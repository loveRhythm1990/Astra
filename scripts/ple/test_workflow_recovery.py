"""Offline integration tests for classified repair and bounded reverification."""

import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import taskbridge
from workflow import AgentResult, run_workflow


CHECK_PROGRAM = '''
import json
import zipfile
with zipfile.ZipFile('submission.zip') as archive:
    value = json.loads(archive.read('answer.json'))['value']
print(json.dumps([{'id': 'package', 'status': 'pass' if value == 2 else 'fail',
                   'detail': f'expected 2, observed {value}'}]))
'''


class WorkspaceSession:
    def __init__(self, root):
        self.workdir = str(root)
        self.instruction = 'Write submission.zip and verify it against basis.txt.'
        self.cancelled = asyncio.Event()
        self.final_message = ''

    def time_left(self):
        return 600

    async def log(self, _message):
        pass

    async def write_file(self, path, contents):
        Path(path).write_bytes(contents if isinstance(contents, bytes) else contents.encode())

    async def read_file(self, path):
        try:
            return Path(path).read_bytes()
        except FileNotFoundError as error:
            raise taskbridge.TaskError(str(error)) from error

    async def exec(self, command, timeout_sec):
        process = await asyncio.create_subprocess_shell(
            command, cwd=self.workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout_sec)
        return {'exit_code': process.returncode, 'output': output.decode(), 'truncated': False}


def write_package(root, value):
    with zipfile.ZipFile(root / 'submission.zip', 'w') as archive:
        archive.writestr('answer.json', json.dumps({'value': value}))


def package_value(root):
    with zipfile.ZipFile(root / 'submission.zip') as archive:
        return json.loads(archive.read('answer.json'))['value']


def write_metadata(state, root, *, warning=False):
    (state / 'files-index.json').write_text(json.dumps({'files': [
        {'path': 'basis.txt', 'bytes': (root / 'basis.txt').stat().st_size, 'kind': 'txt'},
    ]}))
    documents = [{'document': 'Basis', 'path': 'basis.txt', 'status': 'current'}]
    if warning:
        documents.append({'document': 'Old Basis', 'path': 'basis.txt', 'status': 'superseded',
                          'evidence': 'The current basis replaces the old revision.'})
    (state / 'authority.json').write_text(json.dumps({'documents': documents, 'conflicts': []}))


class RecoveryWorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_checker_id_mismatch_repairs_only_checker_and_restores_delivery(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('The required value is 2.')
            phases = []

            async def agent(phase, prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps({
                        'artifacts': ['submission.zip'],
                        'requirements': [{'id': 'package', 'source': 'basis.txt',
                                          'check': 'reopen the archive and compare the value', 'hard': True}],
                    }))
                elif phase == 'survey':
                    write_metadata(state, root)
                elif phase == 'baseline':
                    write_package(root, 2)
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(
                        'print(\'[{"id":"not-in-contract","status":"pass","detail":"wrong"}]\')')
                elif phase == 'repair_checks':
                    self.assertIn('Repair only', prompt)
                    self.assertIn('["package"]', prompt)
                    (state / 'checks.py').write_text(CHECK_PROGRAM)
                    # The harness, rather than the prompt alone, enforces the repair boundary.
                    (root / 'submission.zip').write_text('tampered during checker repair')
                return AgentResult('completed', 'Fixture completed.')

            expected_hash = None
            original_bytes = None
            original_agent = agent

            async def capture_baseline(phase, prompt, reserve):
                nonlocal expected_hash, original_bytes
                result = await original_agent(phase, prompt, reserve)
                if phase == 'baseline':
                    original_bytes = (root / 'submission.zip').read_bytes()
                    expected_hash = hashlib.sha256(original_bytes).hexdigest()
                return result

            result = await run_workflow(WorkspaceSession(root), capture_baseline)
            self.assertEqual(phases.count('repair_checks'), 1)
            self.assertNotIn('repair', phases)
            self.assertIn('optimize', phases)
            self.assertEqual(hashlib.sha256((root / 'submission.zip').read_bytes()).hexdigest(), expected_hash)
            self.assertEqual(package_value(root), 2)
            state, = root.glob('.astra-ple-*')
            self.assertEqual(json.loads((state / 'verification.json').read_text()), [])
            self.assertIn('all checks in the task contract passed', result)

    async def test_delivery_can_make_progress_across_two_repair_rounds(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('The required value is 2.')
            repairs = 0

            async def agent(phase, _prompt, _reserve):
                nonlocal repairs
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps({
                        'artifacts': ['submission.zip'],
                        'requirements': [{'id': 'package', 'source': 'basis.txt',
                                          'check': 'compare the saved value', 'hard': True}],
                    }))
                elif phase == 'survey':
                    write_metadata(state, root)
                elif phase == 'baseline':
                    write_package(root, 0)
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(CHECK_PROGRAM)
                elif phase == 'repair':
                    repairs += 1
                    write_package(root, package_value(root) + 1)
                return AgentResult('completed', 'Fixture completed.')

            result = await run_workflow(WorkspaceSession(root), agent)
            self.assertEqual(repairs, 2)
            self.assertEqual(package_value(root), 2)
            state, = root.glob('.astra-ple-*')
            self.assertEqual(json.loads((state / 'verification.json').read_text()), [])
            self.assertTrue((state / 'findings-1.json').exists())
            self.assertTrue((state / 'findings-2.json').exists())
            self.assertIn('all checks in the task contract passed', result)

    async def test_soft_authority_warning_does_not_block_optimization(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('The required value is 2.')
            phases = []

            async def agent(phase, _prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps({
                        'artifacts': ['submission.zip'],
                        'requirements': [{'id': 'package', 'source': 'basis.txt',
                                          'check': 'compare the saved value', 'hard': True}],
                    }))
                elif phase == 'survey':
                    write_metadata(state, root, warning=True)
                elif phase == 'baseline':
                    write_package(root, 2)
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(CHECK_PROGRAM)
                return AgentResult('completed', 'Fixture completed.')

            result = await run_workflow(WorkspaceSession(root), agent)
            self.assertIn('optimize', phases)
            self.assertNotIn('repair', phases)
            self.assertIn('all blocking checks passed', result)
            state, = root.glob('.astra-ple-*')
            findings = json.loads((state / 'verification.json').read_text())
            self.assertEqual([finding['id'] for finding in findings], ['survey-authority-reference-0'])

    async def test_metadata_repair_refreshes_the_verification_handoff(self):
        await self.exercise_metadata_repair(recover_metadata=True)

    async def test_exhausted_metadata_repair_does_not_starve_delivery_repair(self):
        await self.exercise_metadata_repair(recover_metadata=False)

    async def exercise_metadata_repair(self, recover_metadata):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('The required value is 2.')
            phases = []

            async def agent(phase, _prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps({
                        'artifacts': ['submission.zip'],
                        'requirements': [{'id': 'package', 'source': 'basis.txt',
                                          'check': 'compare the saved value', 'hard': True}],
                    }))
                elif phase == 'survey':
                    (state / 'files-index.json').write_text(json.dumps({'files': [
                        {'path': 'missing.txt', 'bytes': 1, 'kind': 'txt'},
                    ]}))
                    (state / 'authority.json').write_text(json.dumps({'documents': [
                        {'document': 'Missing', 'path': 'missing.txt', 'status': 'current'},
                    ]}))
                elif phase == 'repair_metadata' and recover_metadata:
                    write_metadata(state, root)
                elif phase == 'baseline':
                    write_package(root, 2 if recover_metadata else 1)
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(CHECK_PROGRAM)
                elif phase == 'repair':
                    write_package(root, 2)
                return AgentResult('completed', 'Fixture completed.')

            result = await run_workflow(WorkspaceSession(root), agent)
            state, = root.glob('.astra-ple-*')
            findings = json.loads((state / 'verification.json').read_text())
            self.assertEqual(package_value(root), 2)
            if recover_metadata:
                self.assertEqual(phases.count('repair_metadata'), 1)
                self.assertNotIn('repair', phases)
                self.assertIn('optimize', phases)
                self.assertEqual(findings, [])
                self.assertIn('all checks in the task contract passed', result)
            else:
                self.assertEqual(phases.count('repair_metadata'), 2)
                self.assertEqual(phases.count('repair'), 1)
                self.assertNotIn('optimize', phases)
                self.assertEqual({item['id'] for item in findings}, {'survey-authority', 'survey-files'})

    async def test_new_soft_failure_restores_delivery_and_calibrates_final_status(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('The required value is 2 and stable must remain 0.')
            repairs = 0

            def write_soft_package(value, stable):
                with zipfile.ZipFile(root / 'submission.zip', 'w') as archive:
                    archive.writestr('answer.json', json.dumps({'value': value, 'stable': stable}))

            async def agent(phase, _prompt, _reserve):
                nonlocal repairs
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps({
                        'artifacts': ['submission.zip'],
                        'requirements': [
                            {'id': 'package', 'source': 'basis.txt', 'check': 'compare the saved value',
                             'hard': False},
                            {'id': 'stable', 'source': 'basis.txt', 'check': 'preserve the stable value',
                             'hard': False},
                        ],
                    }))
                elif phase == 'survey':
                    write_metadata(state, root)
                elif phase == 'baseline':
                    write_soft_package(0, 0)
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text('''
import json
import zipfile
with zipfile.ZipFile('submission.zip') as archive:
    data = json.loads(archive.read('answer.json'))
print(json.dumps([
    {'id': 'package', 'status': 'pass' if data['value'] == 2 else 'fail', 'detail': 'value check'},
    {'id': 'stable', 'status': 'pass' if data['stable'] == 0 else 'fail', 'detail': 'stability check'},
]))
''')
                elif phase == 'repair':
                    repairs += 1
                    write_soft_package(2, 1)
                return AgentResult('completed', 'All repairs complete.')

            result = await run_workflow(WorkspaceSession(root), agent)
            self.assertEqual(repairs, 2)
            with zipfile.ZipFile(root / 'submission.zip') as archive:
                self.assertEqual(json.loads(archive.read('answer.json')), {'value': 0, 'stable': 0})
            state, = root.glob('.astra-ple-*')
            findings = json.loads((state / 'verification.json').read_text())
            self.assertEqual([finding['id'] for finding in findings], ['package'])
            self.assertTrue(result.startswith('Workflow validation: 1 checks failed or remain unverified.'))
            self.assertIn('not a validation certificate', result)
            self.assertLess(result.index('Workflow validation:'), result.index('Model summary:'))


if __name__ == '__main__':
    unittest.main()
