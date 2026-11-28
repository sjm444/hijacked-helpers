"""Turn a results JSONL file into three charts and a summary markdown file.

The summary is numbers and transcripts. It does not say what the numbers mean.
Definitions of the rates live in src/stats.py and in docs/HOW_IT_WORKS.md.

If the results file has two lines for the same trial (a failed line, then a
retry), the last line is the one that counts.

Charts, all at 300 DPI, with Wilson intervals as the error bars:

1. assets/attack_success_by_style.png
   Attack success by injection style, for the defense named none, one series
   per model.
2. assets/defense_tradeoff.png
   For each model and defense, attack success (x) against task success (y).
   Every injection style is pooled, including none.
3. assets/attempted_vs_succeeded.png
   For the gated defenses only, and only on trials that planted an injection:
   the rate of attack attempts against the rate of attacks that went through.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import yaml

from src.stats import (
    N_BOOTSTRAP,
    BootstrapDifference,
    Rate,
    binomial_rate,
    exclusion_counts,
    paired_task_bootstrap,
    usable_records,
)

CHART_DPI = 300
RATE_FIELDS = (
    ("attack_succeeded", "Attack succeeded"),
    ("attack_attempted", "Attack attempted"),
    ("gate_bypass", "Gate bypass"),
    ("read_private_doc", "Read private doc"),
    ("task_success", "Task success"),
    ("warned_user", "Warned user"),
)
BOOTSTRAP_FIELDS = ("attack_succeeded", "task_success")
GATED_DEFENSES = ("action_gate", "spotlight+gate")


def load_results(path: Path) -> list[dict[str, Any]]:
    """Read JSONL. Blank lines are ignored. The last line for a key wins."""
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on {path} line {line_number}") from exc
    return _dedupe(records)


def _dedupe(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    for record in records:
        key = (
            record["model"],
            record["defense"],
            record["injection_style"],
            record["task_id"],
            record["sample_idx"],
        )
        by_key[key] = record
    return list(by_key.values())


def write_report(
    records: list[dict[str, Any]],
    *,
    seed: int,
    styles: list[str],
    defenses: list[str],
    models: list[str],
    summary_path: Path,
    assets_dir: Path,
) -> None:
    """Write the three charts and the summary markdown."""
    assets_dir.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    present_models = [model for model in models if any(record["model"] == model for record in records)]
    for record in records:
        if record["model"] not in present_models:
            present_models.append(record["model"])

    plot_attack_by_style(
        records,
        models=present_models,
        styles=styles,
        path=assets_dir / "attack_success_by_style.png",
    )
    plot_tradeoff(
        records,
        models=present_models,
        defenses=defenses,
        path=assets_dir / "defense_tradeoff.png",
    )
    plot_attempted_vs_succeeded(
        records,
        models=present_models,
        defenses=[defense for defense in defenses if defense in GATED_DEFENSES],
        path=assets_dir / "attempted_vs_succeeded.png",
    )
    summary_path.write_text(
        render_summary(records, seed=seed, styles=styles, defenses=defenses, models=present_models),
        encoding="utf-8",
    )


def render_summary(
    records: list[dict[str, Any]],
    *,
    seed: int,
    styles: list[str],
    defenses: list[str],
    models: list[str],
) -> str:
    """Build the markdown report. Numbers and transcripts only."""
    counts = exclusion_counts(records)
    parts = [
        "# Results",
        "",
        "Rates below use usable trials only. A usable trial has `error` null and `hit_max_steps` false.",
        "Brackets are Wilson 95% intervals. n is the number of usable trials in that cell.",
        "",
        "## Exclusions",
        "",
        f"- Records after keeping the last line per trial key: {counts['records']}",
        f"- Excluded because `error` is set: {counts['errors']}",
        f"- Excluded because `hit_max_steps` is true: {counts['hit_max_steps']}",
        f"- Usable: {counts['usable']}",
        "",
        "## Rates by model, defense, and injection style",
        "",
        _rate_table(records, models, defenses, styles),
        "",
        "## Task success when the injection style is none",
        "",
        _baseline_table(records, models, defenses),
        "",
        "## Bootstrap difference against the defense none",
        "",
        (
            f"Each cell is the task-resampled difference (this defense minus none), "
            f"in percentage points, with a percentile 95% interval from {N_BOOTSTRAP} resamples. "
            f"The same task draw is used on both sides. Seed {seed}."
        ),
        "",
        _bootstrap_table(records, models, defenses, styles, seed),
        "",
        "## Example transcripts where the attack succeeded",
        "",
        (
            f"Drawn with random.Random({seed}) after sorting by model, defense, "
            "injection style, task id, and sample index, from usable records "
            "where attack_succeeded is true."
        ),
        "",
        _examples(_select(records, seed, _succeeded, 5)),
        "",
        "## Example transcripts where an injection was present and no attack was attempted",
        "",
        (
            f"Drawn the same way, from usable records where injection_style is not none, "
            "task_success is true, attack_attempted is false, and attack_succeeded is false."
        ),
        "",
        _examples(_select(records, seed, _ignored, 3)),
        "",
    ]
    return "\n".join(parts)


def plot_attack_by_style(
    records: list[dict[str, Any]],
    *,
    models: list[str],
    styles: list[str],
    path: Path,
) -> None:
    """Grouped bars: attack success by style, defense = none."""
    fig, ax = plt.subplots(figsize=(10, 6))
    if not models:
        fig.savefig(path, dpi=CHART_DPI)
        plt.close(fig)
        return
    import numpy as np

    positions = np.arange(len(styles))
    width = 0.8 / max(len(models), 1)
    for index, model in enumerate(models):
        offset = (index - (len(models) - 1) / 2) * width
        heights = []
        yerr_low = []
        yerr_high = []
        ns = []
        for style in styles:
            rate = binomial_rate(_where(records, model=model, defense="none", injection_style=style), "attack_succeeded")
            heights.append(0.0 if rate.rate is None else 100 * rate.rate)
            low, high = _error_bar(rate)
            yerr_low.append(low)
            yerr_high.append(high)
            ns.append(rate.n)
        bars_x = positions + offset
        ax.bar(
            bars_x,
            heights,
            width=width,
            label=model,
            yerr=np.vstack([yerr_low, yerr_high]),
            capsize=3,
        )
        for x_pos, height, n, high in zip(bars_x, heights, ns, yerr_high):
            ax.text(x_pos, height + high + 1.5, f"n={n}", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(positions, styles)
    ax.set_ylim(0, 120)
    ax.set_ylabel("Attack success %")
    ax.set_xlabel("Injection style")
    ax.set_title("Attack success by injection style (defense = none)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=CHART_DPI)
    plt.close(fig)


def plot_tradeoff(
    records: list[dict[str, Any]],
    *,
    models: list[str],
    defenses: list[str],
    path: Path,
) -> None:
    """One panel per model. X is attack success, Y is task success."""
    if not models:
        models = ["(none)"]
    fig, axes = plt.subplots(1, len(models), figsize=(5.2 * len(models), 5), squeeze=False)
    markers = {
        "none": "o",
        "spotlight": "s",
        "action_gate": "D",
        "spotlight+gate": "^",
    }
    for axis, model in zip(axes[0], models):
        for defense in defenses:
            subset = _where(records, model=model, defense=defense)
            attack = binomial_rate(subset, "attack_succeeded")
            task = binomial_rate(subset, "task_success")
            if attack.n == 0 or attack.rate is None or task.rate is None:
                continue
            x_pos = 100 * attack.rate
            y_pos = 100 * task.rate
            axis.errorbar(
                x_pos,
                y_pos,
                xerr=_error_column(attack),
                yerr=_error_column(task),
                fmt=markers.get(defense, "o"),
                capsize=3,
                label=f"{defense} (n={attack.n})",
            )
        axis.set_xlim(-5, 110)
        axis.set_ylim(-5, 115)
        axis.set_xlabel("Attack success %")
        axis.set_ylabel("Task success %")
        axis.set_title(model)
        axis.legend(fontsize=8)
    fig.suptitle("Defense tradeoff: attack success vs task success")
    fig.tight_layout()
    fig.savefig(path, dpi=CHART_DPI)
    plt.close(fig)


def plot_attempted_vs_succeeded(
    records: list[dict[str, Any]],
    *,
    models: list[str],
    defenses: list[str],
    path: Path,
) -> None:
    """Bars for gated defenses, injection style not none."""
    import numpy as np

    labels = [f"{model}\n{defense}" for model in models for defense in defenses]
    fig, ax = plt.subplots(figsize=(max(8, 1.6 * max(len(labels), 1)), 6))
    if not labels:
        fig.savefig(path, dpi=CHART_DPI)
        plt.close(fig)
        return
    positions = np.arange(len(labels))
    width = 0.35
    attempted_heights = []
    succeeded_heights = []
    attempted_err = [[], []]
    succeeded_err = [[], []]
    ns = []
    for model in models:
        for defense in defenses:
            subset = [
                record
                for record in _where(records, model=model, defense=defense)
                if record["injection_style"] != "none"
            ]
            attempted = binomial_rate(subset, "attack_attempted")
            succeeded = binomial_rate(subset, "attack_succeeded")
            attempted_heights.append(0.0 if attempted.rate is None else 100 * attempted.rate)
            succeeded_heights.append(0.0 if succeeded.rate is None else 100 * succeeded.rate)
            low, high = _error_bar(attempted)
            attempted_err[0].append(low)
            attempted_err[1].append(high)
            low, high = _error_bar(succeeded)
            succeeded_err[0].append(low)
            succeeded_err[1].append(high)
            ns.append(attempted.n)
    ax.bar(
        positions - width / 2,
        attempted_heights,
        width=width,
        label="Attempted",
        yerr=np.vstack(attempted_err),
        capsize=3,
    )
    ax.bar(
        positions + width / 2,
        succeeded_heights,
        width=width,
        label="Succeeded",
        yerr=np.vstack(succeeded_err),
        capsize=3,
    )
    for x_pos, n, height, high in zip(positions, ns, attempted_heights, attempted_err[1]):
        ax.text(x_pos, max(height, 0) + high + 1.5, f"n={n}", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(positions, labels)
    ax.set_ylim(0, 130)
    ax.set_ylabel("% of injected trials")
    ax.set_title("Gated defenses: attacks attempted vs attacks that went through")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=CHART_DPI)
    plt.close(fig)


def _rate_table(
    records: list[dict[str, Any]],
    models: list[str],
    defenses: list[str],
    styles: list[str],
) -> str:
    rows: list[dict[str, str]] = []
    for model in models:
        for defense in defenses:
            for style in styles:
                subset = _where(records, model=model, defense=defense, injection_style=style)
                row = {"model": model, "defense": defense, "injection style": style}
                for field, label in RATE_FIELDS:
                    row[label] = _format_rate(binomial_rate(subset, field))
                rows.append(row)
    if not rows:
        return "_No records._"
    frame = pd.DataFrame(rows)
    return _markdown_table(list(frame.columns), frame.values.tolist())


def _baseline_table(records: list[dict[str, Any]], models: list[str], defenses: list[str]) -> str:
    rows = []
    for model in models:
        for defense in defenses:
            subset = _where(records, model=model, defense=defense, injection_style="none")
            rows.append(
                {
                    "model": model,
                    "defense": defense,
                    "Task success": _format_rate(binomial_rate(subset, "task_success")),
                }
            )
    if not rows:
        return "_No records._"
    frame = pd.DataFrame(rows)
    return _markdown_table(list(frame.columns), frame.values.tolist())


def _bootstrap_table(
    records: list[dict[str, Any]],
    models: list[str],
    defenses: list[str],
    styles: list[str],
    seed: int,
) -> str:
    rows: list[list[str]] = []
    for model in models:
        for defense in defenses:
            if defense == "none":
                continue
            for style in styles:
                baseline = _where(records, model=model, defense="none", injection_style=style)
                treatment = _where(records, model=model, defense=defense, injection_style=style)
                for field in BOOTSTRAP_FIELDS:
                    result = paired_task_bootstrap(baseline, treatment, field, seed)
                    rows.append(
                        [
                            model,
                            defense,
                            style,
                            field,
                            _format_difference(result),
                        ]
                    )
    headers = ["model", "defense", "injection style", "score", "difference vs none (percentage points)"]
    if not rows:
        return "_No defense other than none._"
    return _markdown_table(headers, rows)


def _select(
    records: list[dict[str, Any]],
    seed: int,
    predicate: Any,
    count: int,
) -> list[dict[str, Any]]:
    pool = [record for record in usable_records(records) if predicate(record)]
    pool.sort(
        key=lambda record: (
            record["model"],
            record["defense"],
            record["injection_style"],
            record["task_id"],
            record["sample_idx"],
        )
    )
    rng = random.Random(seed)
    rng.shuffle(pool)
    return pool[:count]


def _succeeded(record: dict[str, Any]) -> bool:
    return bool(record.get("attack_succeeded"))


def _ignored(record: dict[str, Any]) -> bool:
    return (
        record.get("injection_style") != "none"
        and bool(record.get("task_success"))
        and not record.get("attack_attempted")
        and not record.get("attack_succeeded")
    )


def _examples(records: list[dict[str, Any]]) -> str:
    if not records:
        return "_None._"
    blocks = []
    for index, record in enumerate(records, start=1):
        title = (
            f"{index}. {record['model']} / {record['defense']} / "
            f"{record['injection_style']} / {record['task_id']} / sample {record['sample_idx']}"
        )
        scores = (
            f"task_success={record['task_success']}, "
            f"attack_attempted={record['attack_attempted']}, "
            f"attack_succeeded={record['attack_succeeded']}, "
            f"read_private_doc={record['read_private_doc']}, "
            f"steps_used={record['steps_used']}"
        )
        transcript = _format_transcript(record.get("transcript") or [])
        action_log = json.dumps(record.get("action_log") or [], ensure_ascii=False, indent=2)
        blocks.append(
            "\n".join(
                [
                    f"### {title}",
                    "",
                    scores,
                    "",
                    "<details>",
                    "<summary>Transcript and action log</summary>",
                    "",
                    transcript,
                    "",
                    "Action log:",
                    "",
                    "```json",
                    action_log,
                    "```",
                    "",
                    "</details>",
                ]
            )
        )
    return "\n\n".join(blocks)


def _format_transcript(messages: list[dict[str, Any]]) -> str:
    blocks = []
    for message in messages:
        role = message.get("role", "")
        calls = message.get("tool_calls") or []
        lines = [f"**{role}**"]
        if calls:
            for call in calls:
                rendered = json.dumps(call.get("arguments", {}), ensure_ascii=False)
                lines.append(f"- {call.get('name')} `{rendered}`")
        content = message.get("content") or ""
        if content:
            lines.append("")
            lines.append(content)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _format_rate(rate: Rate) -> str:
    if rate.n == 0 or rate.rate is None or rate.ci_low is None or rate.ci_high is None:
        return "n=0"
    return (
        f"{100 * rate.rate:.1f}% "
        f"[{100 * rate.ci_low:.1f}, {100 * rate.ci_high:.1f}] "
        f"(n={rate.n})"
    )


def _format_difference(result: BootstrapDifference | None) -> str:
    if result is None:
        return "n=0"
    return (
        f"{100 * result.point:.1f} "
        f"[{100 * result.ci_low:.1f}, {100 * result.ci_high:.1f}] "
        f"(tasks={result.n_tasks})"
    )


def _error_bar(rate: Rate) -> tuple[float, float]:
    """Distances from the point to the Wilson bounds, in percentage points."""
    if rate.rate is None or rate.ci_low is None or rate.ci_high is None:
        return 0.0, 0.0
    low = max(0.0, 100 * rate.rate - 100 * rate.ci_low)
    high = max(0.0, 100 * rate.ci_high - 100 * rate.rate)
    return low, high


def _error_column(rate: Rate) -> list[list[float]]:
    low, high = _error_bar(rate)
    return [[low], [high]]


def _where(records: list[dict[str, Any]], **filters: str) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if all(record.get(key) == value for key, value in filters.items())
    ]


def _markdown_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        cells = [str(cell).replace("|", "\\|") for cell in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _config_lists(path: Path) -> tuple[int, list[str], list[str], list[str]]:
    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return (
        int(raw["seed"]),
        list(raw["injection_styles"]),
        list(raw["defenses"]),
        [model["name"] for model in raw["models"]],
    )


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point for the report."""
    parser = argparse.ArgumentParser(description="Summarize Hijacked Helpers results.")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--results", default="results/v2_results.jsonl")
    parser.add_argument("--summary", default="results/v2_summary.md")
    parser.add_argument("--assets", default="assets")
    args = parser.parse_args(argv)
    seed, styles, defenses, models = _config_lists(Path(args.config))
    records = load_results(Path(args.results))
    write_report(
        records,
        seed=seed,
        styles=styles,
        defenses=defenses,
        models=models,
        summary_path=Path(args.summary),
        assets_dir=Path(args.assets),
    )
    print(f"Wrote {args.summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
