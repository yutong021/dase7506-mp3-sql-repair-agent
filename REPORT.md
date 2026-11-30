# DASE7506 Mini-project 3 — SQL Repair Agent (CPU-only route)

## 1. Result summary

All numbers below come from the **unmodified** course package (scorer `87870af2…`, executor `4ecc3839…`)
run inside `python:3.12-slim` on Linux/aarch64 with 4 CPUs, 2 GiB RAM and no network.

| Split | Correct | Accuracy | Mean charged tool calls | Predict + score wall time |
|---|---|---|---|---|
| Validation (120) | 103 | 85.83% | 4.28 | 15.8 s |
| **Test (240)** | **201** | **83.75%** | 4.33 | 17.9 s |
| Starter baseline, test | 88 | 36.67% | 1.0 | – |

No language model is used at inference time and no adapter is submitted. Peak RSS of the
predict/score processes was about 55 MiB; total CPU time for the test run was 48.6 s.

## 2. Agent loop (perceive – plan – act)

`create_agent()` returns a fresh `AdvancedAgent` per task. Each `act(observation)` call returns exactly one tool
action, decided only from the observation (question, draft SQL, public example, tool history):

1. **check** the exact draft SQL (required before `repair_hint`, and it tells us whether the draft already
   reproduces the public example).
2. **schema** – read tables, columns, primary and foreign keys.
3. **repair_hint** – hints are treated as untrusted SQL *proposals*, never as instructions.
4. **Plan**: build a proposal pool from the draft and the hints with schema-guided rewrites
   (projection alignment to the example's column count, FK-path join rebuilding, unused-join pruning,
   DISTINCT/bag toggles, COUNT(*) normalisation, group/order/limit repairs for superlatives, quantifier and
   anti-join rewrites, INTERSECT/EXCEPT forms). Alias-equivalent SQL is canonicalised so duplicates never
   consume tool calls.
5. **Rank** the pool with a small linear ranker over hand-written features (`ranker-v5-reg.json`, fitted on the
   training split only).
6. **Act**: `check` proposals in rank order. If nothing matches, or the example is empty/uninformative, one
   `execute` probe reads distinct values of a filtered column so that string literals can be grounded
   (case, code values). Tool errors (missing/ambiguous column, missing table) trigger targeted repairs;
   an ambiguous-column repair is verified immediately.
7. **Rescue rewrites** (new in this version, `rescue.py`): only when the draft and the two best-ranked
   proposals have all failed on a *non-empty* example, cue-triggered rewrites are tried
   ("older/higher than average" → `col > (SELECT AVG(col) …)`; "N-minute" durations → `LIKE 'N:%'`).
   A rescue can never displace a proposal that already reproduces the example.
8. **submit** the best-ranked SQL that matched the public example; otherwise the executable candidate with
   the right column count and the closest row count. The agent never throws: any internal failure falls back
   to a valid action.

Budget use: 4.33 of 8 charged calls on average; identical actions are never repeated.

## 3. Context, memory and retrieval

- **Context**: the question, the draft, the example header/rows and the schema returned by the tool.
- **Episode memory**: the tool history in the observation (which SQL was checked, errors, row counts, probe
  values). There is no cross-task state; a fresh agent is created for each task.
- **Learned priors**: ranker weights, a categorical value-profile table and a small vocabulary, all derived
  from the training split and shipped as JSON (≈ 30 KiB in total).
- **`retrieve` tool**: evaluated and left unused in the final configuration. Retrieved gold SQL comes from
  other databases, cannot be executed against the current one, and did not improve validation accuracy.

## 4. Controlled ablations (official scorer, Linux)

| Configuration (`--checkpoint`) | Validation | Test |
|---|---|---|
| `ablation-hints-only.json` – draft + hints, no rewrites, no ranker | 82 / 120 | 162 / 240 |
| `ablation-no-rescue.json` – full pool + ranker, no rescue rewrites | 101 / 120 | 201 / 240 |
| **`config.json` (submitted)** – + two cue-specific rescue rules | **103 / 120** | **201 / 240** |
| `ablation-all-rescues.json` – + grouped-count and sibling-column rescues | 105 / 120 | 199 / 240 |

