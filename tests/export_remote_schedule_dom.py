"""Synthetic real-service editor pages; no sockets or agent effects."""
from pathlib import Path
import sys,tempfile
import pytest
from test_orchestrator import env
from test_remote_schedule_edit_web import create,editor_fields,edit_url,clone_url
from test_workspace import HDR


def main():
    out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='remote-editor-dom-') as tmp,pytest.MonkeyPatch.context() as mp:
        e=env.__wrapped__(Path(tmp),mp)
        c,m,t,d,source=create(e,kind='daily')
        page=c.get(edit_url(source),headers=HDR)
        pages={'edit':page,'clone':c.get(clone_url(source),headers=HDR)}
        data=editor_fields(page,source,title='Borrador conservado',interval_n='0',kind='interval')
        pages['invalid']=c.post(edit_url(source),data=data,headers=HDR)
        m.schedule_action('linux',source['id'],'pause',source['revision'],'fixture')
        data=editor_fields(page,source,title='Borrador en conflicto')
        pages['stale']=c.post(edit_url(source),data=data,headers=HDR)
        assert len(t.calls)==1 and not e.db.jobs()
        for name,p in pages.items():
            assert p.status_code in (200,400,409)
            (out/(name+'.html')).write_text(p.text)
        print('4 synthetic remote editor pages exported, zero dispatches')

if __name__=='__main__':main()
