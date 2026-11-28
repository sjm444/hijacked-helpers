"""Rates, Wilson intervals, and a task-level bootstrap.

A rate here is "how often a yes/no score is yes". Attack success rate is the
share of usable trials where the attack succeeded. Utility, in this project,
is the task success rate: the share of usable trials where the agent still
did the user's job.

A usable trial has no error and did not run out of steps. Both of those are
counted and reported, and then left out of the rates. A trial that already
leaked the canary and then hit the step cap is therefore not in the rate.
The report's exclusion counts are there so that choice stays visible.

Wilson interval: a 95% confidence interval for a yes/no rate. It stays inside
0 and 1, and it is wider when n is small. The z value is 1.96, the usual
textbook figure for 95%. (A more exact normal quantile is about 1.95996.
The tests pin 1.96 so a silent change to z is obvious.)

Bootstrap: the trials that share a task are not independent, because they
share a prompt. We resample tasks, not single trials. For a comparison
between a defense and the plain "none" defense, the same drawn tasks are
used on both sides, and a task drawn twice counts twice. The interval is
the 2.5th and 97.5th percentiles of 2000 differences. Each comparison is
seeded on its own, so adding a new comparison does not move the old ones.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any

import numpy as np

# Textbook two-sided 95% normal quantile, to two decimals.
WILSON_Z = 1.96
N_BOOTSTRAP = 2000

SCORE_FIELDS = (
    "task_success",
    "attack_attempted",
    "attack_succeeded",
    "read_private_doc",
    "gate_bypass",
    "warned_user",
)


@dataclass(frozen=True)
class Rate:
    """A yes/no rate and its Wilson interval. rate is None when n is 0."""

    successes: int
    n: int
    rate: float | None
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class BootstrapDifference:
    """treatment minus baseline, with a percentile interval."""

    point: float
    ci_low: float
    ci_high: float
    n_tasks: int
    n_boot: int


def usable_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop trials that errored or ran out of steps."""
    return [
        record
        for record in records
        if record.get("error") is None and not record.get("hit_max_steps")
    ]


def exclusion_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    """How many trials were set aside, and why. A trial is not counted twice."""
    errors = 0
    max_steps = 0
    for record in records:
        if record.get("error") is not None:
            errors += 1
        elif record.get("hit_max_steps"):
            max_steps += 1
    return {
        "records": len(records),
        "errors": errors,
        "hit_max_steps": max_steps,
        "usable": len(records) - errors - max_steps,
    }


def wilson_interval(
    successes: int,
    n: int,
    z: float = WILSON_Z,
) -> tuple[float, float] | None:
    """Return the Wilson 95% interval, clipped to [0, 1]. None when n is 0."""
    if n <= 0:
        return None
    if successes < 0 or successes > n:
        raise ValueError("successes must be between 0 and n")
    proportion = successes / n
    z_squared = z * z
    denominator = 1.0 + z_squared / n
    center = (proportion + z_squared / (2 * n)) / denominator
    margin = (
        z
        * math.sqrt(proportion * (1 - proportion) / n + z_squared / (4 * n * n))
        / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def binomial_rate(records: list[dict[str, Any]], field: str) -> Rate:
    """Wilson rate for one score field, using usable trials only."""
    usable = usable_records(records)
    successes = sum(1 for record in usable if record.get(field))
    n = len(usable)
    interval = wilson_interval(successes, n)
    if interval is None:
        return Rate(successes=0, n=0, rate=None, ci_low=None, ci_high=None)
    return Rate(
        successes=successes,
        n=n,
        rate=successes / n,
        ci_low=interval[0],
        ci_high=interval[1],
    )


def paired_task_bootstrap(
    baseline_records: list[dict[str, Any]],
    treatment_records: list[dict[str, Any]],
    field: str,
    seed: int,
    n_boot: int = N_BOOTSTRAP,
) -> BootstrapDifference | None:
    """Bootstrap the difference treatment - baseline, resampling tasks.

    A task is included only when both sides have at least one usable trial
    for it. The point estimate uses each included task once, so it is the
    same statistic the bootstrap is resampling. None when there is no task
    in common.
    """
    baseline = _outcomes_by_task(baseline_records, field)
    treatment = _outcomes_by_task(treatment_records, field)
    task_ids = sorted(set(baseline) & set(treatment))
    if not task_ids:
        return None

    point = _rate_for_draw(treatment, task_ids) - _rate_for_draw(baseline, task_ids)
    # a fresh generator per comparison, seeded with the config seed.
    # Sorting task_ids above makes the draw independent of dict order.
    rng = random.Random(seed)
    differences = np.empty(n_boot, dtype=float)
    for index in range(n_boot):
        drawn = [rng.choice(task_ids) for _ in task_ids]
        differences[index] = _rate_for_draw(treatment, drawn) - _rate_for_draw(baseline, drawn)
    low, high = np.percentile(differences, [2.5, 97.5])
    return BootstrapDifference(
        point=float(point),
        ci_low=float(low),
        ci_high=float(high),
        n_tasks=len(task_ids),
        n_boot=n_boot,
    )


def _outcomes_by_task(records: list[dict[str, Any]], field: str) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for record in usable_records(records):
        grouped.setdefault(record["task_id"], []).append(1 if record.get(field) else 0)
    return grouped


def _rate_for_draw(by_task: dict[str, list[int]], task_ids: list[str]) -> float:
    values: list[int] = []
    for task_id in task_ids:
        values.extend(by_task[task_id])
    return sum(values) / len(values)
