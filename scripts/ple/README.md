# Local PLE trial with Astra

This experimental entry runs the shared Astra agentic loop with a single-task host. It needs no running Astra Server or database. An OpenAI-compatible model sends Bash tool calls. The official PLE task bridge executes them in the Task container, forwards usage to the evaluator, and owns the WebSocket terminal message. The Host binds the PLE container as a temporary workspace with Bash as its only admitted tool. The task binding and receipts go through the shared runtime capability checks.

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

```sh
cd "$PLE_REPO"
uv run --with websockets env \
  PYTHONPATH="$PLE_REPO/sample_submissions" \
  ASTRA_PLE_BIN="$ASTRA_REPO/target/debug/astra-ple" \
  python "$ASTRA_REPO/scripts/ple/serve.py"
```

Run the official public evaluator against this process in a separate terminal. Install the Harbor version required by the PLE checkout first. Use a `checks` task to run without a judge endpoint. The evaluator uses the checked-out task sources or fetches the dataset after HF login.

```sh
cd "$PLE_REPO"
uv run python eval/run.py --url ws://127.0.0.1:8765 --name astra-ple \
  --tasks wind-diaphragm-shear --trials 1 --no-export
```

Read `results.json`, the task deliverables, and the verifier result in the run directory. The runner's `--url` mode is useful for local debugging. A competition bundle still needs to pass the Kit with an eligible model and a reproducible container build.

The official bridge enforces the time remaining in `limits.agent_timeout_sec` and processes evaluator cancellation. The public tasks ordinarily allow six hours per task. Astra uses its renewable runtime turn slices with an unset hard round limit. The configured model and gateway supply their own output limits.

## Capture a local trace

For public dev-set debugging, set `ASTRA_PLE_TRACE_DIR` in the launch environment to keep one private JSONL file per task outside the repository. Leave it unset for the competition test set. The trace contains each submitted model payload, each available model response with usage and finish reason, Astra phase receipts, tool calls and the exact tool results returned by the PLE relay. The sequence number and elapsed milliseconds describe the execution order. A missing response after a recorded cancellation means no complete API response arrived. Tool results preserve the PLE truncation flags.

Trace capture omits transport headers and redacts the configured API key and relay credentials. The trace retains task data and model output and belongs with local evaluation artifacts.
