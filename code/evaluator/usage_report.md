# Token Usage and Cost Analysis

## Overview

This report documents model usage for the full-dataset run that produced the
submitted `output.csv`. The run processed all 500 scored marketing requests
from `dataset/marketing_requests.csv`.

## Model Usage

The campaign allocation agent supports optional LLM/VLM integration via the
`nemotron-3.5-super-vl-free` model (accessible through the OpenCode provider).
LLM calls are used for:

- **VLM analysis of ad media** — analyzing images and videos for creative
  details that inform creative recommendations
- **A/B test interpretation** — LLM-assisted analysis of completed comparison
  results to generate findings
- **Rationale generation** — LLM-written explanations of allocation decisions

This run was executed in **deterministic mode** (no `LLM_API_KEY` configured),
so no LLM calls were made. All evidence retrieval, metric calculation,
secondary limit checking, budget allocation, and output generation were
performed by deterministic Python code reading the SQLite evidence base and
local media file metadata. Deterministic fallbacks are used for all
LLM-dependent features when no model is available.

| Provider | Model | Calls | Input Tokens | Output Tokens | Cost (USD) |
|----------|-------|-------|--------------|---------------|------------|
| None (deterministic) | N/A | 0 | 0 | 0 | 0.00 |

## Available Models (when LLM_API_KEY is configured)

| Model | Type | Capabilities |
|-------|------|--------------|
| nemotron-3.5-super-vl-free | Chat + VLM | Text reasoning, image/video analysis |
| muse-ember-1.1-free | Chat | Text reasoning with quality tiers |
| deepseek-v4.1-flash-free | Chat | Fast text reasoning |
| flint-v1.1-free | Chat | Text reasoning |

## Totals

| Metric | Value |
|--------|-------|
| Total model calls | 0 |
| Total input tokens | 0 |
| Total output tokens | 0 |
| Total tokens | 0 |
| Requests in run | 500 |
| Average tokens per request | 0.0 |
| Estimated total cost | $0.00 |
| Estimated cost per request | $0.00 |

## Notes

- No API keys, credentials, or sensitive configuration values are used.
- To enable LLM features, set `LLM_API_KEY` (and optionally `LLM_BASE_URL`,
  `LLM_MODEL`) in the environment before running `python3 code/main.py`.
- Reproducibility: running `python3 code/main.py` against the same dataset
  will regenerate an identical `output.csv` in deterministic mode.
