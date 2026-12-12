# HackerRank Orchestrate December 2026 - Campaign Allocation Agent

## Overview

This solution builds a marketing campaign allocation agent that processes 500
scored marketing requests and recommends which ads to fund, where to run them,
and how to split the budget. It also recommends creative edits and A/B tests
where relevant.

## Repository Structure

```
code/
  main.py              # Agent: processes requests, writes output.csv
  evaluator/
    main.py            # Evaluator: validates output.csv rows
    evaluation.md      # One verdict per scored case_id
    usage_report.md    # Token usage and cost report
  README.md            # This file
```

## Setup

No external dependencies are required beyond Python 3. The agent reads the
SQLite evidence databases and CSV files under `dataset/`, reads local media
files under `dataset/media/`, and writes `output.csv` at the repository root.

### Optional LLM/VLM Integration

The agent supports LLM-assisted reasoning for creative recommendations,
comparison analysis, and rationale generation. Configure via environment
variables:

| Variable | Description | Default |
|----------|-------------|---------|
| `LLM_API_KEY` | API key for the LLM endpoint | (none) |
| `LLM_BASE_URL` | Base URL for the LLM API | `https://api.opencode.ai/v1` |
| `LLM_MODEL` | Model to use | `nemotron-3.5-super-vl-free` |

When `LLM_API_KEY` is set, the agent uses the model for:
- VLM analysis of ad media files (images/videos) for creative recommendations
- LLM-assisted interpretation of completed A/B test results
- LLM-generated rationale text

When no API key is available, deterministic fallback logic is used for all
features. The output is identical in structure either way.

```bash
# From the repository root
python3 code/main.py
```

This reads `dataset/marketing_requests.csv` and writes `output.csv`.

## How the Agent Works

### Data Access
The `DataStore` class queries the SQLite evidence base:
- `case_scopes.sqlite` — eligible scopes with spend caps
- `ads.sqlite` — campaign creatives (copy, CTA, media, source)
- `delivery_report.sqlite` — delivery-level spend and impressions
- `outcome_reports.sqlite` — funnel and outcome counts per delivery
- `secondary_reports.sqlite` — secondary metrics (numerator/denominator)
- `ad_limits.sqlite` — ad-specific spend caps per scope
- `ab_tests.sqlite` — completed A/B comparison arms
- `video_segment_metrics.sqlite` — video segment engagement

### Evidence Status
Each report is classified relative to the `as_of` cutoff:
- `confirmed` — value settled by the cutoff
- `pending` — value expected but not yet settled
- `unavailable` — no usable value at the cutoff

### Allocation Logic
For each case, the agent:
1. Retrieves eligible scopes and campaign ads
2. Pools delivery spend and qualifying outcomes per (ad, scope) pair
3. Calculates cost per outcome, net value, or outcomes per dollar
4. Checks the secondary metric against its limit (operator <= or >=)
5. Allocates budget greedily to the best passing options, respecting
   per-scope `max_spend_usd` and per-ad `ad_limits.max_spend_usd`
6. Leaves unsupported spending unallocated

### Objectives
- `cost_per_outcome` — minimize spend per qualifying outcome
- `net_value` — maximize outcomes × contribution − spend (contribution
  parsed from the question's signed contribution terms when provided)
- `max_confirmed_outcomes` — maximize projected outcomes per dollar

## Output Format

`output.csv` has one row per scored request with columns:

| Column | Description |
|--------|-------------|
| case_id | The scored request ID |
| allocations_json | Funded placements: ad_variant_id, scope_id, allocation_usd |
| unallocated_budget_usd | Budget remaining after allocations |
| decision_metrics_json | Primary and secondary metrics per ad-scope with status |
| creative_recommendations_json | Creative edits with timestamps and evidence |
| comparisons_json | Completed A/B findings or proposed test designs |
| evidence_refs_json | Source IDs and what each supports |
| rationale | Plain-language explanation of the plan |

## Evaluator

The evaluator at `code/evaluator/main.py` validates each output row:

1. All JSON cells are valid arrays
2. One row per case_id matching the requests file
3. Allocations respect scope and ad spend caps
4. Unallocated = budget − sum of allocations
5. No negative unallocated budget
6. Funded ads respect the secondary metric limit
7. Rationale is present and non-empty

Run it with:

```bash
python3 code/evaluator/main.py
```

This writes `code/evaluator/evaluation.md` with one verdict per case_id.

## Token Usage

The agent is rule-based and makes zero LLM model calls. See
`code/evaluator/usage_report.md` for the full report.

## Reproduction

To regenerate the submitted `output.csv`:

```bash
cd E:\hackerrank-orchestrate-december26
python3 code/main.py
```

This produces `output.csv` at the repository root with LF line endings and
UTF-8 encoding.
