"""CarbonTrack local profiler v1. Run only your own trusted Python workload.
No networking, source contents, arguments, environment or absolute paths in report.
Main-thread CPU-time attribution; optional package energy is diagnostic only.
"""
import argparse
import cProfile
from contextlib import contextmanager
import json
from pathlib import Path
import pstats
import runpy
import sys
import threading
import time
import platform

MAX_REPORT = 512 * 1024

SCHEMA = 'carbontrack-profile-v1'
MAX_FUNCTIONS = 250
MAX_OPERATIONS = 100
EXCLUDED = {'.venv', 'venv', 'site-packages', '__pycache__', '.git', 'node_modules'}
_active = False
_owner = None
_operations = {}
_operation_depth = 0
_operation_other = 0

@contextmanager
def operation(label):
    """Optional inclusive named block timer. Nested blocks are not additive."""
    global _operation_depth, _operation_other
    if not _active or threading.get_ident() != _owner:
        yield
        return
    if not isinstance(label, str) or not label.strip() or len(label)>100 or any(not c.isprintable() for c in label):
        raise ValueError('Operation label must be printable, 1–100 characters.')
    label = label.strip()
    start = time.thread_time(); wall = time.perf_counter()
    _operation_depth += 1
    try:
        yield
    finally:
        cpu = max(0.0, time.thread_time()-start); elapsed = max(0.0, time.perf_counter()-wall)
        _operation_depth -= 1
        if label in _operations or len(_operations)<MAX_OPERATIONS:
            row = _operations.setdefault(label, {'label':label,'calls':0,'cpu_seconds':0.0,'wall_seconds':0.0})
            row['calls'] += 1; row['cpu_seconds'] += cpu; row['wall_seconds'] += elapsed
        else:
            _operation_other += 1


def package_snapshot():
    found = {}
    for p in Path('/sys/class/powercap').glob('intel-rapl:[0-9]*'):
        if p.name.count(':') != 1: continue
        try:
            if not (p/'name').read_text().strip().startswith('package-'): continue
            current=int((p/'energy_uj').read_text()); maximum=int((p/'max_energy_range_uj').read_text())
            if 0 <= current < maximum: found[p.name]=(current,maximum)
        except (OSError, ValueError): pass
    return found


def package_delta(before,after,elapsed):
    # Conservative single-wrap bound using a 1000 W/package guard assumption.
    if not before or before.keys()!=after.keys() or elapsed<=0: return None
    total=0
    for key,(start,limit) in before.items():
        end,limit2=after[key]
        if limit!=limit2 or limit<=elapsed*1000*1e6: return None
        delta=(end-start)%limit
        if delta>elapsed*1000*1e6: return None
        total+=delta
    return total/1e6


def project_path(filename,root):
    if not filename or filename.startswith(('<','~')): return None
    try:
        resolved=Path(filename).resolve();rel=resolved.relative_to(root)
    except (ValueError,OSError,RuntimeError): return None
    if any(x.lower() in EXCLUDED for x in rel.parts) or resolved==Path(__file__).resolve(): return None
    s=rel.as_posix()
    if len(s)>240 or any(not c.isprintable() for c in s) or ':' in s or '\\' in s: return None
    return s


def summarize(prof,root):
    project=[]; external=0.0; external_calls=0
    for (filename,line,name),(primitive,calls,self_time,cumulative,_) in pstats.Stats(prof).stats.items():
        self_time=max(0.0,self_time); cumulative=max(self_time,cumulative)
        rel=project_path(filename,root)
        if rel and 1<=line<=10000000 and isinstance(name,str) and 0<len(name)<=180 and all(c.isprintable() for c in name):
            project.append(dict(path=rel,line=line,name=name,calls=calls,primitive_calls=primitive,exclusive_cpu_seconds=self_time,cumulative_cpu_seconds=cumulative))
        else:
            external+=self_time; external_calls+=calls
    project.sort(key=lambda x:(-x['exclusive_cpu_seconds'],x['path'],x['line'],x['name']))
    omitted=project[MAX_FUNCTIONS:]
    return project[:MAX_FUNCTIONS], dict(external_cpu_seconds=external,external_calls=external_calls,omitted_cpu_seconds=sum(x['exclusive_cpu_seconds'] for x in omitted),omitted_calls=sum(x['calls'] for x in omitted),omitted_functions=len(omitted))


