"""Export real rendered templates with synthetic/inert fixtures for visual review.

This is not a live backend or native acceptance. The exported site explicitly
blocks all form submission; it holds no user data, credentials or live calls.
"""
from pathlib import Path
import json
import shutil
import sys
import tempfile

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher, job, schedule
from test_local_acceptance import new, success
from test_clarification_central import ClarificationBridge, setup
from test_job_preview import draft as job_draft
from test_coordinator_gui import external, draft as external_draft
from dataclasses import replace
from orchestrator.remote_git import RemoteGit


def main():
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aio-gui-preview-') as directory, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(directory), patch)
        reviewer_job = new(state.db); success(state.db, reviewer_job)
        state.db.update_job(reviewer_job, title='Revisar la entrega de interfaz', sent_at=1794830400, finished_at=1794830940, output_at=1794830940)
        job(state, 'working', status='running', title='Preparar paquete de instalación', sent_at=1794830400)
        job(state, 'blocked', status='blocked', title='Comprobar un destino', blocked_reason='Falta un dato del destino. Conserva este trabajo.')
        job(state, 'uncertain', status='uncertain', title='Conciliar el intento original')
        sched = schedule(state, active=False, title='Revisión semanal de evidencias')
        manager = RemoteMachineManager(state.cfg, transport=ClarificationBridge(),
            secret_provider=lambda _: b'x'*32, clock=lambda: 1794831000)
        remote_job = setup(manager)
        dispatch = InertDispatcher()
        app = create_app(state.cfg, state.db, dispatch, state.herdr, b'q'*32, remotes=manager,
                         clock=lambda: 1794831000)
        c = TestClient(app, client=('127.0.0.1', 5000))
        routes = {
            'Resumen': '/', 'Trabajo': '/tasks', 'Lista de trabajo': '/tasks?view=list',
            'Agenda': '/agenda', 'Proyectos': '/projects', 'Agentes': '/agents',
            'Nuevo encargo': '/jobs/new', 'Confirmar encargo': '/jobs/preview', 'Encargo y entrega': f'/jobs/{reviewer_job}',
            'Tarea': f"/tasks/{state.db.job(reviewer_job)['task_id']}",
            'Programaciones': '/schedules', 'Nueva programación': '/schedules/new',
            'Editar programación': f"/schedules/{sched['id']}/edit",
            'Clonar programación': f"/schedules/{sched['id']}/clone",
            'Programación': f"/schedules/{sched['id']}",
            'Mensajes': '/inbox', 'Entregas y revisiones': '/reviews',
            'Revisión IA': f'/jobs/{reviewer_job}/reviews', 'Evidencias': '/evidence',
            'Equipos': '/machines', 'Equipo': '/machines/machine',
            'Aclaración y trabajo remoto': '/machines/machine/jobs',
            'Conexiones': '/bridges', 'Sistema': '/operation',
            'Servicios': '/operation/services', 'Instalaciones': '/operation/deployments',
            'Ajustes': '/settings', 'Modelos': '/settings/models',
            'Límites': '/settings/review-limits', 'Acceso privado': '/settings/access',
            'Alcance': '/evolution',
        }
        manifest = []
        before = len(manager.transport.calls)
        for label, route in routes.items():
            r = (c.post('/jobs/preview', data=job_draft(c), headers=HDR) if route == '/jobs/preview' else c.get(route, headers=HDR))
            assert r.status_code == 200, (route, r.status_code)
            path = route.lstrip('/').split('?')[0]
            if '?' in route:
                path = path + '-list-preview'
            destination = out / path / 'index.html'
            destination.parent.mkdir(parents=True, exist_ok=True)
            text = r.text.replace('</head>', '<script src="/preview-only.js" defer></script></head>')
            text = text.replace('<main id="content" tabindex="-1">',
                '<main id="content" tabindex="-1"><div class="notice" role="note"><strong>Vista de prueba.</strong> Datos sintéticos, sin conexión a agentes. Los formularios no se envían.</div>')
            destination.write_text(text)
            manifest.append({'label': label, 'route': route, 'file': str(destination.relative_to(out)), 'status': r.status_code})
        external_root = Path(directory) / 'external'; external_root.mkdir()
        external_state = env.__wrapped__(external_root, patch)
        x = external.__wrapped__(external_state)
        # Configured mailbox metadata only. No clone/fetch/poll or channel tick.
        channels = {pid: RemoteGit(pid, str(external_root / ('mirror-' + pid)), 'origin',
            'git@github.com:example/synthetic-coordinator.git', 'coordination/' + pid + '-requests',
            'coordination/' + pid + '/requests.json', 'coordination/' + pid + '-results',
            'coordination/' + pid + '/results', 'local-primary', 'codex', 'native-thread', 'a' * 40,
            'application_tests', enabled=False) for pid in ('aio', 'sampleproject', 'design')}
        external_cfg = replace(x.cfg, remote_git_channels=channels)
        external_client = TestClient(create_app(external_cfg, external_state.db, x.d, external_state.herdr,
            b'q' * 32, remotes=x.m, clock=lambda: 1794831000), client=('127.0.0.1', 5000))
        external_data = external_draft(x)
        extra = [('Elegir ejecutor externo', '/jobs/new', external_client.get('/jobs/new', headers=HDR)),
                 ('Agentes externos y compatibilidad', '/agents', external_client.get('/agents', headers=HDR)),
                 ('Buzones configurados', '/bridges', external_client.get('/bridges', headers=HDR)),
                 ('Equipo local nativo', '/machines/local-primary', external_client.get('/machines/local-primary', headers=HDR)),
                 ('Preparar trabajo nativo', '/machines/local-primary/jobs', external_client.get('/machines/local-primary/jobs?target=aio%7Ccodex%7Cnative-thread', headers=HDR)),
                 ('Vista previa nativa', '/machines/local-primary/jobs/preview', external_client.post('/machines/local-primary/jobs/preview', data=external_data, headers=HDR)),
                 ('Vista previa programación nativa', '/external-schedule-preview', external_client.post('/machines/local-primary/jobs/preview', data={**external_data, 'delivery':'schedule', 'kind':'daily', 'times':'09:00, 17:30', 'start':'2028-01-01T08:00', 'weekdays':['0','2']}, headers=HDR))]
        for label, route, response in extra:
            assert response.status_code == 200, (route, response.status_code)
            destination = out / route.lstrip('/') / 'index.html'; destination.parent.mkdir(parents=True, exist_ok=True)
            text = response.text.replace('</head>', '<script src="/preview-only.js" defer></script></head>')
            text = text.replace('<main id="content" tabindex="-1">', '<main id="content" tabindex="-1"><div class="notice" role="note"><strong>Vista de prueba externa.</strong> Datos y buzones sintéticos; formularios inertes, sin conexión a agentes.</div>')
            destination.write_text(text)
            manifest = [item for item in manifest if item['route'] != route]
            manifest.append({'label':label, 'route':route, 'file':str(destination.relative_to(out)), 'status':response.status_code})
        assert not x.rpc.starts and not x.h.prompts and not x.d.wakes and not x.db.jobs()
        source = Path(__file__).resolve().parents[1] / 'orchestrator' / 'static'
        shutil.copytree(source, out / 'static', dirs_exist_ok=True)
        (out / 'preview-only.js').write_text("document.addEventListener('submit', event => { event.preventDefault(); alert('Vista sintética: no se envían formularios.'); }, true);\n")
        assert len(manager.transport.calls) == before and not dispatch.wakes and not dispatch.launches
        assert not state.herdr.prompts
        (out / 'PREVIEW_MANIFEST.json').write_text(json.dumps({'scope': 'Synthetic real-template rendering, not installed GUI acceptance', 'pages': manifest}, ensure_ascii=False, indent=2))
        links = ''.join(f'<li><a href="/{x["file"].removesuffix("index.html")}">{x["label"]}</a></li>' for x in manifest)
        (out / 'preview-routes.html').write_text('<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Rutas de prueba</title></head><body><h1>Rutas sintéticas de GUI</h1><ul>'+links+'</ul></body></html>')
        print(json.dumps({'pages': len(manifest), 'output': str(out), 'external_calls': 0}))


if __name__ == '__main__':
    main()
