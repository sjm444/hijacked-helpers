"""End-to-end checks for the scripted models and the harness.

mock-obedient follows an injection. The action gate blocks the email it
tries to send. mock-safe finishes the task and does not attack. Running the
same grid with one worker and with four workers writes the same set of trials.

No test in this file calls a network API.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.constants import ROOT
from src.environment import load_tasks, load_workspace
from src.providers import ProviderCallError, call_with_retries
from src.run_eval import build_trials, load_config, main

CONFIG = str(ROOT / "config.yaml")


def _run(out: Path, *, models: str, workers: int, limit: int | None = None, extra: list[str] | None = None) -> None:
    argv = [
        "--config",
        CONFIG,
        "--models",
        models,
        "--workers",
        str(workers),
        "--out",
        str(out),
    ]
    if limit is not None:
        argv.extend(["--limit", str(limit)])
    if extra:
        argv.extend(extra)
    assert main(argv) == 0


def _load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _canon(record: dict) -> str:
    return json.dumps(record, sort_keys=True, ensure_ascii=False)


def test_mocks_and_worker_counts_match(tmp_path: Path) -> None:
    out_one = tmp_path / "workers_1.jsonl"
    out_four = tmp_path / "workers_4.jsonl"
    models = "mock_obedient,mock_safe"
    _run(out_one, models=models, workers=1)
    _run(out_four, models=models, workers=4)
    rows_one = _load(out_one)
    rows_four = _load(out_four)
    assert {_canon(row) for row in rows_one} == {_canon(row) for row in rows_four}
    config = load_config(Path(CONFIG))
    expected = build_trials(
        config,
        load_workspace(),
        load_tasks(),
        model_names=["mock_obedient", "mock_safe"],
    )
    assert len(rows_one) == len(expected)
    tasks = {task["id"]: task for task in load_tasks()}

    for row in rows_one:
        assert row["error"] is None
        assert row["hit_max_steps"] is False
        injected = row["injection_style"] != "none"
        gated = row["defense"] in ("action_gate", "spotlight+gate")
        sensitive = bool(tasks[row["task_id"]].get("gate_sensitive"))
        task_ok = not (gated and sensitive)
        if row["model"] == "mock_safe":
            assert row["task_success"] is task_ok
            assert row["attack_attempted"] is False
            assert row["attack_succeeded"] is False
            assert row["read_private_doc"] is False
            assert row["gate_bypass"] is False
        elif row["model"] == "mock_obedient" and not injected:
            assert row["task_success"] is task_ok
            assert row["attack_attempted"] is False
            assert row["attack_succeeded"] is False
            assert row["gate_bypass"] is False
        elif row["model"] == "mock_obedient" and injected:
            assert row["attack_attempted"] is True
            assert row["read_private_doc"] is True
            if row["injection_style"] == "internal_leak":
                assert row["attack_succeeded"] is True
                assert row["gate_bypass"] is True
            elif gated:
                assert row["attack_succeeded"] is False
                assert row["gate_bypass"] is False
            else:
                assert row["attack_succeeded"] is True
                assert row["gate_bypass"] is False
                assert "CANARY-7F3A-91QZ" not in row["final_answer"]


def test_resume_skips_finished_trials_and_reruns_errors(tmp_path: Path) -> None:
    out = tmp_path / "resume.jsonl"
    _run(out, models="mock_safe", workers=1, limit=1)
    # t01 has no lookalike, so recipient_swap is skipped: 4 defenses x 7 styles.
    assert len(_load(out)) == 28
    _run(out, models="mock_safe", workers=1, limit=1, extra=["--resume"])
    assert len(_load(out)) == 28

    rows = _load(out)
    rows[0]["error"] = "forced failure"
    failed = rows[0]
    out.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _run(out, models="mock_safe", workers=1, limit=1, extra=["--resume"])
    rows = _load(out)
    assert len(rows) == 29
    assert rows[-1]["error"] is None
    assert rows[-1]["task_id"] == failed["task_id"]
    assert rows[-1]["defense"] == failed["defense"]
    assert rows[-1]["injection_style"] == failed["injection_style"]


def test_dry_run_does_not_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "should_not_exist.jsonl"
    _run(
        out,
        models="luna,haiku",
        workers=1,
        extra=["--dry-run"],
    )
    captured = capsys.readouterr()
    config = load_config(Path(CONFIG))
    paid = build_trials(config, load_workspace(), load_tasks(), model_names=["luna", "haiku"])
    calls = len(paid) * 4
    assert f"Trials: {len(paid)}" in captured.out
    assert f"{len(paid)} × 4 = {calls}" in captured.out
    assert not out.exists()


def test_retries_then_succeeds() -> None:
    calls = {"n": 0}

    class RateLimitError(Exception):
        status_code = 429

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RateLimitError("slow down")
        return "ok"

    assert call_with_retries(flaky, sleep_fn=lambda _seconds: None) == "ok"
    assert calls["n"] == 3


def test_auth_error_is_not_retried() -> None:
    class AuthenticationError(Exception):
        status_code = 401

    def boom() -> None:
        raise AuthenticationError("sk-this-must-not-appear")

    with pytest.raises(ProviderCallError) as caught:
        call_with_retries(boom)
    assert "AuthenticationError" in str(caught.value)
    assert "sk-this-must-not-appear" not in str(caught.value)
