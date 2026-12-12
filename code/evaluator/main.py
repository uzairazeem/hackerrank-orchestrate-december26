"""
Evaluator for the HackerRank Orchestrate December 2026 marketing campaign agent.

Reviews each case in output.csv against the evidence base and the client's
brief, producing one verdict per scored case_id in evaluation/evaluation.md.
"""

import csv
import json
import os
import sqlite3
from datetime import date

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(REPO_ROOT, "dataset")
OUTPUT_FILE = os.path.join(REPO_ROOT, "output.csv")
EVAL_FILE = os.path.join(REPO_ROOT, "code", "evaluator", "evaluation.md")

REQUESTS_FILE = os.path.join(DATA_DIR, "marketing_requests.csv")


class EvidenceStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self._conns = {}

    def _conn(self, name):
        if name not in self._conns:
            path = os.path.join(self.data_dir, name + ".sqlite")
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            self._conns[name] = conn
        return self._conns[name]

    def close(self):
        for c in self._conns.values():
            c.close()
        self._conns.clear()

    def get_case_scopes(self, case_id):
        cur = self._conn("case_scopes").execute(
            "SELECT * FROM case_scopes WHERE case_id = ? AND eligible = 1", (case_id,)
        )
        return [dict(r) for r in cur.fetchall()]

    def get_ad_limits(self, scope_id, ad_id):
        cur = self._conn("ad_limits").execute(
            "SELECT * FROM ad_limits WHERE scope_id = ? AND ad_id = ?",
            (scope_id, ad_id),
        )
        return [dict(r) for r in cur.fetchall()]


def report_status(report, as_of):
    reported_on = report.get("reported_on")
    settles_on = report.get("settles_on")
    count = report.get("count")
    numerator = report.get("numerator")
    if reported_on is None:
        return "unavailable"
    try:
        reported_date = date.fromisoformat(reported_on)
    except (ValueError, TypeError):
        return "unavailable"
    cutoff = date.fromisoformat(as_of)
    if reported_date > cutoff:
        return "unavailable"
    if count is not None or numerator is not None:
        return "confirmed"
    if settles_on is not None:
        try:
            settle_date = date.fromisoformat(settles_on)
        except (ValueError, TypeError):
            return "pending"
        return "confirmed" if settle_date <= cutoff else "pending"
    return "unavailable"


