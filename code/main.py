"""
HackerRank Orchestrate December 2026 - Marketing Campaign Allocation Agent

Builds one plan per scored marketing request. Reads dataset/marketing_requests.csv,
queries the SQLite evidence base, reads local media files, applies the client's
budget/secondary-limit rules, and writes output.csv at the repository root.

The agent combines deterministic evidence retrieval with LLM/VLM-assisted
reasoning for creative recommendations, comparison analysis, and rationale
generation. LLM calls are optional (configured via LLM_API_KEY and LLM_BASE_URL
environment variables); deterministic fallbacks are used when no model is
available.
"""

import csv
import json
import math
import os
import re
import sqlite3
import urllib.request
import urllib.error
from datetime import date


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "dataset")
OUTPUT_FILE = os.path.join(REPO_ROOT, "output.csv")

REQUESTS_FILE = os.path.join(DATA_DIR, "marketing_requests.csv")
MEDIA_DIR = os.path.join(DATA_DIR, "media")


# ---------------------------------------------------------------------------
# LLM Client (optional; falls back to deterministic behavior)
# ---------------------------------------------------------------------------
class LLMClient:
    """Optional LLM client for chat completions and VLM media analysis.

    Reads LLM_API_KEY and LLM_BASE_URL from the environment. All methods return
    None when no configuration is available or the call fails, so callers can
    fall back to deterministic logic.
    """

    def __init__(self):
        self.api_key = os.environ.get("LLM_API_KEY", "")
        self.base_url = os.environ.get("LLM_BASE_URL", "https://api.opencode.ai/v1")
        self.model = os.environ.get("LLM_MODEL", "nemotron-3.5-super-vl-free")
        self.enabled = bool(self.api_key)

    def chat_completion(self, messages, temperature=0.3, max_tokens=1000):
        """Call a chat completion endpoint. Returns parsed JSON or None."""
        if not self.enabled:
            return None
        try:
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                result = json.loads(body)
                content = result["choices"][0]["message"]["content"]
                return content
        except Exception:
            return None

    def structured_completion(self, system_prompt, user_prompt, temperature=0.3):
        """Request structured JSON output from the LLM. Returns dict or None."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        content = self.chat_completion(messages, temperature=temperature)
        if content is None:
            return None
        try:
            # Strip markdown code fences if present
            cleaned = content.strip()
            if cleaned.startswith("```json"):
                cleaned = cleaned[7:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()
            return json.loads(cleaned)
        except (json.JSONDecodeError, ValueError):
            return None

    def analyze_media(self, media_path, prompt):
        """Ask the VLM to analyze an image or video file. Returns text or None."""
        if not self.enabled or not os.path.exists(media_path):
            return None
        try:
            # Read the media file as base64 for VLM input
            import base64
            with open(media_path, "rb") as f:
                media_b64 = base64.b64encode(f.read()).decode("utf-8")

            # Determine media type
            ext = os.path.splitext(media_path)[1].lower()
            if ext in (".jpg", ".jpeg", ".png", ".webp"):
                mime = "image/jpeg" if ext in (".jpg", ".jpeg") else f"image/{ext[1:]}"
            elif ext == ".mp4":
                mime = "video/mp4"
            else:
                mime = "application/octet-stream"

            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime};base64,{media_b64}",
                            },
                        },
                    ],
                },
            ]
            return self.chat_completion(messages, temperature=0.3, max_tokens=800)
        except Exception:
            return None


# Global LLM client (initialized once)
_llm_client = None


def get_llm_client():
    global _llm_client
    if _llm_client is None:
        _llm_client = LLMClient()
    return _llm_client


def clean_num(v):
    """Convert a whole-number float to int for clean JSON output."""
    if isinstance(v, float) and v == int(v):
        return int(v)
    return v


# ---------------------------------------------------------------------------
# Data access layer
# ---------------------------------------------------------------------------
class DataStore:
    """Read-only access to the SQLite evidence databases and local media files."""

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

    # --- media files -------------------------------------------------------
    def list_media_for_brand(self, brand):
        """List media files for a brand directory."""
        brand_dir = os.path.join(MEDIA_DIR, brand.lower().replace(" ", "-").replace("’", ""))
        if not os.path.isdir(brand_dir):
            # Try fuzzy match
            for d in os.listdir(MEDIA_DIR):
                if d.lower().startswith(brand.lower().split()[0]):
                    brand_dir = os.path.join(MEDIA_DIR, d)
                    break
            else:
                return []
        files = []
        for f in sorted(os.listdir(brand_dir)):
            fpath = os.path.join(brand_dir, f)
            if os.path.isfile(fpath):
                files.append({
                    "filename": f,
                    "path": fpath,
                    "size": os.path.getsize(fpath),
                    "ext": os.path.splitext(f)[1].lower(),
                })
        return files

    def read_media_metadata(self, media_path):
        """Read basic metadata for a media file."""
        if not os.path.exists(media_path):
            return None
        stat = os.stat(media_path)
        ext = os.path.splitext(media_path)[1].lower()
        return {
            "path": media_path,
            "size_bytes": stat.st_size,
            "type": "video" if ext == ".mp4" else "image" if ext in (".jpg", ".jpeg", ".png") else "other",
            "ext": ext,
        }


# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------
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
        if settles_on is None:
            return "confirmed"
        try:
            settle_date = date.fromisoformat(settles_on)
        except (ValueError, TypeError):
            return "confirmed"
        return "confirmed" if settle_date <= cutoff else "pending"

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
    num = report.get("numerator")
    den = report.get("denominator")
    if num is None or den is None or den == 0:
        return None
    return (num / den) * 100.0


def meets_secondary_limit(value, operator, limit):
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

    outcomes_by_delivery = {}
    for o in outcomes:
        outcomes_by_delivery.setdefault(o["delivery_id"], []).append(o)

    secondary_by_delivery = {}
    for s in secondary_reports:
        secondary_by_delivery.setdefault(s["delivery_id"], []).append(s)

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

        total_spend = sum(d["spend_usd"] or 0 for d in dlvs)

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

        if total_outcomes > 0 and total_spend > 0:
            cpo = total_spend / total_outcomes
        else:
            cpo = None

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

        ad_limits = store.get_ad_limits(scope_id, ad_id)
        ad_limit_spend = None
        for al in ad_limits:
            if al.get("max_spend_usd") is not None:
                ad_limit_spend = al["max_spend_usd"]
                break

        # Collect media paths for this ad
        media_paths = []
        if ad.get("media_path"):
            media_paths.append(ad["media_path"])
        # Also check brand media directory
        brand = ad.get("brand", "")
        if brand:
            brand_media = store.list_media_for_brand(brand)
            for m in brand_media:
                media_paths.append(m["path"])

        records.append({
            "ad_variant_id": ad_id,
            "ad_copy": ad.get("ad_copy"),
            "cta": ad.get("cta"),
            "media_path": ad.get("media_path"),
            "media_paths": media_paths,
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
    allocations = []
    remaining = budget
    scope_used = {}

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
    candidates = [
        r for r in records
        if r["secondary_meets"] is True and r["cost_per_outcome"] is not None
    ]
    candidates.sort(key=lambda r: r["cost_per_outcome"])
    return _allocate_greedy(candidates, budget)


def allocate_net_value(records, budget, request):
    import re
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
# LLM-assisted creative recommendations
# ---------------------------------------------------------------------------
def build_creative_recommendations(store, records, request, as_of, llm_client):
    """Build creative recommendations using LLM/VLM when available,
    falling back to video segment metrics analysis."""
    recommendations = []
    seen = set()

    # First pass: LLM/VLM-assisted recommendations for ads with media
    for r in records:
        ad_id = r["ad_variant_id"]
        brand = r.get("brand") or ""
        ad_copy = r.get("ad_copy") or ""
        cta = r.get("cta") or ""

        # Try LLM/VLM analysis of media files
        llm_rec = None
        for media_path in r.get("media_paths", [])[:2]:  # Limit to 2 media files per ad
            if media_path in seen:
                continue
            seen.add(media_path)

            meta = store.read_media_metadata(media_path)
            if meta is None:
                continue

            # Try VLM analysis first
            vlm_prompt = (
                f"Analyze this ad creative for {brand}. "
                f"Ad copy: '{ad_copy}'. CTA: '{cta or 'none'}'. "
                f"Describe the key visual elements, messaging, and call-to-action. "
                f"Suggest one specific creative edit that could improve performance "
                f"for the goal: {request.get('objective')} with secondary limit "
                f"{request.get('secondary_metric')} {request.get('secondary_operator')} "
                f"{request.get('secondary_limit_pct')}. "
                f"Reference specific timestamps, image details, or copy lines."
            )
            vlm_result = llm_client.analyze_media(media_path, vlm_prompt)
            if vlm_result:
                ext = meta["ext"]
                ref = "video" if ext == ".mp4" else "image"
                llm_rec = {
                    "ad_variant_id": ad_id,
                    "element": "creative",
                    "proposed_change": vlm_result[:300],
                    "reference": f"{ref}: {os.path.basename(media_path)}",
                    "reason": f"VLM analysis of {brand} creative: {os.path.basename(media_path)}",
                    "source_id": media_path,
                }
                break

        if llm_rec:
            recommendations.append(llm_rec)

    # Second pass: deterministic video segment recommendations for ads without LLM output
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
# LLM-assisted comparison analysis
# ---------------------------------------------------------------------------
def build_comparisons(store, records, request, as_of, allocations, llm_client):
    """Build comparisons_json: completed test findings and proposed tests.
    Uses LLM for finding analysis when available."""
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
                            "changed_element": arms_dict[arm_id]["changed_element"],
                            "held_fixed": arms_dict[arm_id]["held_fixed"],
                            "reported_on": arms_dict[arm_id]["reported_on"],
                        })
                        break

        # Try LLM-assisted finding generation
        llm_finding = None
        if llm_client.enabled and len(arm_results) >= 2:
            finding_prompt = (
                f"Analyze this completed A/B test for a marketing campaign.\n"
                f"Objective: {request.get('objective')}\n"
                f"Secondary metric: {request.get('secondary_metric')} "
                f"{request.get('secondary_operator')} {request.get('secondary_limit_pct')}\n"
                f"Arms:\n"
            )
            for i, a in enumerate(arm_results):
                finding_prompt += (
                    f"  Arm {a['arm_id']} ({a['ad_variant_id']}): "
                    f"spend=${a['spend_usd']}, outcomes={a['qualifying_outcomes']}, "
                    f"cost_per_outcome={a['cost_per_outcome']}, "
                    f"secondary={a['secondary_value']} ({a['secondary_status']}, "
                    f"meets_limit={a['secondary_meets']})\n"
                )
                finding_prompt += f"  Changed: {a['changed_element'][:150]}\n"
                finding_prompt += f"  Held fixed: {a['held_fixed'][:150]}\n"
            finding_prompt += (
                "\nWrite a concise finding (1-2 sentences) explaining what the test showed, "
                "which arm performed better on cost per outcome, which passed the secondary "
                "limit, and whether the result changes the recommendation."
            )
            llm_result = llm_client.chat_completion(
                [{"role": "user", "content": finding_prompt}],
                temperature=0.3,
                max_tokens=300,
            )
            if llm_result:
                llm_finding = llm_result.strip()

        finding = llm_finding or _build_fallback_finding(arm_results)

        comparisons.append({
            "status": "analyzed",
            "comparison_id": comp_id,
            "arms": arm_list,
            "varied": [arms_dict[a]["changed_element"][:80] for a in arm_list],
            "held_fixed": [arms_dict[a]["held_fixed"][:100] for a in arm_list],
            "finding": finding,
        })

    # Proposed test
    budget = float(request.get("budget_usd") or 0)
    allocated_total = sum(a["allocation_usd"] for a in allocations)
    remaining = budget - allocated_total

    proposed_added = False
    if remaining > 0 and llm_client.enabled:
        # Use LLM to design a proposed test
        best_record = None
        for r in records:
            if r.get("media_paths"):
                best_record = r
                break
        if best_record:
            test_prompt = (
                f"Design a proposed A/B test for a marketing campaign.\n"
                f"Objective: {request.get('objective')}\n"
                f"Budget remaining: ${remaining}\n"
                f"Secondary metric: {request.get('secondary_metric')} "
                f"{request.get('secondary_operator')} {request.get('secondary_limit_pct')}\n"
                f"Creative: {best_record.get('ad_copy', '')[:200]}\n"
                f"Media: {best_record.get('media_paths', [])[:1]}\n"
                "\nPropose a single creative edit to test. Specify: "
                "1) what to vary, 2) what to hold fixed, 3) the decision rule "
                "(what result would make you switch), 4) estimated cost, "
                "5) whether it fits the remaining budget."
            )
            llm_test = llm_client.chat_completion(
                [{"role": "user", "content": test_prompt}],
                temperature=0.3,
                max_tokens=400,
            )
            if llm_test:
                comparisons.append({
                    "status": "proposed",
                    "comparison_id": None,
                    "arms": ["current", "llm-proposed variant"],
                    "varied": ["creative element per LLM recommendation"],
                    "held_fixed": ["audience", "placement", "offer", "spend"],
                    "decision_rule": llm_test.strip()[:500],
                })
                proposed_added = True

    if not proposed_added and remaining > 0:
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
                        "arms": ["current opening", f"segment at {best_seg['segment_start_ms']/1000:g}s first"],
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


def _build_fallback_finding(arm_results):
    """Deterministic fallback finding when LLM is unavailable."""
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
    return finding


# ---------------------------------------------------------------------------
# LLM-assisted rationale generation
# ---------------------------------------------------------------------------
def build_rationale(request, allocations, unallocated, records, comparisons, llm_client):
    """Build rationale using LLM when available, deterministic fallback otherwise."""
    if llm_client.enabled:
        rationale_prompt = (
            f"Write a concise rationale (2-4 sentences) for a marketing budget allocation decision.\n"
            f"Objective: {request.get('objective')}\n"
            f"Budget: ${request.get('budget_usd')}\n"
            f"Secondary metric: {request.get('secondary_metric')} "
            f"{request.get('secondary_operator')} {request.get('secondary_limit_pct')}\n"
            f"Cutoff: {request.get('as_of')}\n"
            f"Allocations: {json.dumps(allocations)}\n"
            f"Unallocated: ${unallocated}\n"
            f"Passing options: {sum(1 for r in records if r['secondary_meets'] is True)}\n"
            f"Failing options: {sum(1 for r in records if r['secondary_meets'] is False)}\n"
            f"Completed comparisons: {sum(1 for c in comparisons if c.get('status') == 'analyzed')}\n"
            f"Proposed tests: {sum(1 for c in comparisons if c.get('status') == 'proposed')}\n"
            "\nExplain how the plan fits the client's goal, budget, and secondary "
            "metric limit. Mention why unallocated budget remains if applicable."
        )
        llm_result = llm_client.chat_completion(
            [{"role": "user", "content": rationale_prompt}],
            temperature=0.3,
            max_tokens=300,
        )
        if llm_result:
            return llm_result.strip()

    # Deterministic fallback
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
# Evidence refs
# ---------------------------------------------------------------------------
def build_evidence_refs(store, records, request, comparisons, allocations, scopes):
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
        # Add media file references
        for m in r.get("media_paths", [])[:1]:
            refs.append({
                "source_id": m,
                "detail": f"Media file for {r['ad_variant_id']} ({r.get('brand', 'unknown')}).",
            })

    for c in comparisons:
        if c.get("comparison_id"):
            refs.append({
                "source_id": c["comparison_id"],
                "detail": f"Completed A/B comparison: {c.get('finding', '')[:120]}",
            })

    return refs


# ---------------------------------------------------------------------------
# Output row builder
# ---------------------------------------------------------------------------
def build_output_row(store, request, llm_client):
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

    # decision_metrics_json
    metrics = []
    for r in records:
        entry = {
            "ad_variant_id": r["ad_variant_id"],
            "scope": {"scope_id": r["scope_id"]},
            "spend_usd": clean_num(round(r["spend_usd"], 2)),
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
        metrics.append(entry)

    decision_metrics_json = json.dumps(metrics, separators=(",", ":"))

    # Creative recommendations (LLM-assisted)
    creative_recs = build_creative_recommendations(store, records, request, as_of, llm_client)
    creative_json = json.dumps(creative_recs, separators=(",", ":"))

    # Comparisons (LLM-assisted)
    comparisons = build_comparisons(store, records, request, as_of, allocations, llm_client)
    comparisons_json = json.dumps(comparisons, separators=(",", ":"))

    # Evidence refs
    evidence_refs = build_evidence_refs(
        store, records, request, comparisons, allocations, scopes
    )
    evidence_json = json.dumps(evidence_refs, separators=(",", ":"))

    allocations_json = json.dumps(allocations, separators=(",", ":"))

    # Rationale (LLM-assisted)
    rationale = build_rationale(request, allocations, unallocated, records, comparisons, llm_client)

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
    llm_client = get_llm_client()
    try:
        with open(REQUESTS_FILE, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            requests = list(reader)

        llm_status = "enabled" if llm_client.enabled else "disabled (deterministic fallback)"
        print(f"Processing {len(requests)} marketing requests (LLM: {llm_status})...")

        rows = []
        for i, req in enumerate(requests):
            row = build_output_row(store, req, llm_client)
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
