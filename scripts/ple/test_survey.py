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
        self.assertEqual(summary, {'current': {'design basis'}, 'documents': 2, 'conflicts': 1})

    def test_authority_rejects_unsupported_status_and_duplicate_documents(self):
        cases = []
        unsupported = copy.deepcopy(self.authority)
        unsupported['documents'][1].pop('evidence')
        cases.append(unsupported)
        no_replacement = copy.deepcopy(self.authority)
        no_replacement['documents'][1].pop('superseded_by')
        cases.append(no_replacement)
        bad_status = copy.deepcopy(self.authority)
        bad_status['documents'][0]['status'] = 'latest'
        cases.append(bad_status)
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
    async def test_missing_survey_handoffs_remain_unverified_after_repair(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            phases = []
            contract = {
                'artifacts': ['submission.zip'],
                'requirements': [{'id': 'package', 'source': 'task brief',
                                  'check': 'open the final archive', 'hard': True}],
            }

            async def agent(phase, _prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps(contract))
                elif phase == 'survey':
                    pass
                elif phase == 'baseline':
                    with zipfile.ZipFile(root / 'submission.zip', 'w') as delivery:
                        delivery.writestr('answer.json', '{"status":"complete"}')
                elif phase == 'prepare_checks':
                    (state / 'checks.py').write_text(
                        'print(\'[{"id":"package","status":"pass","detail":"archive reopens"}]\')'
                    )
                return AgentResult('completed', 'Delivery written.')

            class WorkspaceSession:
                workdir = workspace
                instruction = 'Write submission.zip.'
                cancelled = asyncio.Event()

                @staticmethod
                def time_left():
                    return 600

                @staticmethod
                async def log(_message):
                    pass

                @staticmethod
                async def write_file(path, contents):
                    Path(path).write_bytes(contents if isinstance(contents, bytes) else contents.encode())

                @staticmethod
                async def read_file(path):
                    try:
                        return Path(path).read_bytes()
                    except FileNotFoundError as error:
                        raise taskbridge.TaskError(str(error)) from error

                @staticmethod
                async def exec(command, timeout_sec):
                    process = await asyncio.create_subprocess_shell(
                        command, cwd=root, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    output, _ = await asyncio.wait_for(process.communicate(), timeout_sec)
                    return {'exit_code': process.returncode, 'output': output.decode(), 'truncated': False}

            result = await run_workflow(WorkspaceSession(), agent)
            self.assertEqual(phases, ['preflight', 'survey', 'baseline', 'quality', 'optimize',
                                      'prepare_checks', 'repair'])
            state, = root.glob('.astra-ple-*')
            findings = json.loads((state / 'verification.json').read_text())
            self.assertEqual({finding['id'] for finding in findings}, {'survey-files', 'survey-authority'})
            self.assertTrue(all(finding['status'] == 'unknown' for finding in findings))
            self.assertIn('2 checks failed or remain unverified', result)


if __name__ == '__main__':
    unittest.main()
