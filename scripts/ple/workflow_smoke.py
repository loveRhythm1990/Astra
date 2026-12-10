"""Exercise the workflow over PLE WebSocket and an isolated synthetic workspace."""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import taskbridge
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect


INSTRUCTION = """You are working in `/tmp/project`.
Read inputs.json and write output/submission.zip with design.json inside it.
The exact design.json schema is {"A":{"ka":number},"B":{"ka":number}}.
Each pair in inputs.json is [voltage in V, impedance in ohms]. Use the three-phase
relation I = V / (sqrt(3) * Z); divide amperes by 1000. Compare to 0.01 kA tolerance.
This is a synthetic repair test. In the baseline phase only, deliberately report 0.0 kA
for the second bus. In the repair phase, correct it to the recomputed result.
For this synthetic test only, example_check.py is provided as a reference calculation.
In prepare_checks, use it as the independent check program by copying it verbatim to
the requested checks.py path. It recomputes the bus values from inputs.json and opens the ZIP.
Use only one contract requirement with id SCCR, checking both buses and ZIP membership.
"""
INPUTS = {"A": [480, .02], "B": [208, .032]}
CONTRACT = {"artifacts": ["output/submission.zip"], "requirements": [
    {"id": "SCCR", "hard": True, "source": "inputs.json and task brief",
     "check": "Recompute both bus currents and compare with design.json in the ZIP"},
]}
WRITE_PACKAGE = '''
from pathlib import Path
import json, math, sys, zipfile
inputs = json.loads(Path('inputs.json').read_text())
design = {bus: {'ka': v / (math.sqrt(3) * z) / 1000} for bus, (v, z) in inputs.items()}
if sys.argv[1] == 'baseline':
    design['B']['ka'] = 0
Path('output').mkdir(exist_ok=True)
with zipfile.ZipFile('output/submission.zip', 'w') as archive:
    archive.writestr('design.json', json.dumps(design))
'''
VERIFY_PACKAGE = '''
from pathlib import Path
import json, math, zipfile
inputs = json.loads(Path('inputs.json').read_text())
with zipfile.ZipFile('output/submission.zip') as archive:
    design = json.loads(archive.read('design.json'))
errors = []
for bus, (v, z) in inputs.items():
    expected = v / (math.sqrt(3) * z) / 1000
    actual = design[bus]['ka']
    if abs(actual - expected) > .01:
        errors.append(f'{bus}: expected {expected:.3f}, got {actual:.3f} kA')
print(json.dumps([{'id': 'SCCR', 'status': 'fail' if errors else 'pass',
                   'detail': '; '.join(errors) or 'Both bus currents agree with independent calculation'}]))
'''
FILES_INDEX = {"files": [{"path": "inputs.json", "bytes": 40, "kind": "json"},
                         {"path": "example_check.py", "bytes": 400, "kind": "other"}]}
AUTHORITY = {"documents": [
    {"document": "Task inputs", "path": "inputs.json", "status": "current"},
    {"document": "Supplied example check", "path": "example_check.py",
     "status": "reference", "evidence": "Synthetic reference calculation only"},
], "conflicts": []}


