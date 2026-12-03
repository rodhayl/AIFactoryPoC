"""Focused candidate review; no sockets, endpoints, database or live RPC."""
from contextlib import contextmanager
import json
import threading
from types import SimpleNamespace

import pytest
import websockets
from websockets.exceptions import ConnectionClosedError, PayloadTooBig, TooManyFragments
from websockets.frames import Frame, Opcode
from websockets.protocol import CLIENT, Protocol
from websockets.sync.connection import Connection
from websockets.sync.messages import Assembler, MAX_FRAGMENTS
from orchestrator.agent_inbox import MAX_BYTES
from orchestrator.native_executor import NativeRPC, NativeTransportError

assert websockets.__version__ == "17.4"

@pytest.fixture(autouse=True)
def forbid_socket_operations(monkeypatch):
    # Import the client before replacing socket.socket; no connection is made.
    from websockets.sync import client
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError("Socket operations forbidden in offline causal test")
    for name in ("socket", "socketpair", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, forbidden)

def fragment_count_failure():
    # A complete valid JSON reply, padded with legal whitespace, below 1 MB.
    body = b'{"id":4,"result":{"data":[],"nextCursor":null}}' + b' ' * 4200
    assert len(body) > MAX_FRAGMENTS and len(body) < MAX_BYTES
    json.loads(body)
    protocol = Protocol(CLIENT, max_size=MAX_BYTES)
    assembler = Assembler()
    for i, byte in enumerate(body):
        frame = Frame(Opcode.TEXT if i == 0 else Opcode.CONT, bytes([byte]),
                      fin=i == len(body)-1)
        protocol.receive_data(frame.serialize(mask=False))
        for event in protocol.events_received():
            assembler.put(event)
    assert protocol.parser_exc is None  # No PayloadTooBig / protocol failure.
    # Exercise the actual Connection.recv exception path without its socket-
    # allocating constructor or background thread. Only IO teardown is inert.
    conn = object.__new__(Connection)
    conn.protocol = protocol
    conn.protocol_mutex = threading.Lock()
    conn.connection_exc = None
    conn.recv_messages = assembler
    conn.recv_events_thread = SimpleNamespace(join=lambda: None)
    @contextmanager
    def finish_locally():
        yield
        protocol.receive_eof()
    conn.send_context = finish_locally
    with pytest.raises(ConnectionClosedError) as caught:
        conn.recv(timeout=1)
    error = caught.value
    assert isinstance(error.__cause__, TooManyFragments)
    assert not isinstance(error.__cause__, PayloadTooBig)
    assert int(error.sent.code) == 1009 and error.rcvd is None
    return error, len(body)

def payload_failure():
    protocol = Protocol(CLIENT, max_size=MAX_BYTES)
    protocol.receive_data(Frame(Opcode.TEXT, b"x"*(MAX_BYTES+1)).serialize(mask=False))
    protocol.receive_eof()
    error = protocol.close_exc
    assert isinstance(error.__cause__, PayloadTooBig)
    return error

class MemoryPages:
    def __init__(self, error):
        self.error = error
        self.connections = 0
        self.sent = []
        self.current = None
    def connect(self, uri, **options):
        self.connections += 1
        assert options["sock"] is None and options["max_size"] == MAX_BYTES
        return self
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def send(self, body):
        self.current = json.loads(body)
        self.sent.append(self.current)
    def recv(self, **kwargs):
        q = self.current
        if q["method"] == "initialize":
            result = {}
        elif q["method"] == "thread/read":
            result = {"thread": {"id": "fixture-thread", "cwd": "/fixture"}}
        elif q["method"] == "thread/turns/list":
            result = {"data": [{"id": "fixture-turn", "status": "completed"}], "nextCursor": None}
        elif q["method"] == "thread/items/list":
            if q["params"]["limit"] == 50:
                raise self.error
            result = {"data": [], "nextCursor": None}
        else:
            raise AssertionError("Unexpected method")
        return json.dumps({"id": q["id"], "result": result})

def test_local_fragment_count_limit_is_not_byte_overflow_and_never_adapts():
    error, body_bytes = fragment_count_failure()
    pages = MemoryPages(error)
    try:
        NativeRPC("ws://127.0.0.1:1", connector=pages.connect).turn(
            "fixture-thread", "/fixture", "fixture-turn")
    except NativeTransportError as caught:
        assert caught.diagnostic["cause"] == "websocket"
    else:
        pytest.fail("TooManyFragments was incorrectly recovered as local byte overflow")
    assert pages.connections == 1
    assert not any(q["method"] == "turn/start" for q in pages.sent)

def test_real_local_payload_overflow_remains_recoverable():
    pages = MemoryPages(payload_failure())
    value = NativeRPC("ws://127.0.0.1:1", connector=pages.connect).turn(
        "fixture-thread", "/fixture", "fixture-turn")
    assert value == {"id": "fixture-turn", "status": "completed", "items": []}
    assert pages.connections == 2
    assert not any(q["method"] == "turn/start" for q in pages.sent)

