"""Authenticated SSH bootstrap of the SAME admin handler, without an installed AIO.

The caller transfers a closed set of its own stdlib sources, never configuration
or credentials. A fixed isolated-Python wrapper verifies the source digest before
writing a temporary private package and invoking remote_admin.handle. It creates
no persistent helper, listener, scheduler, credential or system installation.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex

FILES = ('__init__.py', 'remote_admin.py', 'remote_lifecycle.py', 'remote_bridge.py', 'remote_preparation.py',
         'herdr_maintenance.py', 'control.py', 'control_delivery.py', 'agent_inbox.py', 'backup.py', 'serve_status.py',
         'receipt_redaction.py', 'remote_closure.py', 'clarification_io.py', 'installed_runtime.py')
LIMIT = 2 * 1024 * 1024

# The only variable executable parameter is an absolute path in the trusted
# server profile. The source digest is hex, not browser-supplied Python code.
WRAPPER = r'''
import hashlib,json,os,pathlib,sys,tempfile
request_id=None
before_handler=True
error_code='BOOTSTRAP_CHECK_FAILED'
try:
 raw=sys.stdin.buffer.read(2097153)
 if len(raw)>2097152: raise ValueError('budget')
 value=json.loads(raw)
 if set(value)!={'sources','request'} or not isinstance(value['request'],dict): raise ValueError('shape')
 request_id=value['request'].get('request_id')
 if sys.version_info[:2] != (3,12):
  error_code='BOOTSTRAP_PYTHON_REQUIRED';raise ValueError('bootstrap_python')
 release_config=value['request'].get('release_config')
 if not isinstance(release_config,str) or not pathlib.Path(release_config).is_file():
  error_code='BOOTSTRAP_PROFILE_REQUIRED';raise ValueError('bootstrap_profile')
 sources=value['sources']
 if not isinstance(sources,dict) or set(sources)!=set(FILES): raise ValueError('sources')
 encoded=json.dumps(sources,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
 if hashlib.sha256(encoded).hexdigest()!=EXPECTED: raise ValueError('digest')
 if any(not isinstance(body,str) for body in sources.values()): raise ValueError('body')
 with tempfile.TemporaryDirectory(prefix='aio-admin-bootstrap-') as tmp:
  package=pathlib.Path(tmp)/'orchestrator';package.mkdir(mode=0o700)
  for name,body in sources.items():
   file=package/name
   fd=os.open(file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
   with os.fdopen(fd,'w',encoding='utf-8') as stream: stream.write(body)
  sys.path.insert(0,tmp)
  sys.dont_write_bytecode=True
  from orchestrator.remote_admin import handle
  before_handler=False
  response=handle(value['request'])
  print(json.dumps(response,ensure_ascii=False))
except Exception:
 print(json.dumps({'schema':'aiorchestrator-remote-admin/1','error':error_code,'request_id':request_id,'before_handler':before_handler,'message':'No se completó bootstrap. Revisa Python 3.12, perfil local, identidad y requisitos existentes. No se instala el entorno base ni se repite un efecto incierto.'}))
 sys.exit(1)
'''


def build_bootstrap(profile, request, *, source_root=None):
    """Return (fixed SSH command, stdin bytes) using only caller-owned sources."""
    python = profile.get('bootstrap_python', '/usr/bin/python3')
    if not isinstance(python, str) or not re.fullmatch(r'/[A-Za-z0-9_./:-]+', python) or '..' in Path(python).parts:
        raise ValueError('Bootstrap Python must be fixed in the server profile')
    root = Path(source_root) if source_root is not None else Path(__file__).parent
    sources = {}
    for name in FILES:
        path = root / name
        if not path.is_file() or path.is_symlink(): raise ValueError('Missing owned bootstrap source')
        sources[name] = path.read_text()
    encoded = json.dumps(sources, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    program = 'FILES=' + repr(FILES) + '\nEXPECTED=' + repr(digest) + '\n' + WRAPPER
    payload = json.dumps({'sources': sources, 'request': request}, separators=(',', ':'), ensure_ascii=True).encode()
    if len(payload) > LIMIT: raise ValueError('Bootstrap source bundle exceeds fixed budget')
    return shlex.join([python, '-I', '-c', program]), payload
