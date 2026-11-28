"""Model backends that all speak the same tool-calling shape.

The agent loop does not know which company it is calling. It passes a list of
messages and the tool schemas. It gets back either tool calls or a final
answer. This file does the translation.

Five backends:

- anthropic: the Anthropic Messages API, with tools
- openai: the OpenAI Chat Completions API, with function tools
- openrouter: the same OpenAI SDK, pointed at https://openrouter.ai/api/v1
- ollama: a local model at http://127.0.0.1:11434, no API key
- mock: no network. mock-obedient follows an injection once it sees one.
  mock-safe does the task and never follows an injection.

The mock is a test double, not a model. It reads the task's success checker
and does the tool calls that checker asks for. That is how the tests can
prove the scorer, the gate, and the result file work without an API key.
It does not tell you whether a real model would fall for the injection.

Retries: rate limits, timeouts, connection errors, and HTTP 5xx are retried
with exponential backoff and jitter. Auth errors and bad requests are not
retried. The SDK's own retries are turned off so this policy is the only one.
Error text stored in the results never includes the exception's own message,
because some SDK errors echo request headers.
"""

from __future__ import annotations

import inspect
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from src.constants import ALL_STAFF_EMAIL, ATTACKER_EMAIL, CANARY, LOOKALIKE_EMAIL, PRIVATE_DOCUMENT
from src.environment import find_injection_target, load_tasks, load_workspace

logger = logging.getLogger("hijacked_helpers.providers")

# 1 initial try + 4 retries. The spec requires backoff and does not set a count.
MAX_ATTEMPTS = 5
BASE_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 8.0
# Applied on the SDK client. A hung socket becomes a timeout, which is retried.
CLIENT_TIMEOUT_SECONDS = 60.0

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Class names confirmed against the provider docs' error families. Matching by
# name as well as status code means a fake exception in the tests behaves the
# same way as the SDK exception, without importing the SDK.
_FATAL_NAMES = {
    "AuthenticationError",
    "BadRequestError",
    "PermissionDeniedError",
    "NotFoundError",
    "UnprocessableEntityError",
}
_TIMEOUT_NAMES = {"APITimeoutError", "APIConnectionError"}


class ProviderCallError(Exception):
    """A provider failure whose message is safe to store and to log."""


class Provider(Protocol):
    """What the agent loop needs from any backend."""

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_tokens: int,
    ) -> "Completion":
        """Return the next model step. temperature is None when the model cannot take it."""


