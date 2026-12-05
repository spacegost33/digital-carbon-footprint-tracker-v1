"""Full repository integration with real Flask and a temporary in-memory database."""
import io,json,os,re,unittest
from sqlalchemy import inspect
from app import create_app,db
from app.models import User,Activity
from app.energy_profiler import EnergyProfile
from app.software_analyzer import SoftwareAnalysis
from test_energy_profile_logic import sample,FORM

class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['SECRET_KEY']='ci-only-not-production-secret'
        cls.app=create_app(dict(TESTING=True,SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',SESSION_COOKIE_SECURE=False,REMEMBER_COOKIE_SECURE=False,WTF_CSRF_ENABLED=True,RATELIMIT_ENABLED=False,SOFTWARE_ANALYZER_ENABLED=True,ENERGY_PROFILER_ENABLED=True))
        with cls.app.app_context():
            a=User(name='A',email='a@example.test',region='IN-KA');a.set_password('ci-password-only')
            b=User(name='B',email='b@example.test',region='IN-KA');b.set_password('ci-password-only')
            db.session.add_all([a,b]);db.session.commit();cls.uid=a.id;cls.other=b.id
            db.session.add(Activity(user_id=cls.uid,category='computing',description='Existing',energy_kwh=.1,carbon_kg=.0675));db.session.commit()
    def setUp(self):
        self.client=self.app.test_client()
        with self.app.app_context():
            EnergyProfile.query.delete();SoftwareAnalysis.query.delete();db.session.get(User,self.uid).region='IN-KA';db.session.commit()
    def login(self,uid=None):
        with self.client.session_transaction() as s:s.clear();s['_user_id']=str(uid or self.uid);s['_fresh']=True
    def csrf(self):
        r=self.client.get('/energy-profiler');self.assertEqual(r.status_code,200);return re.search(r'<meta name="csrf-token" content="([^"]+)"',r.get_data(as_text=True)).group(1)
    def upload(self,data=None,form=None,csrf=True,raw=None):
        values=dict(FORM,consent='yes',**(form or {})) if not form or 'consent' not in form else dict(FORM,**form)
        if csrf:values['csrf_token']=self.csrf()
        values['report']=(io.BytesIO(raw if raw is not None else json.dumps(sample() if data is None else data).encode()),'profile.json')
        return self.client.post('/energy-profiler/import',data=values,content_type='multipart/form-data')
    def create(self,data=None,form=None):
        r=self.upload(data,form);self.assertEqual(r.status_code,302,r.get_data(as_text=True));self.assertIn('run=',r.location);return int(r.location.split('run=')[-1])
    def test_schema_old_pages_and_download(self):
        self.login()
        with self.app.app_context():
            for name in ('activity','software_analysis','energy_profile','telemetry_receipt'):self.assertIn(name,inspect(db.engine).get_table_names())
        for route in ('/dashboard','/devices','/analytics','/intelligence','/device-intelligence','/energy-optimizer','/carbon-assistant','/agent-setup','/emission-methodology','/software-analyzer','/energy-profiler'):
            r=self.client.get(route);self.assertEqual(r.status_code,200,route);self.assertIn(b'Software energy profiler',r.data);self.assertEqual(r.headers.get('Cache-Control'),'private, no-store')
        r=self.client.get('/energy-profiler/download');self.assertEqual(r.status_code,200);self.assertIn(b'cProfile',r.data);self.assertIn('carbontrack_profiler.py',r.headers['Content-Disposition']);r.close()
    def test_import_and_no_double_count(self):
        self.login();rid=self.create();r=self.client.get(f'/energy-profiler?run={rid}');self.assertEqual(r.status_code,200);self.assertIn(b'slow',r.data);self.assertIn(b'60.00%',r.data)
        with self.app.app_context():self.assertEqual(Activity.query.count(),1);self.assertEqual(EnergyProfile.query.count(),1);self.assertEqual(db.session.get(EnergyProfile,rid).payload['total_j'],100)
    def test_private_export_and_delete(self):
        self.login();rid=self.create();r=self.client.get(f'/energy-profiler/{rid}/pdf');self.assertEqual(r.status_code,200);self.assertTrue(r.data.startswith(b'%PDF'));r.close()
        r=self.client.get(f'/energy-profiler/{rid}/json');self.assertEqual(r.status_code,200);self.assertEqual(json.loads(r.data)['total_j'],100);r.close()
        self.login(self.other)
        for path in (f'/energy-profiler?run={rid}',f'/energy-profiler/{rid}/pdf',f'/energy-profiler/{rid}/json'):self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.post(f'/energy-profiler/{rid}/delete',data={'csrf_token':self.csrf()}).status_code,404)
        self.login();self.assertEqual(self.client.post(f'/energy-profiler/{rid}/delete',data={'csrf_token':self.csrf()}).status_code,302);self.assertEqual(self.client.get(f'/energy-profiler?run={rid}').status_code,404)
    def test_bad_input_consent_csrf(self):
        self.login();self.assertEqual(self.upload(csrf=False).status_code,400);self.assertEqual(self.upload(form={'consent':'no'}).status_code,400);self.assertEqual(self.upload(raw=b'not json').status_code,400);self.assertEqual(self.upload(form={'watts':'nan'}).status_code,400)
        with self.app.app_context():self.assertEqual(EnergyProfile.query.count(),0)
    def test_comparison_and_incomplete(self):
        self.login();a=self.create();x=sample();x['functions'][0]['exclusive_cpu_seconds']=3;x['functions'][0]['cumulative_cpu_seconds']=5;x['thread_cpu_seconds']=7;x['process_cpu_seconds']=7
        b=self.create(x,{'version':'v2'});r=self.client.get(f'/energy-profiler?run={b}&baseline={a}');self.assertEqual(r.status_code,200);self.assertIn(b'30.00%',r.data)
        x['status']='interrupted';c=self.create(x,{'version':'v3'});r=self.client.get(f'/energy-profiler?run={c}&baseline={a}');self.assertIn(b'Not comparable',r.data)
    def test_static_link(self):
        self.login()
        # Create static record through the actual existing upload route.
        page=self.client.get('/software-analyzer');token=re.search(r'<meta name="csrf-token" content="([^"]+)"',page.get_data(as_text=True)).group(1)
        form={'title':FORM['title'],'version':FORM['version'],'unit':FORM['unit'],'seconds':'10','watts':'40','runs':'100','days':'30','reduction':'0','consent':'yes','csrf_token':token,'files':(io.BytesIO(b'for x in a:\n    for y in b:\n        pass\n'),'main.py')}
        r=self.client.post('/software-analyzer/analyze',data=form,content_type='multipart/form-data');self.assertEqual(r.status_code,302,r.get_data(as_text=True));sid=int(r.location.split('run=')[-1]);self.assertIn(b'Profile this version',self.client.get(r.location).data)
        r=self.client.get(f'/energy-profiler?static_id={sid}');self.assertEqual(r.status_code,200);self.assertIn(b'Linked static analysis',r.data)
        rid=self.create(form={'static_id':str(sid)});self.assertIn(b'Nested iteration',self.client.get(f'/energy-profiler?run={rid}').data)
        self.assertEqual(self.upload(form={'static_id':str(sid),'version':'different'}).status_code,400)
        self.login(self.other);self.assertEqual(self.client.get(f'/energy-profiler?static_id={sid}').status_code,404);self.assertEqual(self.upload(form={'static_id':str(sid)}).status_code,404)
    def test_anonymous(self):
        for route in ('/energy-profiler','/energy-profiler/download','/energy-profiler/1/pdf'):self.assertEqual(self.client.get(route).status_code,302)
    def test_unverified_region(self):
        with self.app.app_context():db.session.get(User,self.uid).region='XX-TEST';db.session.commit()
        self.login();self.assertEqual(self.upload().status_code,400)
    def test_history_limit(self):
        self.login();rid=self.create()
        with self.app.app_context():
            payload=db.session.get(EnergyProfile,rid).payload
            for i in range(29):db.session.add(EnergyProfile(user_id=self.uid,title='test',version_label=str(i),payload=payload))
            db.session.commit()
        self.assertEqual(self.upload().status_code,400)
        with self.app.app_context():self.assertEqual(EnergyProfile.query.count(),30)
    def test_z_feature_switch(self):
        a=create_app(dict(TESTING=True,SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',SESSION_COOKIE_SECURE=False,RATELIMIT_ENABLED=False,SOFTWARE_ANALYZER_ENABLED=True,ENERGY_PROFILER_ENABLED=False))
        self.assertNotIn('energy_profiler',a.blueprints);self.assertIn('software_analyzer',a.blueprints);self.assertEqual(a.test_client().get('/energy-profiler').status_code,404)
if __name__=='__main__':unittest.main()
