import copy, importlib.util, json, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('energy_profile_logic',ROOT/'app'/'energy_profile_logic.py'); logic=importlib.util.module_from_spec(spec);spec.loader.exec_module(logic)
TOOL=ROOT/'app'/'profiler_tool'/'carbontrack_profiler.py'
FACTOR={'value':.675,'region':'IN-KA','basis':'india-national','source':'test factor','version':'test'}
FORM={'title':'Inventory','version':'v1','unit':'Process 1000 records','environment':'test laptop','watts':'10'}
def sample():
    return dict(schema=logic.SCHEMA,status='completed',timer='thread_time',runtime_seconds=12,thread_cpu_seconds=10,process_cpu_seconds=10,python_version='3.12.8',functions=[dict(path='main.py',line=1,name='slow',calls=2,primitive_calls=2,exclusive_cpu_seconds=6,cumulative_cpu_seconds=8),dict(path='main.py',line=10,name='fast',calls=1,primitive_calls=1,exclusive_cpu_seconds=2,cumulative_cpu_seconds=2)],other=dict(external_cpu_seconds=1,external_calls=3,omitted_cpu_seconds=1,omitted_calls=1,omitted_functions=1),operations=[dict(label='Work',calls=1,cpu_seconds=9,wall_seconds=11)],omitted_operation_calls=0,package_energy_j=300,memory=None)
def parsed(data=None): return logic.parse_report(json.dumps(sample() if data is None else data).encode())
def attributed(data=None,form=None,factor=None):return logic.attribute(parsed(data),form or FORM,factor or FACTOR)
class Validation(unittest.TestCase):
    def test_calculation_and_conservation(self):
        a=attributed(); self.assertEqual(a['total_j'],100);self.assertEqual(a['functions'][0]['energy_j'],60);self.assertEqual(a['functions'][0]['share_pct'],60);self.assertAlmostEqual(a['total_carbon_g'],.01875);self.assertEqual(sum(x['energy_j'] for x in a['functions'])+a['external_j']+a['omitted_j'],a['total_j']);self.assertEqual(a['operations'][0]['energy_j'],90)
    def test_hardware_separate(self):self.assertEqual(attributed()['total_j'],100);self.assertEqual(attributed()['report']['package_energy_j'],300)
    def test_invalid_bytes(self):
        for raw in (b'',b'not json',b'\xff',b'['*10000,b'{"x":1,"x":2}',b'{"x":NaN}',b' '* (logic.MAX_REPORT+1),b'null'):
            with self.subTest(raw=raw[:20]),self.assertRaises(logic.ProfileError):logic.parse_report(raw)
    def test_invalid_schema(self):
        for key,value in [('schema','pickle'),('timer','wall'),('status','bogus'),('runtime_seconds',True),('thread_cpu_seconds',100),('process_cpu_seconds',0),('functions',{}),('operations',[{}]),('memory',{'rss_start_bytes':-1,'rss_end_bytes':0})]:
            x=sample();x[key]=value
            with self.subTest(key=key),self.assertRaises(logic.ProfileError):parsed(x)
    def test_bad_functions(self):
        for key,value in [('path','../a.py'),('path','C:/private.py'),('path','/etc/passwd'),('path','a\\b.py'),('line',0),('calls',0),('primitive_calls',3),('exclusive_cpu_seconds',-1),('exclusive_cpu_seconds',9),('name','bad\nname')]:
            x=sample();x['functions'][0][key]=value
            with self.subTest(key=key,value=value),self.assertRaises(logic.ProfileError):parsed(x)
    def test_duplicate_rows(self):
        x=sample();x['functions'].append(x['functions'][0]);self.assertRaises(logic.ProfileError,parsed,x)
    def test_nonfinite_and_inconsistent(self):
        x=sample();x['other']['external_cpu_seconds']=100;self.assertRaises(logic.ProfileError,parsed,x)
        x=sample();x['functions'][0]['exclusive_cpu_seconds']=float('nan');self.assertRaises(logic.ProfileError,parsed,x)
    def test_invalid_form(self):
        for key,value in [('watts','nan'),('watts','0'),('watts','-1'),('unit',''),('environment',''),('title','x'*101)]:
            with self.subTest(key=key),self.assertRaises(logic.ProfileError):attributed(form=dict(FORM,**{key:value}))
        self.assertRaises(logic.ProfileError,attributed,factor=dict(FACTOR,basis='india-proxy-unverified'))
    def test_comparison(self):
        a=attributed(); x=sample();x['functions'][0]['exclusive_cpu_seconds']=3;x['functions'][0]['line']=2;x['thread_cpu_seconds']=7;x['process_cpu_seconds']=7;x['functions'][0]['cumulative_cpu_seconds']=5
        b=attributed(x,dict(FORM,version='v2'));c=logic.compare(a,b);self.assertAlmostEqual(c['percent'],30);self.assertEqual(c['matched'][0]['delta_j'],30)
        self.assertIsNone(logic.compare(a,dict(b,environment='other')));self.assertIsNone(logic.compare(a,dict(b,watts=20)));self.assertIsNone(logic.compare(a,dict(b,factor=dict(FACTOR,value=.5))))
    def test_partial_comparison(self):
        x=sample();x['status']='interrupted';self.assertIsNone(logic.compare(attributed(),attributed(x)))
    def test_file_level_correlation(self):
        a=attributed();f=dict(path='ziproot/main.py',line=7,title='Nested loop',advice='Review',severity='high');self.assertEqual(logic.correlate(a,{'findings':[f]})['main.py'][0]['line'],7)
        a['functions'].append(dict(a['functions'][0],path='sub/main.py'));self.assertEqual(logic.correlate(a,{'findings':[dict(f,path='main.py')]} )['main.py'][0]['line'],7)
    def test_memory_diagnostic(self):
        x=sample();x['memory']={'rss_start_bytes':1000,'rss_end_bytes':2000};self.assertEqual(attributed(x)['report']['memory']['rss_end_bytes'],2000)