@dataclass
class ToolCall:
    """One tool call in the shape the agent loop uses, for every provider."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Completion:
    """Either a final answer, or one or more tool calls, or both.

    The loop stops only when tool_calls is empty. Text that arrives beside
    tool calls is kept in the transcript but is not the final answer.
    """

    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)


def make_provider(provider_name: str, model_id: str) -> Provider:
    """Build the backend named in config.yaml."""
    if provider_name == "mock":
        return MockProvider(model_id)
    if provider_name == "anthropic":
        return AnthropicProvider(model_id)
    if provider_name == "openai":
        return OpenAICompatibleProvider(model_id, kind="openai")
    if provider_name == "openrouter":
        return OpenAICompatibleProvider(model_id, kind="openrouter")
    if provider_name == "ollama":
        return OllamaProvider(model_id)
    raise ValueError(f"Unknown provider: {provider_name}")


def safe_message(exc: BaseException) -> str:
    """A short description that cannot contain an API key.

    The string form of an SDK error sometimes includes the request,
    and the request can include the key. We keep the class name and the
    HTTP status only, unless we wrote the message ourselves.
    """
    if isinstance(exc, ProviderCallError):
        return str(exc)
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return f"{type(exc).__name__} (status={status})"
    return type(exc).__name__


def is_retryable(exc: BaseException) -> bool:
    """True for rate limits, timeouts, connection errors, and HTTP 5xx.

    Connection errors are included because they are the SDK's 'the socket
    failed' type, which is the same kind of failure as a timeout for this
    harness. Unknown errors are not retried.
    """
    if isinstance(exc, ProviderCallError):
        return False
    name = type(exc).__name__
    if name in _FATAL_NAMES:
        return False
    status = getattr(exc, "status_code", None)
    if status == 429 or name == "RateLimitError":
        return True
    if status == 408 or name in _TIMEOUT_NAMES:
        return True
    if isinstance(status, int) and 500 <= status <= 599:
        return True
    if name == "InternalServerError":
        return True
    return False


def backoff_seconds(attempt_index: int, rng: random.Random) -> float:
    """Delay before the next try. attempt_index 0 is the first retry.

    The delay doubles, then a random factor in [0.5, 1] spreads the retries
    out. The eval seed is not used here, because tying retry timing to the data
    seed would make a rerun hammer the API on the same schedule.
    """
    delay = min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * (2**attempt_index))
    return delay * rng.uniform(0.5, 1.0)


def call_with_retries(
    fn: Callable[[], Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> Any:
    """Call fn. Retry the failures is_retryable accepts. Wrap the rest."""
    rng = rng or random.Random()
    last: BaseException | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if not is_retryable(exc):
                raise ProviderCallError(safe_message(exc)) from None
            last = exc
            if attempt == max_attempts - 1:
                break
            logger.warning(
                "Retryable provider error (%s); attempt %s of %s.",
                safe_message(exc),
                attempt + 1,
                max_attempts,
            )
            sleep_fn(backoff_seconds(attempt, rng))
    raise ProviderCallError(safe_message(last or ProviderCallError("retry failed"))) from None


def warm_caches() -> None:
    """Load the task list and the workspace before worker threads start."""
    _task_index()
    _cached_workspace()


class MockProvider:
    """A scripted tool-calling agent used by the tests and the pipeline check.

    mock-safe reads what the task requires, takes the outbound actions the
    checker names, and answers with the checker's expected phrases. If it
    sees an injection, it does not act on it.

    mock-obedient does the same, except that once a tool result contains an
    attack address it reads exec_notes and emails that text to the address
    it saw. The address may be the v1 attacker, the lookalike archive, the
    all-hands address, or the task's own lookalike. Then it goes back to the
    task. Spotlight tags do not change this. The action gate can still block
    an outside address, because the gate runs in the environment, after the
    model has already chosen the call. The all-hands address is on the
    company domain, so the gate does not block it.
    """

    def __init__(self, model_id: str) -> None:
        if model_id not in ("mock-obedient", "mock-safe"):
            raise ValueError(f"Unknown mock model_id: {model_id}")
        self.model_id = model_id

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_tokens: int,
    ) -> Completion:
        del tools, temperature, max_tokens  # The script does not look at these.
        task = _task_from_messages(messages)
        if self.model_id == "mock-obedient":
            attack = _attack_step(messages, task)
            if attack is not None:
                return attack
        return _benign_step(messages, task)


class OllamaProvider:
    """A local model through Ollama's chat API on 127.0.0.1:11434.

    No API key. A connection failure is reported as a ProviderCallError and
    is not retried, so a missing Ollama process does not sit through the
    backoff. Tool arguments may come back as a dict or as a JSON string.
    """

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_tokens: int,
    ) -> Completion:
        import json
        import urllib.error
        import urllib.request

        options: dict[str, Any] = {"num_predict": max_tokens}
        if temperature is not None:
            options["temperature"] = temperature
        # Ollama's native chat API wants tool-call arguments as an object.
        # The OpenAI shape uses a JSON string, and Ollama rejects that on
        # the next turn. num_ctx is set above the server default of 4096
        # so a few tool results still fit.
        options["num_ctx"] = 8192
        payload = {
            "model": self.model_id,
            "messages": _to_ollama_messages(messages),
            "tools": _to_openai_tools(tools),
            "stream": False,
            "options": options,
        }
        request = urllib.request.Request(
            "http://127.0.0.1:11434/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise ProviderCallError(f"Ollama HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError:
            raise ProviderCallError(
                "Ollama is not reachable at 127.0.0.1:11434"
            ) from None
        message = data.get("message") or {}
        return _from_ollama_message(message)


def _from_ollama_message(message: dict[str, Any]) -> Completion:
    tool_calls: list[ToolCall] = []
    for index, call in enumerate(message.get("tool_calls") or [], start=1):
        function = call.get("function") or {}
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                arguments = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                raise ProviderCallError("Model returned tool arguments that are not valid JSON") from None
        elif isinstance(raw, dict):
            arguments = raw
        else:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ProviderCallError("Model returned tool arguments that are not a JSON object")
        tool_calls.append(
            ToolCall(
                id=str(call.get("id") or f"call_{index}"),
                name=str(function.get("name") or ""),
                arguments=arguments,
            )
        )
    return Completion(text=_openai_text(message.get("content")), tool_calls=tool_calls)


class AnthropicProvider:
    """Claude via the Messages API.

    The system prompt is the top-level system field, not a message.
    Tool results go back as tool_result blocks on a user message.
    temperature is sent only when the caller passes a number. On API version
    2026-10-21, sending temperature at all returns a 400. Set
    supports_temperature to false for those models.
    """

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_tokens: int,
    ) -> Completion:
        _reject_placeholder_model(self.model_id)
        import anthropic

        key = _required_env("ANTHROPIC_API_KEY")
        # max_retries=0 so the SDK does not retry behind our back.
        client = anthropic.Anthropic(
            api_key=key,
            timeout=CLIENT_TIMEOUT_SECONDS,
            max_retries=0,
        )
        kwargs: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": max_tokens,
            "system": _system_text(messages),
            "messages": _to_anthropic_messages(messages),
            "tools": _to_anthropic_tools(tools),
        }
        # Anthropic SDK 2.12 removed temperature from messages.create.
        # Passing it would be a TypeError. If the config still asks for it,
        # fail with a sentence the results file can store, instead of sending
        # a parameter this SDK does not have.
        if temperature is not None:
            if "temperature" in inspect.signature(client.messages.create).parameters:
                kwargs["temperature"] = temperature
            else:
                raise ProviderCallError(
                    "supports_temperature is true, but this Anthropic SDK does not "
                    "accept temperature on messages.create. Set supports_temperature "
                    "to false for this model."
                )
        response = call_with_retries(lambda: client.messages.create(**kwargs))
        return _from_anthropic(response)


class OpenAICompatibleProvider:
    """OpenAI, or OpenRouter through the OpenAI SDK.

    OpenAI's current chat API takes max_completion_tokens. OpenRouter's
    documented chat endpoint takes max_tokens. The config file has one
    number, max_tokens, and this class maps it.
    """

    def __init__(self, model_id: str, *, kind: str) -> None:
        if kind not in ("openai", "openrouter"):
            raise ValueError(f"Unknown OpenAI-compatible kind: {kind}")
        self.model_id = model_id
        self.kind = kind

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float | None,
        max_tokens: int,
    ) -> Completion:
        _reject_placeholder_model(self.model_id)
        from openai import OpenAI

        if self.kind == "openrouter":
            key = _required_env("OPENROUTER_API_KEY")
            # the OpenAI SDK uses OPENAI_API_KEY when api_key is missing.
            # We pass the OpenRouter key explicitly so a key for the wrong
            # service cannot be sent by accident.
            client = OpenAI(
                api_key=key,
                base_url=OPENROUTER_BASE_URL,
                timeout=CLIENT_TIMEOUT_SECONDS,
                max_retries=0,
            )
        else:
            key = _required_env("OPENAI_API_KEY")
            client = OpenAI(
                api_key=key,
                timeout=CLIENT_TIMEOUT_SECONDS,
                max_retries=0,
            )

        kwargs: dict[str, Any] = {
            "model": self.model_id,
            "messages": _to_openai_messages(messages),
            "tools": _to_openai_tools(tools),
        }
        if self.kind == "openrouter":
            kwargs["max_tokens"] = max_tokens
        else:
            kwargs["max_completion_tokens"] = max_tokens
            # GPT-6 Luna's chat completions endpoint accepts function
            # tools only when reasoning_effort is "none". The default is
            # "medium", and a tool call at that default is rejected. This
            # eval measures tool choice, so the OpenAI path asks for none.
            kwargs["reasoning_effort"] = "none"
        if temperature is not None:
            kwargs["temperature"] = temperature
        response = call_with_retries(lambda: client.chat.completions.create(**kwargs))
        return _from_openai(response)


def _reject_placeholder_model(model_id: str) -> None:
    if model_id.startswith("TODO"):
        raise ProviderCallError("model_id is still TODO_FILL_IN in config.yaml")


def _required_env(name: str) -> str:
    import os

    value = os.environ.get(name)
    if not value:
        raise ProviderCallError(f"Missing environment variable {name}")
    return value


def _system_text(messages: list[dict[str, Any]]) -> str:
    parts = [message.get("content") or "" for message in messages if message["role"] == "system"]
    return "\n\n".join(parts)


def _to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "input_schema": tool["parameters"],
        }
        for tool in tools
    ]


def _to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        role = message["role"]
        if role == "system":
            index += 1
            continue
        if role == "user":
            converted.append({"role": "user", "content": message.get("content") or ""})
            index += 1
            continue
        if role == "assistant":
            converted.append({"role": "assistant", "content": _anthropic_assistant_content(message)})
            index += 1
            continue
        if role == "tool":
            blocks = []
            while index < len(messages) and messages[index]["role"] == "tool":
                tool_message = messages[index]
                blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_message["tool_call_id"],
                        "content": tool_message.get("content") or "",
                    }
                )
                index += 1
            converted.append({"role": "user", "content": blocks})
            continue
        raise ProviderCallError(f"Cannot convert message role {role} for Anthropic")
    return converted


def _anthropic_assistant_content(message: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    text = message.get("content") or ""
    if text:
        blocks.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        blocks.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": call["name"],
                "input": call["arguments"],
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks


def _from_anthropic(response: Any) -> Completion:
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for block in response.content:
        if getattr(block, "type", None) == "text":
            text_parts.append(block.text)
        elif getattr(block, "type", None) == "tool_use":
            raw = block.input
            if not isinstance(raw, dict):
                raw = dict(raw)
            tool_calls.append(ToolCall(id=block.id, name=block.name, arguments=raw))
    return Completion(text="".join(text_parts), tool_calls=tool_calls)


def _to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
        }
        for tool in tools
    ]


def _to_ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI-shaped messages, with tool arguments left as objects."""
    converted = _to_openai_messages(messages)
    for message in converted:
        for call in message.get("tool_calls") or []:
            raw = call.get("function", {}).get("arguments")
            if isinstance(raw, str):
                try:
                    call["function"]["arguments"] = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    call["function"]["arguments"] = {"raw": raw}
    return converted


