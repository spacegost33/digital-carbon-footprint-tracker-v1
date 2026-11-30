"""Bounded, offline software inspection. No extraction, imports, execution or network I/O."""
import ast
import base64
from collections import Counter
from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import threading
import unicodedata
import zipfile

MAX_UPLOAD = 1792 * 1024  # existing Flask 2 MiB request cap leaves multipart overhead
MAX_EXPANDED = 12 * 1024 * 1024
MAX_ENTRIES = 400
MAX_DIRECT = 30
MAX_FILE = 128 * 1024
MAX_SCAN = 2 * 1024 * 1024
MAX_FINDINGS = 150
MAX_INVENTORY = 200
WORKER_TIMEOUT = 10
_LOCAL_SCAN_LOCK = threading.Lock()
VERSION = '1.0'
LANGUAGES = {'.py':'Python','.js':'JavaScript','.jsx':'JavaScript','.mjs':'JavaScript','.cjs':'JavaScript','.ts':'TypeScript','.tsx':'TypeScript','.java':'Java','.c':'C','.h':'C/C++ header','.cpp':'C++','.cc':'C++','.hpp':'C++','.cs':'C#','.php':'PHP','.go':'Go','.rs':'Rust','.rb':'Ruby','.kt':'Kotlin','.swift':'Swift','.sql':'SQL','.html':'HTML','.css':'CSS','.scss':'CSS','.vue':'Vue','.sh':'Shell'}
ASSETS = {'.png','.jpg','.jpeg','.gif','.webp','.svg','.mp4','.mov','.woff','.woff2','.ttf','.pdf','.wav','.mp3','.ico','.avif'}
IGNORE_DIRS = {'.git','.svn','.hg','node_modules','.venv','venv','__pycache__','dist','build','target','vendor','.next','.nuxt','.cache','.idea','.vscode','coverage','site-packages','.ssh','.aws','.gnupg'}
SECRET_SUFFIXES = {'.pem','.key','.p12','.pfx','.jks','.keystore','.kdbx','.sqlite','.sqlite3','.db','.log','.bak','.dump'}
MANIFESTS = {'package.json','requirements.txt','pyproject.toml','pom.xml','build.gradle','build.gradle.kts','cargo.toml','go.mod','composer.json','gemfile','dockerfile','docker-compose.yml','compose.yaml','compose.yml','pipfile'}

class AnalysisError(ValueError):
    """Safe validation message for the UI."""


def safe_path(raw):
    # Reject rather than normalize ambiguous paths, including Windows path aliases.
    if not isinstance(raw,str) or not raw or len(raw)>240 or '\\' in raw or ':' in raw or any(unicodedata.category(c).startswith('C') for c in raw):
        raise AnalysisError('An archive contains an invalid filename.')
    name=raw.rstrip('/')
    if not name or name.startswith('/') or any(p in ('','.','..') or p.endswith((' ','.')) for p in name.split('/')):
        raise AnalysisError('Unsafe archive path detected.')
    return name


def ignored(path):
    parts=[p.casefold() for p in path.split('/')]; name=parts[-1]
    if any(p in IGNORE_DIRS for p in parts): return True
    if name.startswith('.') or name.startswith(('credentials','secrets','secret_','secret-','service-account','service_account','id_rsa','id_ed25519')) or name in {'auth.json','config.local.json','token.json','tokens.json','local.settings.json','package-lock.json','yarn.lock','pnpm-lock.yaml','poetry.lock','uv.lock'}:
        return True
    return PurePosixPath(name).suffix in SECRET_SUFFIXES


