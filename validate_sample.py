"""Validate agent logic against sample_output.csv using sample_marketing_requests.csv."""
import csv
import json
import os
import sys

REPO = "E:/hackerrank-orchestrate-december26"
sys.path.insert(0, os.path.join(REPO, "code"))

from main import DataStore, build_output_row, get_llm_client

DATA_DIR = os.path.join(REPO, "dataset")
SAMPLE_REQUESTS = os.path.join(DATA_DIR, "sample_marketing_requests.csv")
SAMPLE_OUTPUT = os.path.join(DATA_DIR, "sample_output.csv")

# Load sample output
sample = {}
with open(SAMPLE_OUTPUT, newline="", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    for row in reader:
        sample[row["case_id"]] = row

# Load sample requests
with open(SAMPLE_REQUESTS, newline="", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    requests = list(reader)

llm_client = get_llm_client()
store = DataStore(DATA_DIR)
try:
    mismatches = 0
    total = 0
    for req in requests:
        case_id = req["case_id"]
        total += 1
        row = build_output_row(store, req, llm_client)
        srow = sample.get(case_id)
        if not srow:
            print(f"NO SAMPLE for {case_id}")
            continue

        # Compare allocations
        sack = json.loads(srow["allocations_json"])
        gack = json.loads(row["allocations_json"])
        alloc_match = sack == gack

        # Compare unallocated
        sun = float(srow["unallocated_budget_usd"])
        gun = float(row["unallocated_budget_usd"])
        unalloc_match = abs(sun - gun) < 0.01

        # Compare decision metrics count
        sm = json.loads(srow["decision_metrics_json"])
        gm = json.loads(row["decision_metrics_json"])
        metrics_count_match = len(sm) == len(gm)

        if not (alloc_match and unalloc_match and metrics_count_match):
            mismatches += 1
            print(f"\n=== MISMATCH {case_id} ===")
            print(f"  Alloc: sample={sack} gen={gack} match={alloc_match}")
            print(f"  Unalloc: sample={sun} gen={gun} match={unalloc_match}")
            print(f"  Metrics count: sample={len(sm)} gen={len(gm)} match={metrics_count_match}")

    print(f"\nTotal: {total}, Mismatches: {mismatches}")
finally:
    store.close()