class ScriptedModel(BaseHTTPRequestHandler):
    """Deterministic model for testing the real astra-ple binary and adapter."""

    corrupt_repair = False
    missing_preflight = False

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body["messages"]
        prompt = next(item["content"] for item in messages if item["role"] == "user")
        phase = re.search(r"Workflow phase: (\w+)", prompt)[1]
        directory = re.search(r"/tmp/project/\.astra-ple-[0-9a-f]+/", prompt)[0]
        if any(item["role"] == "tool" for item in messages):
            message = {"role": "assistant", "content": "Finished " + phase}
            finish = "stop"
        else:
            contract_command = shlex.join([
                "python3", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
                directory + "contract.json", json.dumps(CONTRACT),
            ])
            if phase == "preflight":
                command = "printf 'plan not materialized'" if self.missing_preflight else contract_command
            elif phase == "survey":
                index_command = shlex.join([
                    "python3", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
                    directory + "files-index.json", json.dumps(FILES_INDEX),
                ])
                authority_command = shlex.join([
                    "python3", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
                    directory + "authority.json", json.dumps(AUTHORITY),
                ])
                command = f"{index_command} && {authority_command}"
            elif phase == "prepare_checks":
                command = shlex.join(["python3", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])", directory + "checks.py", VERIFY_PACKAGE])
            elif phase == "repair" and self.corrupt_repair:
                command = "printf 'not a ZIP' > output/submission.zip"
            elif phase in ("quality", "optimize"):
                if phase == "quality" and self.missing_preflight:
                    assert f"Read {directory}contract.json." in prompt
                    assert "Recover it while baselining" not in prompt
                command = "true"
            else:
                command = shlex.join(["python3", "-c", WRITE_PACKAGE, phase])
                if phase == "baseline" and self.missing_preflight:
                    command = f"{contract_command} && {command}"
            command = "cd /tmp/project && " + command
            message = {"role": "assistant", "tool_calls": [{
                "id": "call_" + phase, "type": "function", "function": {
                    "name": "bash", "arguments": json.dumps({"command": command}),
                },
            }]}
            finish = "tool_calls"
        encoded = json.dumps({"choices": [{"message": message, "finish_reason": finish}],
                              "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def docker(*args, data=None, timeout=120):
    return subprocess.run(["docker", *args], input=data, capture_output=True, timeout=timeout)


async def exercise(handler, container, budget, *, expect_rollback=False, expect_recovery=False):
    async with serve(lambda connection: taskbridge._session(connection, handler), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}") as connection:
            await connection.send(json.dumps({
                "type": "task", "protocol": 1, "session": "workflow-smoke", "workdir": "/tmp",
                "instruction": INSTRUCTION, "limits": {"agent_timeout_sec": budget}, "mcp_servers": [],
            }))
            repairs = False
            restored = False
            recovering = False
            usage = 0
            while True:
                frame = json.loads(await asyncio.wait_for(connection.recv(), budget + 15))
                kind = frame["type"]
                if kind == "log":
                    text = frame["text"]
                    if text.startswith("workflow "):
                        print(text, flush=True)
                    repairs |= text == "workflow repair: started"
                    restored |= text.startswith("workflow repair: restored the readable delivery")
                    recovering |= text.startswith("workflow preflight: no valid file contract")
                if kind == "usage":
                    usage += 1
                if kind in ("done", "error"):
                    assert kind == "done", "workflow ended with a protocol error"
                    expected = ("1 checks failed or remain unverified" if expect_rollback
                                else "all checks in the task contract passed")
                    assert expected in frame["final_message"], "unexpected final workflow validation status"
                    assert restored == expect_rollback
                    assert recovering == expect_recovery
                    assert repairs and usage >= 4, (repairs, usage)
                    break
                reply = {"type": "result", "id": frame.get("id"), "ok": True}
                if kind == "exec":
                    proc = await asyncio.to_thread(docker, "exec", "-w", "/tmp", container, "bash", "-c", frame["command"])
                    reply.update(exit_code=proc.returncode, output=(proc.stdout + proc.stderr).decode(errors="replace"), truncated=False, timed_out=False)
                elif kind == "read_file":
                    proc = await asyncio.to_thread(docker, "exec", "-w", "/tmp", container, "cat", "--", frame["path"])
                    reply.update(ok=proc.returncode == 0, size=len(proc.stdout), content_b64=base64.b64encode(proc.stdout).decode(), truncated=False)
                elif kind == "write_file":
                    mode = "ab" if frame.get("append") else "wb"
                    content = base64.b64decode(frame["content_b64"], validate=True)
                    proc = await asyncio.to_thread(docker, "exec", "-i", "-w", "/tmp", container, "python3", "-c", "import sys; open(sys.argv[1], sys.argv[2]).write(sys.stdin.buffer.read())", frame["path"], mode, data=content)
                    reply.update(ok=proc.returncode == 0, size=len(content))
                else:
                    continue
                await connection.send(json.dumps(reply))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corrupt-repair", action="store_true", help="Test rollback with the scripted host model")
    parser.add_argument("--missing-preflight", action="store_true", help="Test contract recovery in baseline")
    args = parser.parse_args()
    ScriptedModel.corrupt_repair = args.corrupt_repair
    ScriptedModel.missing_preflight = args.missing_preflight
    container = "astra-ple-workflow-smoke-" + secrets.token_hex(5)
    started = docker("run", "-d", "--name", container, "--network", "none", "--read-only",
                     "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
                     "--tmpfs", "/tmp:rw,nosuid,size=8m", "--pids-limit", "32", "--memory", "256m",
                     "python:3.12-slim", "sleep", "900")
    if started.returncode:
        raise RuntimeError("Could not launch the synthetic task container")
    try:
        assert docker("exec", container, "mkdir", "-p", "/tmp/project").returncode == 0
        seed = docker("exec", "-i", "-w", "/tmp/project", container, "python3", "-c",
                      "import sys; open('inputs.json','wb').write(sys.stdin.buffer.read())", data=json.dumps(INPUTS).encode())
        assert seed.returncode == 0
        supplied = docker("exec", "-i", "-w", "/tmp/project", container, "python3", "-c",
                          "import sys; open('example_check.py','wb').write(sys.stdin.buffer.read())", data=VERIFY_PACKAGE.encode())
        assert supplied.returncode == 0
        from serve import solve
        with tempfile.TemporaryDirectory(prefix="astra-workflow-trace-") as trace, ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel) as model:
            threading.Thread(target=model.serve_forever, daemon=True).start()
            os.environ.update(MODEL_NAME="workflow-smoke", MODEL_API_KEY="local-only",
                              MODEL_BASE_URL=f"http://127.0.0.1:{model.server_port}/v1",
                              ASTRA_PLE_TRACE_DIR=trace, ASTRA_PLE_TRACE_LEVEL="INFO", ASTRA_PLE_WORKFLOW="1")
            os.environ.setdefault("ASTRA_PLE_BIN", str(Path(__file__).resolve().parents[2] / "target/debug/astra-ple"))
            try:
                asyncio.run(exercise(solve, container, 160, expect_rollback=args.corrupt_repair,
                                     expect_recovery=args.missing_preflight))
            finally:
                model.shutdown()
            run_dirs = [path for path in Path(trace).iterdir() if path.is_dir()]
            assert len(run_dirs) == 1, run_dirs
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d{2})?", run_dirs[0].name)
            task_dir = run_dirs[0] / "workflow-smoke"
            phase_paths = sorted((task_dir / "phases").glob("*.jsonl"))
            traces = {re.sub(r"^\d+-", "", path.name) for path in phase_paths}
            expected_traces = {"baseline.jsonl", "preflight.jsonl", "prepare_checks.jsonl",
                               "quality.jsonl", "repair.jsonl", "survey.jsonl"}
            if not args.corrupt_repair:
                expected_traces.add("optimize.jsonl")
            assert traces == expected_traces, traces
            event_records = [json.loads(line) for line in (task_dir / "events.jsonl").read_text().splitlines()]
            assert event_records and all(record["level"] in {"INFO", "WARN", "ERROR"} for record in event_records)
            assert any(record["event"] == "repair.iteration_finished" for record in event_records)
            summary = json.loads((task_dir / "summary.json").read_text())
            assert summary["status"] == "completed" and summary["phase_files"] == [path.name for path in phase_paths]
            assert not any(path.name.startswith("run-") for path in Path(trace).iterdir())
        verified = docker("exec", "-w", "/tmp/project", container, "python3", "-c", VERIFY_PACKAGE)
        expected = "fail" if args.corrupt_repair else "pass"
        assert verified.returncode == 0, "final ZIP failed the external fixture schema check"
        observed = json.loads(verified.stdout)[0]
        assert observed["status"] == expected, observed["detail"]
        if args.corrupt_repair:
            print("host: unreadable repair discarded; readable initial ZIP restored and rechecked")
        else:
            print("astra-ple: independent check detected the seeded defect and the repaired ZIP passed")
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    main()
