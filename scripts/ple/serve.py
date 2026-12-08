"""Run the Astra PLE host using the official taskbridge for a single task."""

import json
import math
import os
from pathlib import Path
import secrets
import tempfile

import taskbridge


async def solve(session):
    model = os.environ["MODEL_NAME"]
    binary = Path(os.environ["ASTRA_PLE_BIN"]).resolve(strict=True)
    configured_limit = int(os.environ.get("ASTRA_PLE_MAX_SECONDS", "21600"))
    async with taskbridge.Relay(session) as relay:
        time_left = session.time_left()
        if time_left is not None:
            configured_limit = min(configured_limit, math.floor(time_left - 5))
        task = {
            "instruction": session.instruction,
            "workdir": session.workdir,
            "session": session.task["session"],
            "budget_sec": max(1, configured_limit),
        }

        async def on_line(line):
            try:
                event = json.loads(line)
            except ValueError:
                return
            if not isinstance(event, dict):
                return
            if event.get("type") == "usage":
                await session.usage(
                    model,
                    event["input_tokens"],
                    event["output_tokens"],
                    event["cache_read_tokens"],
                )
            elif event.get("type") == "final":
                session.final_message = event["text"]

        allowed_env = (
            "MODEL_NAME", "MODEL_BASE_URL", "MODEL_API_KEY",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        )
        env = {name: os.environ[name] for name in allowed_env if name in os.environ}
        if trace_dir := os.environ.get("ASTRA_PLE_TRACE_DIR"):
            trace_root = Path(trace_dir).resolve()
            trace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            env["ASTRA_PLE_TRACE_FILE"] = str(trace_root / f"{secrets.token_hex(16)}.jsonl")
        with tempfile.TemporaryDirectory(prefix="astra-ple-") as scratch:
            env["HOME"] = scratch
            result = await taskbridge.run_process(
                [str(binary)],
                session,
                env=relay.env(env),
                cwd=scratch,
                stdin=json.dumps(task).encode(),
                on_line=on_line,
                stop_before_sec=1,
            )
    if session.final_message:
        return session.final_message
    if result.stopped or session.cancelled.is_set():
        return "Stopped at the time limit. Grade any completed task deliverables."
    raise RuntimeError(f"Astra PLE process ended without a final response ({result.code})")


if __name__ == "__main__":
    taskbridge.run(solve)
