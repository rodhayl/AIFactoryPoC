import hashlib
import hmac
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from orchestrator.remote_machines import (BridgeTransport, RemoteMachineError, RemoteMachineManager,
                                         RemoteMachineStore, SCHEMA, canonical, validate_address)


class FakeBridge:
    def __init__(self):
        self.calls = []
        self.drop = False
        self.wrong_identity = False
        self.backend = "herdr"
        self.sequence = 1
        self.state = "succeeded"

    def call(self,machine,request,secret):
        self.calls.append(request)
        if self.drop:
            raise RemoteMachineError("transport","Respuesta perdida")
        op=request["operation"]
        if op == "capabilities":
            value={"protocol":SCHEMA,"projects":[{"project_id":request["project_id"],"agents":[{
                "agent_id":"worker","thread_id":"123abc-thread","backend":self.backend,"operations":["dispatch","status","results"],"dispatch_enabled":True}]}]}
        elif op == "dispatch":
            value={"dispatch_id":request["command_id"],"delivered":True}
        else:
            content="Salida real vinculada de la prueba"
            value={"dispatch_id":request["payload"]["dispatch_id"],"technical_status":self.state,"summary":"Resultado retenido",
                   "receipt_id":"receipt-"+str(self.sequence),"sequence":self.sequence,"evidence":[{"id":"result-1","kind":"result","sha256":hashlib.sha256(content.encode()).hexdigest(),"content":content}],"control":None}
        answer={k:request[k] for k in ("schema","authority_id","machine_id","project_id","agent_id","thread_id","command_id","operation")}
        answer.update(status="ok",result=value)
        if self.wrong_identity:
            answer["project_id"]="other"
        return answer


@pytest.fixture
def manager(tmp_path):
    cfg=SimpleNamespace(data_dir=tmp_path,public_origin="https://hub.tail123.ts.net:9443",prepare_tickets=False)
    return RemoteMachineManager(cfg,transport=FakeBridge(),secret_provider=lambda mid:b"x"*32,clock=lambda:1000)


def test_polling_keeps_wal_files_until_service_shutdown(manager, tmp_path):
    with manager.keep_wal_open():
        register(manager)
        paths = [tmp_path / (name + suffix) for name in ("remote-machines.sqlite", "remote-closure.sqlite")
                 for suffix in ("-wal", "-shm")]
        def poll(_):
            assert manager.store.machine("machine")["id"] == "machine"
            assert manager._closures().get("absent", missing_ok=True) is None
            return [p.stat().st_ino for p in paths]

        expected = poll(0)
        with ThreadPoolExecutor(max_workers=4) as workers:
            assert all(result == expected for result in workers.map(poll, range(32)))
        for connect in (manager.store.connect, manager._closures()._connection):
            with connect() as c:
                assert c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    assert all(not p.exists() for p in paths)
    assert manager.store.machine("machine")["id"] == "machine"


def register(manager,mid="machine"):
    return manager.register({"id":mid,"label":"Mi VM","address":"worker.tail123.ts.net","projects":["demo"],"agents":{"demo":["worker"]}},"register-key-0000"+mid,"owner")


def ready(manager):
    m=register(manager)
    m=manager.verify(m["id"],m["revision"],"owner","verify-key-00000001")
    return manager.action(m["id"],"activate",m["revision"],"activate-key-00001","owner")


def job_payload(**updates):
    return {"project_id":"demo","agent_id":"worker","thread_id":"123abc-thread","title":"Prueba","instructions":"Haz la prueba", "criteria":["Evidencia verificable"],**updates}


@pytest.mark.parametrize("address",["100.64.1.2","100.127.255.254","fd7a:115c:a1e0::123","worker","worker.tail123.ts.net"])
def test_private_addresses(address):
    assert validate_address(address)==address


@pytest.mark.parametrize("address",["127.0.0.1","192.168.1.2","8.8.8.8","169.254.169.254","https://worker.ts.net","worker.evil.org","-oProxyCommand=bad","worker;touch /tmp/x","worker.ts.net/x","localhost","ts.net",""])
def test_non_tailscale_and_shell_inputs_rejected(address):
    with pytest.raises(RemoteMachineError): validate_address(address)


