"""Untrusted JSON validation and transparent CPU-time attribution. No execution."""
import json, math

SCHEMA='carbontrack-profile-v1'
MAX_REPORT=512*1024
MAX_FUNCTIONS=250
MAX_OPERATIONS=100
class ProfileError(ValueError): pass

def fail(message): raise ProfileError(message)
def num(value,lo,hi,label):
    if isinstance(value,bool) or not isinstance(value,(int,float)): fail('Invalid '+label+'.')
    try: result=float(value)
    except (OverflowError,ValueError): fail('Invalid '+label+'.')
    if not math.isfinite(result) or not lo<=result<=hi: fail('Invalid '+label+'.')
    return result

def integer(value,lo,hi,label):
    if isinstance(value,bool) or not isinstance(value,int) or not lo<=value<=hi: fail('Invalid '+label+'.')
    return value

def text(value,limit,label):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or any(not c.isprintable() for c in value): fail('Invalid '+label+'.')
    return value.strip()

def path(value):
    s=text(value,240,'relative source path')
    if s.startswith('/') or ':' in s or '\\' in s or any(part in ('','.','..') for part in s.split('/')): fail('Only normalized project-relative source paths are accepted.')
    return s

def object_keys(obj,keys,label):
    if not isinstance(obj,dict) or set(obj)!=set(keys): fail('Invalid '+label+' schema.')

def pairs(values):
    result={}
    for k,v in values:
        if k in result: fail('Duplicate JSON field.')
        result[k]=v
    return result

def reject_constant(value): fail('Non-finite JSON number.')

def parse_report(raw):
    if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_REPORT: fail('Choose a JSON report of at most 512 KiB.')
    try: r=json.loads(raw.decode('utf-8'),object_pairs_hook=pairs,parse_constant=reject_constant)
    except (UnicodeError,ValueError,RecursionError,OverflowError): fail('Invalid profiling JSON. Use the CarbonTrack profiler export.')
    object_keys(r,('schema','status','timer','runtime_seconds','thread_cpu_seconds','process_cpu_seconds','python_version','functions','other','operations','omitted_operation_calls','package_energy_j','memory'),'report')
    if r['schema']!=SCHEMA or r['timer']!='thread_time' or r['status'] not in ('completed','interrupted','failed'): fail('Unsupported profile version, timer or status.')
    wall=num(r['runtime_seconds'],0,86400,'wall runtime'); thread=num(r['thread_cpu_seconds'],0,86400,'thread CPU time'); process=num(r['process_cpu_seconds'],0,86400*128,'process CPU time')
    if thread>wall+max(.05,wall*.05) or thread>process+max(.05,process*.05): fail('Inconsistent CPU and wall timing.')
    py=text(r['python_version'],40,'Python version')
    fs=r['functions'];ops=r['operations'];o=r['other']
    if not isinstance(fs,list) or len(fs)>MAX_FUNCTIONS or not isinstance(ops,list) or len(ops)>MAX_OPERATIONS: fail('Too many profiling rows.')
    object_keys(o,('external_cpu_seconds','external_calls','omitted_cpu_seconds','omitted_calls','omitted_functions'),'other timing')
    other={k:(num(v,0,86400,k) if k.endswith('seconds') else integer(v,0,10**12,k)) for k,v in o.items()}
    rows=[];seen=set()
    for f in fs:
        object_keys(f,('path','line','name','calls','primitive_calls','exclusive_cpu_seconds','cumulative_cpu_seconds'),'function')
        key=(path(f['path']),integer(f['line'],1,10000000,'line'),text(f['name'],180,'function name'))
        if key in seen: fail('Duplicate function.')
        seen.add(key)
        calls=integer(f['calls'],1,10**12,'calls'); primitive=integer(f['primitive_calls'],1,calls,'primitive calls')
        own=num(f['exclusive_cpu_seconds'],0,86400,'exclusive CPU time'); cumulative=num(f['cumulative_cpu_seconds'],0,86400,'cumulative CPU time')
        if cumulative+1e-8<own or cumulative>thread+max(.05,thread*.05): fail('Inconsistent function timing.')
        rows.append(dict(path=key[0],line=key[1],name=key[2],calls=calls,primitive_calls=primitive,exclusive_cpu_seconds=own,cumulative_cpu_seconds=cumulative))
    operations=[];seen=set()
    for op in ops:
        object_keys(op,('label','calls','cpu_seconds','wall_seconds'),'operation')
        label=text(op['label'],100,'operation label')
        if label in seen: fail('Duplicate operation label.')
        seen.add(label)
        calls=integer(op['calls'],1,10**12,'operation calls'); cpu=num(op['cpu_seconds'],0,86400,'operation CPU time'); elapsed=num(op['wall_seconds'],0,86400,'operation wall time')
        # Recursive/nested repeated labels can overlap; aggregate timings may exceed workload time.
        if cpu>elapsed+max(.05,elapsed*.05): fail('Inconsistent operation timing.')
        operations.append(dict(label=label,calls=calls,cpu_seconds=cpu,wall_seconds=elapsed))
    total=sum(x['exclusive_cpu_seconds'] for x in rows)+other['external_cpu_seconds']+other['omitted_cpu_seconds']
    if total<=0 or total>thread+max(.05,thread*.05): fail('Missing or inconsistent exclusive CPU timing.')
    package=None if r['package_energy_j'] is None else num(r['package_energy_j'],0,1e10,'package energy')
    memory=r['memory']
    if memory is not None:
        object_keys(memory,('rss_start_bytes','rss_end_bytes'),'RSS observation')
        memory={k:integer(v,0,10**13,k) for k,v in memory.items()}
    return dict(schema=SCHEMA,status=r['status'],timer='thread_time',runtime_seconds=wall,thread_cpu_seconds=thread,process_cpu_seconds=process,python_version=py,functions=rows,other=other,operations=operations,omitted_operation_calls=integer(r['omitted_operation_calls'],0,10**12,'omitted operation calls'),package_energy_j=package,memory=memory,profiled_cpu_seconds=total)