class LocalProfiler(unittest.TestCase):
    def test_real_workload_and_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory);(p/'main.py').write_text('from carbontrack_profiler import operation\nimport sys\ndef work():\n    result=0\n    for n in range(1000000):\n        result+=n*n\n    return result\nwith operation("Work"):\n    work()\nassert sys.argv[1]=="private_arg_123"\n')
            r=subprocess.run([sys.executable,str(TOOL),'--project-root',str(p),'--output',str(p/'profile.json'),str(p/'main.py'),'private_arg_123'],cwd=p,capture_output=True,text=True,timeout=30)
            self.assertEqual(r.returncode,0,r.stderr);raw=(p/'profile.json').read_bytes();self.assertNotIn(b'private_arg_123',raw);self.assertNotIn(str(p).encode(),raw);a=logic.parse_report(raw);self.assertEqual(a['status'],'completed');self.assertTrue(any(x['name']=='work' and x['exclusive_cpu_seconds']>0 for x in a['functions']));self.assertEqual(a['operations'][0]['label'],'Work');self.assertGreater(a['operations'][0]['cpu_seconds'],0)
            self.assertNotEqual(subprocess.run([sys.executable,str(TOOL),'--output',str(p/'profile.json'),str(p/'main.py')],cwd=p,capture_output=True,timeout=30).returncode,0)
    def test_failed_run_marked(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory);(p/'main.py').write_text('for i in range(1000000):\n    x=i*i\nraise RuntimeError("test")\n');r=subprocess.run([sys.executable,str(TOOL),'main.py'],cwd=p,capture_output=True,timeout=30);self.assertNotEqual(r.returncode,0);self.assertEqual(logic.parse_report((p/'carbontrack_profile.json').read_bytes())['status'],'failed')
    def test_package_guard(self):
        spec=importlib.util.spec_from_file_location('tool',TOOL);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
        self.assertIsNone(m.package_delta({}, {},1));self.assertIsNone(m.package_delta({'p':(1,100)},{'p':(2,100)},1));self.assertAlmostEqual(m.package_delta({'p':(10,10**10)},{'p':(1000010,10**10)},1),1)
if __name__=='__main__':unittest.main()
