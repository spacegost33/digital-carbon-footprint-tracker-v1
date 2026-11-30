"""Standalone analyzer tests, requiring only the Python standard library."""
import importlib.util
import io
from pathlib import Path
import stat
import unittest
import zipfile

spec=importlib.util.spec_from_file_location('software_analysis_logic',Path(__file__).resolve().parents[1]/'app'/'software_analysis_logic.py')
a=importlib.util.module_from_spec(spec); spec.loader.exec_module(a)

SAMPLE=b'''import requests
for user in users:
    for order in orders:
        if order["user_id"] == user["id"]:
            process(order)
    sorted(orders)
    requests.get("https://example.invalid")
    cursor.execute("SELECT * FROM orders")
'''
FACTOR=dict(value=.675,region='IN-KA',basis='india-national',version='CEA-v22-FY2025-26',source='test source')
FORM=dict(title='Inventory API',version='v1',unit='Process 1000 orders',seconds='10',watts='40',runs='100',days='30',reduction='25')

def zipped(entries,method=zipfile.ZIP_DEFLATED):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',compression=method) as z:
        for name,data in entries: z.writestr(name,data)
    return out.getvalue()

def scan(entries): return a.inspect_uploads([('project.zip',io.BytesIO(zipped(entries)))])

class Inspection(unittest.TestCase):
    def test_python_findings(self):
        result=scan([('app/main.py',SAMPLE)])
        self.assertEqual(result['source_files'],1)
        self.assertEqual(result['python_parsed'],1)
        self.assertEqual({f['rule'] for f in result['findings']},{'nested-loop','loop-sort','loop-network','loop-query'})
        self.assertTrue(all(f['line']>0 for f in result['findings']))
    def test_sort_in_outer_iterable_not_repeated(self):
        result=scan([("a.py",b"for x in sorted(items):\n    print(x)\n")]);self.assertEqual(result["total_findings"],0)
    def test_multiple_languages(self):
        result=scan([('main.py',b'print(1)'),('a.js',b'const y = x.map(f).filter(g);'),('a.sql',b'SELECT * FROM users;'),('requirements.txt',b'flask\nrequests\n# comment\n'),('package.json',b'{"dependencies":{"react":"1"}}')])
        self.assertEqual(result['source_files'],3);self.assertEqual(result['manifests'],2);self.assertEqual(result['dependency_declarations'],3)
        self.assertIn('sql-star',[f['rule'] for f in result['findings']]);self.assertIn('array-passes',[f['rule'] for f in result['findings']])
    def test_isolated_worker(self):
        result=a.inspect_isolated([("project.zip",io.BytesIO(zipped([("app/main.py",SAMPLE),(".env",b"SECRET")])))])
        self.assertEqual(result["source_files"],1);self.assertEqual(result["total_findings"],4);self.assertEqual(len(result["inventory"]),1)
        self.assertNotIn(".env",str(result))
    def test_scan_concurrency_gate(self):
        with a.scan_slot():
            with self.assertRaises(a.AnalysisError):a.inspect_isolated([('a.py',io.BytesIO(SAMPLE))])
    def test_isolated_rejects_unsafe(self):
        with self.assertRaises(a.AnalysisError):a.inspect_isolated([("project.zip",io.BytesIO(zipped([("../unsafe.py",SAMPLE)])))])
    def test_individual_files(self):
        result=a.inspect_uploads([('a.py',io.BytesIO(SAMPLE)),('b.sql',io.BytesIO(b'SELECT * FROM example'))]);self.assertEqual(result['source_files'],2)
    def test_no_execution(self):
        result=scan([('a.py',b'raise RuntimeError("DO NOT RUN")\nimport os\nos.remove("anything")')]);self.assertEqual(result['python_parsed'],1)
    def test_secret_exclusion_and_no_source_retention(self):
        secret=b'PRIVATE_SOURCE_SECRET_9F6C2'
        result=scan([('app/main.py',b'x="'+secret+b'"\nfor x in y:\n    for z in w: pass'),('app/.env',secret),('credentials.json',secret),('node_modules/lib.js',secret),('private.pem',secret)])
        self.assertNotIn(secret.decode(),str(result));self.assertEqual(result['source_files'],1);self.assertEqual(result['skips']['Excluded dependencies / sensitive filenames'],4)
    def test_unsafe_paths(self):
        for path in ['../main.py','/main.py','a/../../main.py','C:/main.py','a\\main.py','a//main.py','a/./main.py','a. /main.py']:
            with self.subTest(path=path),self.assertRaises(a.AnalysisError): scan([(path,SAMPLE)])
    def test_duplicate_path(self):
        with self.assertRaises(a.AnalysisError):scan([('a.py',SAMPLE),('A.py',SAMPLE)])
    def test_symlink(self):
        item=zipfile.ZipInfo('link.py');item.create_system=3;item.external_attr=(stat.S_IFLNK|0o777)<<16
        with self.assertRaises(a.AnalysisError):scan([(item,b'/etc/passwd'),('safe.py',SAMPLE)])
    def test_special_entry(self):
        item=zipfile.ZipInfo('pipe.py');item.create_system=3;item.external_attr=(stat.S_IFIFO|0o600)<<16
        with self.assertRaises(a.AnalysisError):scan([(item,b'x')])
    def test_zip_bomb(self):
        with self.assertRaises(a.AnalysisError):scan([('huge.txt',b'x'*(a.MAX_EXPANDED+1))])
    def test_entry_cap(self):
        with self.assertRaises(a.AnalysisError):scan([(f'{n}.py',b'x') for n in range(a.MAX_ENTRIES+1)])
    def test_upload_cap(self):
        with self.assertRaises(a.AnalysisError):a.inspect_uploads([('large.py',io.BytesIO(b'x'*(a.MAX_UPLOAD+1)))])
    def test_direct_cap(self):
        with self.assertRaises(a.AnalysisError):a.inspect_uploads([(f'{n}.py',io.BytesIO(b'x')) for n in range(a.MAX_DIRECT+1)])
    def test_bad_zip(self):
        with self.assertRaises(a.AnalysisError):a.inspect_uploads([('bad.zip',io.BytesIO(b'not zip'))])
    def test_nested_zip_not_opened(self):
        result=scan([('main.py',SAMPLE),('nested.zip',zipped([('../x.py',b'x')]))]);self.assertEqual(result['skips']['Nested archives (not opened)'],1)
    def test_binary_and_unreadable(self):
        with self.assertRaises(a.AnalysisError):scan([('binary.py',b'\xff\x00'),('x.bin',b'123')])
    def test_no_empty_files(self):
        with self.assertRaises(a.AnalysisError):a.inspect_uploads([('empty.py',io.BytesIO(b''))])
    def test_syntax_problem_does_not_abort(self):
        result=scan([('bad.py',b'not valid python!'),('good.py',SAMPLE)]);self.assertEqual(result['python_parsed'],1);self.assertEqual(result['skips']['Python syntax / parser limits'],1)
    def test_source_cap(self):
        result=a.inspect_uploads([('project.zip',io.BytesIO(zipped([('big.py',b'x=1\n'*(a.MAX_FILE//4+1)),('good.py',SAMPLE)],zipfile.ZIP_STORED)))]);self.assertEqual(result['source_files'],1);self.assertEqual(result['skips']['Source exceeded scan size budget'],1)
    def test_findings_cap(self):
        result=scan([('many.py',b'for x in y:\n'+b'    sorted(y)\n'*(a.MAX_FINDINGS+20))]);self.assertEqual(len(result['findings']),a.MAX_FINDINGS);self.assertTrue(result['truncated'])
    def test_large_asset(self):
        result=scan([('main.py',SAMPLE),('asset.png',bytes(range(256))*600)],);self.assertTrue(any(f['rule']=='large-asset' for f in result['findings']))
    def test_mixed_archive_and_source_rejected(self):
        with self.assertRaises(a.AnalysisError):a.inspect_uploads([('a.zip',io.BytesIO(zipped([('a.py',SAMPLE)]))),('b.py',io.BytesIO(SAMPLE))])

class Estimation(unittest.TestCase):
    def test_formula(self):
        e=a.estimate(FORM,FACTOR);self.assertAlmostEqual(e['energy_kwh'],1/3);self.assertAlmostEqual(e['carbon_kg'],.225);self.assertAlmostEqual(e['saved_carbon_kg'],.05625);self.assertAlmostEqual(e['optimized_carbon_kg'],.16875)
    def test_bad_numbers(self):
        for field,value in [('seconds','nan'),('watts','inf'),('watts','-1'),('days','1.5'),('runs','0'),('reduction','96'),('seconds','0')]:
            with self.subTest(field=field,value=value),self.assertRaises(a.AnalysisError):a.estimate(dict(FORM,**{field:value}),FACTOR)
    def test_unverified_factor(self):
        with self.assertRaises(a.AnalysisError):a.estimate(FORM,dict(FACTOR,basis='india-proxy-unverified'))
    def test_factor_snapshot(self):
        e=a.estimate(FORM,FACTOR);self.assertEqual(e['factor'],FACTOR)
    def test_comparison(self):
        x={'estimate':a.estimate(FORM,FACTOR),'inspection':{'total_findings':5}}
        y={'estimate':a.estimate(dict(FORM,version='v2',seconds='5'),FACTOR),'inspection':{'total_findings':1}}
        self.assertAlmostEqual(a.compare(x,y)['percent'],50);self.assertEqual(a.compare(x,y)['finding_delta'],4)
        y['estimate']['unit']='Different unit';self.assertIsNone(a.compare(x,y))
    def test_zero_factor(self):
        e=a.estimate(FORM,dict(FACTOR,value=0));x={'estimate':e,'inspection':{'total_findings':0}};self.assertIsNone(a.compare(x,x)['percent'])

if __name__=='__main__':unittest.main()
