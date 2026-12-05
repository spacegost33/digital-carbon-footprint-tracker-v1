"""Private profiling reports, independent from device telemetry and static analysis."""
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from . import db, limiter
from .models import User
from .reliability import factor_details
from .energy_profile_logic import MAX_REPORT, ProfileError, parse_report, attribute, correlate, compare

energy_profiler = Blueprint('energy_profiler', __name__, url_prefix='/energy-profiler')
MAX_HISTORY=30

class EnergyProfile(db.Model):
    __tablename__='energy_profile'
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('user.id'),nullable=False,index=True)
    title=db.Column(db.String(100),nullable=False)
    version_label=db.Column(db.String(40),nullable=False)
    created_at=db.Column(db.DateTime,nullable=False,default=lambda:datetime.now(timezone.utc).replace(tzinfo=None))
    payload=db.Column(db.JSON,nullable=False)


def parse_id(s):
    if not isinstance(s,str) or not s.isascii() or not s.isdigit() or len(s)>10 or not 1<=int(s)<=2147483647: abort(404)
    return int(s)

def owned(i):
    if not 1<=i<=2147483647: abort(404)
    return EnergyProfile.query.filter_by(id=i,user_id=current_user.id).first_or_404()

def static_record(s):
    if not current_app.config.get('SOFTWARE_ANALYZER_ENABLED'): abort(404)
    from .software_analyzer import SoftwareAnalysis
    return SoftwareAnalysis.query.filter_by(id=parse_id(s),user_id=current_user.id).first_or_404()

def context(selected=None,baseline=None,linked=None,form=None):
    history=EnergyProfile.query.filter_by(user_id=current_user.id).order_by(EnergyProfile.created_at.desc(),EnergyProfile.id.desc()).limit(MAX_HISTORY).all()
    return dict(history=history,selected=selected,baseline=baseline,comparison=compare(baseline.payload,selected.payload) if selected and baseline else None,linked=linked,form=form or {},factor=factor_details(current_user.region),max_history=MAX_HISTORY)

@energy_profiler.get('')
@login_required
def overview():
    selected=owned(parse_id(request.args['run'])) if 'run' in request.args else None
    if 'baseline' in request.args and not selected: abort(404)
    baseline=owned(parse_id(request.args['baseline'])) if 'baseline' in request.args else None
    linked=static_record(request.args['static_id']) if 'static_id' in request.args else None
    form={}
    if linked:
        e=linked.payload['estimate'];form={'title':linked.title,'version':linked.version_label,'unit':e['unit']}
    return render_template('energy_profiler.html',**context(selected,baseline,linked,form))

@energy_profiler.get('/download')
@login_required
def download():
    return send_file(Path(__file__).resolve().parent/'profiler_tool'/'carbontrack_profiler.py',as_attachment=True,download_name='carbontrack_profiler.py',mimetype='text/plain',max_age=0)

@energy_profiler.post('/import')
@login_required
@limiter.limit('8 per hour')
def import_report():
    linked=None
    try:
        if request.form.get('consent')!='yes': raise ProfileError('Confirm authorization and review the report before uploading.')
        if request.form.get('static_id'): linked=static_record(request.form['static_id'])
        files=request.files.getlist('report')
        if len(files)!=1 or not files[0].filename or not files[0].filename.lower().endswith('.json'): raise ProfileError('Upload one CarbonTrack JSON report.')
        report=parse_report(files[0].stream.read(MAX_REPORT+1))
        data=attribute(report,request.form,factor_details(current_user.region))
        if linked:
            if (linked.title,linked.version_label,linked.payload['estimate']['unit'])!=(data['title'],data['version'],data['unit']): raise ProfileError('Linked static analysis must have the same project, version and functional unit.')
            data['static']={'id':linked.id,'matches':correlate(data,linked.payload['inspection'])}
        else: data['static']=None
        uid=current_user.id
        db.session.rollback()
        User.query.filter_by(id=uid).with_for_update().first_or_404()
        if EnergyProfile.query.filter_by(user_id=uid).count()>=MAX_HISTORY: raise ProfileError('History is full. Delete an older profile first.')
        row=EnergyProfile(user_id=uid,title=data['title'],version_label=data['version'],payload=data)
        db.session.add(row);db.session.flush();rid=row.id;db.session.commit()
    except ProfileError as exc:
        db.session.rollback();flash(str(exc),'error')
        form={k:request.form.get(k,'')[:100] for k in ('title','version','unit','environment','watts')}
        return render_template('energy_profiler.html',**context(linked=linked,form=form)),400
    except SQLAlchemyError:
        db.session.rollback();flash('Profile could not be saved. Existing records were not changed.','error');return redirect(url_for('energy_profiler.overview'))
    flash('Profile saved separately from your personal device totals.','success')
    return redirect(url_for('energy_profiler.overview',run=rid))