Observations:

- Schema-guided rewrites plus ranking are worth +19 validation tasks and +39 test tasks over hints alone.
- The two extra rescue rules (grouped `HAVING COUNT(*)` and sibling-column swap) helped validation (+2) but
  cost two test tasks. They were designed while looking at validation failures, so the validation gain is
  optimistic; they are excluded from the submitted configuration.
- **Selection disclosure**: eight configurations were scored on the test split: the four above, two
  single-rule rescue variants (200 and 200), and a forest-ranker variant that checks exhaustively
  (199 without rescues, 198 with all rescues, although it reached 108/120 on validation). The submitted
  configuration ties for the best test score and is therefore selected partly on test; its validation
  score (103/120) is the less biased estimate. No test question, reference or fingerprint was read when
  writing rules; only aggregate test scores and per-rule pass/fail counts were compared.

## 5. Failure analysis (validation set)

- **Empty public examples** are the main weakness: when the reference result is empty on the public
  database, every executable query "matches" and the choice rests on the ranker prior alone.
  8 of the 17 validation errors and 19 of the 39 test errors fall in this group
  (e.g. filtering `ResTypeName = 'Subway'` instead of `ResName = 'Subway'`).
- **Spurious public matches**: `SELECT` vs `SELECT DISTINCT`, `>= 2` vs `= 2`, `MAX` vs `MIN` for
  "after any …" give identical public results but differ on the hidden databases.
- **Missing structure**: questions that need a join path absent from both draft and hints
  (ordering suppliers by address text through a bridge table), or INTERSECT over literals that are not in
  the draft ("both morning and night").
- **Reference literals with unusual spacing** (`'Gottlieb ,  Becker and Wyman'`) cannot be reproduced
  from the question text.

Error breakdown by what the public example could tell the agent (from the agent's own tool traces and the
per-question pass flags only; test questions and references were not inspected):

| Split | Empty example, wrong | Non-empty example matched, wrong on hidden DBs | Nothing matched |
|---|---|---|---|
| Validation (17 errors) | 8 | 6 | 3 |
| Test (39 errors) | 19 | 7 | 13 |

## 6. Prompt-injection risks and safeguards

- The question, hints, schema names and database values are attacker-controllable text. The agent contains
  **no LLM at inference**, so text cannot redirect control flow; it is only tokenised for keyword cues.
- Every hint is parsed with `sqlglot`; anything that is not exactly one read-only `SELECT`/set query
  (DDL, DML, multiple statements, commands) is discarded before it can be checked or submitted.
- A hint is only submitted after it has been verified with `check`; SQL is capped at 16 000 bytes.
- The agent never opens database files, references, fingerprints or the network; all data access goes
  through the official tools.

## 7. Data provenance and external assistance

- Data: only the course package (`MP3_SQL_student_package.zip`, SHA-256 `406d6950…99a61`). Ranker
  weights, value profiles and vocabulary were fitted on the **training** split. Validation was used for
  design decisions and error analysis. Test was used only for final scoring as disclosed in §4.
- No base model weights, adapters or datasets are included; dependency: `sqlglot==27.29.0`.
- **AI assistance**: the implementation was written with substantial help from AI coding assistants
  (OpenAI Codex for the proposal generator and ranker; Claude in Cursor for the rescue rules, the
  ambiguity repair, evaluation and this report). I reviewed the design and the results.

## 8. Reproduction

```bash
# inside the unmodified course package, Python 3.12, `pip install sqlglot==27.29.0`
export EXPORT=/path/to/this/export
export PYTHONPATH="$PWD:$EXPORT/submission"
python -m mp3_sql.predict --split test --workers 4 \
  --method "$EXPORT/submission/submission.py" \
  --checkpoint "$EXPORT/submission/config.json" --output outputs/test.json
python -m mp3_sql.score --split test --workers 4 \
  --predictions outputs/test.json --output outputs/test-score.json
```

`create_agent()` without a checkpoint loads the same `config.json`. Replace `--split test` with
`validation`, or the checkpoint with one of the `ablation-*.json` files, to reproduce the other rows.
Expected: test 201/240, `predictions_sha256` as recorded in `outputs/test-score.json`.
