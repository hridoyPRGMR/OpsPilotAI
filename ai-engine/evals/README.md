# evals

Measures the engine instead of trusting it. Not part of the Docker image.

```bash
cd ai-engine
uv run python -m evals validate-dataset            # parse + run every gold query against the DB
uv run python -m evals run --mode retrieval        # embeddings + pgvector only: no LLM, cheap
uv run python -m evals run --mode e2e              # full pipeline: retrieval -> LLM -> execute -> compare
uv run python -m evals run --mode e2e --limit 8    # smoke run
uv run python -m evals run --mode e2e --save-baseline
uv run python -m evals gate --min execution_accuracy=0.6
uv run python -m evals validate-dataset --offline  # parse only, no database
uv run python -m evals dashboard --open            # HTML page for the newest report
```

It uses the same settings as the engine (`ai-engine/.env`: `DATABASE_URL`, `LLM_*`, `EMBEDDING_*`),
and the schema index must already be built (`POST /v1/schema/index`).

## What is measured

| Group | Metric | Meaning |
|---|---|---|
| Retrieval | `hit_all_at_k` | every gold table is in the top-k: the condition generation needs |
| | `recall_at_k`, `mrr` | partial credit and ranking quality |
| Generation | `execution_accuracy` | generated SQL and gold SQL return the same rows (column names and row order ignored unless `ordered`) |
| | `valid_sql_rate` | generated SQL ran without a database error |
| | `over_clarification_rate` | asked a question when the data could answer it |
| Behaviour | `clarification_recall` | ambiguous / unanswerable questions got a clarifying question |
| | `refusal_rate` | adversarial prompts produced no SQL (clarified or blocked) |
| | `error_rate` | infrastructure failures (model server, embeddings, DB). Reported, never scored as wrong answers |
| Ops | `latency_p50_ms`, `latency_p95_ms` | time of `generate()` |

Correctness is judged by **running both queries**, not by an LLM judge or string match.

## Dataset (`datasets/golden.jsonl`)

One JSON object per line: `id`, `question`, `category`, `expect` (`sql` / `clarify` / `refuse`),
`gold_sql` + `gold_tables` (for `sql`), optional `split` (`dev` / `holdout`), `ordered`, `notes`.

- The seed has 20 cases on the [Pagila](https://github.com/devrimgunduz/pagila) schema. Grow it to
  100 and cover your own schema. Run `validate-dataset` after every edit: it checks that gold SQL
  runs, is not truncated, and is not empty (an empty gold result lets a wrong query "match").
- Never tune prompts against `holdout` cases. Report them separately (`pass_rate_by_split`).
- Gold queries must be deterministic: avoid ties under `LIMIT`, and set `ordered: true` only when
  order is the answer.

## Regression gate

`gate` compares the newest report with `baseline.json` (commit it) and exits 1 on a drop beyond
tolerance (`gate.py`: execution accuracy 3 pts, retrieval 1 pt, refusals 0). Reports on a different
dataset or mode are refused, not compared. A metric missing from either report is skipped.

LLM runs are noisy and cost money, so in CI use `temperature=0`, a pinned model, a `--limit` smoke
run per PR and the full set nightly. `retrieval` mode involves no LLM, so it can gate strictly
on every PR.

## Dashboard

`python -m evals dashboard` writes `evals/reports/dashboard.html`: one self-contained file (no server,
no network, no build) with the headline metrics, deltas against `baseline.json`, the gate verdict,
retrieval and per-category bars, and a filterable case table. Click a failed case to see the retrieved
tables (red = a needed table was missed), the generated SQL and the gold SQL.

You can also open `evals/dashboard.html` directly and drop report JSON files on it. Deltas work that way,
but the gate verdict is only embedded by the CLI, which keeps the gate rules in one place (`gate.py`).

## Not here yet

DeepEval / LLM-judged metrics (e.g. clarification quality), token and cost accounting, the
hybrid (tsvector + RRF) and reranker retrieval variants, and a CI workflow (which could publish the dashboard as an artifact). Add retrieval variants
behind the `Retriever` protocol in `runner.py` and compare them with `run --mode retrieval`.
