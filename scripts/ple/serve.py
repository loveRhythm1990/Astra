"""Run the shared delivery workflow with Astra's PLE execution host."""

import asyncio
import json
import os
from pathlib import Path
import tempfile

import taskbridge

from trace import RunTrace
from workflow import AgentResult, PhaseClock, run_workflow


_TRACE_RUNS = {}


def task_trace(session):
    root = os.environ.get("ASTRA_PLE_TRACE_DIR")
    if not root:
        return None
    level = os.environ.get("ASTRA_PLE_TRACE_LEVEL", "INFO").upper()
    key = (str(Path(root).expanduser().resolve()), level)
    if key not in _TRACE_RUNS:
        _TRACE_RUNS[key] = RunTrace.create(root, level)
    task_id = session.task.get("task_id") or session.task.get("task") or session.task["session"]
    return _TRACE_RUNS[key].task(task_id)


async def solve(session):
    model = os.environ["MODEL_NAME"]
    binary = Path(os.environ["ASTRA_PLE_BIN"]).resolve(strict=True)
    trace = task_trace(session)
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
            if trace:
                stage_env["ASTRA_PLE_TRACE_FILE"] = str(trace.phase_file(phase))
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

        async def execute():
            if os.environ.get("ASTRA_PLE_WORKFLOW", "1") != "0":
                return await run_workflow(session, agent, trace=trace)
            result = await agent("single", session.instruction, 0)
            if result.status == "stopped":
                return "Stopped at the time limit. Grade any completed task deliverables."
            if result.status != "completed":
                raise RuntimeError("Astra PLE process ended without a final response")
            return result.text

        status = "completed"
        try:
            return await execute()
        except (asyncio.CancelledError, taskbridge.Cancelled):
            status = "cancelled"
            raise
        except Exception as error:
            status = "error"
            if trace:
                trace.event("ERROR", "run.failed", "The workflow terminated with an exception",
                            data={"type": type(error).__name__}, action="inspect_raw_trace")
            raise
        finally:
            if trace:
                trace.finish("cancelled" if session.cancelled.is_set() else status)


if __name__ == "__main__":
    taskbridge.run(solve)
