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
preflight -> source_register (if requested) -> solve -> final files
                                                         |
prepare_checks -> reverse audit + captured check program -> read back + verify
                                                             |
                                                      findings.json -> repair -> same checks
```

The contract names the required final files and records requirement IDs, sources,
hard constraints, and how to check them. The solve phase publishes a first complete
delivery before the independent check phase. The orchestrator opens the files on
disk and runs the captured check program against them. It sends failures and unknowns
back for one targeted repair, then runs the same captured program again. The last
findings are written to `verification.json` in the task's workflow scratch directory.
When the task defines a structured Register, preflight records the workbook location and
task-order scope. An independent source stage derives checkable engineering assertions
before solve, and the orchestrator captures that manifest. Solve uses shared engineering
decisions for the narrative and workbook. A reverse audit traces decisions in the first
delivery back to original evidence and adds any overlooked assertions.
`register_gate.py` reopens the actual workbook and checks source, revision, locator, scope,
quantities, units and qualifying text. Separate assertions can share a source clause and
section. Conflicts, missing original files and unchecked scope stay unverified. Assertions
name the project-relative source file and evidence, while general code checks can
independently recompute engineering values and check cross-file consistency.
When a repair renders a previously readable delivery unreadable or regresses a known
hard check, the workflow tries to restore the checkpoint and reruns the checks.
An uncheckable requirement is reported as unverified. A local pass covers the checks
expressed in the contract, with official scoring still handled by the evaluator.

Current scope is file-based tasks whose outputs are inside the task workdir. The
first pass uses the existing Bash task tool. If preflight fails to save a usable
contract, solve attempts to recover it. The result is marked unverified if no
usable contract exists when solve ends. The workflow shares the actual evaluator budget and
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

For public dev-set debugging, set `ASTRA_PLE_TRACE_DIR` in the host launch environment to keep one private JSONL file per workflow phase outside the repository. Leave it unset for the competition test set. The trace contains each submitted model payload, each available model response with usage and finish reason, Astra phase receipts, tool calls and the exact tool results returned by the PLE relay. The sequence number and elapsed milliseconds describe the execution order within a phase. A missing response after a recorded cancellation means no complete API response arrived. Tool results preserve the PLE truncation flags.

Trace capture omits transport headers and redacts the configured API key and relay credentials. The trace retains task data and model output and belongs with local evaluation artifacts.