def test_register_no_io_and_enrollment_is_only_supported_command(manager):
    m=register(manager)
    assert m["status"]=="unpaired" and not manager.transport.calls
    assert "./scripts/remote-bridgectl enroll" in m["enrollment"]["manual_command"]
    assert "BatchMode=yes" in m["enrollment"]["ssh_command"]
    assert "--guided --install-service" in m["enrollment"]["manual_command"]
    assert "--apply" not in m["enrollment"]["manual_command"]
    assert manager.get_machine(m["id"])["revision"]==1
    assert not manager.transport.calls
    assert "xxxxxxxx" not in json.dumps(m)


def test_registration_dedup_conflict_and_secrets_never_admitted(manager):
    one=register(manager)
    assert register(manager)==one
    with pytest.raises(RemoteMachineError,match="diferentes"):
        manager.register({"id":"other","address":"worker","projects":["demo"]},"register-key-0000machine","owner")
    with pytest.raises(RemoteMachineError,match="claves"):
        manager.register({"id":"other","secret":"secret"},"another-key-000000","owner")


def test_key_references_do_not_collide(manager):
    assert manager.key_environment("a-b")!=manager.key_environment("a_b")
    assert manager.key_environment("abc")!=manager.key_environment("ABC")


def test_probe_is_not_activation_and_replay_has_no_io(manager):
    m=register(manager)
    one=manager.verify(m["id"],1,"owner","verify-key-00000001")
    assert one["status"]=="probed"
    assert manager.verify(m["id"],1,"owner","verify-key-00000001")==one
    assert len(manager.transport.calls)==1
    with pytest.raises(RemoteMachineError,match="habilitada"):
        manager.dispatch(m["id"],job_payload(),"dispatch-key-00001","owner")


def test_probe_wrong_identity_leaves_error_not_old_success(manager):
    m=ready(manager)
    manager.transport.wrong_identity=True
    m=manager.verify(m["id"],m["revision"],"owner","verify-key-00000002")
    assert m["status"]=="error" and not m["capabilities"]
    assert "otra" in m["last_error"]


def test_scope_changes_invalidate_observations_and_revision(manager):
    m=ready(manager)
    old=m["revision"]
    m=manager.configure(m["id"],{"projects":["other"],"agents":{"other":["worker"]}},old,"owner","config-key-000001")
    assert m["status"]=="unpaired" and not m["capabilities"]
    with pytest.raises(RemoteMachineError,match="cambió"):
        manager.action(m["id"],"disable",old,"disable-key-00001","owner")


def test_pause_disable_and_plans_preserve_history_without_network(manager):
    m=ready(manager)
    before=len(manager.transport.calls)
    m=manager.action(m["id"],"pause",m["revision"],"pause-key-00000001","owner")
    m=manager.action(m["id"],"prepare_uninstall",m["revision"],"plan-key-000000001","owner")
    assert not m["last_plan"]["applied"] and m["status"]=="paused"
    assert "lifecycle --config" in m["last_plan"]["manual_command"]
    assert "--apply" not in m["last_plan"]["manual_command"]
    assert len(manager.transport.calls)==before
    m=manager.action(m["id"],"disable",m["revision"],"disable-key-00001","owner")
    assert m["status"]=="disabled" and len(m["history"])==6
    m=manager.verify(m["id"],m["revision"],"owner","verify-key-00000003")
    assert m["status"]=="probed"  # explicit recovery, never implicit activation


@pytest.mark.parametrize("update",[{"project_id":"other"},{"agent_id":"other"},{"thread_id":"wrong-thread"}])
def test_dispatch_requires_complete_observed_authorized_binding(manager,update):
    ready(manager)
    before=len(manager.transport.calls)
    with pytest.raises(RemoteMachineError):
        manager.dispatch("machine",job_payload(**update),"dispatch-key-00001","owner")
    assert len(manager.transport.calls)==before


