"""Real Flask/SQLite integration, run in the independent cloud CI workflow."""
import io
import os
import re
import unittest
import zipfile
from sqlalchemy import inspect
from app import create_app, db
from app.models import User, Activity, Device
from app.software_analyzer import SoftwareAnalysis

BASE_FORM={'title':'Inventory API','version':'v1','unit':'Process 1000 orders','seconds':'10','watts':'40','runs':'100','days':'30','reduction':'25','consent':'yes'}
CODE=b'private_marker = "NO_SOURCE_RETENTION_7D9A"\nfor x in y:\n    for z in w:\n        pass\n    sorted(w)\n'

class SoftwareIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['SECRET_KEY']='ci-only-not-production-secret'
        cls.app=create_app({'TESTING':True,'SQLALCHEMY_DATABASE_URI':'sqlite:///:memory:','SESSION_COOKIE_SECURE':False,'REMEMBER_COOKIE_SECURE':False,'WTF_CSRF_ENABLED':True,'RATELIMIT_ENABLED':False,'SOFTWARE_ANALYZER_ENABLED':True})
        with cls.app.app_context():
            a=User(name='Alice',email='alice@example.test',region='IN-KA');a.set_password('ci-password-only')
            b=User(name='Bob',email='bob@example.test',region='IN-KA');b.set_password('ci-password-only')
            db.session.add_all([a,b]);db.session.commit();cls.uid=a.id;cls.other=b.id
            db.session.add(Activity(user_id=cls.uid,category='computing',energy_kwh=.1,carbon_kg=.0675,description='Existing record'));db.session.commit()
    def setUp(self):
        self.client=self.app.test_client()
        with self.app.app_context():
            SoftwareAnalysis.query.delete();db.session.get(User,self.uid).region='IN-KA';db.session.commit()
    def login(self,uid=None):
        with self.client.session_transaction() as s:s.clear();s['_user_id']=str(uid or self.uid);s['_fresh']=True
    def token(self):
        r=self.client.get('/software-analyzer');self.assertEqual(r.status_code,200)
        return re.search(r'<meta name="csrf-token" content="([^"]+)"',r.get_data(as_text=True)).group(1)
    def upload(self,changes=None,code=CODE,filename='demo.py',csrf=True):
        form=dict(BASE_FORM,**(changes or {}));form['files']=(io.BytesIO(code),filename)
        if csrf:form['csrf_token']=self.token()
        return self.client.post('/software-analyzer/analyze',data=form,content_type='multipart/form-data')
    def create_record(self,changes=None):
        r=self.upload(changes);self.assertEqual(r.status_code,302,r.get_data(as_text=True));self.assertIn('run=',r.location)
        return int(r.location.split('run=')[-1])
    def test_additive_schema_and_old_pages(self):
        self.login()
        with self.app.app_context():
            tables=inspect(db.engine).get_table_names()
            for name in ('user','device','activity','emission_factor','software_analysis','telemetry_receipt','activity_factor'):self.assertIn(name,tables)
        for path in ('/dashboard','/devices','/analytics','/intelligence','/device-intelligence','/energy-optimizer','/carbon-assistant','/agent-setup','/emission-methodology','/software-analyzer'):
            r=self.client.get(path);self.assertEqual(r.status_code,200,path);self.assertEqual(r.headers.get('Cache-Control'),'private, no-store')
            self.assertIn(b'Software carbon analyzer',r.data)
    def test_upload_and_no_double_count(self):
        self.login(); rid=self.create_record()
        with self.app.app_context():
            self.assertEqual(Activity.query.count(),1);self.assertEqual(Device.query.count(),0)
            row=db.session.get(SoftwareAnalysis,rid);self.assertAlmostEqual(row.payload['estimate']['carbon_kg'],.225)
            self.assertNotIn('NO_SOURCE_RETENTION_7D9A',str(row.payload));self.assertEqual(row.payload['inspection']['total_findings'],2)
        r=self.client.get(f'/software-analyzer?run={rid}');self.assertEqual(r.status_code,200);self.assertIn(b'Nested iteration',r.data);self.assertIn(b'225',r.data)
        self.assertNotIn(b'NO_SOURCE_RETENTION_7D9A',r.data)
    def test_private_exports_delete_and_comparison(self):
        self.login();rid=self.create_record();other=self.create_record({'version':'v2','seconds':'5'})
        r=self.client.get(f'/software-analyzer?run={other}&baseline={rid}');self.assertIn(b'50.00%',r.data)
        r=self.client.get(f'/software-analyzer/{rid}/pdf');self.assertEqual(r.status_code,200);self.assertTrue(r.data.startswith(b'%PDF'))
        r=self.client.get(f'/software-analyzer/{rid}/json');self.assertEqual(r.status_code,200);self.assertNotIn(b'NO_SOURCE_RETENTION_7D9A',r.data)
        self.login(self.other)
        for path in (f'/software-analyzer?run={rid}',f'/software-analyzer/{rid}/pdf',f'/software-analyzer/{rid}/json'):
            self.assertEqual(self.client.get(path).status_code,404,path)
        self.assertEqual(self.client.post(f'/software-analyzer/{rid}/delete',data={'csrf_token':self.token()}).status_code,404)
        self.login();self.assertEqual(self.client.post(f'/software-analyzer/{rid}/delete',data={'csrf_token':self.token()}).status_code,302)
        self.assertEqual(self.client.get(f'/software-analyzer?run={rid}').status_code,404)
    def test_csrf_consent_and_invalid_values(self):
        self.login();self.assertEqual(self.upload(csrf=False).status_code,400);self.assertEqual(self.upload({'consent':'no'}).status_code,400);self.assertEqual(self.upload({'watts':'nan'}).status_code,400)
        with self.app.app_context():self.assertEqual(SoftwareAnalysis.query.count(),0)
    def test_zip_security(self):
        self.login();buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:z.writestr('../bad.py',CODE)
        self.assertEqual(self.upload(code=buf.getvalue(),filename='bad.zip').status_code,400)
        with self.app.app_context():self.assertEqual(SoftwareAnalysis.query.count(),0)
    def test_unverified_region(self):
        with self.app.app_context():db.session.get(User,self.uid).region='XX-TEST';db.session.commit()
        self.login();self.assertEqual(self.upload().status_code,400)
    def test_anonymous(self):
        self.assertEqual(self.client.get('/software-analyzer').status_code,302)
    def test_record_limit(self):
        self.login()
        with self.app.app_context():
            for n in range(30):db.session.add(SoftwareAnalysis(user_id=self.uid,title='history',version_label=str(n),payload={}))
            db.session.commit()
        # Populate valid payloads, because the error page renders history metadata.
        with self.app.app_context():
            from app.software_analysis_logic import estimate,inspect_uploads
            from app.reliability import factor_details
            payload={'estimate':estimate(BASE_FORM,factor_details('IN-KA')),'inspection':inspect_uploads([('demo.py',io.BytesIO(CODE))])}
            for row in SoftwareAnalysis.query.all():row.payload=payload
            db.session.commit()
        self.assertEqual(self.upload().status_code,400)
        with self.app.app_context():self.assertEqual(SoftwareAnalysis.query.count(),30)
    def test_z_disable_switch(self):
        app=create_app({'TESTING':True,'SQLALCHEMY_DATABASE_URI':'sqlite:///:memory:','SESSION_COOKIE_SECURE':False,'RATELIMIT_ENABLED':False,'SOFTWARE_ANALYZER_ENABLED':False})
        self.assertNotIn('software_analyzer',app.blueprints)
        self.assertEqual(app.test_client().get('/software-analyzer').status_code,404)

if __name__=='__main__':unittest.main()
