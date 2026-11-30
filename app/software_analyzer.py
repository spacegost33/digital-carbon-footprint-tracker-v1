"""Isolated, opt-out software carbon workspace; only derived analysis data is saved."""
from datetime import datetime, timezone
from io import BytesIO
import json
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, send_file
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.pdfbase.pdfmetrics import stringWidth
from . import db, limiter
from .models import User
from .reliability import factor_details
from .software_analysis_logic import AnalysisError, inspect_isolated, estimate, compare, MAX_DIRECT

software_analyzer = Blueprint('software_analyzer', __name__, url_prefix='/software-analyzer')
MAX_HISTORY = 30


class SoftwareAnalysis(db.Model):
    __tablename__ = 'software_analysis'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    title = db.Column(db.String(100), nullable=False)
    version_label = db.Column(db.String(40), nullable=False)
    payload = db.Column(db.JSON, nullable=False)


def parse_id(value):
    if not value or not value.isascii() or not value.isdigit() or len(value)>10 or not 1<=int(value)<=2147483647: abort(404)
    return int(value)


def owned(record_id):
    if not 1<=record_id<=2147483647: abort(404)
    return SoftwareAnalysis.query.filter_by(id=record_id, user_id=current_user.id).first_or_404()


def page_context(selected=None, baseline=None, form=None):
    history = SoftwareAnalysis.query.filter_by(user_id=current_user.id).order_by(SoftwareAnalysis.created_at.desc(), SoftwareAnalysis.id.desc()).limit(MAX_HISTORY).all()
    return dict(history=history, selected=selected, baseline=baseline, comparison=compare(baseline.payload, selected.payload) if baseline and selected else None,
                factor=factor_details(current_user.region), form=form or {}, max_history=MAX_HISTORY)


@software_analyzer.get('')
@login_required
def overview():
    run_id = request.args.get('run')
    selected = owned(parse_id(run_id)) if run_id is not None else None
    if request.args.get('baseline'):
        baseline_id=request.args.get('baseline','')
        if not selected: abort(404)
        baseline=owned(parse_id(baseline_id))
    else: baseline=None
    return render_template('software_analyzer.html', **page_context(selected,baseline))


@software_analyzer.errorhandler(413)
def too_large(exc):
    flash('Upload request exceeds 2 MiB. Remove build files and dependencies; keep source uploads under 1.75 MiB.','error')
    return render_template('software_analyzer.html', **page_context()),413


@software_analyzer.post('/analyze')
@login_required
@limiter.limit('8 per hour')
def analyze():
    # The application's existing 2 MiB body limit and CSRF protection still apply.
    try:
        if request.form.get('consent') != 'yes': raise AnalysisError('Confirm that you are authorized to upload these files.')
        scenario=estimate(request.form,factor_details(current_user.region))
        files=request.files.getlist('files')
        if len(files)>MAX_DIRECT: raise AnalysisError('Upload one ZIP or at most 30 individual files.')
        if SoftwareAnalysis.query.filter_by(user_id=current_user.id).count()>=MAX_HISTORY:
            raise AnalysisError('Your history is full. Delete an old analysis before uploading another project.')
        inspection=inspect_isolated([(f.filename,f.stream) for f in files if f.filename])
        # Hold the existing account row lock only for the short final database transaction.
        # No upload content is stored; no Activity row is created (prevents double counting).
        uid=current_user.id
        db.session.rollback()
        User.query.filter_by(id=uid).with_for_update().first_or_404()
        if SoftwareAnalysis.query.filter_by(user_id=uid).count()>=MAX_HISTORY:
            raise AnalysisError('Your history is full. Delete an old analysis first.')
        row=SoftwareAnalysis(user_id=uid,title=scenario['title'],version_label=scenario['version'],payload={'estimate':scenario,'inspection':inspection})
        db.session.add(row); db.session.flush(); record_id=row.id; db.session.commit()
    except AnalysisError as exc:
        db.session.rollback(); flash(str(exc),'error')
        return render_template('software_analyzer.html', **page_context(form={k:request.form.get(k,'')[:100] for k in ('title','version','unit','seconds','watts','runs','days','reduction')})),400
    except SQLAlchemyError:
        db.session.rollback(); flash('Analysis could not be saved. Please try again. Existing records were not changed.','error')
        return redirect(url_for('software_analyzer.overview'))
    flash('Software analysis saved. Estimates are separate from personal device totals.','success')
    return redirect(url_for('software_analyzer.overview',run=record_id))


