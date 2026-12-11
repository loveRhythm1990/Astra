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

from register_gate import compare_rows, main, number_count, sheet_rows
from workflow import AgentResult, contract_from, merge_register, register_manifest, run_workflow


def workbook_bytes(value='65 kA', scope_field='applies_to', data_rows=None, columns='ABCDE'):
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    rows = [
        ['document', 'clause', 'value', scope_field, 'requirement'],
        *(data_rows if data_rows is not None else [
            ['UFC 3-520-01 (2025 Change 1)', '4.10, 4.11', value, '26 20 00, 26-51-00',
             'Use the rating while both sources operate.'],
        ]),
    ]
    body = ''
    for number, row in enumerate(rows, 1):
        body += '<row>' + ''.join(
            f'<c r="{col}{number}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            for col, value in zip(columns, row)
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

    def test_multi_letter_columns_do_not_overwrite_other_cells(self):
        with zipfile.ZipFile(BytesIO(workbook_bytes(columns=('A', 'B', 'C', 'D', 'AA')))) as book:
            rows = sheet_rows(book, 'Register')
        self.assertEqual(compare_rows(rows, [self.requirement]), [])
        self.assertIn('Use the rating', rows[0]['requirement'])

    def test_number_count_includes_quantities_with_attached_units(self):
        self.assertEqual(number_count('AISC360 — 1,200kN, .75in, 1.2e3psi'), 3)

    def test_native_items_scope_column_maps_to_internal_scope(self):
        with zipfile.ZipFile(BytesIO(workbook_bytes(scope_field='items'))) as book:
            rows = sheet_rows(book, 'Register', scope_field='items')
        self.assertEqual(rows[0]['applies_to'], '26 20 00, 26-51-00')
        self.assertEqual(compare_rows(rows, [self.requirement]), [])

    def test_zip_member_location_recovers_from_workbook_only_manifest(self):
        plan = contract_from({'artifacts': ['submission.zip'], 'requirements': [
            {'id': 'engineering', 'source': 'basis.pdf', 'check': 'recompute', 'hard': True},
        ]}, '/work')
        manifest = register_manifest({'artifact': 'design_basis.xlsx', 'member': None, 'sheet': 'Register',
                                      'scope_field': 'items', 'sections': ['26 20 00'],
                                      'rows': [self.requirement]}, plan, Path('/work'))
        self.assertEqual(manifest['artifact'], 'submission.zip')
        self.assertEqual(manifest['member'], 'design_basis.xlsx')
        self.assertEqual(manifest['scope_field'], 'items')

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

    def test_only_preflight_accepts_section_summary_placeholders(self):
        plan = contract_from({'artifacts': ['submission.zip'], 'requirements': [
            {'id': 'engineering', 'source': 'basis.pdf', 'check': 'recompute', 'hard': True},
        ]}, '/work')
        data = {'artifact': 'submission.zip', 'member': None, 'sheet': 'Register',
                'sections': [], 'rows': [
                    {'section': f'26 {index:02d} 00', 'rows': ''} for index in range(12)
                ]}
        preflight = register_manifest(data, plan, Path('/work'), allow_section_summaries=True)
        self.assertEqual(preflight['rows'], [])
        self.assertEqual(preflight['issues'], [])
        strict = register_manifest(data, plan, Path('/work'))
        self.assertEqual(strict['rows'], [])
        self.assertEqual(len(strict['issues']), 12)

    def test_merge_preserves_row_rules_and_rejects_conflicts(self):
        plan = contract_from({'artifacts': ['submission.zip'], 'requirements': [
            {'id': 'engineering', 'source': 'basis.pdf', 'check': 'recompute', 'hard': True},
        ]}, '/work')
        location = {'artifact': 'submission.zip', 'member': None, 'sheet': 'Register',
                    'sections': [], 'rows': []}
        preflight = register_manifest(dict(location, row_rules={
            'max_rows_judged': 150, 'max_clauses_per_row': 3,
        }), plan, Path('/work'))
        review = register_manifest(dict(location, scope_field='items', row_rules={
            'max_clauses_per_row': 3, 'one_document_per_row': True,
        }), plan, Path('/work'))
        merged = merge_register(preflight, review)
        self.assertEqual(merged['scope_field'], 'items')
        self.assertEqual(merged['row_rules'], {
            'max_rows_judged': 150, 'max_clauses_per_row': 3, 'one_document_per_row': True,
        })
        conflict = register_manifest(dict(location, row_rules={'max_rows_judged': 100}),
                                     plan, Path('/work'))
        with self.assertRaisesRegex(ValueError, 'max_rows_judged'):
            merge_register(preflight, conflict)

    def test_judged_window_excludes_late_rows_from_coverage(self):
        late_row = ['UFC 3-520-01 (2025 Change 1)', '4.11', '65 kA', '26 20 00, 26-51-00',
                    'Use the rating while both sources operate.']
        data_rows = [[*late_row[:2], '1 kA', *late_row[3:]] for _ in range(150)] + [late_row]
        with zipfile.ZipFile(BytesIO(workbook_bytes(data_rows=data_rows))) as book:
            rows = sheet_rows(book, 'Register')
        self.assertEqual(rows[-1]['_row'], 152)
        self.assertEqual(compare_rows(rows, [self.requirement]), [])
        findings = compare_rows(rows, [self.requirement], row_rules={'max_rows_judged': 150})
        self.assertEqual(len(findings), 2)
        self.assertTrue(all(finding['status'] == 'fail' for finding in findings))

    def test_physical_row_rejects_multiple_documents_and_joined_clauses_once(self):
        data_rows = [['Basis A; Basis B', '4.1, 4.2; Note 3', 'rating', 'scope', 'condition']]
        with zipfile.ZipFile(BytesIO(workbook_bytes(data_rows=data_rows))) as book:
            rows = sheet_rows(book, 'Register')
        findings = compare_rows(rows, [], row_rules={
            'one_document_per_row': True, 'max_clauses_per_row': 2,
        })
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['id'], 'register-row:2')
        self.assertIn('2 document references', findings[0]['detail'])
        self.assertIn('3 clauses', findings[0]['detail'])

    def test_number_limit_covers_every_cell_in_the_physical_row(self):
        data_rows = [['Basis', 'Clause', '1', '2', '3 4']]
        with zipfile.ZipFile(BytesIO(workbook_bytes(data_rows=data_rows))) as book:
            rows = sheet_rows(book, 'Register')
        findings = compare_rows(rows, [], row_rules={'max_numbers_per_row': 3})
        self.assertEqual(len(findings), 1)
        self.assertIn('4 numbers across the physical row', findings[0]['detail'])
        self.assertEqual(compare_rows(rows, [], row_rules={'max_numbers_per_row': 4}), [])

    def test_clause_limit_does_not_split_ordinary_prose_commas(self):
        data_rows = [
            ['Basis', 'Use 4.1, then apply the general rule, where required', 'ok', 'scope', 'note'],
            ['Basis', '4.1, 4.2, and Note 3', 'ok', 'scope', 'note'],
        ]
        with zipfile.ZipFile(BytesIO(workbook_bytes(data_rows=data_rows))) as book:
            rows = sheet_rows(book, 'Register')
        self.assertEqual(compare_rows(rows[:1], [], row_rules={'max_clauses_per_row': 1}), [])
        findings = compare_rows(rows[1:], [], row_rules={'max_clauses_per_row': 2})
        self.assertEqual(len(findings), 1)
        self.assertIn('3 clauses', findings[0]['detail'])

    def test_empty_source_fields_fail_only_when_row_rules_are_enabled(self):
        data_rows = [['', '', 'value', 'scope', 'requirement']]
        with zipfile.ZipFile(BytesIO(workbook_bytes(data_rows=data_rows))) as book:
            rows = sheet_rows(book, 'Register')
        self.assertEqual(compare_rows(rows, []), [])
        findings = compare_rows(rows, [], row_rules={'one_document_per_row': True})
        self.assertEqual(len(findings), 1)
        self.assertIn('document is empty', findings[0]['detail'])
        self.assertIn('clause is empty', findings[0]['detail'])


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