def main(argv=None):
    global _active,_owner,_operations,_operation_other,_operation_depth
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project-root',default='.',help='Root used to produce relative source paths')
    p.add_argument('--output',default='carbontrack_profile.json',help='New JSON file (never overwrites)')
    p.add_argument('--memory',action='store_true',help='Optional process RSS snapshots (requires psutil locally)')
    p.add_argument('--rapl',action='store_true',help='Optional diagnostic Linux package energy observation')
    p.add_argument('script');p.add_argument('args',nargs=argparse.REMAINDER)
    a=p.parse_args(argv)
    root=Path(a.project_root).resolve(); script=Path(a.script).resolve(); out=Path(a.output).resolve()
    if not root.is_dir() or not script.is_file() or script.suffix.lower()!='.py': p.error('Choose an existing project root and Python script.')
    try: script.relative_to(root)
    except ValueError: p.error('Script must be inside project root.')
    if script==Path(__file__).resolve() or out.exists() or out.suffix.lower()!='.json' or not out.parent.is_dir(): p.error('Use a trusted target script and a new .json output path.')
    # Allow target code to import the same operation context manager when this tool is run as a script.
    sys.modules['carbontrack_profiler']=sys.modules[__name__]
    _operations={};_operation_other=0;_operation_depth=0;_owner=threading.get_ident();_active=True
    memory=None; process_handle=None; rss_before=None
    if a.memory:
        try:
            import psutil
            process_handle=psutil.Process(); rss_before=process_handle.memory_info().rss
        except Exception:
            print('Optional RSS unavailable. Install psutil locally if needed.'); process_handle=None
    before=package_snapshot() if a.rapl else {}
    start=time.perf_counter();thread_start=time.thread_time();proc_start=time.process_time()
    profile=cProfile.Profile(timer=time.thread_time)
    old_argv=sys.argv[:];old_path=sys.path[:];status='completed';exit_code=0
    try:
        sys.argv=[str(script)]+a.args;sys.path.insert(0,str(script.parent))
        profile.enable()
        try: runpy.run_path(str(script),run_name='__main__')
        except KeyboardInterrupt: status='interrupted';exit_code=130
        except SystemExit as exc:
            if exc.code not in (None,0): status='failed';exit_code=1
        except Exception:
            import traceback
            traceback.print_exc();status='failed';exit_code=1
        finally: profile.disable()
    finally:
        _active=False;sys.argv=old_argv;sys.path[:]=old_path
    wall=max(0.0,time.perf_counter()-start);thread_cpu=max(0.0,time.thread_time()-thread_start);process_cpu=max(0.0,time.process_time()-proc_start)
    if process_handle is not None:
        try: memory={'rss_start_bytes':rss_before,'rss_end_bytes':process_handle.memory_info().rss}
        except Exception: pass
    after=package_snapshot() if a.rapl else {}
    rows,other=summarize(profile,root)
    # Package observation includes other workloads; NEVER used for function allocations.
    report=dict(schema=SCHEMA,status=status,timer='thread_time',runtime_seconds=wall,thread_cpu_seconds=thread_cpu,process_cpu_seconds=process_cpu,python_version=platform.python_version(),functions=rows,other=other,operations=sorted(_operations.values(),key=lambda x:-x['cpu_seconds']),omitted_operation_calls=_operation_other,package_energy_j=package_delta(before,after,wall) if a.rapl else None,memory=memory)
    def encode(): return json.dumps(report,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
    raw=encode()
    while len(raw)>MAX_REPORT and rows:
        item=rows.pop();other['omitted_cpu_seconds']+=item['exclusive_cpu_seconds'];other['omitted_calls']+=item['calls'];other['omitted_functions']+=1;raw=encode()
    while len(raw)>MAX_REPORT and report['operations']:
        item=report['operations'].pop();report['omitted_operation_calls']+=item['calls'];raw=encode()
    if len(raw)>MAX_REPORT: raise ValueError('Profile report exceeds size limit.')
    with out.open('xb') as f: f.write(raw)
    print('CarbonTrack report written:',out.name,'|',status,'|',len(rows),'project functions. Inspect before uploading.')
    return exit_code

if __name__=='__main__': raise SystemExit(main())
