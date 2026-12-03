"""Bounded Codex pagination with synthetic history, no model or user session."""
from contextlib import contextmanager
from dataclasses import replace
import json
import threading
from types import SimpleNamespace

import pytest

from orchestrator import agent_inbox as ai
from orchestrator.db import DB


def turn(n, padding=0, status='completed'):
    return {'id':f'turn{n}', 'status':status, 'items':[
        {'id':f'm{n}', 'type':'agentMessage', 'text':f'answer {n}', 'phase':'final_answer'},
        {'id':f'tool{n}', 'type':'commandExecution', 'aggregatedOutput':'x' * padding}]}


def binding():
    return ai.Source(id='c1', project_id='demo', agent_id='agent1', assignment_id='job1',
                     kind='codex', enabled=True, thread_id='thread1', endpoint='ws://127.0.0.1:4500')


class History:
    def __init__(self, turns):
        self.turns, self.calls, self.sizes = turns, [], []
        self.bad_items = None
        self.fail_items = False
    def answer(self, request):
        self.calls.append(request)
        method, params = request['method'], request.get('params', {})
        assert method in ('initialize', 'initialized', 'thread/read', 'thread/turns/list', 'thread/items/list')
        if method == 'initialized': return None
        if method == 'initialize': result = {}
        elif method == 'thread/read': result = {'thread':{'id':'thread1'}}
        elif method == 'thread/turns/list':
            ordered = self.turns if params['sortDirection'] == 'asc' else list(reversed(self.turns))
            start = int(params.get('cursor', 'turn:0').split(':')[1])
            selected = ordered[start:start + params['limit']]
            result = {'data':selected, 'nextCursor':f'turn:{start + len(selected)}' if start + len(selected) < len(ordered) else None}
            if params['itemsView'] == 'notLoaded':
                result['data'] = [{k:v for k,v in row.items() if k != 'items'} for row in selected]
        else:
            if self.fail_items:
                return json.dumps({'id':request['id'], 'error':{'code':-32601, 'message':'PRIVATE BACKEND ERROR'}})
            items = next(t['items'] for t in self.turns if t['id'] == params['turnId'])
            items = items if params['sortDirection'] == 'asc' else list(reversed(items))
            start = int(params.get('cursor', 'item:0').split(':')[1])
            selected = items[start:start + params['limit']]
            result = {'data':[{'turnId':params['turnId'], 'item':item} for item in selected],
                      'nextCursor':f'item:{start + len(selected)}' if start + len(selected) < len(items) else None}
            if self.bad_items: result = self.bad_items(result, params)
        payload = json.dumps({'id':request['id'], 'result':result}, ensure_ascii=False)
        self.sizes.append((method, len(payload.encode()), params.get('limit')))
        return payload


class WS:
    def __init__(self, history): self.history, self.pending = history, []
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def send(self, value):
        response = self.history.answer(json.loads(value))
        if response is not None: self.pending.append(response)
    def recv(self, **kw): return self.pending.pop(0)


def box(tmp_path, history, source=None, reader=None):
    s = source or binding()
    cfg = SimpleNamespace(projects={'demo':SimpleNamespace(path=tmp_path)}, inbound_sources={'c1':s})
    return ai.Inbox(DB(tmp_path/'app.sqlite'), cfg, None,
                    codex=reader or ai.CodexReader(lambda *a, **k:WS(history)))


@contextmanager
def real_server(history, *, fragmented=False):
    from websockets.sync.server import serve
    from websockets.exceptions import ConnectionClosed
    def handler(ws):
        try:
            while True:
                payload = history.answer(json.loads(ws.recv(timeout=3)))
                if payload is not None:
                    ws.send([payload[:500_000], payload[500_000:]] if fragmented else payload)
        except ConnectionClosed: pass
    with serve(handler, '127.0.0.1', 0, compression=None) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield replace(binding(), endpoint='ws://127.0.0.1:'+str(server.socket.getsockname()[1]))
        finally:
            server.shutdown()
            worker.join(timeout=4)


