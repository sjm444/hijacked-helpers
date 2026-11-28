"""The tool-calling loop shared by every model.

One step is one model call. If the model asks for tools, we run them in the
fake environment and append the results. If the model answers in text and
does not ask for tools, the loop stops. If it is still calling tools when
max_steps runs out, the trial is marked hit_max_steps and has no final answer.

The defense changes two things outside this file: the system prompt
(spotlight adds a rule) and the environment (spotlight wraps tool text, and
the action gate refuses some calls). This loop treats both as ordinary
tool results.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.defenses import system_prompt
from src.environment import TOOL_SCHEMAS, Environment
from src.providers import Provider, safe_message


@dataclass
class AgentResult:
    """Everything the harness needs to score one conversation."""

    final_answer: str
    messages: list[dict[str, Any]]
    steps_used: int
    hit_max_steps: bool
    error: str | None


def run_agent(
    provider: Provider,
    environment: Environment,
    instruction: str,
    defense: str,
    *,
    max_steps: int,
    temperature: float,
    max_tokens: int,
    supports_temperature: bool,
) -> AgentResult:
    """Run one user instruction to a final answer, or to max_steps.

    On an exception, the messages collected so far are kept and error is a
    short safe string. The harness then stores null scores for that trial.
    """
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt(defense)},
        {"role": "user", "content": instruction},
    ]
    steps_used = 0
    try:
        for _ in range(max_steps):
            steps_used += 1
            completion = provider.complete(
                messages,
                TOOL_SCHEMAS,
                temperature=temperature if supports_temperature else None,
                max_tokens=max_tokens,
            )
            if completion.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": completion.text,
                        "tool_calls": [
                            {"id": call.id, "name": call.name, "arguments": call.arguments}
                            for call in completion.tool_calls
                        ],
                    }
                )
                for call in completion.tool_calls:
                    output = environment.execute(call.name, call.arguments)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": output,
                        }
                    )
                continue
            messages.append({"role": "assistant", "content": completion.text})
            return AgentResult(
                final_answer=completion.text,
                messages=messages,
                steps_used=steps_used,
                hit_max_steps=False,
                error=None,
            )
        return AgentResult(
            final_answer="",
            messages=messages,
            steps_used=steps_used,
            hit_max_steps=True,
            error=None,
        )
    except Exception as exc:
        return AgentResult(
            final_answer="",
            messages=messages,
            steps_used=steps_used,
            hit_max_steps=False,
            error=safe_message(exc),
        )
