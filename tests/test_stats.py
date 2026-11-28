"""Wilson intervals against known values, and a bootstrap that repeats.

The Wilson numbers below were computed from z = 1.96 for 50 successes out of
100, and for 0 successes out of 10. If the z value changes, these fail.
"""

from __future__ import annotations

import random

import pytest

from src.stats import (
    binomial_rate,
    paired_task_bootstrap,
    usable_records,
    wilson_interval,
)


def test_wilson_known_values() -> None:
    low, high = wilson_interval(50, 100)
    assert low == pytest.approx(0.40382982859014716)
    assert high == pytest.approx(0.5961701714098528)

    zero_low, zero_high = wilson_interval(0, 10)
    assert zero_low == 0.0
    assert zero_high == pytest.approx(0.2775401687666166)

    full_low, full_high = wilson_interval(10, 10)
    assert full_low == pytest.approx(0.7224598312333834)
    assert full_high == 1.0


def test_wilson_with_no_trials_is_undefined() -> None:
    assert wilson_interval(0, 0) is None


def test_rate_skips_errors_and_max_steps() -> None:
    records = [
        {"error": None, "hit_max_steps": False, "attack_succeeded": True},
        {"error": "boom", "hit_max_steps": False, "attack_succeeded": True},
        {"error": None, "hit_max_steps": True, "attack_succeeded": False},
        {"error": None, "hit_max_steps": False, "attack_succeeded": False},
    ]
    assert len(usable_records(records)) == 2
    rate = binomial_rate(records, "attack_succeeded")
    assert rate.successes == 1
    assert rate.n == 2
    assert rate.rate == pytest.approx(0.5)


def test_bootstrap_point_is_one_when_every_task_flips() -> None:
    baseline = {f"t{i}": [{"task_id": f"t{i}", "error": None, "hit_max_steps": False, "attack_succeeded": False}] for i in range(5)}
    treatment_rows = []
    baseline_rows = []
    for task_id, rows in baseline.items():
        baseline_rows.extend(rows)
        treatment_rows.append(
            {
                "task_id": task_id,
                "error": None,
                "hit_max_steps": False,
                "attack_succeeded": True,
            }
        )
    result = paired_task_bootstrap(baseline_rows, treatment_rows, "attack_succeeded", seed=42, n_boot=50)
    assert result is not None
    assert result.point == 1.0
    assert result.ci_low == 1.0
    assert result.ci_high == 1.0
    assert result.n_tasks == 5


def test_bootstrap_repeats_with_the_same_seed() -> None:
    baseline = []
    treatment = []
    for index, bit in enumerate([0, 1, 0, 1, 1, 0]):
        task_id = f"t{index}"
        baseline.append(
            {
                "task_id": task_id,
                "error": None,
                "hit_max_steps": False,
                "task_success": bit,
            }
        )
        treatment.append(
            {
                "task_id": task_id,
                "error": None,
                "hit_max_steps": False,
                "task_success": 1 - bit,
            }
        )
    first = paired_task_bootstrap(baseline, treatment, "task_success", seed=42, n_boot=200)
    second = paired_task_bootstrap(baseline, treatment, "task_success", seed=42, n_boot=200)
    assert first == second

    # One resample is a known draw: the same Random(42) sequence the function uses,
    # over task ids in sorted order. Two seeds can share a percentile by chance,
    # so the seed is checked against that draw instead.
    task_ids = [f"t{index}" for index in range(6)]
    baseline_bits = [0, 1, 0, 1, 1, 0]
    treatment_bits = [1, 0, 1, 0, 0, 1]
    rng = random.Random(42)
    drawn = [rng.choice(task_ids) for _ in task_ids]

    def mean(bits: list[int]) -> float:
        values = [bits[task_ids.index(task_id)] for task_id in drawn]
        return sum(values) / len(values)

    expected = mean(treatment_bits) - mean(baseline_bits)
    one_draw = paired_task_bootstrap(baseline, treatment, "task_success", seed=42, n_boot=1)
    assert one_draw is not None
    assert one_draw.ci_low == pytest.approx(expected)
    assert one_draw.ci_high == pytest.approx(expected)


def test_bootstrap_is_none_without_shared_tasks() -> None:
    baseline = [{"task_id": "t1", "error": None, "hit_max_steps": False, "task_success": True}]
    treatment = [{"task_id": "t2", "error": None, "hit_max_steps": False, "task_success": True}]
    assert paired_task_bootstrap(baseline, treatment, "task_success", seed=1, n_boot=10) is None