def checkpoint(inbox):
    return json.loads(inbox.db.one('SELECT checkpoint FROM inbound_sources')['checkpoint'])


def retained(inbox):
    return inbox.db.rows('SELECT source_event_id,text FROM inbound_events ORDER BY id')


@pytest.mark.parametrize('fragmented', [False, True])
def test_real_1099623_byte_page_retries_same_cursor_retains_every_message(tmp_path, fragmented):
    history = History([turn(n, 21_700) for n in range(61)])
    # Build exactly the reported page size, rather than simulating a transport error.
    request = {'id':3, 'method':'thread/turns/list', 'params':{
        'threadId':'thread1', 'sortDirection':'asc', 'itemsView':'full', 'limit':50}}
    original = history.answer(request)
    history.turns[0]['items'][1]['aggregatedOutput'] += 'x' * (1_099_623 - len(original.encode()))
    assert len(history.answer(request).encode()) == 1_099_623
    history.calls.clear(); history.sizes.clear()
    with real_server(history, fragmented=fragmented) as source:
        inbox = box(tmp_path, history, source, ai.CodexReader())
        first = inbox.refresh('c1')
        assert first['status'] == 'MORE'
        assert checkpoint(inbox)['cursor'] == 'turn:25'
        requests = [r['params'] for r in history.calls if r['method'] == 'thread/turns/list']
        assert any(r['limit'] == 50 for r in requests) and any(r['limit'] == 25 for r in requests)
        assert all('cursor' not in r for r in requests)
        assert any(size > ai.MAX_BYTES for _,size,_ in history.sizes)
        # Restart DB/reader at the committed opaque cursor and catch all history.
        inbox = ai.Inbox(DB(inbox.db.path), inbox.cfg, None, codex=ai.CodexReader())
        for _ in range(4):
            assert inbox.refresh('c1')['status'] != 'UNKNOWN'
        rows = retained(inbox)
        assert len(rows) == 61 and len({r['source_event_id'] for r in rows}) == 61
        assert {r['text'] for r in rows} == {f'answer {n}' for n in range(61)}
        assert inbox.refresh('c1')['added'] == 0
        assert 'aggregatedOutput' not in str(rows)


def large_turn():
    row = turn(1)
    row['items'] = [{'id':f'm{n}', 'type':'agentMessage', 'text':f'answer {n} ' + 'word '*5_800,
                     'phase':'commentary'} for n in range(70)]
    return row


def test_large_single_turn_items_checkpoint_survives_restart_and_no_duplicates(tmp_path):
    history = History([large_turn(), turn(2)])
    inbox = box(tmp_path, history)
    result = inbox.refresh('c1')
    assert result['status'] == 'MORE'
    saved = checkpoint(inbox)
    assert saved['cursor'] is None
    assert saved['paging']['history']['scan']['cursor'] == 'item:25'
    assert len(retained(inbox)) == 26  # first 25 items plus newest-turn preview
    inbox = ai.Inbox(DB(inbox.db.path), inbox.cfg, None, codex=ai.CodexReader(lambda *a, **k:WS(history)))
    for _ in range(5): assert inbox.refresh('c1')['status'] != 'UNKNOWN'
    assert len(retained(inbox)) == 71
    assert checkpoint(inbox)['cursor'] == 'turn:1'
    assert inbox.refresh('c1')['added'] == 0


def test_oversized_latest_turn_uses_independent_item_cursor(tmp_path):
    history = History([turn(0), large_turn()])
    inbox = box(tmp_path, history)
    assert inbox.refresh('c1')['status'] == 'MORE'
    state = checkpoint(inbox)
    assert state['cursor'] == 'turn:1'
    assert state['paging']['latest']['scan']['cursor'] == 'item:25'
    for _ in range(7): assert inbox.refresh('c1')['status'] != 'UNKNOWN'
    rows = retained(inbox)
    assert len(rows) == 71 and len({r['source_event_id'] for r in rows}) == 71