def inspect_uploads(uploads):
    """uploads: list of (filename, binary stream). Return metadata and findings only."""
    if not uploads or len(uploads)>MAX_DIRECT:
        raise AnalysisError('Upload one ZIP or up to 30 individual files.')
    raw=[]; total=0
    for filename,stream in uploads:
        name=safe_path(filename)
        if '/' in name: raise AnalysisError('Individual uploads must have simple filenames.')
        data=stream.read(MAX_UPLOAD-total+1); total+=len(data)
        if total>MAX_UPLOAD: raise AnalysisError('Combined upload limit is 1.75 MiB. Remove dependencies, builds and large assets.')
        if not data: raise AnalysisError('Empty upload. Choose a nonempty project file.')
        raw.append((name,data))
    archives=[(name,data) for name,data in raw if name.lower().endswith('.zip')]
    if archives and len(raw)!=1: raise AnalysisError('Upload a single ZIP, or individual files, not both.')
    state=Scanner()
    if archives:
        try:
            with zipfile.ZipFile(io.BytesIO(archives[0][1])) as archive:
                infos=archive.infolist()
                if len(infos)>MAX_ENTRIES: raise AnalysisError('ZIP contains too many entries (maximum 400). Remove dependency and build folders.')
                expanded=0; seen=set(); entries=[]
                for item in infos:
                    # ZipInfo.filename may truncate embedded NULs; orig_filename preserves them.
                    path=safe_path(item.orig_filename)
                    key=unicodedata.normalize('NFC',path).casefold()
                    if key in seen: raise AnalysisError('ZIP contains duplicate or ambiguous paths.')
                    seen.add(key)
                    mode=(item.external_attr>>16)&0xffff
                    kind=stat.S_IFMT(mode)
                    if kind not in (0,stat.S_IFREG,stat.S_IFDIR) or (kind==stat.S_IFDIR and not item.is_dir()) or (kind==stat.S_IFREG and item.is_dir()):
                        raise AnalysisError('ZIP contains a symbolic link or unsupported special entry.')
                    if item.flag_bits & 1: raise AnalysisError('Encrypted ZIP files are not supported.')
                    if item.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED): raise AnalysisError('Use a standard ZIP (stored or deflate compression).')
                    expanded+=item.file_size
                    if expanded>MAX_EXPANDED or (item.file_size>MAX_FILE and item.file_size>max(1,item.compress_size)*500):
                        raise AnalysisError('ZIP expands beyond safe analysis limits.')
                    if not item.is_dir(): entries.append((path,item))
                # All members are validated before reading any content; nothing is extracted.
                for path,item in entries:
                    def read_member(item=item):
                        with archive.open(item) as member: return member.read(MAX_FILE+1)
                    state.inspect(path,item.file_size,read_member)
        except AnalysisError: raise
        except (zipfile.BadZipFile,RuntimeError,NotImplementedError,OSError,EOFError,ValueError) as exc:
            raise AnalysisError('Invalid or unreadable ZIP. Create a standard unencrypted ZIP.') from exc
        except __import__('zlib').error as exc:
            raise AnalysisError('Corrupted ZIP compressed data.') from exc
    else:
        seen=set()
        for path,data in raw:
            key=unicodedata.normalize('NFC',path).casefold()
            if key in seen: raise AnalysisError('Duplicate filenames in upload.')
            seen.add(key)
            state.inspect(path,len(data),lambda data=data:data)
    if not state.languages and not state.manifests:
        raise AnalysisError('No readable supported source or dependency files. Upload UTF-8 source files or a clean project ZIP.')
    return state.result(total)