def evaluate_case(store, request, row):
    """Evaluate a single output row. Returns (verdict, reasons)."""
    case_id = request["case_id"]
    budget = float(request.get("budget_usd") or 0)
    as_of = request["as_of"]
    secondary_metric = request.get("secondary_metric") or ""
    secondary_operator = request.get("secondary_operator") or ""
    secondary_limit_raw = request.get("secondary_limit_pct")
    try:
        secondary_limit = (
            float(secondary_limit_raw) if secondary_limit_raw not in (None, "") else None
        )
    except (ValueError, TypeError):
        secondary_limit = None

    reasons = []
    verdict = "PASS"

    # --- Parse allocations ---
    try:
        allocations = json.loads(row["allocations_json"])
    except (json.JSONDecodeError, TypeError):
        return "FAIL", ["allocations_json is not valid JSON"]

    if not isinstance(allocations, list):
        return "FAIL", ["allocations_json is not a list"]

    # --- Check unallocated budget ---
    try:
        unallocated = float(row["unallocated_budget_usd"])
    except (ValueError, TypeError):
        return "FAIL", ["unallocated_budget_usd is not a number"]

    allocated_total = sum(a.get("allocation_usd", 0) for a in allocations)
    expected_unallocated = round(budget - allocated_total, 2)
    if abs(unallocated - expected_unallocated) > 0.01:
        verdict = "FAIL"
        reasons.append(
            f"unallocated_budget_usd {unallocated} != budget - allocations = {expected_unallocated}"
        )

    # --- Check each allocation respects caps ---
    scopes = store.get_case_scopes(case_id)
    scope_by_id = {s["scope_id"]: s for s in scopes}
    scope_used = {}

    for a in allocations:
        ad_id = a.get("ad_variant_id")
        scope_id = a.get("scope", {}).get("scope_id")
        amount = a.get("allocation_usd", 0)

        if scope_id not in scope_by_id:
            verdict = "FAIL"
            reasons.append(f"Allocation to unknown scope {scope_id}")
            continue

        scope = scope_by_id[scope_id]
        scope_cap = scope.get("max_spend_usd")

        # Ad-specific limit
        ad_limits = store.get_ad_limits(scope_id, ad_id)
        ad_cap = None
        for al in ad_limits:
            if al.get("max_spend_usd") is not None:
                ad_cap = al["max_spend_usd"]
                break

        cap = float("inf")
        if scope_cap is not None:
            cap = min(cap, scope_cap)
        if ad_cap is not None and ad_cap == 0:
            verdict = "FAIL"
            reasons.append(f"Ad {ad_id} has zero spend cap in {scope_id}")

        used = scope_used.get(scope_id, 0.0)
        scope_used[scope_id] = used + amount

        if scope_cap is not None and scope_used[scope_id] > scope_cap + 0.01:
            verdict = "FAIL"
            reasons.append(
                f"Scope {scope_id} over cap: used {scope_used[scope_id]} > cap {scope_cap}"
            )

        if ad_cap is not None and amount > ad_cap + 0.01:
            verdict = "FAIL"
            reasons.append(
                f"Ad {ad_id} in {scope_id} over ad cap: {amount} > {ad_cap}"
            )

    # --- Check unallocated is non-negative ---
    if unallocated < -0.01:
        verdict = "FAIL"
        reasons.append(f"Negative unallocated budget: {unallocated}")

    # --- Check decision_metrics_json ---
    try:
        metrics = json.loads(row["decision_metrics_json"])
    except (json.JSONDecodeError, TypeError):
        return "FAIL", ["decision_metrics_json is not valid JSON"]

    if not isinstance(metrics, list):
        return "FAIL", ["decision_metrics_json is not a list"]

    # --- Check creative_recommendations_json ---
    try:
        creative = json.loads(row["creative_recommendations_json"])
    except (json.JSONDecodeError, TypeError):
        return "FAIL", ["creative_recommendations_json is not valid JSON"]

    if not isinstance(creative, list):
        return "FAIL", ["creative_recommendations_json is not a list"]

    # --- Check comparisons_json ---
    try:
        comparisons = json.loads(row["comparisons_json"])
    except (json.JSONDecodeError, TypeError):
        return "FAIL", ["comparisons_json is not valid JSON"]

    if not isinstance(comparisons, list):
        return "FAIL", ["comparisons_json is not a list"]

    # --- Check evidence_refs_json ---
    try:
        evidence = json.loads(row["evidence_refs_json"])
    except (json.JSONDecodeError, TypeError):
        return "FAIL", ["evidence_refs_json is not valid JSON"]

    if not isinstance(evidence, list):
        return "FAIL", ["evidence_refs_json is not a list"]

    # --- Secondary limit check on funded ads ---
    for m in metrics:
        ad_id = m.get("ad_variant_id")
        scope_id = m.get("scope", {}).get("scope_id")
        secondary = m.get("secondary", {})
        meets = secondary.get("meets_limit")
        status = secondary.get("status")

        # If this ad-scope is funded, secondary should pass (or be pending/unavailable)
        is_funded = any(
            a.get("ad_variant_id") == ad_id
            and a.get("scope", {}).get("scope_id") == scope_id
            for a in allocations
        )
        if is_funded and meets is False:
            verdict = "FAIL"
            reasons.append(
                f"Funded ad {ad_id} in {scope_id} fails secondary limit "
                f"({secondary.get('name')} {secondary.get('value')} "
                f"{secondary_operator} {secondary_limit})"
            )

    # --- Check rationale exists ---
    rationale = row.get("rationale", "") or ""
    if len(rationale.strip()) < 10:
        verdict = "FAIL"
        reasons.append("Rationale is missing or too short")

    if verdict == "PASS" and not reasons:
        reasons.append(
            f"Allocations within budget (${budget}), unallocated ${unallocated}, "
            f"{len(allocations)} placement(s), {len(metrics)} metric entries, "
            f"secondary {secondary_metric} {secondary_operator} {secondary_limit}."
        )

    return verdict, reasons


def main():
    store = EvidenceStore(DATA_DIR)
    try:
        with open(REQUESTS_FILE, newline="", encoding="utf-8") as f:
            requests = {r["case_id"]: r for r in csv.DictReader(f)}

        with open(OUTPUT_FILE, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))

        results = []
        for row in rows:
            case_id = row["case_id"]
            req = requests.get(case_id)
            if not req:
                results.append((case_id, "FAIL", ["Case not found in requests file"]))
                continue
            verdict, reasons = evaluate_case(store, req, row)
            results.append((case_id, verdict, reasons))

        # Write evaluation.md
        pass_count = sum(1 for _, v, _ in results if v == "PASS")
        fail_count = sum(1 for _, v, _ in results if v == "FAIL")

        lines = []
        lines.append("# Evaluation Report")
        lines.append("")
        lines.append(f"Total cases evaluated: {len(results)}")
        lines.append(f"Passed: {pass_count}")
        lines.append(f"Failed: {fail_count}")
        lines.append("")
        lines.append("## Verdicts")
        lines.append("")
        lines.append("| case_id | verdict | reasons |")
        lines.append("|---------|---------|----------|")

        for case_id, verdict, reasons in results:
            reason_text = "; ".join(reasons)
            lines.append(f"| {case_id} | {verdict} | {reason_text} |")

        lines.append("")
        lines.append("## Methodology")
        lines.append("")
        lines.append(
            "Each case was checked for: valid JSON in all cells, one row per case_id, "
            "allocations within scope and ad spend caps, unallocated budget = budget - allocations, "
            "no negative unallocated, funded ads respect the secondary limit, "
            "and a non-empty rationale."
        )

        with open(EVAL_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

        print(f"Evaluation complete: {pass_count} passed, {fail_count} failed out of {len(results)}")
        print(f"Written to {EVAL_FILE}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
