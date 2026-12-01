"""OpenChatCut keep-alive relay against a fake OpenChatCut MCP endpoint."""

import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tgmcp_desk.core.ocut_relay import MCP_PATH, OcutRelay, parse_rpc


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeOcut:
    """Session-bound MCP server: like OpenChatCut, an edit belongs to one session id."""

    def __init__(self):
        self.sessions: set[str] = set()
        self.stale: set[str] = set()
        self.counter = 0
        self.hosts: list[str] = []
        self.auths: list[str | None] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                fake.hosts.append(self.headers.get("Host"))
                fake.auths.append(self.headers.get("Authorization"))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                msg = json.loads(body)
                if msg.get("method") == "initialize":
                    fake.counter += 1
                    sid = f"S{fake.counter}"
                    fake.sessions.add(sid)
                    out = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "protocolVersion": "2025-06-18",
                                "serverInfo": {"name": "fake-ocut"},
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", sid)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                sid = self.headers.get("Mcp-Session-Id")
                params = msg.get("params") or {}
                if params.get("name") == "target_project" and sid in fake.stale:
                    text = json.dumps(
                        {
                            "outcome": "stale",
                            "message": "open in a browser editor. Start a new MCP session",
                        }
                    )
                    out = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "isError": True,
                                "content": [{"type": "text", "text": text}],
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                if sid not in fake.sessions:
                    err = b'{"error":"Session not found"}'
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if "id" not in msg:  # notification
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                # Streamed SSE reply, chunked like a real Node server.
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (
                    {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}},
                    {"jsonrpc": "2.0", "id": msg["id"], "result": {"sid": sid}},
                ):
                    data = f"event: message\ndata: {json.dumps(part)}\n\n".encode()
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")

            def do_GET(self):
                out = b"hello"
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.port = free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def env():
    fake = FakeOcut()
    lines: list[str] = []
    relay = OcutRelay(free_port(), f"http://127.0.0.1:{fake.port}", log=lines.append)
    relay.start()
    yield fake, relay, lines
    relay.stop()
    fake.close()


def call(port, body, headers=None, method="POST", path=MCP_PATH):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    h.update(headers or {})
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    out = r.read()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, out


def init(port, rid=1):
    return call(
        port,
        {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {"Authorization": "Bearer tok"},
    )


def tool(port, rid, sid="whatever"):
    status, headers, out = call(
        port,
        {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "read_timeline"}},
        {"Authorization": "Bearer tok", "Mcp-Session-Id": sid},
    )
    msgs = parse_rpc(out, headers.get("content-type"))
    return status, headers, [m for m in msgs if m.get("id") == rid]


def test_two_gateway_transports_share_one_upstream_session(env):
    fake, relay, _ = env
    s1, h1, b1 = init(relay.listen_port, 1)
    assert s1 == 200 and h1["mcp-session-id"] == "S1"
    assert json.loads(b1)["result"]["serverInfo"]["name"] == "fake-ocut"
    # The gateway closes its transport and opens a new one for the next call.
    assert call(relay.listen_port, None, method="DELETE")[0] == 200
    s2, h2, _ = init(relay.listen_port, 7)
    assert h2["mcp-session-id"] == "S1"
    status, headers, msgs = tool(relay.listen_port, 2, sid="gateway-made-this-up")
    assert status == 200 and msgs[0]["result"]["sid"] == "S1"
    assert headers["mcp-session-id"] == "S1"
    assert fake.counter == 1
    assert set(fake.hosts) == {f"localhost:{fake.port}"}
    assert set(fake.auths) == {"Bearer tok"}
    assert relay.stats["calls"] == 1 and relay.stats["last_call"] == "read_timeline"


def test_initialized_notification_is_swallowed(env):
    _, relay, _ = env
    status, _, _ = call(
        relay.listen_port, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert status == 202


def test_get_stream_not_offered(env):
    _, relay, _ = env
    assert call(relay.listen_port, None, method="GET")[0] == 405


def test_reinitializes_after_openchatcut_restart(env):
    fake, relay, lines = env
    tool(relay.listen_port, 1)
    fake.sessions.clear()  # OpenChatCut restarted and forgot every session
    status, _, msgs = tool(relay.listen_port, 2)
    assert status == 200 and msgs[0]["result"]["sid"] == "S2"
    assert any("重新握手" in line for line in lines)


def test_other_paths_pass_through(env):
    _, relay, _ = env
    status, _, out = call(relay.listen_port, None, method="GET", path="/health")
    assert status == 200 and out == b"hello"


def test_upstream_down_reports_502():
    lines = []
    relay = OcutRelay(free_port(), f"http://127.0.0.1:{free_port()}", log=lines.append)
    relay.start()
    try:
        status, _, out = tool(relay.listen_port, 1)
        assert status == 502
        assert relay.stats["last_error"]
    finally:
        relay.stop()


def test_port_in_use_raises():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        relay = OcutRelay(s.getsockname()[1], "http://127.0.0.1:9")
        with pytest.raises(OSError):
            relay.start()
        assert not relay.running


def test_monitor_tracks_upstream(env):
    fake, relay, _ = env
    deadline = time.time() + 5
    while relay.stats["upstream_online"] is None and time.time() < deadline:
        time.sleep(0.05)
    assert relay.stats["upstream_online"] is True
    snap = relay.snapshot()
    assert snap["running"] is True


def test_parse_rpc_json_and_sse():
    assert parse_rpc(b'{"id":1}', "application/json") == [{"id": 1}]
    sse = b'event: message\ndata: {"id":2}\n\ndata: {"id":3}\n\n'
    assert parse_rpc(sse, "text/event-stream") == [{"id": 2}, {"id": 3}]
    assert parse_rpc(b"nope", "application/json") == []


def test_target_project_stale_starts_new_session(env):
    fake, relay, lines = env
    tool(relay.listen_port, 1)
    fake.stale.add("S1")  # offline binding taken over by the browser editor
    status, headers, out = call(
        relay.listen_port,
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "target_project"}},
    )
    msgs = [m for m in parse_rpc(out, headers.get("content-type")) if m.get("id") == 5]
    assert status == 200 and msgs[0]["result"]["sid"] == "S2"
    assert headers["mcp-session-id"] == "S2"
    assert any("编辑器打开" in line for line in lines)
