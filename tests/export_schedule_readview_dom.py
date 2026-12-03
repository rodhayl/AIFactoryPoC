"""Export synthetic HTTP pages for schedule read-view DOM checks."""
from pathlib import Path
import json,sys,tempfile
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from test_orchestrator import env
from test_workspace import client, HDR
from test_schedule_readview import corrupt

def main():
    out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aio-readview-') as d, pytest.MonkeyPatch.context() as patch:
        state=env.__wrapped__(Path(d),patch);bad,good=corrupt(state,'[]');c,dispatch=client(state)
        before=list(state.db.conn().iterdump())
        pages={'list':'/schedules','board':'/tasks','agenda':'/agenda','home':'/',
               'detail':f"/schedules/{bad['id']}",'edit':f"/schedules/{bad['id']}/edit"}
        for name,path in pages.items():
            res=c.get(path,headers=HDR);assert res.status_code==(409 if name=='edit' else 200)
            (out/(name+'.html')).write_text(res.text)
        assert list(state.db.conn().iterdump())==before and not dispatch.wakes and not state.herdr.prompts
        (out/'identity.json').write_text(json.dumps({'bad':bad['id'],'good':good['id']}))

if __name__=='__main__': main()
