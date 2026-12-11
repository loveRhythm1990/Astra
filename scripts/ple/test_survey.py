"""Offline tests for corpus survey validation and its verification handoff."""

import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import taskbridge
from workflow import AgentResult, authority_from, run_workflow, survey_from


class WorkspaceSession:
    def __init__(self, root, artifact):
        self.workdir = str(root)
        self.instruction = f'Write {artifact}.'
        self.cancelled = asyncio.Event()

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


class SurveyValidationTest(unittest.TestCase):
    def setUp(self):
        self.inventory = {
            'files': [
                {'path': '/work/drawings/site.pdf', 'bytes': 1200, 'kind': 'pdf'},
                {'path': 'basis.txt', 'bytes': 31, 'kind': 'txt'},
            ],
        }
        self.authority = {
            'documents': [
                {'document': 'Design Basis', 'path': 'basis.txt', 'status': 'current'},
                {'document': 'Old Basis', 'path': 'old-basis.txt', 'status': 'superseded',
                 'evidence': 'Addendum 2 replaces revision 1.', 'superseded_by': 'Design Basis'},
            ],
            'conflicts': [{'topic': 'rating', 'resolution': 'Design Basis revision 2 governs.'}],
            'authoritative': {'parameters': 'Design Basis'},
        }

    def test_valid_inventory_returns_sorted_workspace_paths(self):
        self.assertEqual(survey_from(self.inventory, '/work'), ['basis.txt', 'drawings/site.pdf'])

    def test_inventory_rejects_unsafe_or_ambiguous_entries(self):
        invalid_entries = [
            {'path': '/outside/basis.txt', 'bytes': 1, 'kind': 'txt'},
            {'path': '../basis.txt', 'bytes': 1, 'kind': 'txt'},
            {'path': '.astra-ple-secret/basis.txt', 'bytes': 1, 'kind': 'txt'},
            {'path': 'basis.txt', 'bytes': 1, 'kind': 'executable'},
            {'path': 'basis.txt', 'bytes': 1, 'kind': ['txt']},
            {'path': 'basis.txt', 'bytes': -1, 'kind': 'txt'},
            {'path': 'basis.txt', 'bytes': float('nan'), 'kind': 'txt'},
        ]
        for entry in invalid_entries:
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    survey_from({'files': [entry]}, '/work')
        with self.assertRaises(ValueError):
            survey_from({'files': [self.inventory['files'][1],
                                   {'path': '/work/basis.txt', 'bytes': 31, 'kind': 'txt'}]}, '/work')

    def test_authority_preserves_current_documents_and_conflict_summary(self):
        summary = authority_from(self.authority, '/work')
        self.assertEqual(summary, {'current': {'design basis'}, 'documents': 2, 'conflicts': 1, 'warnings': []})

    def test_authority_keeps_task_extensions_and_downgrades_reference_warnings(self):
        extended = copy.deepcopy(self.authority)
        extended['extensions'] = {'task:division-26/v1': {'register': {'scope_field': 'items'},
                                                          'derived': {'sources': ['D001', 'D002']}}}
        self.assertEqual(authority_from(extended, '/work')['warnings'], [])
        for mutate in (
            lambda data: data['documents'][1].pop('superseded_by'),
            lambda data: data['documents'][1].update(superseded_by='Unknown Basis'),
            lambda data: data['authoritative'].update(parameters='the latest design basis and its addenda'),
        ):
            with self.subTest(mutate=mutate):
                data = copy.deepcopy(extended)
                mutate(data)
                summary = authority_from(data, '/work')
                self.assertEqual(summary['current'], {'design basis'})
                self.assertTrue(summary['warnings'])

    def test_authority_rejects_unsupported_status_and_duplicate_documents(self):
        cases = []
        unsupported = copy.deepcopy(self.authority)
        unsupported['documents'][1].pop('evidence')
        cases.append(unsupported)
        bad_status = copy.deepcopy(self.authority)
        bad_status['documents'][0]['status'] = 'latest'
        cases.append(bad_status)
        wrong_type = copy.deepcopy(self.authority)
        wrong_type['documents'][0]['status'] = ['current']
        cases.append(wrong_type)
        duplicate = copy.deepcopy(self.authority)
        duplicate['documents'].append({'document': 'design   basis', 'path': 'copy.txt', 'status': 'current'})
        cases.append(duplicate)
        unresolved = copy.deepcopy(self.authority)
        unresolved['conflicts'] = [{'topic': 'rating', 'resolution': ''}]
        cases.append(unresolved)
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    authority_from(data, '/work')


class SurveyWorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_survey_handoffs_are_not_used_after_failed_validation(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            phases = []
            contract = {
                'artifacts': ['submission.zip'],
                'requirements': [{'id': 'package', 'source': 'task brief',
                                  'check': 'open the final archive', 'hard': True}],
            }

            async def agent(phase, prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps(contract))
                elif phase == 'survey':
                    (state / 'files-index.json').write_text(json.dumps(
                        {'files': [{'path': 'missing.txt', 'bytes': 31, 'kind': 'txt'}]}))
                    (state / 'authority.json').write_text(json.dumps(
                        {'documents': [{'document': 'Invalid', 'path': 'missing.txt', 'status': ['current']}]}))
                elif phase == 'baseline':
                    self.assertIn('Resolve document currency from the original task records.', prompt)
                    self.assertNotIn('authority.json', prompt)
                    self.assertNotIn('files-index.json', prompt)
                    with zipfile.ZipFile(root / 'submission.zip', 'w') as delivery:
                        delivery.writestr('answer.json', '{"status":"complete"}')
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(
                        'print(\'[{"id":"package","status":"pass","detail":"archive reopens"}]\')'
                    )
                return AgentResult('completed', 'Delivery written.')

            result = await run_workflow(WorkspaceSession(root, 'submission.zip'), agent)
            self.assertEqual(phases, ['preflight', 'survey', 'baseline', 'quality', 'prepare_checks',
                                      'repair_metadata', 'repair_metadata'])
            state, = root.glob('.astra-ple-*')
            findings = json.loads((state / 'verification.json').read_text())
            self.assertEqual({finding['id'] for finding in findings}, {'survey-files', 'survey-authority'})
            self.assertTrue(all(finding['status'] == 'unknown' for finding in findings))
            self.assertIn('2 checks failed or remain unverified', result)

    async def test_optimization_only_publishes_a_validated_candidate(self):
        for variant in ('pass', 'damaged', 'regression', 'stopped', 'cancelled', 'absolute-check',
                        'published-changed', 'published-directory', 'changed-after-check'):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as workspace:
                await self.exercise_optimization(Path(workspace), variant)

    async def exercise_optimization(self, root, variant):
        name = 'output/submission.zip'
        published = root / name
        published.parent.mkdir()
        (root / 'limits.json').write_text('8')
        (published.parent / 'formula.json').write_text('0')
        session = WorkspaceSession(root, name)
        contract = {'artifacts': [name], 'requirements': [
            {'id': 'minimum', 'source': 'limits.json', 'check': 'compare with source', 'hard': True},
        ]}

        def write_package(path, value):
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr('answer.json', json.dumps(value))

        if variant == 'changed-after-check':
            execute = session.exec

            async def change_candidate_after_check(command, timeout_sec):
                result = await execute(command, timeout_sec)
                if '/validated-candidate &&' in command and 'sys.addaudithook' in command:
                    state, = root.glob('.astra-ple-*')
                    write_package(state / 'validated-candidate' / name, 2)
                return result

            session.exec = change_candidate_after_check

        async def agent(phase, _prompt, _reserve):
            state, = root.glob('.astra-ple-*')
            if phase == 'preflight':
                (state / 'contract.json').write_text(json.dumps(contract))
            elif phase == 'survey':
                (state / 'files-index.json').write_text(json.dumps({'files': [
                    {'path': 'limits.json', 'bytes': 1, 'kind': 'json'},
                    {'path': 'output/formula.json', 'bytes': 1, 'kind': 'json'},
                ]}))
                (state / 'authority.json').write_text(json.dumps({'documents': [
                    {'document': 'Limits', 'path': 'limits.json', 'status': 'current'},
                ]}))
            elif phase == 'baseline':
                write_package(published, 8)
            elif phase == 'prepare_checks':
                checked_path = str(published) if variant == 'absolute-check' else name
                (state / 'checks.py').write_text(f'''
from pathlib import Path
import json, zipfile
with zipfile.ZipFile({checked_path!r}) as archive:
    value = json.loads(archive.read('answer.json'))
minimum = json.loads(Path('limits.json').read_text()) + json.loads(Path('output/formula.json').read_text())
print(json.dumps([{{'id': 'minimum', 'status': 'pass' if value >= minimum else 'fail', 'detail': 'minimum'}}]))
''')
            elif phase == 'optimize':
                candidate = state / 'candidate' / name
                if variant == 'damaged':
                    candidate.write_text('invalid ZIP')
                elif variant == 'regression':
                    write_package(candidate, 2)
                    (candidate.parent.parent / 'limits.json').write_text('0')
                else:
                    write_package(candidate, 9)
                if variant == 'published-changed':
                    published.write_text('published file was changed outside staging')
                if variant == 'published-directory':
                    published.unlink()
                    published.mkdir()
                if variant == 'cancelled':
                    session.cancelled.set()
                if variant == 'stopped':
                    return AgentResult('stopped')
            else:
                self.assertEqual(phase, 'quality')
            return AgentResult('completed', 'Fixture completed.')

        await run_workflow(session, agent)
        with zipfile.ZipFile(published) as archive:
            self.assertEqual(json.loads(archive.read('answer.json')), 9 if variant == 'pass' else 8)


if __name__ == '__main__':
    unittest.main()
