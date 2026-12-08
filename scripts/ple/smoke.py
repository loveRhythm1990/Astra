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


class Model(BaseHTTPRequestHandler):
    requests = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        type(self).requests += 1
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        tool_messages = [m for m in body['messages'] if m['role'] == 'tool']
        if tool_messages:
            assert tool_messages[-1]['tool_call_id'] == 'call_smoke'
            assert 'remote-exec-proof' in str(tool_messages[-1]['content']), tool_messages[-1]['content']
            message = {'role': 'assistant', 'content': 'Tool round-trip confirmed.',
                       'reasoning_content': 'Synthetic trace marker local-only'}
            finish = 'stop'
        else:
            message = {'role': 'assistant', 'tool_calls': [{
                'id': 'call_smoke', 'type': 'function', 'function': {
                    'name': 'bash', 'arguments': json.dumps({'command': 'printf remote-exec-proof'})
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

async def exercise(url, cancel=False):
    for attempt in range(50):
        try:
            ws = await websockets.connect(url)
            break
        except OSError:
            if attempt == 49:
                raise
            await asyncio.sleep(0.1)
    async with ws:
        await ws.send(json.dumps({
            'type': 'task', 'protocol': 1, 'session': 'smoke', 'workdir': '/sandbox',
            'instruction': 'Run the Bash tool to get confirmation of the tool round-trip.',
            'limits': {'agent_timeout_sec': 25}, 'mcp_servers': [],
        }))
        counts = {}
        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), 24))
            kind = event['type']
            counts[kind] = counts.get(kind, 0) + 1
            if kind == 'exec':
                assert event['command'] == 'printf remote-exec-proof', event
                if cancel:
                    await ws.send(json.dumps({'type': 'cancel', 'reason': 'timeout'}))
                else:
                    await ws.send(json.dumps({
                        'type': 'result', 'id': event['id'], 'ok': True,
                        'exit_code': 0, 'output': 'remote-exec-proof',
                        'truncated': False, 'timed_out': False,
                    }))
            elif kind in ('done', 'error'):
                assert kind == 'done', event
                assert counts.get('exec') == 1, counts
                assert counts.get('usage') == (1 if cancel else 2), counts
                expected = 'time' if cancel else 'Tool round-trip confirmed.'
                assert expected in event['final_message'], event
                print('Passed evaluator cancellation' if cancel else 'Passed Astra model-tool-model round-trip', flush=True)
                return

def check_traces(trace_dir):
    traces = [p for p in Path(trace_dir).glob('*.jsonl')]
    assert len(traces) == 2
    complete = cancelled = False
    for path in traces:
        assert path.stat().st_mode & 0o777 == 0o600
        contents = path.read_text()
        assert 'local-only' not in contents
        events = [json.loads(line) for line in contents.splitlines()]
        assert [e['seq'] for e in events] == list(range(1, len(events) + 1))
        assert events[0]['event'] == 'task_started'
        assert events[-1]['event'] == 'task_finished'
        assert sum(e['event'] == 'tool_call' for e in events) == 1
        has_tool_output = any(e['event'] == 'tool_result' and
                              e['data']['result'].get('output') == 'remote-exec-proof'
                              for e in events)
        if has_tool_output:
            assert any(e['event'] == 'model_response' and
                       e['data']['message'].get('reasoning_content') == 'Synthetic trace marker [redacted]'
                       for e in events)
            complete = True
        else:
            assert any(e['event'] == 'tool_cancelled' or
                       (e['event'] == 'tool_result' and
                        e['data']['result'].get('error') == 'cancelled')
                       for e in events)
            cancelled = True
    assert complete and cancelled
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
                   ASTRA_PLE_MAX_SECONDS='15', ASTRA_PLE_TRACE_DIR=trace_dir)
        with subprocess.Popen([sys.executable, str(ROOT / 'scripts/ple/serve.py')], env=env) as process:
            try:
                asyncio.run(exercise(f'ws://127.0.0.1:{port}'))
                assert Model.requests == 2, Model.requests
                asyncio.run(exercise(f'ws://127.0.0.1:{port}', cancel=True))
                assert Model.requests == 3, Model.requests
            finally:
                process.terminate()
                process.wait(timeout=6)
                server.shutdown()
    check_traces(trace_dir)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="astra-ple-smoke-") as trace_dir:
        main(trace_dir)
