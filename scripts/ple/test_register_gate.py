"""Offline checks for the deterministic Register gate and source-list merge."""

import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
import zipfile

from register_gate import compare_rows, main, sheet_rows
from workflow import AgentResult, contract_from, merge_register, register_manifest, run_workflow


def workbook_bytes(value='65 kA'):
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    rows = [
        ['document', 'clause', 'value', 'applies_to', 'requirement'],
        ['UFC 3-520-01 (2025 Change 1)', '4.10, 4.11', value, '26 20 00, 26-51-00',
         'Use the rating while both sources operate.'],
    ]
    body = ''
    for number, row in enumerate(rows, 1):
        body += '<row>' + ''.join(
            f'<c r="{col}{number}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            for col, value in zip('ABCDE', row)
        ) + '</row>'
    output = BytesIO()
    with zipfile.ZipFile(output, 'w') as book:
        book.writestr('xl/workbook.xml',
                      f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets><sheet name="Register" r:id="rId1"/></sheets></workbook>')
        book.writestr('xl/_rels/workbook.xml.rels', '<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        book.writestr('xl/worksheets/sheet1.xml', f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>')
    return output.getvalue()


class RegisterGateTest(unittest.TestCase):
    def setUp(self):
        self.requirement = {'id': 'rating', 'document': 'UFC 3-520-01 2025 C1', 'clause': '4.11',
                            'applies_to': ['26 20 00', '26 51 00'], 'value': '65 kA', 'hard': True}
        with zipfile.ZipFile(BytesIO(workbook_bytes())) as book:
            self.rows = sheet_rows(book, 'Register')

    def test_matches_revision_clause_value_and_both_sections(self):
        self.assertEqual(compare_rows(self.rows, [self.requirement]), [])

    def test_wrong_scope_revision_clause_or_value_cannot_pass(self):
        for field, value in (
            ('applies_to', ['26 05 73']), ('document', 'UFC 3-520-01 2025 C2'),
            ('clause', '4.110'), ('value', '6 kA'),
        ):
            with self.subTest(field=field):
                result = compare_rows(self.rows, [dict(self.requirement, **{field: value})])
                self.assertTrue(result and all(x['hard'] and x['status'] == 'fail' for x in result))

    def test_reopens_workbook_in_the_final_zip(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as scratch:
            final = Path(scratch) / 'submission.zip'
            with zipfile.ZipFile(final, 'w') as delivery:
                delivery.writestr('design_basis.xlsx', workbook_bytes())
            manifest = {'artifact': str(final), 'member': 'design_basis.xlsx', 'sheet': 'Register',
                        'rows': [self.requirement]}
            with patch('sys.argv', ['register_gate.py', json.dumps(manifest)]), redirect_stdout(StringIO()) as out:
                main()
            self.assertEqual(json.loads(out.getvalue()), [])

    def test_independent_requirements_expand_coverage_without_discarding_conflicts(self):
        plan = contract_from({'artifacts': ['submission.zip'], 'requirements': [
            {'id': 'engineering', 'source': 'basis.pdf', 'check': 'recompute', 'hard': True},
        ]}, '/work')
        location = {'artifact': 'submission.zip', 'member': 'design_basis.xlsx', 'sheet': 'Register'}
        preflight = register_manifest(dict(location, rows=[self.requirement]), plan, Path('/work'))
        review = register_manifest(dict(location, rows=[
            dict(self.requirement, applies_to=['26 20 00'], value='85 kA'),
            dict(self.requirement, clause='4.12', applies_to=['26 20 00']),
        ]), plan, Path('/work'))
        merged = merge_register(preflight, review)
        self.assertEqual(len(merged['rows']), 3)
        self.assertEqual(sorted(x['status'] for x in compare_rows(self.rows, merged['rows'])), ['fail', 'unknown'])

    def test_assertions_detect_dropped_threshold_condition_or_source(self):
        requirement = dict(self.requirement, document='UFC 3-520-01', revision='Change 1',
                           source='basis.txt', evidence='65 kA while both sources operate', subject='joint operation rating',
                           checks=[{'number': 65, 'unit': 'kA'}, {'text': ['both sources operate']}])
        self.assertEqual(compare_rows(self.rows, [requirement]), [])
        self.assertEqual(compare_rows([dict(self.rows[0], value='65,000 A')], [requirement]), [])
        for field, replacement in (
            ('value', 'Provide compliant ratings'), ('value', '165 kA'), ('value', '65 kVA'),
            ('requirement', 'Apply the governing requirement'), ('document', 'Product data (Change 1)'),
            ('document', 'UFC 3-520-01 (2025 Change 2)'),
        ):
            with self.subTest(field=field, replacement=replacement):
                findings = compare_rows([dict(self.rows[0], **{field: replacement})], [requirement])
                self.assertEqual([f['status'] for f in findings], ['fail', 'fail'])

    def test_file_backed_check_uses_actual_workbook_and_requires_the_original_source(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as scratch:
            source = Path(scratch) / 'basis.txt'
            final = Path(scratch) / 'submission.xlsx'
            final.write_bytes(workbook_bytes())
            manifest, output = (Path(scratch) / name for name in ('manifest.json', 'findings.json'))
            row = dict(self.requirement, source=str(source), evidence='65 kA', subject='rating',
                       checks=[{'number': 65, 'unit': 'kA'}])
            manifest.write_text(json.dumps({'artifact': str(final), 'member': None, 'sheet': 'Register', 'rows': [row]}))
            with patch('sys.argv', ['register_gate.py', str(manifest), str(output)]):
                main()
                self.assertEqual(json.loads(output.read_text())[0]['status'], 'unknown')
                source.write_text('65 kA')
                main()
                self.assertEqual(json.loads(output.read_text()), [])

    def test_one_clause_keeps_distinct_scope_conditions_and_reports_bad_rows(self):
        plan = contract_from({'artifacts': ['submission.zip'], 'requirements': [
            {'id': 'engineering', 'source': 'basis.pdf', 'check': 'recompute', 'hard': True},
        ]}, '/work')
        common = dict(self.requirement, applies_to=['26 20 00'], source='/work/criteria.txt',
                      evidence='Cooling 95 F and heating 25 F.')
        data = {'artifact': 'submission.zip', 'member': None, 'sheet': 'Register', 'sections': ['26 20 00'], 'rows': [
            dict(common, subject='cooling', checks=[{'number': 95, 'unit': 'F'}]),
            dict(common, subject='heating', checks=[{'number': 25, 'unit': 'F'}]),
            dict(common, subject='bogus', checks=[{'number': 25, 'unit': 'F'}], source='../wrong.txt'),
        ]}
        manifest = register_manifest(data, plan, Path('/work'))
        self.assertEqual(len(manifest['issues']), 1)
        self.assertEqual(len({r['id'] for r in manifest['rows']}), 2)
        self.assertTrue(all(r['source'] == 'criteria.txt' for r in manifest['rows']))
        observed = [dict(self.rows[0], value='35 °C design cooling')]
        findings = compare_rows(observed, manifest['rows'])
        self.assertEqual(len(findings), 1)
        self.assertIn('heating', findings[0]['detail'])

class RegisterWorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_source_snapshot_precedes_delivery_and_controls_final_verification(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / 'basis.txt').write_text('65 kA while both sources operate')
            deliverable = root / 'submission.xlsx'
            manifest = {'artifact': deliverable.name, 'member': None, 'sheet': 'Register',
                        'sections': ['26 20 00'], 'rows': []}
            required = {'document': 'UFC 3-520-01', 'revision': 'Change 1', 'clause': '4.11',
                        'applies_to': ['26 20 00'], 'subject': 'rating', 'hard': True,
                        'source': 'basis.txt', 'evidence': '65 kA while both sources operate',
                        'checks': [{'number': 65, 'unit': 'kA'}, {'text': 'both sources operate'}]}
            contract = {'artifacts': [deliverable.name], 'register': manifest, 'requirements': [
                {'id': 'package', 'source': 'task brief', 'check': 'read actual workbook', 'hard': True},
            ]}
            phases = []

            async def agent(phase, _prompt, _reserve):
                phases.append(phase)
                state, = root.glob('.astra-ple-*')
                source = state / 'independent-register.json'
                if phase == 'preflight':
                    (state / 'contract.json').write_text(json.dumps(contract))
                elif phase == 'survey':
                    (state / 'files-index.json').write_text(json.dumps(
                        {'files': [{'path': 'basis.txt', 'bytes': 31, 'kind': 'txt'}]}))
                    (state / 'authority.json').write_text(json.dumps(
                        {'documents': [{'document': 'Basis', 'path': 'basis.txt', 'status': 'current'}],
                         'conflicts': []}))
                elif phase == 'source_register':
                    self.assertFalse(deliverable.exists())
                    source.write_text(json.dumps(dict(manifest, rows=[required])))
                elif phase == 'baseline':
                    deliverable.write_bytes(workbook_bytes('64 kA'))
                elif phase == 'quality':
                    replacement = dict(required, checks=[{'number': 64, 'unit': 'kA'}])
                    source.write_text(json.dumps(dict(manifest, rows=[replacement])))
                elif phase == 'optimize':
                    pass
                elif phase == 'prepare_checks':
                    (state / 'reverse-register.json').write_text(json.dumps(manifest))
                    (state / 'checks.py').write_text('print(\'[ {"id":"package","status":"pass","detail":"pass"} ]\')')
                else:
                    findings = json.loads((state / 'findings.json').read_text())
                    self.assertEqual(len(findings), 1)
                    self.assertIn('65', findings[0]['detail'])
                    deliverable.write_bytes(workbook_bytes())
                return AgentResult('completed')

            class WorkspaceSession:
                workdir = workspace
                instruction = '| `Register` | Record the governing rating. |'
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
                    return Path(path).read_bytes()

                @staticmethod
                async def exec(command, timeout_sec):
                    process = await asyncio.create_subprocess_shell(command, cwd=root, stdout=asyncio.subprocess.PIPE)
                    output, _ = await asyncio.wait_for(process.communicate(), timeout_sec)
                    return {'exit_code': process.returncode, 'output': output.decode(), 'truncated': False}

            await run_workflow(WorkspaceSession(), agent)
            self.assertEqual(phases, ['preflight', 'survey', 'source_register', 'baseline',
                                      'quality', 'prepare_checks', 'repair', 'optimize'])
            state, = root.glob('.astra-ple-*')
            self.assertEqual(json.loads((state / 'verification.json').read_text()), [])


if __name__ == '__main__':
    unittest.main()
