# Orchestrate Budget & Experiment Pipeline

## Setup
- Python 3.10+ (standard library only; no extra pip packages required).
- Optional: set GEMINI_API_KEY or GOOGLE_API_KEY if using Gemini; otherwise runs deterministically with 0 model calls and .00 cost.

## Reproduce output.csv
Run from the repository root (hackerrank-orchestrate-december26-main):

python code/main.py --input dataset/marketing_requests.csv --output output.csv

## How Comparisons, Guardrails & Evaluation Work
- Filters case_scopes to eligible = 1 and restricts records to <= as_of (excluding unsettled records where settles_on is set).
- Evaluates confirmed cost per outcome, secondary limits (<=, <, >=, >), and scope/ad spend caps, recording any remaining funds in unallocated_budget_usd.
- Populates comparisons_json from b_tests and creative_recommendations_json from ds and ideo_segment_metrics.
- Writes verdicts to code/evaluation/evaluation.md and token/cost summary to code/evaluation/usage_report.md.

## Costs & Reproducibility
- Deterministic with fixed inputs and s_of dates when no external LLM key is used (0 model calls, .00 cost).
