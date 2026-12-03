"""Synthetic GUI evidence only; no SSH, services or agents."""
from pathlib import Path
from dataclasses import replace
import sys
import tempfile
import pytest
from test_remote_admin_ssh import profile, Remote
from test_remote_web_service import setup
from test_remote_web import fields
from test_orchestrator import env
from test_workspace import HDR

out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory() as t, pytest.MonkeyPatch.context() as patch:
    p=Path(t);e=env.__wrapped__(p,patch);c,m,b,d=setup(e)
    pages={'unconfigured':c.get('/machines/linux',headers=HDR)}
    m.cfg=replace(e.cfg,remote_admin={'linux':profile(p,address='linux.tailtest.ts.net')});m.admin.transport=Remote()
    old=m.admin.transport.call
    def call(p,r):
        result=old(p,r);result['bindings'][0]['agent_id']='a1';return result
    m.admin.transport.call=call
    page=c.get('/machines/linux',headers=HDR);pages['configured']=page
    form=fields(page,'/maintenance/prepare')
    page=c.post('/machines/linux/maintenance/prepare',data={**form,'action':'install','confirm_ssh':'yes'},headers=HDR)
    pages['prepared']=page
    record=m.admin.records('linux')[0];m.admin.transport.fail=True
    m.admin.apply('linux',record['id'],'a'*40,'b'*64,record['by'])
    pages['uncertain']=c.get('/machines/linux',headers=HDR)
    for name,page in pages.items():
        assert page.status_code==200
        (out/(name+'.html')).write_text(page.text)
    assert b.calls==[] and not d.launches and not e.herdr.prompts