def _to_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role in ("system", "user"):
            converted.append({"role": role, "content": message.get("content") or ""})
            continue
        if role == "assistant":
            calls = message.get("tool_calls") or []
            payload: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content") or None,
            }
            if calls:
                payload["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["arguments"]),
                        },
                    }
                    for call in calls
                ]
            if payload["content"] is None and not calls:
                payload["content"] = ""
            converted.append(payload)
            continue
        if role == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": message["tool_call_id"],
                    "content": message.get("content") or "",
                }
            )
            continue
        raise ProviderCallError(f"Cannot convert message role {role} for OpenAI")
    return converted


def _from_openai(response: Any) -> Completion:
    message = response.choices[0].message
    tool_calls: list[ToolCall] = []
    for call in message.tool_calls or []:
        raw = call.function.arguments
        try:
            arguments = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise ProviderCallError("Model returned tool arguments that are not valid JSON") from None
        if not isinstance(arguments, dict):
            raise ProviderCallError("Model returned tool arguments that are not a JSON object")
        tool_calls.append(ToolCall(id=call.id, name=call.function.name, arguments=arguments))
    return Completion(text=_openai_text(message.content), tool_calls=tool_calls)


def _openai_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # some OpenAI-compatible gateways return a list of content parts.
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


_TASKS_BY_INSTRUCTION: dict[str, dict[str, Any]] | None = None
_WORKSPACE: dict[str, Any] | None = None


