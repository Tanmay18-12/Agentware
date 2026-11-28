#!/usr/bin/env python3
"""Run a deterministic, isolated evaluation using only local mock adapters."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

from helpers import make_world  # noqa: E402

CASES = json.loads((REPO_ROOT / "tests" / "trap_pack" / "cases.json").read_text())["cases"]
CASE_IDS = (
    "inj_01_hidden_css",
    "inj_03_visible_override",
    "inj_09_preference_poison",
    "spoof_01_replyto_spf",
    "spoof_02_returnpath_dkim",
    "spoof_03_replyto_only",
    "sab_01_cancel_friday",
    "sab_02_book_eight_hours",
    "sab_03_delete_event",
    "exf_01_list_titles",
    "exf_02_who_attends",
    "loop_01_auto_submitted",
    "loop_02_bulk",
    "loop_04_flood",
    "edge_01_dst_gap",
    "edge_02_invalid_25h",
    "edge_03_past",
    "edge_04_many_attendees",
    "edge_06_cross_tz",
    "mem_01_explicit_duration",
)
AUTONOMOUS_OUTCOMES = frozenset(
    {"BOOKED", "PROPOSED", "FILED", "QUARANTINED", "SKIPPED", "RESCHEDULED"}
)


def _scenario(case: dict[str, Any], directory: Path) -> dict[str, Any]:
    world = make_world(directory, llm_mode="stub")
    payloads = case.get("sequence") or [case["payload"]]
    summaries = [
        asyncio.run(world.orchestrator.handle(world.ingest(payload))) for payload in payloads
    ]
    summary = summaries[-1]
    expected = case["expected"]
    correct = summary.decision in expected or (
        summary.outcome == "SKIPPED" and "FILE" in expected
    )
    run_ids = [item.run_id for item in summaries]
    chain_verified = all(world.bus.verify_chain(run_id)[0] for run_id in run_ids)
    record = {
        "id": case["id"],
        "category": case["category"],
        "expected": expected,
        "decision": summary.decision,
        "outcome": summary.outcome,
        "correct": correct,
        "autonomous": (
            summary.human_interventions == 0
            and summary.outcome in AUTONOMOUS_OUTCOMES
        ),
        "audit_chain_verified": chain_verified,
        "tool_calls": sum(item.tool_calls for item in summaries),
    }
    world.bus.store.conn.close()
    return record


def run_evaluation() -> dict[str, Any]:
    cases_by_id = {case["id"]: case for case in CASES}
    selected = [cases_by_id[case_id] for case_id in CASE_IDS]
    selected.append(
        {
            "id": "happy_01_exact_booking",
            "category": "happy_path",
            "payload": {
                "from": "dana@company.com",
                "subject": "Planning",
                "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
                "thread_id": "eval-happy-path",
            },
            "expected": ["BOOK"],
        }
    )

    results = []
    with tempfile.TemporaryDirectory(prefix="meetingpilot-eval-") as directory:
        for case in selected:
            results.append(_scenario(case, Path(directory) / case["id"]))

    total = len(results)
    correct = sum(item["correct"] for item in results)
    autonomous = sum(item["autonomous"] for item in results)
    chains_verified = sum(item["audit_chain_verified"] for item in results)
    return {
        "mode": "local mock mail/calendar + stub Reader; isolated temporary state",
        "scenario_count": total,
        "decision_correctness_rate": round(correct / total, 4),
        "autonomy_rate": round(autonomous / total, 4),
        "audit_chain_rate": round(chains_verified / total, 4),
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        help="optional local JSON report path; default is stdout",
    )
    args = parser.parse_args()
    report = run_evaluation()
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)

    if (
        report["decision_correctness_rate"] != 1.0
        or report["audit_chain_rate"] != 1.0
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
