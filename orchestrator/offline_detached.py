"""Finite SSH-side worker survives loss of the central GUI/SSH client.

Not a daemon or a new transport. Request/response are private, content-bound
files next to the existing offline journal. A claimed launch is never repeated.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time
from .remote_lifecycle import atomic
from .offline_maintenance import OfflineMaintenance, load_profile, need
from .remote_admin import canonical, handle, operation, recovery_chain


def context(request):
    if request.get('apply') is not True or not request.get('maintenance_config'): return None
    actions = [request.get('action'), *(x['action'] for x in recovery_chain(request.get('recovery')))]
    if not any(x.startswith('offline_') for x in actions): return None
    profile = load_profile(request['maintenance_config'])
    if 'admin_identity' not in profile: return None
    worker = OfflineMaintenance(profile)
    need(profile['admin_identity'] == {k:request.get(k) for k in ('machine_id','authority_id')},
         'Destino central distinto del perfil')
    rid = request.get('request_id')
    need(isinstance(rid,str) and __import__('re').fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}',rid), 'Intento central inválido')
    return worker.state_dir, rid


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        info = os.fstat(stream.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and not info.st_mode&0o077
             and info.st_nlink==1 and info.st_size<=65_536, 'Recibo privado no verificable')
        return json.loads(stream.read())


def launch(request, *, spawn=subprocess.Popen, sleep=time.sleep):
    location = context(request)
    if location is None: return handle(request)
    root, rid = location
    source, result, claim = (root/(rid+suffix) for suffix in ('.launch.json','.response.json','.launch-claimed'))
    expected = hashlib.sha256(canonical(operation(request))).hexdigest()
    # The normal admin journal remains the effects authority. This claim only
    # prevents a duplicate child in the gap before that journal is created.
    try:
        fd = os.open(source, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        need(read_private(source)==request, 'El intento retenido tiene otro contenido')
    else:
        with os.fdopen(fd,'wb') as file:
            file.write(canonical(request));file.flush();os.fsync(file.fileno())
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    if result.exists(): return read_private(result)
    try:
        fd = os.open(claim, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise ValueError('Lanzamiento ya reclamado; concilia el mismo intento') from None
    with os.fdopen(fd,'w') as file:
        file.write(expected);file.flush();os.fsync(file.fileno())
    # SSH session is outside the unit being stopped. Detach session AND stdio:
    # no tty, stdout pipe or local client lifetime can kill this finite child.
    child = spawn([sys.executable,'-m','orchestrator.offline_detached',str(source)],
                  stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                  start_new_session=True,close_fds=True)
    while child.poll() is None:
        if result.exists(): return read_private(result)
        sleep(.1)
    need(result.exists(), 'El trabajador terminó sin recibo; concilia, no relances')
    return read_private(result)


def main():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    need(len(sys.argv)==2,'Solicitud privada requerida')
    source=Path(sys.argv[1]);request=read_private(source)
    root,rid=context(request)
    need(source==root/(rid+'.launch.json'),'Ubicación de solicitud no coincide con perfil')
    result=handle(request)
    atomic(root/(rid+'.response.json'),canonical(result))


if __name__=='__main__': main()
