"""Run the shared delivery workflow with Astra's PLE execution host."""

import json
import os
from pathlib import Path
import secrets
import tempfile

import taskbridge

from workflow import AgentResult, PhaseClock, run_workflow


async def solve(session):
    model = os.environ["MODEL_NAME"]
    binary = Path(os.environ["ASTRA_PLE_BIN"]).resolve(strict=True)
    allowed_env = (
        "MODEL_NAME", "MODEL_BASE_URL", "MODEL_API_KEY",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    )
    env = {name: os.environ[name] for name in allowed_env if name in os.environ}

    async with taskbridge.Relay(session) as relay:
        async def agent(phase, instruction, reserve):
            final = ""
            clock = PhaseClock(session, reserve)
            task = {
                "instruction": instruction,
                "workdir": session.workdir,
                "session": session.task["session"],
                "budget_sec": clock.time_left(),
            }

            async def on_line(line):
                nonlocal final
                event = json.loads(line)
                if not isinstance(event, dict):
                    return
                if event.get("type") == "usage":
                    await session.usage(
                        model, event["input_tokens"], event["output_tokens"],
                        event["cache_read_tokens"],
                    )
                elif event.get("type") == "final":
                    final = event["text"]

            stage_env = relay.env(env)
            if trace_dir := os.environ.get("ASTRA_PLE_TRACE_DIR"):
                trace_root = Path(trace_dir).resolve()
                trace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                stage_env["ASTRA_PLE_TRACE_FILE"] = str(trace_root / f"{secrets.token_hex(16)}-{phase}.jsonl")
            with tempfile.TemporaryDirectory(prefix="astra-ple-") as scratch:
                stage_env["HOME"] = scratch
                result = await taskbridge.run_process(
                    [str(binary)], clock, env=stage_env, cwd=scratch,
                    stdin=json.dumps(task).encode(), on_line=on_line,
                    stop_before_sec=0,
                )
            if result.stopped or session.cancelled.is_set():
                return AgentResult("stopped")
            if result.code != 0 or not final:
                return AgentResult("failed")
            return AgentResult("completed", final)

        if os.environ.get("ASTRA_PLE_WORKFLOW", "1") != "0":
            return await run_workflow(session, agent)
        result = await agent("single", session.instruction, 0)
        if result.status == "stopped":
            return "Stopped at the time limit. Grade any completed task deliverables."
        if result.status != "completed":
            raise RuntimeError("Astra PLE process ended without a final response")
        return result.text


if __name__ == "__main__":
    taskbridge.run(solve)
