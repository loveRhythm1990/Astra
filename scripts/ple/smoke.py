"""Test the PLE bridge and the native Astra loop with a scripted model."""

import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading

import websockets

ROOT = Path(__file__).resolve().parents[2]
LONG_ROUNDS = 42
LONG_INSTRUCTION = "Create the numbered marker files in the Task container, then report completion."
SMOKE_INSTRUCTION = "Run the Bash tool to get confirmation of the tool round-trip."


def tool_input(index, rounds):
    if rounds == 1:
        return 'call_smoke', 'printf remote-exec-proof', 'remote-exec-proof'
    marker = f'remote-exec-proof-{index}'
    return f'call_{index}', f'printf {marker} > proof-{index}.txt', marker


class Model(BaseHTTPRequestHandler):
    requests = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        type(self).requests += 1
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert 'max_tokens' not in body and 'max_completion_tokens' not in body
        rounds = LONG_ROUNDS if any(
            m['role'] == 'user' and m['content'] == LONG_INSTRUCTION
            for m in body['messages']
        ) else 1
        tool_messages = [m for m in body['messages'] if m['role'] == 'tool']
        if tool_messages:
            call_id, _, proof = tool_input(len(tool_messages), rounds)
            assert tool_messages[-1]['tool_call_id'] == call_id
            assert proof in str(tool_messages[-1]['content']), tool_messages[-1]['content']
        if len(tool_messages) == rounds:
            message = {'role': 'assistant', 'content': 'Tool round-trip confirmed.',
                       'reasoning_content': 'Synthetic trace marker local-only'}
            finish = 'stop'
        else:
            assert body.get('tools'), 'Bash should still be available before completion'
            call_id, command, _ = tool_input(len(tool_messages) + 1, rounds)
            message = {'role': 'assistant', 'tool_calls': [{
                'id': call_id, 'type': 'function', 'function': {
                    'name': 'bash', 'arguments': json.dumps({'command': command})
                }
            }]}
            finish = 'tool_calls'
        chunks = json.dumps({
            'choices': [{'message': message, 'finish_reason': finish}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
        }).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(chunks)))
        self.end_headers()
        self.wfile.write(chunks)

async def exercise(url, case, *, rounds=1, timeout_sec=25):
    for attempt in range(50):
        try:
            ws = await websockets.connect(url)
            break
        except OSError:
            if attempt == 49:
                raise
            await asyncio.sleep(0.1)
    stopped = case in {'cancel', 'deadline'}
    async with ws:
        await ws.send(json.dumps({
            'type': 'task', 'protocol': 1, 'session': case, 'workdir': '/sandbox',
            'instruction': SMOKE_INSTRUCTION if rounds == 1 else LONG_INSTRUCTION,
            'limits': {'agent_timeout_sec': timeout_sec}, 'mcp_servers': [],
        }))
        counts = {}
        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), 24))
            kind = event['type']
            counts[kind] = counts.get(kind, 0) + 1
            if kind == 'exec':
                _, command, proof = tool_input(counts[kind], rounds)
                assert event['command'] == command, event
                if case == 'cancel':
                    await ws.send(json.dumps({'type': 'cancel', 'reason': 'timeout'}))
                elif case != 'deadline':
                    await ws.send(json.dumps({
                        'type': 'result', 'id': event['id'], 'ok': True,
                        'exit_code': 0, 'output': proof,
                        'truncated': False, 'timed_out': False,
                    }))
            elif kind in ('done', 'error'):
                assert kind == 'done', event
                assert counts.get('exec') == rounds, counts
                assert counts.get('usage') == (1 if stopped else rounds + 1), counts
                expected = 'time' if stopped else 'Tool round-trip confirmed.'
                assert expected in event['final_message'], event
                print(f'Passed PLE smoke case: {case}', flush=True)
                return

def check_traces(trace_dir):
    traces = [p for p in Path(trace_dir).glob('*.jsonl')]
    assert len(traces) == 4
    seen = set()
    for path in traces:
        assert path.stat().st_mode & 0o777 == 0o600
        contents = path.read_text()
        assert 'local-only' not in contents
        events = [json.loads(line) for line in contents.splitlines()]
        assert [e['seq'] for e in events] == list(range(1, len(events) + 1))
        assert events[0]['event'] == 'task_started'
        assert events[-1]['event'] == 'task_finished'
        case = events[0]['data']['session']
        seen.add(case)
        assert sum(e['event'] == 'tool_call' for e in events) == (
            LONG_ROUNDS if case == 'long-run' else 1
        )
        if case == 'long-run':
            assert 21_590 < events[0]['data']['budget_sec'] <= 21_600
        if case in {'round-trip', 'long-run'}:
            assert any(e['event'] == 'tool_result' and
                       e['data']['result'].get('output', '').startswith('remote-exec-proof')
                       for e in events)
            assert any(e['event'] == 'model_response' and
                       e['data']['message'].get('reasoning_content') == 'Synthetic trace marker [redacted]'
                       for e in events)
        else:
            assert events[-1]['data']['status'] == 'cancelled', events[-1]
            assert any(e['event'] == 'tool_cancelled' or
                       (e['event'] == 'tool_result' and
                        e['data']['result'].get('error') == 'cancelled')
                       for e in events)
    assert seen == {'round-trip', 'cancel', 'deadline', 'long-run'}
    print('Passed persisted model output, tool receipts, cancellation and redaction')


def main(trace_dir):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = dict(os.environ, PORT=str(port), MODEL_NAME='smoke',
                   MODEL_API_KEY='local-only', MODEL_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                   ASTRA_PLE_BIN=str(ROOT / 'target/debug/astra-ple'),
                   ASTRA_PLE_TRACE_DIR=trace_dir, ASTRA_PLE_WORKFLOW='0')
        with subprocess.Popen([sys.executable, str(ROOT / 'scripts/ple/serve.py')], env=env) as process:
            try:
                url = f'ws://127.0.0.1:{port}'
                asyncio.run(exercise(url, 'round-trip'))
                assert Model.requests == 2, Model.requests
                asyncio.run(exercise(url, 'cancel'))
                assert Model.requests == 3, Model.requests
                asyncio.run(exercise(url, 'deadline', timeout_sec=3))
                assert Model.requests == 4, Model.requests
                asyncio.run(exercise(url, 'long-run', rounds=LONG_ROUNDS, timeout_sec=21_600))
                assert Model.requests == 5 + LONG_ROUNDS, Model.requests
            finally:
                process.terminate()
                process.wait(timeout=6)
                server.shutdown()
    check_traces(trace_dir)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="astra-ple-smoke-") as trace_dir:
        main(trace_dir)