def form_number(value,lo,hi,label):
    try: v=float(value)
    except (ValueError,TypeError,OverflowError): fail('Invalid '+label+'.')
    return num(v,lo,hi,label)

def attribute(report,form,factor):
    title=text(form.get('title'),100,'project name'); version=text(form.get('version'),40,'version'); unit=text(form.get('unit'),100,'functional unit'); environment=text(form.get('environment'),100,'test environment')
    watts=form_number(form.get('watts'),.001,5000,'effective CPU watts')
    if factor.get('basis')=='india-proxy-unverified': fail('Set an applicable grid region before calculating carbon.')
    intensity=num(factor.get('value'),0,10,'grid factor')
    total=report['profiled_cpu_seconds']; rows=[]
    for f in report['functions']:
        seconds=f['exclusive_cpu_seconds'];j=seconds*watts
        rows.append(dict(f,energy_j=j,carbon_g=j/3600000*intensity*1000,share_pct=seconds/total*100))
    rows.sort(key=lambda x:-x['energy_j'])
    operations=[dict(op,energy_j=op['cpu_seconds']*watts,carbon_g=op['cpu_seconds']*watts/3600000*intensity*1000) for op in report['operations']]
    total_j=total*watts
    return dict(title=title,version=version,unit=unit,environment=environment,watts=watts,factor={k:factor[k] for k in ('value','region','basis','source','version')},report=report,functions=rows,operations=operations,total_j=total_j,total_carbon_g=total_j/3600000*intensity*1000,external_j=report['other']['external_cpu_seconds']*watts,omitted_j=report['other']['omitted_cpu_seconds']*watts)

def correlate(profile,inspection):
    """File-level hints only; unique exact or suffix path match, never guess line ownership."""
    files={f['path'] for f in profile['functions']};result={}
    for finding in inspection.get('findings',[])[:200]:
        source=finding.get('path','')
        if not isinstance(source,str): continue
        matches=[p for p in files if source==p]
        if not matches: matches=[p for p in files if source.endswith('/'+p) or p.endswith('/'+source)]
        if len(matches)==1:
            result.setdefault(matches[0],[]).append({k:finding.get(k) for k in ('path','line','title','advice','severity')})
    return result

def compare(old,new):
    if any(old[k]!=new[k] for k in ('title','unit','environment','watts','factor')) or old['report']['python_version']!=new['report']['python_version'] or any(p['report']['status']!='completed' for p in (old,new)): return None
    delta=old['total_j']-new['total_j']
    # Match by file/name only when unique in both versions; line changes are permitted.
    def unique(rows):
        out={};duplicates=set()
        for f in rows:
            k=(f['path'],f['name'])
            if k in out: duplicates.add(k)
            out[k]=f
        return {k:v for k,v in out.items() if k not in duplicates}
    a,b=unique(old['functions']),unique(new['functions']);matched=[]
    for k in a.keys() & b.keys():
        matched.append(dict(path=k[0],name=k[1],before_j=a[k]['energy_j'],after_j=b[k]['energy_j'],delta_j=a[k]['energy_j']-b[k]['energy_j']))
    matched.sort(key=lambda x:(-abs(x['delta_j']),x['path'],x['name']))
    return dict(delta_j=delta,delta_carbon_g=old['total_carbon_g']-new['total_carbon_g'],percent=100*delta/old['total_j'] if old['total_j'] else None,matched=matched)