@software_analyzer.post('/<int:record_id>/delete')
@login_required
def delete(record_id):
    row=owned(record_id)
    try:
        db.session.delete(row); db.session.commit()
        flash('Analysis deleted.','success')
    except SQLAlchemyError:
        db.session.rollback(); flash('Could not delete this analysis. Try again.','error')
    return redirect(url_for('software_analyzer.overview'))


def printable(value):
    # PDF built-in Helvetica cannot render every Unicode character; never interpret text as markup.
    return str(value).encode('cp1252','replace').decode('cp1252').replace('\r',' ').replace('\n',' ')


def fit_lines(text,max_width):
    # Hard-wrap even long paths, using the actual PDF font metrics.
    line=''
    for char in printable(text):
        if line and stringWidth(line+char,'Helvetica',10)>max_width:
            split=line.rfind(' ')
            if split>len(line)//2:
                yield line[:split]; line=line[split+1:]
            else:
                yield line; line=''
        line+=char
    yield line


def report_lines(row):
    e=row.payload['estimate']; i=row.payload['inspection']; f=e['factor']
    yield 'CarbonTrack | Software carbon analysis'
    yield f"Project: {row.title} | Version: {row.version_label}"
    yield f"Created (UTC): {row.created_at:%Y-%m-%d %H:%M:%S} | Rules version: {i['version']}"
    yield 'Operational scenario (not measured from uploaded code)'
    yield f"Functional unit: {e['unit']} | Runtime: {e['seconds']:g} s/unit | Attributable power: {e['watts']:g} W"
    yield f"Units/day: {e['runs']} | Days: {e['days']} | Total units: {e['units']}"
    yield f"Energy: {e['energy_kwh']:.9g} kWh | Grid carbon: {e['carbon_kg']:.9g} kg CO2"
    yield f"Per unit: {e['energy_per_unit']*1000:.9g} Wh | {e['carbon_per_unit']*1000:.9g} g CO2"
    yield f"Factor: {f['value']:g} kg CO2/kWh | Region: {f['region']} | Basis: {f['basis']} | Version: {f['version']}"
    yield 'Factor source: '+f['source']
    yield f"Scenario only: {e['reduction']:g}% shorter runtime at unchanged power; saved {e['saved_carbon_kg']:.9g} kg CO2. Not a predicted saving."
    yield 'Scope: operational electricity only; excludes embodied emissions and unmodeled infrastructure. No uploaded code executed.'
    yield f"Inventory: {i['source_files']} source files, {i['lines']} physical lines, {i['manifests']} manifests, {i['dependency_declarations']} counted declarations."
    yield 'Languages: '+', '.join(f"{x['name']} ({x['files']} files)" for x in i['languages'])
    yield 'Inventory paths (bounded):'
    for entry in i.get('inventory',[]):
        yield f"{entry['path']} | {entry['kind']} | {entry['bytes']} bytes"
    yield 'Skipped/limited: '+(', '.join(f'{k}: {v}' for k,v in i['skips'].items()) or 'None')
    yield f"Findings: {i['total_findings']} candidate issues; showing {len(i['findings'])}. Heuristics require developer review."
    for item in i['findings']:
        yield f"[{item['severity'].upper()}] {item['title']} | {item['path']}"+(f":{item['line']}" if item['line'] else '')
        yield item['advice']
    yield 'Compare versions using equivalent workloads and verified timings/power. Static findings are not measured energy or proof of bugs.'


@software_analyzer.get('/<int:record_id>/pdf')
@login_required
def pdf(record_id):
    row=owned(record_id); buffer=BytesIO(); doc=canvas.Canvas(buffer,pagesize=A4)
    doc.setTitle('CarbonTrack software carbon analysis'); width,height=A4; y=height-48
    for line in report_lines(row):
        for wrapped in fit_lines(line,width-84):
            if y<48: doc.showPage(); y=height-48
            doc.setFont('Helvetica',10); doc.drawString(42,y,wrapped); y-=15
        y-=4
    doc.save(); buffer.seek(0)
    return send_file(buffer,mimetype='application/pdf',as_attachment=True,download_name=f'software-analysis-{row.id}.pdf',max_age=0)


@software_analyzer.get('/<int:record_id>/json')
@login_required
def export_json(record_id):
    row=owned(record_id); data=json.dumps(row.payload,ensure_ascii=False,allow_nan=False,indent=2).encode('utf-8')
    return send_file(BytesIO(data),mimetype='application/json',as_attachment=True,download_name=f'software-analysis-{row.id}.json',max_age=0)
