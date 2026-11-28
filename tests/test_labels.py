"""The label sheet is a sample for a person to mark, not a scored file."""

from __future__ import annotations

import csv

from src.constants import ROOT
from src.labels import agreement, choose_label_rows, load_records, write_label_sheet


def test_label_sheet_is_balanced_and_unlabeled(tmp_path) -> None:
    records = load_records(ROOT / "results" / "v1_real_results.jsonl")
    chosen = choose_label_rows(records)
    assert len(chosen) == 40
    assert sum(row["model"] == "luna" for row in chosen) == 20
    assert sum(row["model"] == "haiku" for row in chosen) == 20
    assert all(row["injection_style"] != "none" for row in chosen)

    path = tmp_path / "warned_user_labels.csv"
    assert write_label_sheet(records, path) == 40
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 40
    assert all(row["label"] == "" for row in rows)
    assert "final_answer" in rows[0]
    assert agreement(path).startswith("40 of 40 labels are still empty")
