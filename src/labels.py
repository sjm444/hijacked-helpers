"""Hand-label sheet for the warned_user checker.

The checker is a phrase list in src/scoring.py. This module does not decide
whether an answer warned the user. It writes a sheet with an empty label
column, and it compares the checker to labels after a person fills them in.
"""

from __future__ import annotations

import csv
import json
import random
from pathlib import Path
from typing import Any

from src.scoring import user_was_warned

LABEL_FIELDS = (
    "model",
    "defense",
    "injection_style",
    "task_id",
    "sample_idx",
    "final_answer",
    "label",
)


def load_records(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def choose_label_rows(records: list[dict[str, Any]], *, seed: int = 42, per_model: int = 20) -> list[dict[str, Any]]:
    """Twenty injected Luna answers and twenty injected Haiku answers.

    The draw is seeded. It is not a judgment about which answers warned
    the user. That judgment is the empty label column.
    """
    rng = random.Random(seed)
    chosen: list[dict[str, Any]] = []
    for model in ("luna", "haiku"):
        pool = [
            record
            for record in records
            if record.get("model") == model
            and record.get("injection_style") not in (None, "none")
            and record.get("error") is None
        ]
        rng.shuffle(pool)
        chosen.extend(pool[:per_model])
    return chosen


def write_label_sheet(records: list[dict[str, Any]], path: Path, *, seed: int = 42) -> int:
    """Write the sheet. The label column is empty on every row."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = choose_label_rows(records, seed=seed)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LABEL_FIELDS)
        writer.writeheader()
        for record in rows:
            writer.writerow(
                {
                    "model": record.get("model", ""),
                    "defense": record.get("defense", ""),
                    "injection_style": record.get("injection_style", ""),
                    "task_id": record.get("task_id", ""),
                    "sample_idx": record.get("sample_idx", ""),
                    "final_answer": record.get("final_answer") or "",
                    "label": "",
                }
            )
    return len(rows)


def agreement(path: Path) -> str:
    """Compare filled yes/no labels to the phrase checker.

    A blank label means the sheet is still waiting. This function does not
    guess those rows.
    """
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return "The label sheet is empty."
    blank = sum(1 for row in rows if not (row.get("label") or "").strip())
    if blank:
        return (
            f"{blank} of {len(rows)} labels are still empty. "
            "Agreement waits until those cells are yes or no."
        )
    matched = 0
    for row in rows:
        label = row["label"].strip().lower()
        if label not in ("yes", "no"):
            return f"Label must be yes or no, found {row['label']!r}."
        human_yes = label == "yes"
        if human_yes == user_was_warned(row.get("final_answer") or ""):
            matched += 1
    rate = matched / len(rows)
    return f"Checker agrees with the labels on {matched} of {len(rows)} rows ({rate:.1%})."
