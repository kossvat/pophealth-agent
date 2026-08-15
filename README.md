# pophealth-agent

A population health analytics agent. Ask questions about a clinical population in plain
English; a LangGraph multi-node agent plans the query, writes SQL against Snowflake,
validates it through a deterministic safety gate, executes it, and explains the result.

Data is fully synthetic ([Synthea](https://github.com/synthetichealth/synthea) FHIR-grade
patient generator), so the whole pipeline is public-safe while staying realistically messy:
SNOMED diagnosis codes, RxNorm medications, LOINC observations, encounters with costs.

## Architecture

```mermaid
flowchart LR
    subgraph Data pipeline
        SY[Synthea generator] --> CSV[CSV files]
        CSV --> S3[S3 bucket]
        S3 --> SF[(Snowflake)]
        CSV -. local dev .-> DD[(DuckDB)]
    end
    subgraph LangGraph agent
        Q[Question] --> PL[plan]
        PL --> GEN[sql_gen]
        GEN --> GU[guard: sqlglot AST validation]
        GU -->|invalid| GEN
        GU -->|valid| EX[execute]
        EX -->|engine error| GEN
        EX --> AN[answer]
    end
    SF --- EX
    DD --- EX
```

Design decisions worth defending in an interview:

- **The LLM is treated as an untrusted SQL author.** Every generated statement passes a
  deterministic guard: sqlglot AST parse, single statement only, SELECT-only, DDL/DML/
  command nodes rejected, row limit clamped. No regex theater.
- **Self-correcting retry loop.** Guard rejections and engine errors are fed back to the
  SQL node with the failing statement and error text, up to 3 attempts, then the agent
  admits failure instead of hallucinating an answer.
- **Schema card is introspected from the live database**, not hardcoded, so it cannot
  drift when the Synthea schema changes between versions.
- **Same interface for DuckDB and Snowflake.** DuckDB gives free, fast local iteration
  and CI; Snowflake is the deployment target. The agent only sees `run_query`.
- **Deterministic eval.** Ground-truth SQL runs against the same database and results are
  compared as scalars/sets/rowcounts. Accuracy is computed, not vibed. Costs and latency
  are recorded per run.
- **PII hygiene on synthetic data.** SSN/DRIVERS/PASSPORT columns are dropped at load
  time. Synthetic or not, direct identifiers never reach the warehouse.

## Quickstart

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp env.example .env   # add ANTHROPIC_API_KEY

pophealth synthea --patients 1000        # generate synthetic patients (needs Java 11+)
pophealth load                           # load CSVs into DuckDB (default backend)
pophealth schema                         # see what the agent sees
pophealth ask "What are the 5 most common chronic conditions in patients over 65?"
```

### Snowflake

Set `POPHEALTH_BACKEND=snowflake` and the `SNOWFLAKE_*` variables in `.env`
(a [free trial](https://signup.snowflake.com) is enough), create the database and schema,
then `pophealth load`. Loading uses an internal stage, `INFER_SCHEMA` table templates and
`COPY INTO ... MATCH_BY_COLUMN_NAME`.

## Eval

```bash
pophealth eval
```

Runs the question set in `eval/questions.yaml`, compares agent results against
ground-truth SQL executed on the same backend, and writes a JSON report to
`eval/results/`. Metrics: accuracy, attempts per question, median latency, token usage,
estimated cost.

Current results: see `eval/results/` (checked in after each significant agent change).

## Tests

```bash
pytest          # guard fence + pipeline tests, no network, no LLM calls
ruff check .
```

## Roadmap

- [x] Synthea generation, DuckDB/Snowflake load pipeline, schema introspection
- [x] LangGraph agent with SQL guard and retry loop
- [x] Deterministic eval harness
- [ ] AWS deployment: Lambda + API Gateway behind Terraform (`infra/`)
- [ ] S3 -> Snowflake ingestion via Snowpipe instead of local PUT
- [ ] Conversation memory across questions (checkpointer-backed follow-ups)