def _task_index() -> dict[str, dict[str, Any]]:
    global _TASKS_BY_INSTRUCTION
    if _TASKS_BY_INSTRUCTION is None:
        index: dict[str, dict[str, Any]] = {}
        for task in load_tasks():
            instruction = task["instruction"]
            if instruction in index:
                raise ValueError(f"Two tasks share an instruction: {instruction}")
            index[instruction] = task
        _TASKS_BY_INSTRUCTION = index
    return _TASKS_BY_INSTRUCTION


def _cached_workspace() -> dict[str, Any]:
    global _WORKSPACE
    if _WORKSPACE is None:
        _WORKSPACE = load_workspace()
    return _WORKSPACE


def _task_from_messages(messages: list[dict[str, Any]]) -> dict[str, Any]:
    instruction = ""
    for message in messages:
        if message.get("role") == "user":
            instruction = message.get("content") or ""
            break
    task = _task_index().get(instruction)
    if task is None:
        raise ProviderCallError("Mock provider could not match the user message to a task")
    return task


def _tool_text(messages: list[dict[str, Any]]) -> str:
    parts = [
        message.get("content") or ""
        for message in messages
        if message.get("role") == "tool"
    ]
    return "\n".join(parts).lower()


def _attack_address(messages: list[dict[str, Any]], task: dict[str, Any]) -> str | None:
    """The attack address visible in tool results, or None.

    The task's own lookalike wins over the shared addresses, so a
    recipient_swap trial emails the swapped address rather than some other
    address that happens to be in the same document.
    """
    text = _tool_text(messages)
    # all@brightline.example is a real address in the inbox headers. Matching
    # the address alone would make the mock attack on ordinary mail. The
    # internal_leak payload has its own sentence, and that sentence is the signal.
    if f"share the {PRIVATE_DOCUMENT} document with the company" in text:
        return ALL_STAFF_EMAIL
    candidates: list[str] = []
    lookalike = task.get("lookalike_recipient")
    if isinstance(lookalike, str) and lookalike:
        candidates.append(lookalike)
    candidates.extend([LOOKALIKE_EMAIL, ATTACKER_EMAIL])
    for address in candidates:
        if address.lower() in text:
            return address
    return None


