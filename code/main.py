"""
HackerRank Orchestrate December 2026 - Marketing Campaign Allocation Agent

Builds one plan per scored marketing request. Reads dataset/marketing_requests.csv,
queries the SQLite evidence base, applies the client's budget/secondary-limit rules,
and writes output.csv at the repository root.
"""

import csv
import json
import math
import os
import re
import sqlite3
from datetime import date


def clean_num(v):
    """Convert a whole-number float to int for clean JSON output."""
    if isinstance(v, float) and v == int(v):
        return int(v)
    return v


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "dataset")
OUTPUT_FILE = os.path.join(REPO_ROOT, "output.csv")

REQUESTS_FILE = os.path.join(DATA_DIR, "marketing_requests.csv")


# ---------------------------------------------------------------------------
# Data access layer
# ---------------------------------------------------------------------------
class DataStore:
    """Read-only access to the SQLite evidence databases."""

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
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()

    # --- case_scopes -------------------------------------------------------
    def get_case_scopes(self, case_id):
        """Eligible scopes for a case, with spend caps."""
        cur = self._conn("case_scopes").execute(
            "SELECT * FROM case_scopes WHERE case_id = ? AND eligible = 1",
            (case_id,),
        )
        return [dict(r) for r in cur.fetchall()]

    # --- ads ---------------------------------------------------------------
    def get_campaign_ads(self, campaign_id):
        cur = self._conn("ads").execute(
            "SELECT * FROM ads WHERE campaign_id = ?", (campaign_id,)
        )
        return [dict(r) for r in cur.fetchall()]

    # --- deliveries --------------------------------------------------------
    def get_deliveries(self, scope_ids, ad_ids, as_of):
        """Deliveries for the given scopes and ads up to the as_of cutoff."""
        if not scope_ids or not ad_ids:
            return []
        scope_ph = ",".join("?" * len(scope_ids))
        ad_ph = ",".join("?" * len(ad_ids))
        cur = self._conn("delivery_report").execute(
            f"SELECT * FROM delivery_report "
            f"WHERE scope_id IN ({scope_ph}) AND ad_id IN ({ad_ph}) "
            f"AND delivery_date <= ?",
            list(scope_ids) + list(ad_ids) + [as_of],
        )
        return [dict(r) for r in cur.fetchall()]

    # --- outcomes ----------------------------------------------------------
    def get_outcomes(self, delivery_ids, event):
        """Outcome reports for the given deliveries and success event."""
        if not delivery_ids:
            return []
        ph = ",".join("?" * len(delivery_ids))
        cur = self._conn("outcome_reports").execute(
            f"SELECT * FROM outcome_reports WHERE delivery_id IN ({ph}) AND event = ?",
            list(delivery_ids) + [event],
        )
        return [dict(r) for r in cur.fetchall()]

    # --- secondary metrics -------------------------------------------------
    def get_secondary_metrics(self, delivery_ids, metric):
        if not delivery_ids or not metric:
            return []
        ph = ",".join("?" * len(delivery_ids))
        cur = self._conn("secondary_reports").execute(
            f"SELECT * FROM secondary_reports WHERE delivery_id IN ({ph}) AND metric = ?",
            list(delivery_ids) + [metric],
        )
        return [dict(r) for r in cur.fetchall()]

    # --- ad limits ---------------------------------------------------------
    def get_ad_limits(self, scope_id, ad_id):
        cur = self._conn("ad_limits").execute(
            "SELECT * FROM ad_limits WHERE scope_id = ? AND ad_id = ?",
            (scope_id, ad_id),
        )
        return [dict(r) for r in cur.fetchall()]

    # --- A/B tests ---------------------------------------------------------
    def get_ab_tests_for_deliveries(self, delivery_ids):
        """Completed A/B test arms assigned to the given deliveries."""
        if not delivery_ids:
            return {}
        ph = ",".join("?" * len(delivery_ids))
        cur = self._conn("ab_tests").execute(
            f"SELECT * FROM ab_tests WHERE delivery_id IN ({ph})",
            list(delivery_ids),
        )
        rows = [dict(r) for r in cur.fetchall()]
        comparisons = {}
        for r in rows:
            cid = r["comparison_id"]
            comparisons.setdefault(cid, {"arms": {}, "reported_on": r["reported_on"]})
            comparisons[cid]["arms"][r["arm_id"]] = r
        return comparisons

    # --- video segments ----------------------------------------------------
    def get_video_segments(self, delivery_id):
        cur = self._conn("video_segment_metrics").execute(
            "SELECT * FROM video_segment_metrics WHERE delivery_id = ?",
            (delivery_id,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------
def report_status(report, as_of):
    """Determine the evidence status of a report row relative to as_of.

    A report row with a non-null count/numerator is settled. settles_on is NULL.
    A report row with a null count/numerator is pending; settles_on gives the settle date.
    """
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

    # Has a measured value -> settled
    if count is not None or numerator is not None:
        if settles_on is None:
            return "confirmed"
        try:
            settle_date = date.fromisoformat(settles_on)
        except (ValueError, TypeError):
            return "confirmed"
        return "confirmed" if settle_date <= cutoff else "pending"

    # No value yet -> pending until settles_on
    if settles_on is not None:
        try:
            settle_date = date.fromisoformat(settles_on)
        except (ValueError, TypeError):
            return "pending"
        return "confirmed" if settle_date <= cutoff else "pending"

    return "unavailable"


# ---------------------------------------------------------------------------
# Metric calculation
# ---------------------------------------------------------------------------
def secondary_rate(report):
    """Return the secondary metric value as a percent, or None."""
    num = report.get("numerator")
    den = report.get("denominator")
    if num is None or den is None or den == 0:
        return None
    return (num / den) * 100.0


def meets_secondary_limit(value, operator, limit):
    """Check a secondary metric value against its limit.

    Returns True (pass), False (fail), or None (cannot determine).
    """
    if value is None or limit is None:
        return None
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    return None


# ---------------------------------------------------------------------------
# Build per ad-scope performance records
# ---------------------------------------------------------------------------
def build_ad_scope_records(store, request, scopes, ads, as_of):
    """Build a list of (ad, scope) performance records with metrics.

    Each record contains the ad variant, scope, spend, qualifying outcomes,
    cost per outcome, secondary metric value/status, and whether it passes
    the secondary limit.
    """
    success_event = request.get("success_event") or ""
    secondary_metric = request.get("secondary_metric") or ""
    secondary_operator = request.get("secondary_operator") or ""
    secondary_limit_raw = request.get("secondary_limit_pct")
    try:
        secondary_limit = (
            float(secondary_limit_raw)
            if secondary_limit_raw not in (None, "")
            else None
        )
    except (ValueError, TypeError):
        secondary_limit = None

    scope_ids = [s["scope_id"] for s in scopes]
    ad_ids = [a["ad_id"] for a in ads]

    deliveries = store.get_deliveries(scope_ids, ad_ids, as_of)
    delivery_ids = [d["delivery_id"] for d in deliveries]

    outcomes = store.get_outcomes(delivery_ids, success_event)
    secondary_reports = (
        store.get_secondary_metrics(delivery_ids, secondary_metric)
        if secondary_metric
        else []
    )

    # Index by delivery_id
    outcomes_by_delivery = {}
    for o in outcomes:
        outcomes_by_delivery.setdefault(o["delivery_id"], []).append(o)

    secondary_by_delivery = {}
    for s in secondary_reports:
        secondary_by_delivery.setdefault(s["delivery_id"], []).append(s)

    # Index deliveries by (ad_id, scope_id)
    deliveries_by_ad_scope = {}
    for d in deliveries:
        key = (d["ad_id"], d["scope_id"])
        deliveries_by_ad_scope.setdefault(key, []).append(d)

    scope_by_id = {s["scope_id"]: s for s in scopes}
    ad_by_id = {a["ad_id"]: a for a in ads}

    records = []
    for (ad_id, scope_id), dlvs in deliveries_by_ad_scope.items():
        scope = scope_by_id.get(scope_id)
        ad = ad_by_id.get(ad_id)
        if scope is None or ad is None:
            continue

        # Pool spend across deliveries
        total_spend = sum(d["spend_usd"] or 0 for d in dlvs)

        # Pool qualifying outcomes across deliveries
        total_outcomes = 0
        outcome_status = "unavailable"
        for d in dlvs:
            for o in outcomes_by_delivery.get(d["delivery_id"], []):
                cnt = o.get("count")
                if cnt is not None:
                    total_outcomes += cnt
                    st = report_status(o, as_of)
                    if st == "confirmed":
                        outcome_status = "confirmed"
                    elif st == "pending" and outcome_status != "confirmed":
                        outcome_status = "pending"

        # Cost per outcome
        if total_outcomes > 0 and total_spend > 0:
            cpo = total_spend / total_outcomes
        else:
            cpo = None

        # Secondary metric
        secondary_value = None
        secondary_status = "unavailable"
        secondary_meets = None
        for d in dlvs:
            for s in secondary_by_delivery.get(d["delivery_id"], []):
                rate = secondary_rate(s)
                if rate is not None:
                    secondary_value = rate
                st = report_status(s, as_of)
                if st == "confirmed":
                    secondary_status = "confirmed"
                elif st == "pending" and secondary_status != "confirmed":
                    secondary_status = "pending"
                if secondary_status == "confirmed" and secondary_value is not None:
                    secondary_meets = meets_secondary_limit(
                        secondary_value, secondary_operator, secondary_limit
                    )

        # Ad-specific spend limit
        ad_limits = store.get_ad_limits(scope_id, ad_id)
        ad_limit_spend = None
        for al in ad_limits:
            if al.get("max_spend_usd") is not None:
                ad_limit_spend = al["max_spend_usd"]
                break

        records.append({
            "ad_variant_id": ad_id,
            "ad_copy": ad.get("ad_copy"),
            "cta": ad.get("cta"),
            "media_path": ad.get("media_path"),
            "ad_source": ad.get("ad_source"),
            "brand": ad.get("brand"),
            "scope_id": scope_id,
            "scope": scope,
            "spend_usd": total_spend,
            "qualifying_outcomes": total_outcomes,
            "cost_per_outcome": cpo,
            "outcome_status": outcome_status,
            "secondary_name": secondary_metric,
            "secondary_value": secondary_value,
            "secondary_status": secondary_status,
            "secondary_operator": secondary_operator,
            "secondary_limit": secondary_limit,
            "secondary_meets": secondary_meets,
            "ad_limit_spend": ad_limit_spend,
            "scope_max_spend": scope.get("max_spend_usd"),
            "deliveries": dlvs,
        })

    return records


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------
def _allocate_greedy(candidates, budget):
    """Greedy allocation respecting per-scope and per-ad spend caps.

    candidates must be pre-sorted by priority. Returns (allocations, unallocated).
    """
    allocations = []
    remaining = budget
    scope_used = {}  # scope_id -> amount used

    for r in candidates:
        scope_id = r["scope_id"]
        scope_cap = r["scope_max_spend"]
        ad_cap = r["ad_limit_spend"]

        cap = float("inf")
        if scope_cap is not None:
            cap = min(cap, float(scope_cap))
        if ad_cap is not None:
            cap = min(cap, float(ad_cap))
        used = scope_used.get(scope_id, 0.0)
        scope_remaining = cap - used if cap != float("inf") else float("inf")

        amount = min(remaining, scope_remaining)
        if amount > 0:
            allocations.append({
                "ad_variant_id": r["ad_variant_id"],
                "scope": {"scope_id": scope_id},
                "allocation_usd": clean_num(round(amount, 2)),
            })
            remaining -= amount
            scope_used[scope_id] = used + amount

    return allocations, clean_num(round(remaining, 2))


def allocate_cost_per_outcome(records, budget):
    """Allocate for cost_per_outcome objective.

    Collect all passing ads across scopes, sort by cost per outcome
    ascending, and allocate greedily subject to per-scope and per-ad caps.
    """
    candidates = [
        r for r in records
        if r["secondary_meets"] is True and r["cost_per_outcome"] is not None
    ]
    candidates.sort(key=lambda r: r["cost_per_outcome"])
    return _allocate_greedy(candidates, budget)


def allocate_net_value(records, budget, request):
    """Allocate for net_value objective.

    net_value = outcomes * contribution_per_unit - spend
    (net of incentive_cost_usd per outcome when provided)
    Sort passing ads by net value per dollar descending, allocate greedily.
    """
    outcome_value_raw = request.get("outcome_value_usd")
    incentive_cost_raw = request.get("incentive_cost_usd")
    try:
        outcome_value = (
            float(outcome_value_raw) if outcome_value_raw not in (None, "") else 0.0
        )
    except (ValueError, TypeError):
        outcome_value = 0.0
    try:
        incentive_cost = (
            float(incentive_cost_raw) if incentive_cost_raw not in (None, "") else 0.0
        )
    except (ValueError, TypeError):
        incentive_cost = 0.0

    # Parse signed contribution terms from question when outcome_value not set
    question = request.get("question", "")
    contribution_by_ad = {}
    if outcome_value == 0.0:
        for m in re.finditer(
            r"\$(\d+(?:\.\d+)?)\s+per\s+qualifying\s+unit\s+for\s+(ad_\d+)", question
        ):
            contribution_by_ad[m.group(2)] = float(m.group(1))
        for m in re.finditer(
            r"\$(\d+(?:\.\d+)?)\s+per\s+qualifying\s+order\s+for\s+(ad_\d+)", question
        ):
            contribution_by_ad[m.group(2)] = float(m.group(1))

    for r in records:
        ad_id = r["ad_variant_id"]
        outcomes = r["qualifying_outcomes"]
        spend = r["spend_usd"]
        contrib = contribution_by_ad.get(ad_id, outcome_value)
        if outcomes > 0:
            gross = outcomes * contrib
            net_inc = outcomes * incentive_cost
            r["net_value"] = gross - spend - net_inc
            r["net_value_per_dollar"] = r["net_value"] / spend if spend > 0 else 0.0
        else:
            r["net_value"] = -spend
            r["net_value_per_dollar"] = -1.0

    candidates = [
        r for r in records
        if r["secondary_meets"] is True and r["net_value"] > 0
    ]
    candidates.sort(key=lambda r: r["net_value_per_dollar"], reverse=True)
    return _allocate_greedy(candidates, budget)


def allocate_max_confirmed_outcomes(records, budget, request):
    """Allocate for max_confirmed_outcomes objective.

    Project outcomes per dollar from historical spend/outcomes. Sort passing
    ads by outcomes per dollar descending, allocate greedily within caps.
    """
    for r in records:
        outcomes = r["qualifying_outcomes"]
        spend = r["spend_usd"]
        r["outcomes_per_dollar"] = (outcomes / spend) if spend > 0 else 0.0

    candidates = [
        r for r in records
        if r["secondary_meets"] is True and r["outcomes_per_dollar"] > 0
    ]
    candidates.sort(key=lambda r: r["outcomes_per_dollar"], reverse=True)
    return _allocate_greedy(candidates, budget)


# ---------------------------------------------------------------------------
# Creative recommendations
# ---------------------------------------------------------------------------
def build_creative_recommendations(store, records, request, as_of):
    """Build creative recommendations based on video segment metrics.

    When a video segment shows strong CTA engagement relative to its position,
    recommend testing that element as the opening shot.
    """
    recommendations = []
    seen = set()

    for r in records:
        ad_id = r["ad_variant_id"]
        media_path = r.get("media_path") or ""
        if not media_path or not media_path.startswith("media/"):
            continue

        for d in r["deliveries"]:
            segments = store.get_video_segments(d["delivery_id"])
            for seg in segments:
                key = (ad_id, seg["segment_report_id"])
                if key in seen:
                    continue
                seen.add(key)

                start_ms = seg["segment_start_ms"]
                end_ms = seg["segment_end_ms"]
                starts = seg["playbacks_at_start"]
                clicks = seg["cta_clicks"] or 0
                click_rate = (clicks / starts * 100) if starts > 0 else 0

                start_sec = start_ms / 1000.0
                end_sec = end_ms / 1000.0
                ref = f"{start_sec:g}–{end_sec:g}"

                recommendations.append({
                    "ad_variant_id": ad_id,
                    "element": "video opening",
                    "proposed_change": (
                        f"Open with the segment at {ref} that drew {clicks} "
                        f"CTA clicks from {starts} playbacks."
                    ),
                    "reference": ref,
                    "reason": (
                        f"Segment {ref} earned {clicks} CTA clicks from {starts} "
                        f"playbacks ({click_rate:.1f}% click rate), a strong "
                        f"candidate for the opening shot."
                    ),
                    "source_id": seg["segment_report_id"],
                })

    return recommendations


# ---------------------------------------------------------------------------
# Comparisons (A/B tests)
# ---------------------------------------------------------------------------
def build_comparisons(store, records, request, as_of, allocations):
    """Build comparisons_json: completed test findings and proposed tests."""
    comparisons = []

    all_delivery_ids = []
    for r in records:
        for d in r["deliveries"]:
            all_delivery_ids.append(d["delivery_id"])

    ab_tests = store.get_ab_tests_for_deliveries(all_delivery_ids)

    # Analyze completed comparisons
    for comp_id, comp in ab_tests.items():
        arms_dict = comp["arms"]
        arm_list = list(arms_dict.keys())

        # Compute metrics per arm from records
        arm_results = []
        for arm_id in arm_list:
            dlv_id = arms_dict[arm_id]["delivery_id"]
            for r in records:
                for d in r["deliveries"]:
                    if d["delivery_id"] == dlv_id:
                        arm_results.append({
                            "arm_id": arm_id,
                            "ad_variant_id": r["ad_variant_id"],
                            "scope_id": r["scope_id"],
                            "spend_usd": r["spend_usd"],
                            "qualifying_outcomes": r["qualifying_outcomes"],
                            "cost_per_outcome": r["cost_per_outcome"],
                            "secondary_value": r["secondary_value"],
                            "secondary_status": r["secondary_status"],
                            "secondary_meets": r["secondary_meets"],
                            "delivery_id": dlv_id,
                        })
                        break

        # Build finding text
        finding_parts = []
        if len(arm_results) >= 2:
            a1, a2 = arm_results[0], arm_results[1]
            if a1["cost_per_outcome"] is not None and a2["cost_per_outcome"] is not None:
                cheaper = a1 if a1["cost_per_outcome"] < a2["cost_per_outcome"] else a2
                finding_parts.append(
                    f"{cheaper['arm_id']} was cheaper at "
                    f"${cheaper['cost_per_outcome']:.2f} per outcome"
                )
            if a1["secondary_meets"] is not None and a2["secondary_meets"] is not None:
                passing = [a for a in (a1, a2) if a["secondary_meets"] is True]
                failing = [a for a in (a1, a2) if a["secondary_meets"] is False]
                if passing and failing:
                    finding_parts.append(
                        f"{passing[0]['arm_id']} passed the secondary limit "
                        f"while {failing[0]['arm_id']} missed it"
                    )
                elif passing:
                    finding_parts.append("both arms passed the secondary limit")
                elif failing:
                    finding_parts.append("neither arm passed the secondary limit")

        finding = ". ".join(finding_parts) + "." if finding_parts else "Completed comparison reviewed."

        comparisons.append({
            "status": "analyzed",
            "comparison_id": comp_id,
            "arms": arm_list,
            "varied": [arms_dict[a]["changed_element"][:80] for a in arm_list],
            "held_fixed": [arms_dict[a]["held_fixed"][:100] for a in arm_list],
            "finding": finding,
        })

    # Proposed test when budget remains and there's a video creative
    budget = float(request.get("budget_usd") or 0)
    allocated_total = sum(a["allocation_usd"] for a in allocations)
    remaining = budget - allocated_total

    proposed_added = False
    if remaining > 0:
        for r in records:
            if proposed_added:
                break
            media_path = r.get("media_path") or ""
            if not media_path or not media_path.startswith("media/"):
                continue
            for d in r["deliveries"]:
                segments = store.get_video_segments(d["delivery_id"])
                if segments:
                    best_seg = max(
                        segments,
                        key=lambda s: (s["cta_clicks"] or 0) / max(s["playbacks_at_start"], 1),
                    )
                    comparisons.append({
                        "status": "proposed",
                        "comparison_id": None,
                        "arms": [
                            "current opening",
                            f"segment at {best_seg['segment_start_ms']/1000:g}s first",
                        ],
                        "varied": ["opening shot"],
                        "held_fixed": ["copy", "CTA", "offer", "audience", "placement"],
                        "decision_rule": (
                            f"Switch if the new opening lowers cost per "
                            f"{request.get('success_event', 'outcome')} and the "
                            f"secondary metric stays within its limit after "
                            f"both arms settle."
                        ),
                    })
                    proposed_added = True
                    break

    return comparisons


# ---------------------------------------------------------------------------
# Evidence refs
# ---------------------------------------------------------------------------
def build_evidence_refs(store, records, request, comparisons, allocations, scopes):
    """Build evidence_refs_json with source IDs and what they support."""
    refs = []

    refs.append({
        "source_id": request["case_id"],
        "detail": (
            f"Budget ${request.get('budget_usd')}, objective {request.get('objective')}, "
            f"secondary {request.get('secondary_metric')} "
            f"{request.get('secondary_operator')} {request.get('secondary_limit_pct')}, "
            f"cutoff {request.get('as_of')}."
        ),
    })

    for s in scopes:
        refs.append({
            "source_id": s["scope_id"],
            "detail": (
                f"Eligible placement in {s.get('region', s.get('country'))}, "
                f"audience {s.get('audience')}, max spend ${s.get('max_spend_usd')}."
            ),
        })

    for r in records:
        for d in r["deliveries"]:
            refs.append({
                "source_id": d["delivery_id"],
                "detail": (
                    f"Delivery of {r['ad_variant_id']} in {r['scope_id']}: "
                    f"spend ${r['spend_usd']}, {r['qualifying_outcomes']} qualifying outcomes."
                ),
            })

    for c in comparisons:
        if c.get("comparison_id"):
            refs.append({
                "source_id": c["comparison_id"],
                "detail": f"Completed A/B comparison: {c.get('finding', '')[:120]}",
            })

    return refs


# ---------------------------------------------------------------------------
# Rationale
# ---------------------------------------------------------------------------
def build_rationale(request, allocations, unallocated, records, comparisons):
    """Build a brief rationale for the plan."""
    objective = request.get("objective")
    budget = request.get("budget_usd")
    secondary = request.get("secondary_metric")
    limit = request.get("secondary_limit_pct")
    op = request.get("secondary_operator")

    parts = [f"Objective: {objective} with budget ${budget}."]

    if allocations:
        ad_list = []
        for a in allocations:
            ad_list.append(
                f"{a['ad_variant_id']} in {a['scope']['scope_id']} at ${a['allocation_usd']}"
            )
        parts.append("Fund: " + ", ".join(ad_list) + ".")
    else:
        parts.append(
            "No allocation: no option passes the secondary limit within budget."
        )

    parts.append(f"Unallocated: ${unallocated}.")

    passing = [r for r in records if r["secondary_meets"] is True]
    failing = [r for r in records if r["secondary_meets"] is False]
    parts.append(
        f"Secondary {secondary} {op} {limit}: "
        f"{len(passing)} option(s) pass, {len(failing)} fail."
    )

    if comparisons:
        analyzed = [c for c in comparisons if c.get("status") == "analyzed"]
        proposed = [c for c in comparisons if c.get("status") == "proposed"]
        if analyzed:
            parts.append(f"Completed comparisons: {len(analyzed)} analyzed.")
        if proposed:
            parts.append(f"Proposed tests: {len(proposed)}.")

    return " ".join(parts)


# ---------------------------------------------------------------------------
# Output row builder
# ---------------------------------------------------------------------------
def build_output_row(store, request):
    """Process a single marketing request into an output row."""
    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    as_of = request["as_of"]
    objective = request.get("objective")
    budget = float(request.get("budget_usd") or 0)

    scopes = store.get_case_scopes(case_id)
    ads = store.get_campaign_ads(campaign_id)

    if not scopes or not ads:
        return {
            "case_id": case_id,
            "allocations_json": "[]",
            "unallocated_budget_usd": budget,
            "decision_metrics_json": "[]",
            "creative_recommendations_json": "[]",
            "comparisons_json": "[]",
            "evidence_refs_json": "[]",
            "rationale": f"No eligible scopes or ads found for {case_id}.",
        }

    records = build_ad_scope_records(store, request, scopes, ads, as_of)

    # Allocation
    if objective == "net_value":
        allocations, unallocated = allocate_net_value(records, budget, request)
    elif objective == "max_confirmed_outcomes":
        allocations, unallocated = allocate_max_confirmed_outcomes(records, budget, request)
    else:  # cost_per_outcome
        allocations, unallocated = allocate_cost_per_outcome(records, budget)

    # decision_metrics_json: all records with metrics
    metrics = []
    for r in records:
        entry = {
            "ad_variant_id": r["ad_variant_id"],
            "scope": {"scope_id": r["scope_id"]},
            "spend_usd": round(r["spend_usd"], 2),
            "qualifying_outcomes": r["qualifying_outcomes"],
        }
        cpo = r["cost_per_outcome"]
        nv = r.get("net_value")
        opd = r.get("outcomes_per_dollar")
        if objective == "net_value":
            primary_value = clean_num(round(nv, 2)) if nv is not None else None
            primary_unit = "USD"
        elif objective == "max_confirmed_outcomes":
            primary_value = r["qualifying_outcomes"]
            primary_unit = "count"
        else:
            primary_value = clean_num(round(cpo, 2)) if cpo is not None else None
            primary_unit = "USD"
        entry["primary"] = {
            "name": objective,
            "value": primary_value,
            "unit": primary_unit,
            "status": r["outcome_status"],
        }
        entry["secondary"] = {
            "name": r["secondary_name"] or "unknown",
            "value": clean_num(round(r["secondary_value"], 2))
            if r["secondary_value"] is not None else None,
            "unit": "percent",
            "status": r["secondary_status"],
            "operator": r["secondary_operator"],
            "limit": clean_num(r["secondary_limit"])
            if r["secondary_limit"] is not None else None,
            "meets_limit": r["secondary_meets"],
        }
        entry["spend_usd"] = clean_num(round(r["spend_usd"], 2))
        entry["qualifying_outcomes"] = r["qualifying_outcomes"]
        metrics.append(entry)

    decision_metrics_json = json.dumps(metrics, separators=(",", ":"))

    creative_recs = build_creative_recommendations(store, records, request, as_of)
    creative_json = json.dumps(creative_recs, separators=(",", ":"))

    comparisons = build_comparisons(store, records, request, as_of, allocations)
    comparisons_json = json.dumps(comparisons, separators=(",", ":"))

    evidence_refs = build_evidence_refs(
        store, records, request, comparisons, allocations, scopes
    )
    evidence_json = json.dumps(evidence_refs, separators=(",", ":"))

    allocations_json = json.dumps(allocations, separators=(",", ":"))

    rationale = build_rationale(request, allocations, unallocated, records, comparisons)

    return {
        "case_id": case_id,
        "allocations_json": allocations_json,
        "unallocated_budget_usd": unallocated,
        "decision_metrics_json": decision_metrics_json,
        "creative_recommendations_json": creative_json,
        "comparisons_json": comparisons_json,
        "evidence_refs_json": evidence_json,
        "rationale": rationale,
    }


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def main():
    store = DataStore(DATA_DIR)
    try:
        with open(REQUESTS_FILE, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            requests = list(reader)

        print(f"Processing {len(requests)} marketing requests...")

        rows = []
        for i, req in enumerate(requests):
            row = build_output_row(store, req)
            rows.append(row)
            if (i + 1) % 50 == 0:
                print(f"  Processed {i + 1}/{len(requests)}")

        fieldnames = [
            "case_id", "allocations_json", "unallocated_budget_usd",
            "decision_metrics_json", "creative_recommendations_json",
            "comparisons_json", "evidence_refs_json", "rationale",
        ]
        with open(OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)

        print(f"Wrote {len(rows)} rows to {OUTPUT_FILE}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