@energy_profiler.post('/<int:record_id>/delete')
@login_required
def delete(record_id):
    row=owned(record_id)
    try: db.session.delete(row);db.session.commit();flash('Profile deleted.','success')
    except SQLAlchemyError: db.session.rollback();flash('Could not delete profile.','error')
    return redirect(url_for('energy_profiler.overview'))

@energy_profiler.get('/<int:record_id>/json')
@login_required
def export_json(record_id):
    row=owned(record_id)
    return send_file(BytesIO(json.dumps(row.payload,ensure_ascii=True,allow_nan=False,indent=2).encode()),as_attachment=True,download_name=f'carbontrack-energy-analysis-{row.id}.json',mimetype='application/json',max_age=0)


def lines(row):
    d=row.payload;r=d['report'];f=d['factor']
    yield 'CarbonTrack | Software energy profiling report'
    yield f"{row.title} / {row.version_label} | {row.created_at:%Y-%m-%d %H:%M UTC}"
    yield f"Functional unit: {d['unit']} | Environment: {d['environment']} | Status: {r['status']}"
    yield f"Wall: {r['runtime_seconds']:.6g} s | Main thread CPU: {r['thread_cpu_seconds']:.6g} s | Process CPU: {r['process_cpu_seconds']:.6g} s"
    yield f"Profiled CPU: {r['profiled_cpu_seconds']:.6g} s | Assumed effective CPU W: {d['watts']:g} | Python: {r['python_version']}"
    yield f"Modeled total: {d['total_j']:.8g} J | {d['total_carbon_g']:.8g} g CO2"
    yield f"Factor: {f['value']} kg CO2/kWh | {f['region']} | {f['basis']} | {f['version']} | {f['source']}"
    yield 'CPU-time model, not direct function energy measurements. Excludes other hardware and unprofiled threads/processes. Profiler overhead and workload variation affect results.'
    yield f"External/tool aggregate: {d['external_j']:.8g} J | Omitted project functions: {r['other']['omitted_functions']} ({d['omitted_j']:.8g} J)"
    if r.get('memory'): yield f"Optional process RSS snapshots: {r['memory']['rss_start_bytes']/1048576:.3g} MiB before, {r['memory']['rss_end_bytes']/1048576:.3g} MiB after; not peak or function memory."
    yield f"Optional CPU package observation (whole package, diagnostic only): {r['package_energy_j']} J"
    for x in d['functions']:
        yield f"{x['path']}:{x['line']} | {x['name']} | {x['calls']} calls | exclusive {x['exclusive_cpu_seconds']:.6g} s | cumulative {x['cumulative_cpu_seconds']:.6g} s | {x['energy_j']:.8g} J | {x['carbon_g']:.8g} g CO2 | {x['share_pct']:.3g}%"
    yield 'Named blocks (inclusive and potentially overlapping; do not add to function totals):'
    for x in d['operations']: yield f"{x['label']} | {x['calls']} calls | {x['cpu_seconds']:.6g} CPU s | {x['wall_seconds']:.6g} wall s | {x['energy_j']:.8g} J | {x['carbon_g']:.8g} g CO2"
    yield 'Static findings (same file, not proof of function-level causation):'
    for path,findings in (d.get('static') or {}).get('matches',{}).items():
        for x in findings: yield f"{path} | {x['path']}:{x['line']} | {x['title']} | {x['advice']}"
    yield 'Prioritize high exclusive CPU functions; inspect callers/callees and repeat equivalent workloads under comparable conditions. Verify correctness and power assumptions.'

@energy_profiler.get('/<int:record_id>/pdf')
@login_required
def pdf(record_id):
    row=owned(record_id);buf=BytesIO();doc=canvas.Canvas(buf,pagesize=A4);w,h=A4;y=h-45
    doc.setTitle('CarbonTrack software energy profile')
    for value in lines(row):
        s=str(value).encode('cp1252','replace').decode('cp1252').replace('\r',' ').replace('\n',' ')
        line=''
        for ch in s+'\n':
            if ch=='\n' or (line and stringWidth(line+ch,'Helvetica',10)>w-84):
                if y<45: doc.showPage();y=h-45
                doc.setFont('Helvetica',10);doc.drawString(42,y,line);y-=14;line=''
            if ch!='\n': line+=ch
        y-=3
    doc.save();buf.seek(0)
    return send_file(buf,as_attachment=True,download_name=f'carbontrack-energy-profile-{row.id}.pdf',mimetype='application/pdf',max_age=0)