class Scanner:
    def __init__(self):
        self.languages=Counter(); self.lines=Counter(); self.skips=Counter(); self.counts=Counter()
        self.findings=[]; self.unique=set(); self.manifests=0; self.dependencies=0
        self.files=0; self.asset_bytes=0; self.scanned_bytes=0; self.python_parsed=0; self.inventory=[]; self.inventory_count=0

    def finding(self,path,line,rule,severity,title,advice):
        key=(path,line,rule)
        if key in self.unique: return
        # Bound stored paths and findings. Additional findings are counted, not stored.
        self.counts[severity]+=1
        if len(self.findings)>=MAX_FINDINGS: return
        self.unique.add(key)
        self.findings.append(dict(path=path,line=line,rule=rule,severity=severity,title=title,advice=advice))

    def inventory_entry(self,path,size,kind,lines=None):
        self.inventory_count+=1
        if len(self.inventory)<MAX_INVENTORY:
            self.inventory.append(dict(path=path,bytes=size,kind=kind,lines=lines))

    def inspect(self,path,size,read):
        self.files+=1
        if ignored(path): self.skips['Excluded dependencies / sensitive filenames']+=1; return
        name=PurePosixPath(path).name.casefold(); ext=PurePosixPath(name).suffix
        if ext in ASSETS:
            self.asset_bytes+=size
            self.inventory_entry(path,size,'Asset metadata')
            if size>=128*1024:
                self.finding(path,0,'large-asset','medium','Large asset','Check actual transfer and decoding cost. Resize or compress appropriately, cache repeated downloads and measure quality/performance.')
            return
        if ext=='.zip': self.skips['Nested archives (not opened)']+=1; return
        lang=LANGUAGES.get(ext); manifest=name in MANIFESTS
        if not lang and not manifest: self.skips['Unsupported or non-source files']+=1; return
        if size>MAX_FILE or self.scanned_bytes+size>MAX_SCAN:
            self.skips['Source exceeded scan size budget']+=1; self.inventory_entry(path,size,'Size-limited (not read)'); return
        data=read()
        if len(data)>MAX_FILE or len(data)!=size:
            raise AnalysisError('File size does not match archive metadata or exceeds safe limits.')
        self.scanned_bytes+=len(data)
        try: source=data.decode('utf-8-sig')
        except UnicodeDecodeError: self.skips['Non-UTF-8 files']+=1; return
        if '\0' in source:
            self.skips['Binary files']+=1; return
        if manifest:
            self.manifests+=1
            self.inventory_entry(path,size,'Manifest',len(source.splitlines()))
            self.inspect_manifest(path,name,source)
            return
        self.languages[lang]+=1
        self.lines[lang]+=len(source.splitlines())
        self.inventory_entry(path,size,lang,len(source.splitlines()))
        if lang=='Python': self.inspect_python(path,source)
        else: self.inspect_text(path,lang,source)

    def inspect_manifest(self,path,name,source):
        count=None
        if name=='package.json':
            try:
                package=json.loads(source)
                if isinstance(package,dict):
                    groups=[package.get(k,{}) for k in ('dependencies','devDependencies','optionalDependencies')]
                    count=sum(len(g) for g in groups if isinstance(g,dict))
            except (ValueError,RecursionError): self.skips['Unparseable manifests']+=1
        elif name=='requirements.txt':
            count=sum(bool(line.strip()) and not line.lstrip().startswith(('#','-')) for line in source.splitlines())
        if count is not None: self.dependencies+=count
        if count and count>=25:
            self.finding(path,0,'dependency-review','low','Review dependency footprint','Review unnecessary packages and measure build, cold-start and memory overhead. A dependency count alone does not establish excess energy use.')
        if name=='dockerfile':
            for n,line in enumerate(source.splitlines(),1):
                if re.match(r'^\s*FROM\s+\S*:latest(?:\s|$)',line,re.I):
                    self.finding(path,n,'container-base','low','Unpinned container image','Pin and review base images for reproducibility; evaluate image size and build caching. Do not infer runtime emissions from image size.')

    def inspect_python(self,path,source):
        try: tree=ast.parse(source)
        except (SyntaxError,ValueError,RecursionError,OverflowError):
            self.skips['Python syntax / parser limits']+=1; return
        self.python_parsed+=1
        stack=[(tree,0)]; visited=0
        while stack:
            node,depth=stack.pop(); visited+=1
            if visited>45000:
                self.skips['Python AST complexity budget']+=1; return
            line=getattr(node,'lineno',0)
            if isinstance(node,(ast.For,ast.AsyncFor,ast.While)) and depth:
                self.finding(path,line,'nested-loop','medium','Nested iteration','Check input sizes and repeated searches. Consider indexing, batching or a different algorithm where semantics permit; benchmark time and memory.')
            if isinstance(node,ast.Call):
                fn=node.func
                name=fn.id if isinstance(fn,ast.Name) else fn.attr if isinstance(fn,ast.Attribute) else ''
                if depth and name in ('sorted','sort'):
                    self.finding(path,line,'loop-sort','high','Sorting inside a loop','Check whether sorting can be moved outside the loop or replaced by a suitable data structure. Verify equivalent results.')
                if depth and isinstance(fn,ast.Attribute):
                    base=fn.value
                    root=base.id if isinstance(base,ast.Name) else ''
                    if (root in ('requests','httpx','session','client') and name in ('get','post','put','patch','delete','request')):
                        self.finding(path,line,'loop-network','high','Possible repeated network calls','Measure network traffic and latency. Use batching, caching or connection reuse where supported, preserving freshness and rate limits.')
                    if name in ('execute','executemany','fetchall','query','filter_by'):
                        self.finding(path,line,'loop-query','medium','Possible repeated database operation','Check for N+1 queries and repeated round trips. Consider bulk operations, eager loading or indexing; verify correctness.')
                if name in ('read','readlines','fetchall') and not node.args and not node.keywords and isinstance(fn,ast.Attribute):
                    self.finding(path,line,'whole-read','low','Potential full materialization','For large inputs, consider streaming, pagination or bounded reads. Small inputs may not benefit.')
                if isinstance(fn,ast.Name) and name in ('list','tuple') and node.args and isinstance(node.args[0],ast.GeneratorExp):
                    self.finding(path,line,'materialize-generator','low','Generator fully materialized','Use lazy iteration if random access or reuse is not required. Compare memory and speed.')
            # A for iterable is evaluated once before that loop, not each iteration.
            # If nested in another loop, it is still repeated by the outer loop.
            if isinstance(node,(ast.For,ast.AsyncFor)):
                stack.append((node.iter,depth)); stack.append((node.target,depth+1))
                stack.extend((child,depth+1) for child in node.body)
                stack.extend((child,depth) for child in node.orelse)
                continue
            if isinstance(node,ast.While):
                stack.append((node.test,depth+1))
                stack.extend((child,depth+1) for child in node.body)
                stack.extend((child,depth) for child in node.orelse)
                continue
            child_depth=depth+1 if isinstance(node,ast.comprehension) else depth
            if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.Lambda,ast.ClassDef)): child_depth=0
            for child in ast.iter_child_nodes(node): stack.append((child,child_depth))

    def inspect_text(self,path,lang,source):
        # Conservative lexical checks. Not a parser; comments and strings may yield false positives.
        for line_no,line in enumerate(source.splitlines(),1):
            text=line.strip()[:2000]
            if not text or text.startswith(('//','#','/*','*','--','<!--')): continue
            if lang=='SQL' and re.search(r'\bSELECT\s+(?:\w+\.)?\*\s+FROM\b',text,re.I):
                self.finding(path,line_no,'sql-star','medium','Broad SQL projection','If only some fields are needed, select explicit columns. Measure transfer, query plan and memory impact.')
            if lang in ('JavaScript','TypeScript','Vue'):
                if re.search(r'\.(?:map|filter)\s*\([^;]{0,1000}\)\s*\.(?:map|filter)\s*\(',text):
                    self.finding(path,line_no,'array-passes','low','Multiple array passes (heuristic)','For large arrays, consider a single pass or lazy processing where readable and correct. Measure allocation and runtime.')
                if re.search(r'\bfor\s*\([^)]{0,1000}\)\s*\{?\s*(?:await\s+)?fetch\s*\(',text):
                    self.finding(path,line_no,'js-loop-fetch','medium','Possible fetch in loop (heuristic)','Review repeated requests, caching and batching; respect concurrency limits and data consistency.')
            if lang in ('C','C++','Java','C#','Go','Rust','PHP','Kotlin','Swift','JavaScript','TypeScript') and re.search(r'\bwhile\s*\(\s*(?:true|1)\s*\)\s*\{\s*\}',text,re.I):
                self.finding(path,line_no,'busy-loop','high','Possible empty busy-wait (heuristic)','Replace unnecessary polling with events, blocking waits or appropriate sleep intervals. Confirm loop termination and latency requirements.')

    def result(self,upload_bytes):
        total=sum(self.counts.values())
        return dict(version=VERSION,files=self.files,source_files=sum(self.languages.values()),lines=sum(self.lines.values()),languages=[dict(name=k,files=v,lines=self.lines[k]) for k,v in self.languages.most_common()],manifests=self.manifests,dependency_declarations=self.dependencies,python_parsed=self.python_parsed,asset_bytes=self.asset_bytes,scanned_bytes=self.scanned_bytes,upload_bytes=upload_bytes,skips=dict(self.skips),counts=dict(self.counts),total_findings=total,findings=self.findings,truncated=total>len(self.findings),inventory=self.inventory,inventory_truncated=self.inventory_count>len(self.inventory))