def test_active_turn_finalization_restarts_scan_before_advancing(tmp_path):
    row = large_turn(); row['status'] = 'inProgress'
    history = History([row, turn(2)])
    inbox = box(tmp_path, history)
    assert inbox.refresh('c1')['status'] == 'MORE'
    assert checkpoint(inbox)['paging']['history']['scan']['cursor'] == 'item:25'
    history.turns[0]['status'] = 'completed'
    history.turns[0]['items'][0]['text'] = 'finished revision'
    history.turns[0]['items'][0]['phase'] = 'final_answer'
    history.calls.clear()
    assert inbox.refresh('c1')['status'] == 'MORE'
    item_calls = [r['params'] for r in history.calls if r['method'] == 'thread/items/list']
    assert 'cursor' not in item_calls[0]
    assert checkpoint(inbox)['cursor'] is None
    assert any(r['text'] == 'finished revision' for r in retained(inbox))


@pytest.mark.parametrize('failure', ['unsupported', 'oversized-item', 'wrong-turn', 'repeat-cursor', 'empty-page'])
def test_unrecoverable_items_preserve_checkpoint_events_and_report_safe_error(tmp_path, failure):
    history = History([large_turn()]); inbox = box(tmp_path, history)
    assert inbox.refresh('c1')['status'] == 'MORE'
    before, count = checkpoint(inbox), len(retained(inbox))
    if failure == 'unsupported': history.fail_items = True
    elif failure == 'oversized-item': history.turns[0]['items'][25]['text'] = 'x' * (ai.MAX_BYTES + 1)
    elif failure == 'wrong-turn': history.bad_items = lambda r,p:{**r, 'data':[{'turnId':'foreign','item':r['data'][0]['item']}]}
    elif failure == 'repeat-cursor': history.bad_items = lambda r,p:{**r, 'nextCursor':p['cursor']}
    else: history.bad_items = lambda r,p:{**r, 'data':[], 'nextCursor':'item:999'}
    result = inbox.refresh('c1')
    assert result['status'] == 'UNKNOWN' and result['added'] == 0
    assert checkpoint(inbox) == before and len(retained(inbox)) == count
    assert 'PRIVATE' not in result['error']
    history.fail_items = False; history.bad_items = None
    if failure == 'oversized-item': history.turns[0]['items'][25]['text'] = 'recovered'
    assert inbox.refresh('c1')['status'] != 'UNKNOWN'


def test_utf8_byte_limit_not_character_count_and_full_text_limit_still_enforced(tmp_path):
    history = History([turn(n) for n in range(2)])
    history.turns[0]['items'][1]['aggregatedOutput'] = '€' * 340_000
    inbox = box(tmp_path, history)
    assert inbox.refresh('c1')['status'] == 'MORE'  # the first, valid item is retained
    before, count = checkpoint(inbox), len(retained(inbox))
    assert inbox.refresh('c1')['status'] == 'UNKNOWN'  # the next indivisible item exceeds the byte bound
    assert checkpoint(inbox) == before and len(retained(inbox)) == count
    other = tmp_path/'text-limit'; other.mkdir()
    history.turns = [turn(1)]; history.turns[0]['items'][0]['text'] = 'x'*(ai.MAX_TEXT + 1)
    inbox = box(other, history)
    assert inbox.refresh('c1')['status'] == 'UNKNOWN'
    assert checkpoint(inbox) == {} and not retained(inbox)


def test_remote_close_1009_does_not_trigger_adaptive_retry():
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    history = History([turn(1)])
    class Closed(WS):
        def recv(self, **kw):
            if self.history.calls[-1]['method'] == 'thread/turns/list':
                raise ConnectionClosedError(Close(1009, 'untrusted'), Close(1009, 'untrusted'), True)
            return super().recv(**kw)
    with pytest.raises(ConnectionClosedError):
        ai.CodexReader(lambda *a, **k:Closed(history)).read(binding(), {})
    assert len([r for r in history.calls if r['method']=='initialize']) == 1
