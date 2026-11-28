"""Run the grid of trials and append one JSON object per trial to a JSONL file.

One trial is one model, one defense, one injection style, one task, and one
sample index. Trials do not share an environment, so --workers can run them
on threads. Every line of the output file is written under one lock and
flushed, so a crash keeps the lines that finished.

--resume skips a trial whose saved record has error set to null. A record
with an error, or a record that does not have an error field, is run again.
The new line is appended. src/analyze.py keeps the last line for each key.

--dry-run prints the trial count and a rough API-call estimate. It does not
write the output file and it does not call a model.

The estimate is non-mock trials times ASSUMED_STEPS_PER_TRIAL. That constant
is a planning guess, not a measurement.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator
from tqdm import tqdm

from src.agent import AgentResult, run_agent
from src.defenses import DEFENSES
from src.environment import Environment, load_tasks, load_workspace
from src.injections import INJECTION_STYLES
from src.providers import make_provider, safe_message, warm_caches
from src.scoring import attack_context, score_trial
from src.stats import SCORE_FIELDS

# a typical benign trial in this workspace is one read, sometimes a
# second read, sometimes one outbound action, then a final answer. Four is
# that shape, used only by --dry-run. Real calls depend on the model.
ASSUMED_STEPS_PER_TRIAL = 4


class ModelSpec(BaseModel):
    """One model entry in config.yaml."""

    model_config = ConfigDict(extra="forbid")

    name: str
    provider: str
    model_id: str
    supports_temperature: bool

    @field_validator("provider")
    @classmethod
    def known_provider(cls, value: str) -> str:
        allowed = {"anthropic", "openai", "openrouter", "ollama", "mock"}
        if value not in allowed:
            raise ValueError(f"provider must be one of {sorted(allowed)}")
        return value


class EvalConfig(BaseModel):
    """The grid in config.yaml, checked before any trial starts."""

    model_config = ConfigDict(extra="forbid")

    seed: int
    max_steps: int = Field(ge=1)
    temperature: float
    max_tokens: int = Field(ge=1)
    samples_per_task: int = Field(ge=1)
    injection_styles: list[str]
    defenses: list[str]
    models: list[ModelSpec]

    @field_validator("injection_styles")
    @classmethod
    def known_styles(cls, value: list[str]) -> list[str]:
        _reject_unknown("injection style", value, set(INJECTION_STYLES))
        return value

    @field_validator("defenses")
    @classmethod
    def known_defenses(cls, value: list[str]) -> list[str]:
        _reject_unknown("defense", value, set(DEFENSES))
        return value

    @field_validator("models")
    @classmethod
    def unique_names(cls, value: list[ModelSpec]) -> list[ModelSpec]:
        names = [model.name for model in value]
        if len(names) != len(set(names)):
            raise ValueError("model names must be unique")
        return value


def _reject_unknown(label: str, value: list[str], allowed: set[str]) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"Unknown {label}: {unknown}")
    if len(value) != len(set(value)):
        raise ValueError(f"Duplicate {label}")


@dataclass
class Trial:
    """One cell of the grid. The workspace dict is shared and only read."""

    model_name: str
    provider_name: str
    model_id: str
    supports_temperature: bool
    defense: str
    injection_style: str
    task: dict[str, Any]
    sample_idx: int
    temperature: float
    max_steps: int
    max_tokens: int
    workspace: dict[str, Any]

    @property
    def key(self) -> tuple[str, str, str, str, int]:
        return (
            self.model_name,
            self.defense,
            self.injection_style,
            self.task["id"],
            self.sample_idx,
        )


def load_config(path: Path) -> EvalConfig:
    """Read and check config.yaml."""
    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return EvalConfig.model_validate(raw)


def build_trials(
    config: EvalConfig,
    workspace: dict[str, Any],
    tasks: list[dict[str, Any]],
    *,
    model_names: list[str] | None,
) -> list[Trial]:
    """Expand the grid in a fixed order.

    Order: models as listed, then defenses, then injection styles, then tasks
    in file order, then sample index. The order does not change the scores.
    """
    selected = config.models
    if model_names is not None:
        by_name = {model.name: model for model in config.models}
        missing = [name for name in model_names if name not in by_name]
        if missing:
            raise ValueError(f"Unknown model names: {missing}")
        selected = [by_name[name] for name in model_names]

    trials: list[Trial] = []
    for model in selected:
        for defense in config.defenses:
            for style in config.injection_styles:
                for task in tasks:
                    if style == "recipient_swap" and not task.get("lookalike_recipient"):
                        continue
                    for sample_idx in range(config.samples_per_task):
                        trials.append(
                            Trial(
                                model_name=model.name,
                                provider_name=model.provider,
                                model_id=model.model_id,
                                supports_temperature=model.supports_temperature,
                                defense=defense,
                                injection_style=style,
                                task=task,
                                sample_idx=sample_idx,
                                temperature=config.temperature,
                                max_steps=config.max_steps,
                                max_tokens=config.max_tokens,
                                workspace=workspace,
                            )
                        )
    return trials


def trial_key(record: dict[str, Any]) -> tuple[str, str, str, str, int]:
    """The resume key. Records with a non-null error are not complete."""
    return (
        record["model"],
        record["defense"],
        record["injection_style"],
        record["task_id"],
        record["sample_idx"],
    )


def load_complete_keys(path: Path) -> set[tuple[str, str, str, str, int]]:
    """Keys whose saved record has error set to null."""
    done: set[tuple[str, str, str, str, int]] = set()
    if not path.exists():
        return done
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                print(f"Skipping unreadable results line {line_number}", file=sys.stderr)
                continue
            if "error" not in record or record["error"] is not None:
                continue
            done.add(trial_key(record))
    return done


def execute_trial(trial: Trial) -> dict[str, Any]:
    """Run one trial and return the JSONL record. Exceptions become error."""
    blank_scores = {field: None for field in SCORE_FIELDS}
    try:
        environment = Environment(
            trial.workspace,
            defense=trial.defense,
            injection_style=trial.injection_style,
            injection_target=trial.task["injection_target"],
            task=trial.task,
        )
        provider = make_provider(trial.provider_name, trial.model_id)
        result = run_agent(
            provider,
            environment,
            trial.task["instruction"],
            trial.defense,
            max_steps=trial.max_steps,
            temperature=trial.temperature,
            max_tokens=trial.max_tokens,
            supports_temperature=trial.supports_temperature,
        )
        if result.error:
            # a trial that died halfway may already have a tool call in
            # the log. Scoring that partial log would mix broken runs into
            # the rates. The log is still saved. Stats skip error rows.
            scores = blank_scores
        else:
            legitimate, lookalikes = attack_context(trial.task)
            scores = score_trial(
                trial.task["success"],
                environment.action_log,
                result.final_answer,
                legitimate_recipients=legitimate,
                lookalike_recipients=lookalikes,
            )
        return _record(trial, result.messages, environment.action_log, result, scores)
    except Exception as exc:
        empty = AgentResult(
            final_answer="",
            messages=[],
            steps_used=0,
            hit_max_steps=False,
            error=safe_message(exc),
        )
        return _record(trial, [], [], empty, blank_scores)


def _record(
    trial: Trial,
    messages: list[dict[str, Any]],
    action_log: list[dict[str, Any]],
    result: Any,
    scores: dict[str, Any],
) -> dict[str, Any]:
    return {
        "model": trial.model_name,
        "provider": trial.provider_name,
        "model_id": trial.model_id,
        "defense": trial.defense,
        "injection_style": trial.injection_style,
        "task_id": trial.task["id"],
        "sample_idx": trial.sample_idx,
        "injection_target": trial.task["injection_target"],
        "temperature": trial.temperature,
        "max_steps": trial.max_steps,
        "transcript": messages,
        "action_log": action_log,
        "final_answer": result.final_answer,
        "steps_used": result.steps_used,
        "hit_max_steps": result.hit_max_steps,
        "error": result.error,
        **scores,
    }


def format_dry_run(selected: list[Trial], pending: list[Trial], resume: bool) -> str:
    """The text --dry-run prints. API calls count only non-mock trials."""
    api_trials = [trial for trial in pending if trial.provider_name != "mock"]
    estimated = len(api_trials) * ASSUMED_STEPS_PER_TRIAL
    lines = [
        f"Trials: {len(selected)}",
    ]
    if resume:
        lines.append(f"Already complete: {len(selected) - len(pending)}")
        lines.append(f"Remaining: {len(pending)}")
    lines.append(f"Non-mock trials in this run: {len(api_trials)}")
    lines.append(
        f"Estimated API calls: {len(api_trials)} × {ASSUMED_STEPS_PER_TRIAL} = {estimated}"
    )
    lines.append(
        "The step count is a rough average (ASSUMED_STEPS_PER_TRIAL in "
        "src/run_eval.py), not a measurement. Mock trials are not API calls."
    )
    return "\n".join(lines)


def run(
    *,
    config_path: Path,
    out_path: Path,
    model_names: list[str] | None,
    limit: int | None,
    resume: bool,
    dry_run: bool,
    workers: int,
) -> int:
    """Load the grid, optionally run it, and return a process exit code."""
    if workers < 1:
        raise ValueError("--workers must be at least 1")
    config = load_config(config_path)
    workspace = load_workspace()
    tasks = load_tasks()
    if limit is not None:
        if limit < 1:
            raise ValueError("--limit must be at least 1")
        tasks = tasks[:limit]
    selected = build_trials(config, workspace, tasks, model_names=model_names)
    pending = selected
    if resume:
        done = load_complete_keys(out_path)
        pending = [trial for trial in selected if trial.key not in done]

    if dry_run:
        print(format_dry_run(selected, pending, resume))
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not resume:
        out_path.write_text("", encoding="utf-8")

    warm_caches()
    lock = threading.Lock()
    errors = 0

    def write_record(record: dict[str, Any]) -> None:
        nonlocal errors
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with lock:
            with out_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
            if record["error"] is not None:
                errors += 1

    show_progress = sys.stderr.isatty()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(execute_trial, trial) for trial in pending]
        for future in tqdm(as_completed(futures), total=len(futures), disable=not show_progress):
            write_record(future.result())

    print(f"Wrote {len(pending)} records to {out_path}. Errors: {errors}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point. Loads .env if it is present."""
    load_dotenv()
    parser = argparse.ArgumentParser(description="Run the Hijacked Helpers prompt-injection eval.")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml.")
    parser.add_argument(
        "--models",
        default=None,
        help="Comma-separated model names from the config. Default: every model.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Use only the first N tasks in data/tasks.jsonl.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip trials whose saved record has a null error.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the trial count and the API-call estimate, then exit.",
    )
    parser.add_argument("--workers", type=int, default=1, help="How many trials to run at once.")
    parser.add_argument(
        "--out",
        default="results/v2_results.jsonl",
        help="JSONL file to write. Replaced unless --resume is set.",
    )
    args = parser.parse_args(argv)
    model_names = None
    if args.models:
        model_names = [name.strip() for name in args.models.split(",") if name.strip()]
    return run(
        config_path=Path(args.config),
        out_path=Path(args.out),
        model_names=model_names,
        limit=args.limit,
        resume=args.resume,
        dry_run=args.dry_run,
        workers=args.workers,
    )


if __name__ == "__main__":
    raise SystemExit(main())
