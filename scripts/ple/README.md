# Local PLE trial with Astra

This experimental entry runs the shared Astra agentic loop in a PLE task host. It needs no running Astra Server or database. An OpenAI-compatible model sends Bash tool calls. The official PLE task bridge executes them in the Task container, forwards usage to the evaluator, and owns the WebSocket terminal message. The Host binds the PLE container as a temporary workspace with Bash as its only admitted tool. The task binding and receipts go through the shared runtime capability checks.

## Workflow

`serve.py` runs the delivery workflow in `workflow.py`. The stages are scoped to one PLE
task and share its workspace and evaluator deadline. Each stage starts a fresh Astra
loop and reads its handoff files from that workspace.
If the task brief names a project root beneath the evaluator's working directory,
the workflow resolves relative artifacts against the project root and passes absolute
container paths for its handoff files.

```text
preflight -> survey -> source_register (if requested) -> baseline -> quality
    -> prepare_checks -> checker preflight and checker-only repair (at most twice)
    -> verify -> classified repair and reverify (metadata / checker / delivery)
    -> optimize, verify and publish candidate (if a single artifact has no blocking findings)
```

The stages implement the full single-task delivery loop:

1. **Preflight** saves an initial contract with exact artifact paths, requirement IDs,
   sources, hard constraints and checks. When present in the brief, it also records
   grading, required MCP actions, parser capability gaps, allowed values, tolerances,
   format rules, exclusions and required narrative points.
2. **Survey** writes `files-index.json` and `authority.json`. The inventory covers the
   project corpus. The authority file has a small stable envelope for document identity,
   path, status, evidence and conflicts; arbitrary task-specific semantics live under
   namespaced `extensions`, with optional document `relations`. The workflow checks core
   structure and that listed files exist. An unresolved replacement or natural-language
   authoritative reference becomes a local warning instead of invalidating the whole file.
   A validated handoff guides the agent back to the original records. Invalid core handoffs
   become verification findings and are left out of subsequent phase instructions.
3. **Source register**, when the task defines a structured Register, independently derives
   source-backed engineering assertions before any delivery exists.
4. **Baseline** publishes a complete, schema-valid skeleton of every required artifact,
   including all sheets, rows, layers and sections, and builds the final ZIP immediately.
5. **Quality** replaces provisional values with code-computed results. It uses worked
   examples and supplied checking conventions first, maintains shared resource ledgers,
   preserves intermediate calculations, and accumulates engineering decisions in the
   narrative and Register together.
6. **Prepare checks, verify and repair** re-read the original brief and independently reopen
   the saved artifacts. Before freezing the checker, the harness probes its JSON protocol and
   exact contract-ID coverage, allowing at most two checker-only repairs. It then routes core
   metadata failures to `repair_metadata`, checker failures to `repair_checks`, and actual
   delivery failures to `repair`; a delivery edit cannot clear an invalid checker. Every repair
   reruns the same frozen checks. The loop permits six safety-bounded iterations, stops after
   two unchanged finding sets for delivery repair, and gives metadata at most two attempts.
   Unresolved metadata still blocks final verification, while separately identified delivery
   defects can be repaired after the metadata attempts. Soft authority-reference
   warnings remain visible without triggering delivery edits.
7. **Optimize** starts when local verification has no blocking findings for a task with one
   published artifact. The agent writes a separate candidate. The same checks reopen it against
   the original project inputs. Before atomic replacement, the harness checks that the candidate
   still has the digest captured before verification. Non-blocking authority warnings do not
   prevent optimization.

The orchestrator checks artifact existence, non-empty content and container readability,
then sends failures and unknowns to the repair stage that owns them. Each iteration and the
last findings are written to `findings-<iteration>.json` and `verification.json` in the task's
workflow scratch directory. For a structured Register, preflight records the workbook location,
task-order scope and optional native `scope_field` such as `applies_to` or `items`. Preflight-only
`{"section", "rows"}` summary entries are ignored while its assertion rows are empty; source and
review manifests still reject them. If the brief declares only a ZIP but the manifest names its
workbook as a standalone artifact, the harness recovers the ZIP-plus-member location. The
orchestrator captures the independent source manifest before the baseline. A reverse audit traces
decisions in the delivery back to original evidence and adds overlooked assertions.
`register_gate.py` reopens the actual workbook and checks source, revision, locator, scope,
quantities, units and qualifying text. Separate assertions can share a source clause and section.
Conflicts, missing original files and unchecked scope stay unverified.

Optional `row_rules` are copied only from explicit task-brief rules: `max_rows_judged`,
`max_clauses_per_row`, `max_numbers_per_row`, `one_document_per_row` and the metadata-only
`precision_floor`. Independent manifests may add non-conflicting rules; conflicting values invalidate
the merge. The deterministic gate applies the judged-row window to both coverage and row checks,
rejects concatenated documents or clauses and excess numbers across the whole physical row when
those limits exist, and emits at most one finding per physical row. Ordinary prose commas do not
count as clause separators. These are structural checks, not a claim to recompute official precision
or prove every document, clause and number semantically correct. Task checkers must implement any
brief-defined wrong/neutral/claimed and precision semantics and run synthetic negative self-tests.
General code checks can independently recompute engineering values and check cross-file
consistency, placeholders, exact format rules and archive freshness where required by the brief.

Metadata-only and checker-only stages run behind an artifact checkpoint and the published bytes
are restored afterward. When a delivery repair renders a previously readable delivery unreadable
or introduces any new fail/unknown finding ID, including a non-hard requirement, the workflow tries
to restore the checkpoint and reruns the checks. An uncheckable requirement is reported as unverified.
When blockers remain, the final message puts workflow validation before the model summary and explicitly
states that the summary is not a validation certificate. A local pass covers the checks expressed in
the contract, with official scoring still handled by the evaluator.

