"""Adversarial storage/transport latency must not determine happy-path test outcome."""
import time
import pytest
from orchestrator import engine as engine_mod
from test_orchestrator import env, run_happy_capture


@pytest.mark.parametrize('delay_s',[0.04,0.12])
def test_happy_capture_survives_storage_latency_above_old_30ms_budget(env,monkeypatch,delay_s):
    original=env.engine._set
    def slow(jid,**fields):
        if fields.get('status_detail','').startswith('Recibo o cierre registrado'):
            time.sleep(delay_s)
        return original(jid,**fields)
    env.engine._set=slow
    original_time=time.monotonic
    job,capture=run_happy_capture(env,monkeypatch)
    assert capture['state']=='settled' and job['output_text']
    assert time.monotonic is original_time and engine_mod.time is not time


def test_happy_capture_survives_slow_terminal_read_without_changing_global_clock(env,monkeypatch):
    original=env.herdr.agent_read;original_time=time.monotonic
    def slow(*args,**kwargs):
        time.sleep(0.04)
        return original(*args,**kwargs)
    env.herdr.agent_read=slow
    run_happy_capture(env,monkeypatch)
    assert time.monotonic is original_time


def test_default_production_capture_limits_are_not_test_constants():
    assert engine_mod.FINAL_OUTPUT_WAIT_S==20.0
    assert engine_mod.FINAL_OUTPUT_QUIET_S==1.0
