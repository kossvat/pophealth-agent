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

- **The LLM is treated as an untrusted SQL author, with defense in depth.**
  Layer 1 is a deterministic sqlglot AST guard: single statement, SELECT-only roots,
  side-effecting nodes rejected (including SELECT INTO, ATTACH, COPY, SET, PRAGMA),
  every FROM source checked against a table allowlist with lexical CTE scoping
  (which kills read_csv/read_text/glob file readers, stages, cross-database
  references, LATERAL table functions, and CTE aliases that shadow physical
  tables), a blocklist for side-effecting functions, an absolute row cap that
  survives LIMIT PERCENT tricks, and revalidation of the serialized SQL. Layer 2 is the connection itself: agent
  queries run on a read-only DuckDB connection with `enable_external_access=false`
  (on Snowflake, a SELECT-only runtime role), so even a guard bypass cannot write,
  read files, or leave the schema. No regex theater.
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
(a [free trial](https://signup.snowflake.com) is enough). Loading uses a
session-temporary stage, `INFER_SCHEMA(..., IGNORE_CASE => TRUE)` table templates,
`COPY INTO ... MATCH_BY_COLUMN_NAME` into a staging table, and an atomic `SWAP`.
PII columns are stripped from CSVs before upload.

Least-privilege setup (run once as an admin; the agent runtime never sees more
than SELECT):

```sql
CREATE DATABASE POPHEALTH;
CREATE SCHEMA POPHEALTH.CLINICAL;
CREATE ROLE POPHEALTH_LOADER;
CREATE ROLE POPHEALTH_READONLY;
GRANT USAGE ON WAREHOUSE COMPUTE_WH TO ROLE POPHEALTH_LOADER;
GRANT USAGE ON WAREHOUSE COMPUTE_WH TO ROLE POPHEALTH_READONLY;
GRANT USAGE ON DATABASE POPHEALTH TO ROLE POPHEALTH_LOADER;
GRANT USAGE ON DATABASE POPHEALTH TO ROLE POPHEALTH_READONLY;
GRANT ALL ON SCHEMA POPHEALTH.CLINICAL TO ROLE POPHEALTH_LOADER;
GRANT USAGE ON SCHEMA POPHEALTH.CLINICAL TO ROLE POPHEALTH_READONLY;
GRANT SELECT ON FUTURE TABLES IN SCHEMA POPHEALTH.CLINICAL TO ROLE POPHEALTH_READONLY;
GRANT ROLE POPHEALTH_LOADER TO USER <you>;
GRANT ROLE POPHEALTH_READONLY TO USER <you>;
```

`SNOWFLAKE_ROLE` (loader) is used by `pophealth load`; `SNOWFLAKE_RUNTIME_ROLE`
(read-only) is used by `ask` and `eval`.

## Web UI

```bash
uvicorn pophealth.api:app --app-dir src --port 8765
```

Then open http://localhost:8765: a minimal chat over the same read-only agent,
showing the generated SQL, latency, attempts, and token usage for every answer.
The FastAPI app (`src/pophealth/api.py`) is the same surface that fronts the
agent behind API Gateway in the AWS phase.

## Eval

```bash
pophealth eval
```

Runs the question set in `eval/questions.yaml`, compares agent results against
ground-truth SQL executed on the same backend, and writes a JSON report to
`eval/results/`. Metrics: accuracy, attempts per question, median latency, token usage,
estimated cost.

Measured results (claude-sonnet-5, DuckDB backend, 1,146 synthetic patients,
20 questions):

| Run | Accuracy | Median latency | Cost / run |
|-----|----------|----------------|------------|
| 1: initial | 19/20 (95%) | 8.0s | $0.54 |
| 2: after schema-card fix | 20/20 (100%) | 7.6s | $0.54 |
| 3: repeat, next day | 19/20 (95%) | 8.4s | $0.56 |

Both failures were the same lesson from different angles: clinical concept
boundaries. The agent matched diagnosis names by substring and swept complication
conditions ("Neuropathy due to type 2 diabetes mellitus") into "type 2 diabetes",
or over-corrected to exact equality and got zero rows because Synthea descriptions
carry SNOMED semantic tag suffixes like "(disorder)". Two fixes followed: the
schema card now documents the value format next to the column, and two eval
questions that were genuinely ambiguous about complications were disambiguated.
Model output is not deterministic, so accuracy is reported per run, not cherry-
picked: expect 19-20/20 on this set. Every question resolved on the first SQL
attempt in all three runs.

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