def test_dispatch_replays_exactly_once_under_concurrency(manager):
    ready(manager)
    with ThreadPoolExecutor(4) as pool:
        jobs=list(pool.map(lambda _:manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner"),range(4)))
    assert len({x["id"] for x in jobs})==1
    assert len([x for x in manager.transport.calls if x["operation"]=="dispatch"])==1
    with pytest.raises(RemoteMachineError,match="otro encargo"):
        manager.dispatch("machine",job_payload(title="Otro"),"dispatch-key-00001","owner")


def test_lost_dispatch_response_recovered_without_resend_or_new_identity(manager):
    ready(manager)
    manager.transport.drop=True
    job=manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner")
    assert job["status"]=="unknown"
    manager.transport.drop=False
    recovered=RemoteMachineManager(manager.cfg,transport=manager.transport,secret_provider=lambda mid:b"x"*32,clock=lambda:1100)
    result=recovered.refresh_job("machine",job["id"],"owner")
    assert result["status"]=="succeeded"
    assert len([x for x in manager.transport.calls if x["operation"]=="dispatch"])==1
    assert not recovered._closures().dependencies_ready([job["id"]],"demo")


def test_accepted_evidence_gates_dependencies_not_technical_success(manager):
    ready(manager)
    first=manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner")
    manager.refresh_job("machine",first["id"],"owner")
    with pytest.raises(RemoteMachineError,match="dependencias"):
        manager.dispatch("machine",job_payload(dependencies=[first["id"]]),"dispatch-key-00002","owner")
    closure=manager._closures().get(first["id"])
    manager.accept_job("machine",first["id"],closure["revision"],"owner","He comprobado la salida retenida")
    second=manager.dispatch("machine",job_payload(dependencies=[first["id"]]),"dispatch-key-00002","owner")
    assert second["status"]=="sent"
    assert not manager._closures().dependencies_ready([first["id"]],"other")


def test_results_wrong_identity_and_hash_do_not_update_closure(manager):
    ready(manager)
    first=manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner")
    manager.transport.wrong_identity=True
    result=manager.refresh_job("machine",first["id"],"owner")
    assert result["last_error"] and result["status"]=="sent"
    assert not manager._closures().get(first["id"])["can_accept"]


def test_passive_read_recovery_uses_existing_command_never_dispatch(manager):
    ready(manager)
    first=manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner")
    manager.clock=lambda:1061
    manager.refresh_due()
    assert len([x for x in manager.transport.calls if x["operation"]=="dispatch"])==1
    assert manager.store.job(first["id"])["status"]=="succeeded"
    count=len(manager.transport.calls)
    manager.refresh_due()
    assert len(manager.transport.calls)==count


def test_disabled_machine_stops_background_reads_but_keeps_evidence(manager):
    m=ready(manager)
    first=manager.dispatch("machine",job_payload(),"dispatch-key-00001","owner")
    m=manager.action("machine","disable",m["revision"],"disable-key-00001","owner")
    count=len(manager.transport.calls)
    manager.clock=lambda:1061
    manager.refresh_due()
    assert len(manager.transport.calls)==count
    assert manager.store.job(first["id"])["identity"]["machine_id"]=="machine"


def test_https_transport_signs_and_verifies_without_proxy_or_redirect():
    key=b"z"*32
    seen=[]
    envelope={"schema":SCHEMA,"authority_id":"authority","machine_id":"vm","project_id":"demo","agent_id":"","thread_id":"","command_id":"cmd-1","idempotency_key":"cmd-1","operation":"capabilities","payload":{}}
    def handler(request):
        seen.append(request)
        ts,nonce=request.headers["X-AIO-Timestamp"],request.headers["X-AIO-Nonce"]
        expected=hmac.new(key,b"request\n"+ts.encode()+b"\n"+nonce.encode()+b"\nPOST\n/v1/bridge\n"+request.content,hashlib.sha256).hexdigest()
        assert request.headers["X-AIO-Signature"]==expected
        reply={k:envelope[k] for k in ("schema","authority_id","machine_id","project_id","agent_id","thread_id","command_id","operation")}
        reply.update(status="ok",result={})
        raw=canonical(reply)
        sig=hmac.new(key,b"response\n"+ts.encode()+b"\n"+nonce.encode()+b"\n"+raw,hashlib.sha256).hexdigest()
        return httpx.Response(200,content=raw,headers={"X-AIO-Signature":sig})
    client=httpx.Client(transport=httpx.MockTransport(handler))
    resolver=lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,"",("100.64.1.2",9444))]
    transport=BridgeTransport(client=client,resolver=resolver)
    assert transport.call({"address":"vm.tail123.ts.net","port":9444},envelope,key)["status"]=="ok"
    assert len(seen)==1


def test_transport_public_dns_rejected_before_any_request():
    seen=[]
    client=httpx.Client(transport=httpx.MockTransport(lambda r:seen.append(r)))
    resolver=lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,6,"",("8.8.8.8",9444))]
    with pytest.raises(RemoteMachineError,match="exclusivamente"):
        BridgeTransport(client=client,resolver=resolver).call({"address":"vm.tail123.ts.net","port":9444},{},b"x"*32)
    assert not seen
