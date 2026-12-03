"""Finite central worker in the already-authorized local systemd manager.

No SSH bootstrap, daemon, persistent unit, sudo, credentials or policy changes.
The transient worker owns the same remote_admin journal outside the AIO cgroup.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .offline_detached import read_private
from .offline_maintenance import OfflineMaintenance, load_profile, need
from .remote_admin import handle
from .remote_lifecycle import atomic
from .remote_machines import RemoteMachineError, canonical

ACTIONS = {'offline_backup','offline_verify','offline_restore_test','review'}


def context(profile, request):
    need(request.get('action') in ACTIONS, 'Acción central no permitida')
    worker=OfflineMaintenance(load_profile(profile['maintenance_config']))
    need(worker.config==Path(profile['config']) and worker.scope==profile['scope'], 'Perfil de otro servicio/ámbito')
    need(worker.profile.get('admin_identity')=={k:request.get(k) for k in ('machine_id','authority_id')}
         and request.get('machine_id')=='central-maintenance', 'Identidad central no coincide')
    need(request.get('config')==str(worker.config) and request.get('scope')==worker.scope
         and request.get('maintenance_config')==profile['maintenance_config'], 'Solicitud de otro perfil')
    need(worker.scope!='system' or os.geteuid()==0,
         'El supervisor system debe usar su propietario root ya autorizado; no se usa sudo ni se cambian permisos')
    need(type(request.get('apply')) is bool, 'Falta tipo de operación')
    rid=request.get('request_id')
    need(isinstance(rid,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}',rid), 'Identidad de solicitud inválida')
    return worker, rid + ('.apply' if request['apply'] else '.plan')


def write_once(path, value):
    body=canonical(value)
    try:fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:
        need(read_private(path)==value, 'Solicitud retenida con otro contenido')
        return False
    with os.fdopen(fd,'wb') as f:f.write(body);f.flush();os.fsync(f.fileno())
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
    return True


def command(argv):
    try:
        result=subprocess.run(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              timeout=30,check=False)
    except (OSError,subprocess.SubprocessError):
        raise RemoteMachineError('uncertain','El supervisor no confirmó la solicitud; concilia sin repetir') from None
    if len(result.stdout)>16_384:raise RemoteMachineError('uncertain','Respuesta del supervisor no verificable')
    return result.returncode,result.stdout.decode('utf-8',errors='replace')


class LocalSupervisor:
    def __init__(self,run=command,clock=time.monotonic,sleep=time.sleep,observation_seconds=180):
        self.run,self.clock,self.sleep,self.observation_seconds=run,clock,sleep,observation_seconds

    def call(self,profile,request):
        try:
            worker,key=context(profile,request)
            from .installed_runtime import interpreter
            checkout=Path(profile['checkout']);python=interpreter(checkout)
            need(checkout.resolve()==checkout and python.is_file() and os.access(python,os.X_OK)
                 and (checkout/'orchestrator/central_supervisor.py').is_file(), 'Falta el checkout/entorno instalado')
            root=worker.state_dir
            source=root/(key+'.supervisor-request.json');result=root/(key+'.supervisor-response.json')
            claim=root/(key+'.supervisor-claim.json')
            unit='aiorchestrator-maintenance-'+hashlib.sha256(key.encode()).hexdigest()[:40]+'.service'
            envelope={'profile':profile,'request':request}
            write_once(source,envelope)
        except (OSError,ValueError,KeyError,TypeError):
            raise RemoteMachineError('unavailable','Falta el perfil o supervisor local del propietario existente; no se crean accesos ni permisos') from None
        def response():
            data=read_private(result)
            need(isinstance(data,dict) and set(data)=={'ok','response'} and type(data['ok']) is bool, 'Respuesta central inválida')
            if not data['ok']:raise RemoteMachineError('uncertain','El trabajador no acreditó el resultado; revisa el intento conservado')
            value=data['response']
            need(isinstance(value,dict) and isinstance(value.get('result'),dict) and value.get('schema')==request.get('schema') and value.get('request_id')==request['request_id'], 'Respuesta de otra solicitud')
            return value['result']
        if result.exists():return response()
        if not write_once(claim,{'unit':unit,'sha256':hashlib.sha256(canonical(envelope)).hexdigest()}):
            raise RemoteMachineError('uncertain','Solicitud ya reclamada; concilia ese intento, no la relances')
        prefix=['--user'] if worker.scope=='user' else []
        argv=['systemd-run',*prefix,'--quiet','--no-ask-password','--no-block','--collect','--service-type=exec','--unit='+unit,
              '--property=StandardInput=null','--property=StandardOutput=null','--property=StandardError=null',
              '--working-directory='+str(checkout),'--',str(python),'-m','orchestrator.central_supervisor','--worker',str(source)]
        code,_=self.run(argv)
        if code!=0:raise RemoteMachineError('uncertain','El supervisor no confirmó el lanzamiento; concilia el mismo intento')
        if request['apply'] and request['action']=='offline_backup':
            if result.exists():return response()
            # The worker must stop this HTTP server. Waiting here would keep
            # uvicorn draining until systemd kills AIO at TimeoutStopSec, making
            # the otherwise valid backup fail before its snapshot starts.
            raise RemoteMachineError('uncertain','La observación de la copia se cierra para permitir la parada de AIO; el trabajador continúa. Usa Comprobar / recuperar, no repitas la copia')
        deadline=self.clock()+self.observation_seconds
        while self.clock()<deadline:
            if result.exists():return response()
            code,raw=self.run(['systemctl',*prefix,'show',unit,'--no-pager','--property=LoadState,ActiveState,SubState'])
            state=dict(line.split('=',1) for line in raw.splitlines() if '=' in line)
            if result.exists():return response()
            if code not in (0,4) or state.get('LoadState')=='not-found' or state.get('ActiveState') in ('inactive','failed'):
                raise RemoteMachineError('uncertain','El trabajador terminó o no es observable sin respuesta; concilia el intento')
            self.sleep(.2)
        # Only the HTTP observation ends. Never stop or time-limit the worker.
        raise RemoteMachineError('uncertain','La observación terminó sin recibo; el trabajador conserva su operación. Concilia, no repitas')


def main():
    need(len(sys.argv)==3 and sys.argv[1]=='--worker','Solicitud de supervisor requerida')
    source=Path(sys.argv[2]);envelope=read_private(source)
    need(set(envelope)=={'profile','request'},'Sobre de supervisor inválido')
    profile,request=envelope['profile'],envelope['request']
    worker,key=context(profile,request)
    need(source==worker.state_dir/(key+'.supervisor-request.json'),'Solicitud fuera de su estado privado')
    claim=read_private(worker.state_dir/(key+'.supervisor-claim.json'))
    need(claim.get('sha256')==hashlib.sha256(canonical(envelope)).hexdigest(),'Solicitud distinta de su reclamación')
    result=worker.state_dir/(key+'.supervisor-response.json')
    if result.exists():return
    try:reply={'ok':True,'response':handle(request)}
    except (ValueError,OSError,KeyError,TypeError):reply={'ok':False,'response':None}
    atomic(result,canonical(reply))


if __name__=='__main__':main()
