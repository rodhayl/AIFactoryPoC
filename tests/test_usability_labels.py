"""Labels distinguish saved task versions, reported receipts and shadow evaluation."""
import json
import pytest

from test_orchestrator import env
from test_workspace import client, HDR, job, accepted


@pytest.mark.parametrize('page', ['job','task','board','evidence'])
def test_technical_receipt_does_not_claim_delivery_acceptance(env,page):
    j=job(env,'receipt-label',status='succeeded',result_json=accepted())
    paths={'job':f"/jobs/{j['id']}",'task':f"/tasks/{j['task_id']}",'board':'/tasks?view=board','evidence':'/evidence'}
    c,dispatch=client(env)
    before=list(env.db.conn().iterdump())
    response=c.get(paths[page],headers=HDR)
    assert response.status_code==200
    assert 'aceptación' in response.text or 'no aceptada por el revisor' in response.text
    assert 'Resultado y criterios aceptados' not in response.text
    assert 'Resultado aceptado' not in response.text
    assert 'comprobación técnica' in response.text.lower() or 'Éxito técnico' in response.text
    assert list(env.db.conn().iterdump())==before and not dispatch.launches and not dispatch.wakes


def test_unknown_receipt_criterion_not_rendered_as_declared_failure(env):
    j=job(env,'absent-criterion',status='needs_decision',result_json=json.dumps({'ok':False,'data':{'summary':'Synthetic receipt','criteria':[]}}))
    c,_=client(env)
    response=c.get(f"/jobs/{j['id']}",headers=HDR)
    assert response.status_code==200 and 'sin declaración' in response.text
    assert 'Según el agente' in response.text
    assert 'versión de tarea 1' in response.text
    assert 'no los archivos ni su aceptación' in response.text


@pytest.mark.parametrize('page',['job','board','home'])
def test_shared_state_next_explanation_is_escaped_and_read_only(env,page):
    j=job(env,'step',status='blocked',blocked_reason='<script>untrusted</script>')
    c,dispatch=client(env)
    paths={'job':f"/jobs/{j['id']}",'board':'/tasks?view=board','home':'/'}
    before=list(env.db.conn().iterdump())
    r=c.get(paths[page],headers=HDR)
    assert r.status_code==200
    if page == 'home':
        assert 'class="reason"' in r.text and 'class="next"' in r.text
        assert 'El trabajo tiene un fallo o bloqueo registrado' in r.text
        assert 'Abre el motivo registrado y las acciones disponibles.' in r.text
    else:
        assert 'data-component="state-next"' in r.text
        assert 'Siguiente paso:' in r.text and 'Estado registrado:' in r.text
    assert '&lt;script&gt;untrusted&lt;/script&gt;' in r.text and '<script>untrusted</script>' not in r.text
    if page=='job': assert 'id="wait-explanation"' in r.text
    elif page == 'home': assert f'/jobs/{j["id"]}' in r.text
    else: assert f'/jobs/{j["id"]}#wait-explanation' in r.text
    assert list(env.db.conn().iterdump())==before and not dispatch.launches and not dispatch.wakes


def test_task_version_label_does_not_suggest_model_review(env):
    j=job(env,'version',status='queued')
    c,_=client(env)
    task=c.get(f"/tasks/{j['task_id']}",headers=HDR)
    review=c.get(f"/jobs/{j['id']}/reviews",headers=HDR)
    assert task.status_code==review.status_code==200
    assert 'versión de tarea 1' in task.text and 'Versión de tarea usada' in task.text
    assert 'versión evaluada 1' in review.text and 'no acepta la entrega' in review.text
