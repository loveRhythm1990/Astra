"""Offline tests for timestamped, levelled JSONL run traces."""

import asyncio
import json
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import serve
from trace import RunTrace


class RunTraceTest(unittest.TestCase):
    def test_timestamped_run_filters_levels_and_writes_jsonl_summary(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            run = RunTrace.create(root, 'INFO')
            self.assertRegex(run.directory.name, r'^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d{2})?$')
            self.assertNotEqual(run.directory.name, run.run_id)
            task = run.task('division/26 specifications')
            self.assertEqual(task.directory, run.directory / 'division-26-specifications')
            raw = task.phase_file('prepare_checks')
            self.assertFalse(raw.exists())
            raw.write_text('{"type":"request"}\n', encoding='utf-8')

            task.event('DEBUG', 'debug.hidden', 'hidden diagnostic')
            task.event('INFO', 'stage.started', 'stage started', phase='preflight')
            task.event('WARN', 'verification.finished', 'finding remains', phase='verification',
                       iteration=1, data={'blocking': 1}, action='repair')
            task.event('ERROR', 'run.failed', 'failure', data={'type': 'RuntimeError'})
            task.finish('error', blocking=1)

            lines = task.events.read_text(encoding='utf-8').splitlines()
            records = [json.loads(line) for line in lines]
            self.assertEqual([record['level'] for record in records], ['INFO', 'WARN', 'ERROR'])
            self.assertEqual([record['seq'] for record in records], [1, 2, 3])
            self.assertTrue(all(record['run_id'] == run.run_id for record in records))
            self.assertEqual(records[1]['iteration'], 1)
            self.assertEqual(records[1]['action'], 'repair')
            summary = json.loads((task.directory / 'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(summary['status'], 'error')
            self.assertEqual(summary['events_by_level'], {'ERROR': 1, 'INFO': 1, 'WARN': 1})
            self.assertEqual(summary['phase_files'], ['001-prepare_checks.jsonl'])
            self.assertEqual(summary['blocking'], 1)
            self.assertFalse(any(path.name.startswith('run-') for path in root.iterdir()))

    def test_debug_level_retains_debug_events(self):
        with tempfile.TemporaryDirectory() as workspace:
            task = RunTrace.create(workspace, 'DEBUG').task('task')
            task.event('DEBUG', 'debug.visible', 'visible')
            record = json.loads(task.events.read_text(encoding='utf-8'))
            self.assertEqual(record['level'], 'DEBUG')

    def test_invalid_level_fails_closed(self):
        with tempfile.TemporaryDirectory() as workspace:
            with self.assertRaises(ValueError):
                RunTrace.create(workspace, 'VERBOSE')

    def test_retries_and_sanitized_name_collisions_keep_separate_histories(self):
        with tempfile.TemporaryDirectory() as workspace:
            run = RunTrace.create(workspace, 'INFO')
            first = run.task('task/a')
            first.phase_file('preflight').touch()
            first.finish('cancelled')
            second = run.task('task-a')
            retry = run.task('task/a')
            for task in (second, retry):
                self.assertEqual(task.phase_file('preflight').name, '001-preflight.jsonl')
            self.assertEqual(len({first.directory, second.directory, retry.directory}), 3)
            self.assertEqual(json.loads((first.directory / 'summary.json').read_text())['status'], 'cancelled')


class TraceCancellationTest(unittest.IsolatedAsyncioTestCase):
    async def test_transport_and_coroutine_cancellation_are_recorded_as_cancelled(self):
        errors = (serve.taskbridge.Cancelled, asyncio.CancelledError)
        with tempfile.TemporaryDirectory() as workspace:
            run = RunTrace.create(workspace, 'INFO')
            for error in errors:
                with self.subTest(error=error):
                    trace = run.task('task')
                    session = SimpleNamespace(cancelled=asyncio.Event())
                    with (patch.dict('os.environ', {'MODEL_NAME': 'fixture', 'ASTRA_PLE_BIN': sys.executable,
                                                    'ASTRA_PLE_WORKFLOW': '1'}),
                          patch.object(serve, 'task_trace', return_value=trace),
                          patch.object(serve.taskbridge, 'Relay'),
                          patch.object(serve, 'run_workflow', AsyncMock(side_effect=error))):
                        with self.assertRaises(error):
                            await serve.solve(session)
                    summary = json.loads((trace.directory / 'summary.json').read_text())
                    self.assertEqual(summary['status'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
