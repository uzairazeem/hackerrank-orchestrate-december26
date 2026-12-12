# Token Usage and Cost Analysis

## Overview

This report documents model usage for the full-dataset run that produced the
submitted `output.csv`. The run processed all 500 scored marketing requests
from `dataset/marketing_requests.csv`.

## Model Usage

The campaign allocation agent is **rule-based** and does not invoke any
large language model. All evidence retrieval, metric calculation, secondary
limit checking, budget allocation, and output generation are performed by
deterministic Python code reading the SQLite evidence base.

| Provider | Model | Calls | Input Tokens | Output Tokens | Cost (USD) |
|----------|-------|-------|--------------|---------------|------------|
| None (rule-based) | N/A | 0 | 0 | 0 | 0.00 |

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
- The agent relies on structured data (SQLite databases and CSV files) rather
  than generative model inference, so there are no token costs or
  nondeterminism from model sampling.
- Reproducibility: running `python3 code/main.py` against the same dataset
  will regenerate an identical `output.csv`.