Current scope is file-based tasks whose outputs are inside the task workdir. The
workflow uses the existing Bash task tool. If preflight fails to save a usable contract,
baseline attempts to recover it, and quality reads the recovered contract when available.
The result is marked unverified if no usable contract exists when the delivery stages end.
The workflow shares the actual evaluator budget and
reserves parts of the remaining time for checking and repair. To compare with the
previous single-pass host locally, set `ASTRA_PLE_WORKFLOW=0`.

Build the binary on the developer host.

```sh
cargo build --locked -p astra-runtime --bin astra-ple --no-default-features --features ple-host
```

Point `PLE_REPO` and `ASTRA_REPO` at the absolute paths of the official PLE checkout and Astra worktree. Set `MODEL_BASE_URL`, `MODEL_NAME`, and `MODEL_API_KEY` in the launch environment. The base URL includes the provider's API prefix, typically `/v1`. A local server that accepts any client key can use a dummy value.

The offline smoke exercises the real loop and the official relay against a scripted model. It covers the evaluator's deadline and cancellation and a task whose tool use continues past 40 rounds.

```sh
cd "$PLE_REPO"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/smoke.py"
```

The workflow smoke starts a network-isolated Linux task container and writes a
synthetic electrical package with an intentionally incorrect bus current. It verifies
that the independent check detects the defect and that the repaired ZIP passes through
the real `astra-ple` binary with a scripted model.

```sh
cd "$PLE_REPO"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/workflow_smoke.py"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/test_register_gate.py"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/test_survey.py"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/test_workflow_recovery.py"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/test_trace.py"
```

## Two-task evaluation

Compare `astra-ple` with the official `pi-opus` sample on `division-26-specifications`
and `wind-diaphragm-shear`. Use the same model, pinned task revision, evaluator budget,
and original task verifier across both harnesses. For `astra-ple`, start the serve entry.

```sh
cd "$PLE_REPO"
uv run --with websockets env \
  PYTHONPATH="$PLE_REPO/sample_submissions" \
  ASTRA_PLE_BIN="$ASTRA_REPO/target/debug/astra-ple" \
  python "$ASTRA_REPO/scripts/ple/serve.py"
```

From the official PLE checkout, run the evaluator in a separate terminal. Install the
Harbor version required by that checkout first. Configure `pi-opus` for the same model in
the evaluation copy of its submission, with credentials supplied by the local evaluator environment.
Set `PLE_TASKS_DIR` to the local `tasks/` directory from the pinned dataset revision. Set
`PI_OPUS_SUBMISSION` if the evaluation copy is outside `sample_submissions/pi-opus`.

```sh
cd "$PLE_REPO"
uv run python eval/run.py --url ws://127.0.0.1:8765 --name astra-ple \
  --model "$MODEL_NAME" --tasks division-26-specifications,wind-diaphragm-shear \
  --tasks-dir "$PLE_TASKS_DIR" --trials 1 --no-export
uv run python eval/run.py "${PI_OPUS_SUBMISSION:-sample_submissions/pi-opus}" \
  --tasks division-26-specifications,wind-diaphragm-shear \
  --tasks-dir "$PLE_TASKS_DIR" --trials 1 --no-export
```

Read `results.json`, the task deliverables, and the verifier result in the run directory. The runner's `--url` mode is useful for local debugging. A competition bundle still needs to pass the Kit with an eligible model and a reproducible container build.

The official bridge enforces the time remaining in `limits.agent_timeout_sec` and processes evaluator cancellation. The public tasks ordinarily allow six hours per task. Astra uses its renewable runtime turn slices with an unset hard round limit. The configured model and gateway supply their own output limits.

## Capture a local trace

For public dev-set debugging, set `ASTRA_PLE_TRACE_DIR` in the host launch environment. A recommended local location is:

```sh
export ASTRA_PLE_TRACE_DIR="$HOME/Documents/Astra-PLE/测试记录/原始运行输出/trace"
export ASTRA_PLE_TRACE_LEVEL=INFO
```

Leave tracing unset for the competition test set. Each serve process creates one local-start-time directory named `YYYY-MM-DD_HH-mm-ss` (with `_02`, `_03`, ... on a same-second collision), not a directory named by `run_id`. The random run ID is only a JSON field. Each task has this layout:

```text
2026-12-10_11-18-30/
└── division-26-specifications/
    ├── events.jsonl
    ├── summary.json
    └── phases/
        ├── 001-preflight.jsonl
        ├── 002-survey.jsonl
        └── ...
```

`events.jsonl` is the concise operational view. Every line is one JSON object with timestamp,
run/task identity, sequence, elapsed time, `DEBUG`/`INFO`/`WARN`/`ERROR` level, event name,
message, optional phase/iteration/action, and structured aggregate data. `INFO` is the default;
`DEBUG` adds routine checkpoints and verification starts, while `WARN` and `ERROR` highlight
failed checks, exhausted repair paths and publishing problems. Sessions with the same directory
name get separate attempt folders. `summary.json` records final
status, per-level event counts and raw phase files.

The numbered `phases/*.jsonl` files retain the detailed model and tool history: submitted model
payloads, available responses with usage and finish reason, Astra phase receipts, tool calls and
exact PLE relay results. Sequence and elapsed milliseconds describe execution order within a
phase. A missing response after a recorded cancellation means no complete API response arrived.
Tool results preserve the PLE truncation flags.

Trace capture omits transport headers and redacts the configured API key and relay credentials.
Both event and phase traces can retain task data and model output and belong with private local
evaluation artifacts, not source control.