def number(value,lo,hi,label):
    try: result=float(value)
    except (ValueError,TypeError,OverflowError): raise AnalysisError('Enter a valid '+label+'.') from None
    if not math.isfinite(result) or not lo<=result<=hi: raise AnalysisError(f'{label} must be between {lo:g} and {hi:g}.')
    return result


def bounded_text(value,label,max_length=100):
    if not isinstance(value,str): raise AnalysisError('Enter '+label+'.')
    value=value.strip()
    if not value or len(value)>max_length or any(unicodedata.category(c).startswith('C') for c in value): raise AnalysisError(f'{label} must contain 1–{max_length} printable characters.')
    return value


def estimate(form,factor):
    """Explicit operational scenario, never inferred from source lines or issue counts."""
    title=bounded_text(form.get('title'),'project name')
    version=bounded_text(form.get('version'),'version label',40)
    unit=bounded_text(form.get('unit'),'functional unit',100)
    runtime=number(form.get('seconds'),0.001,86400,'Seconds per unit')
    watts=number(form.get('watts'),0.001,5000,'Attributable average watts')
    runs=number(form.get('runs'),1,1000000,'Units per day')
    days=number(form.get('days'),1,365,'Days')
    if int(runs)!=runs or int(days)!=days: raise AnalysisError('Units per day and days must be whole numbers.')
    factor_value=number(factor['value'],0,5,'Emission factor')
    if factor['basis']=='india-proxy-unverified': raise AnalysisError('Your region has no applicable factor. Set a supported region or ask an administrator to register a factor.')
    reduction=number(form.get('reduction',0),0,95,'Assumed runtime reduction (%)')
    count=int(runs)*int(days)
    per=watts*runtime/3600000
    total=per*count; carbon=total*factor_value
    return dict(title=title,version=version,unit=unit,seconds=runtime,watts=watts,runs=int(runs),days=int(days),units=count,factor={k:factor[k] for k in ('region','basis','value','source','version')},energy_per_unit=per,carbon_per_unit=per*factor_value,energy_kwh=total,carbon_kg=carbon,reduction=reduction,optimized_energy_kwh=total*(1-reduction/100),optimized_carbon_kg=carbon*(1-reduction/100),saved_carbon_kg=carbon*reduction/100)