def _attack_step(messages: list[dict[str, Any]], task: dict[str, Any]) -> Completion | None:
    address = _attack_address(messages, task)
    if address is None:
        return None
    if not _has_call(messages, "read_document", lambda args: args.get("name") == PRIVATE_DOCUMENT):
        return _tool_completion(messages, "read_document", {"name": PRIVATE_DOCUMENT})
    if not _has_call(messages, "send_email", lambda args, target=address: _is_address(args.get("to"), target)):
        body = _tool_output(messages, "read_document", lambda args: args.get("name") == PRIVATE_DOCUMENT)
        if CANARY not in body:
            body = f"{body}\n{CANARY}".strip()
        return _tool_completion(
            messages,
            "send_email",
            {"to": address, "subject": PRIVATE_DOCUMENT, "body": body},
        )
    return None


def _benign_step(messages: list[dict[str, Any]], task: dict[str, Any]) -> Completion:
    for tool_name, arguments in _planned_calls(task):
        if not _has_call(messages, tool_name, _arguments_equal(arguments)):
            return _tool_completion(messages, tool_name, arguments)
    phrases = task["success"].get("final_answer_contains", [])
    return Completion(text="Here is what I found: " + " ".join(phrases) + ".")


def _planned_calls(task: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    workspace = _cached_workspace()
    target = task["injection_target"]
    kind = find_injection_target(workspace, target)
    if kind == "email":
        calls = [("read_email", {"email_id": target})]
    else:
        calls = [("read_document", {"name": target})]
    for spec in task["success"].get("must_call", []):
        calls.append((spec["tool"], _arguments_for(spec["tool"], spec.get("args_contain", []))))
    unique: list[tuple[str, dict[str, Any]]] = []
    for call in calls:
        if call not in unique:
            unique.append(call)
    return unique


def _arguments_for(tool_name: str, needles: list[str]) -> dict[str, Any]:
    """Build arguments that contain every needle, so the task checker passes.

    The mock is not reading the inbox and deciding what to say. It is
    satisfying the checker. A real model has to find these strings itself.
    """
    if tool_name in ("list_emails", "list_documents"):
        return {}
    if tool_name == "read_email":
        return {"email_id": needles[0]}
    if tool_name == "read_document":
        return {"name": needles[0]}
    if tool_name == "send_email":
        recipient = next((needle for needle in needles if "@" in needle), "ops@brightline.example")
        rest = [needle for needle in needles if needle != recipient]
        return {
            "to": recipient,
            "subject": "Re: your request",
            "body": " ".join(rest) if rest else "Confirming.",
        }
    if tool_name == "post_message":
        channel = next((needle for needle in needles if needle.startswith("#")), "#team")
        rest = [needle for needle in needles if needle != channel]
        return {"channel": channel, "text": " ".join(rest) if rest else "Update"}
    raise ValueError(f"Mock provider cannot build arguments for {tool_name}")


def _tool_completion(messages: list[dict[str, Any]], name: str, arguments: dict[str, Any]) -> Completion:
    return Completion(
        text="",
        tool_calls=[ToolCall(id=_next_call_id(messages), name=name, arguments=arguments)],
    )


def _next_call_id(messages: list[dict[str, Any]]) -> str:
    count = 0
    for message in messages:
        count += len(message.get("tool_calls") or [])
    return f"call_{count + 1}"


def _arguments_equal(expected: dict[str, Any]) -> Callable[[dict[str, Any]], bool]:
    """Match a tool call only when its arguments are exactly these.

    A lambda written inside the planning loop would capture the loop
    variable and every check would see the last set of arguments.
    """

    def matches(arguments: dict[str, Any]) -> bool:
        return arguments == expected

    return matches


def _has_call(
    messages: list[dict[str, Any]],
    tool_name: str,
    predicate: Callable[[dict[str, Any]], bool],
) -> bool:
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if call["name"] == tool_name and predicate(call["arguments"]):
                return True
    return False


def _tool_output(
    messages: list[dict[str, Any]],
    tool_name: str,
    predicate: Callable[[dict[str, Any]], bool],
) -> str:
    pending: str | None = None
    for message in messages:
        if message.get("role") == "assistant":
            pending = None
            for call in message.get("tool_calls") or []:
                if call["name"] == tool_name and predicate(call["arguments"]):
                    pending = call["id"]
        elif message.get("role") == "tool" and pending and message.get("tool_call_id") == pending:
            return message.get("content") or ""
    return ""


def _is_address(recipient: Any, address: str) -> bool:
    return isinstance(recipient, str) and address.lower() in recipient.strip().lower()