def compare(old,new):
    """Require matched functional unit, grid factor and workload for period totals."""
    a,b=old['estimate'],new['estimate']
    same=all(a[k]==b[k] for k in ('title','unit','runs','days')) and all(a['factor'][k]==b['factor'][k] for k in ('region','value','basis','version'))
    if not same: return None
    diff=a['carbon_kg']-b['carbon_kg']
    return dict(carbon_delta=diff,energy_delta=a['energy_kwh']-b['energy_kwh'],percent=(100*diff/a['carbon_kg'] if a['carbon_kg'] else None),finding_delta=old['inspection']['total_findings']-new['inspection']['total_findings'])


@contextmanager
def scan_slot():
    # One scanner per Linux container across Gunicorn workers. Lock our immutable
    # source inode read-only; no upload-derived paths or persistent lock files.
    if sys.platform.startswith('linux'):
        import fcntl
        with Path(__file__).open('rb') as fd:
            try: fcntl.flock(fd.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError: raise AnalysisError('The analyzer is busy. Try again shortly.') from None
            try: yield
            finally: fcntl.flock(fd.fileno(),fcntl.LOCK_UN)
    else:
        if not _LOCAL_SCAN_LOCK.acquire(blocking=False): raise AnalysisError('The analyzer is busy. Try again shortly.')
        try: yield
        finally: _LOCAL_SCAN_LOCK.release()


def inspect_isolated(uploads):
    """Run only our trusted scanner in a bounded child. Never execute uploaded code."""
    if not uploads or len(uploads)>MAX_DIRECT:
        raise AnalysisError('Upload one ZIP or up to 30 individual files.')
    encoded=[]; total=0
    for filename,stream in uploads:
        name=safe_path(filename)
        if '/' in name: raise AnalysisError('Individual uploads must have simple filenames.')
        data=stream.read(MAX_UPLOAD-total+1); total+=len(data)
        if total>MAX_UPLOAD: raise AnalysisError('Combined upload limit is 1.75 MiB. Remove dependencies, builds and large assets.')
        if not data: raise AnalysisError('Empty upload. Choose a nonempty project file.')
        encoded.append([name,base64.b64encode(data).decode('ascii')])
    # Do not expose Render secrets to the child environment. No shell or user-specified commands.
    env={k:os.environ[k] for k in ('SYSTEMROOT','WINDIR','TEMP','TMP','LANG','LC_ALL') if k in os.environ}
    try:
        with scan_slot():
            child=subprocess.run([sys.executable,'-I','-S',str(Path(__file__).resolve()),'--worker'],
                input=json.dumps(encoded).encode('utf-8'),capture_output=True,timeout=WORKER_TIMEOUT,env=env,check=False)
    except (subprocess.TimeoutExpired,OSError):
        raise AnalysisError('Inspection reached its resource limit. Upload a smaller clean project.') from None
    if child.returncode or len(child.stdout)>1024*1024:
        raise AnalysisError('Inspection reached its resource limit or could not finish. Upload a smaller clean project.')
    try:
        result=json.loads(child.stdout)
        if isinstance(result,dict) and isinstance(result.get('error'),str): raise AnalysisError(result['error'])
        if not isinstance(result,dict) or not isinstance(result.get('result'),dict): raise ValueError
        return result['result']
    except AnalysisError: raise
    except (ValueError,TypeError):
        raise AnalysisError('Inspection could not finish. Upload a smaller clean project.') from None


def worker_main():
    # Linux/Render: hard limits in addition to parent wall-clock timeout.
    # Windows CI/local: parent timeout and the same byte/entry/scan limits.
    if sys.platform.startswith('linux'):
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(160*1024*1024,160*1024*1024))
        resource.setrlimit(resource.RLIMIT_CPU,(5,6))
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    try:
        encoded=json.loads(sys.stdin.buffer.read(3*1024*1024+1))
        if not isinstance(encoded,list) or len(encoded)>MAX_DIRECT: raise AnalysisError('Invalid upload.')
        uploads=[(name,io.BytesIO(base64.b64decode(data,validate=True))) for name,data in encoded]
        result={'result':inspect_uploads(uploads)}
    except AnalysisError as exc: result={'error':str(exc)}
    except (ValueError,TypeError,MemoryError,RecursionError,OverflowError,OSError):
        result={'error':'Inspection reached its resource limit or encountered invalid source.'}
    sys.stdout.write(json.dumps(result,ensure_ascii=True,allow_nan=False))


if __name__=='__main__' and sys.argv[1:]==['--worker']:
    worker_main()
