"""OpenChatCut MCP keep-alive relay.

OpenChatCut binds an edit session to one MCP transport (``Mcp-Session-Id``).
Remote MCP gateways such as the Cloudflare MCP portal open a new transport for
every call, so a multi-step edit fails with "edit session does not belong to
this MCP transport". This relay sits between the gateway and OpenChatCut's
local MCP endpoint, keeps one upstream session of its own and funnels every
incoming request into it:

* ``initialize`` is answered from the cached upstream handshake;
* ``notifications/initialized`` and ``DELETE`` are swallowed (202 / 200);
* every other POST is forwarded with the shared session id, streaming the
  reply (JSON or SSE) back unchanged;
* when OpenChatCut forgets the session (restart), the relay handshakes again
  and retries the request once.

Pure standard library, no Qt, so it can be unit tested and runs in a thread.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import socketserver
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MCP_PATH = "/api/external-mcp/mcp"
DEFAULT_PROTOCOL = "2025-06-18"
INIT_ID = "keepalive-init"
# OpenChatCut's target_project error when a browser took the project over an offline binding.
STALE_HINT = b"Start a new MCP session"
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "content-length",
    "host",
}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second program bind a port that is already in use,
    # which would hide a clash with an old relay; ask for exclusive use instead.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Skip HTTPServer.server_bind: its reverse DNS lookup can stall on Windows.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def parse_rpc(body: bytes, content_type: str | None) -> list[dict]:
    """JSON-RPC messages in a JSON or SSE response body."""
    text = body.decode("utf-8", "replace")
    if "text/event-stream" in (content_type or ""):
        out = []
        for block in re.split(r"\r?\n\r?\n", text):
            data = "\n".join(
                line[5:].strip() for line in block.splitlines() if line.startswith("data:")
            )
            if data:
                try:
                    out.append(json.loads(data))
                except ValueError:
                    pass
        return out
    try:
        j = json.loads(text)
    except ValueError:
        return []
    return j if isinstance(j, list) else [j]


class UpstreamSession:
    __slots__ = ("sid", "init_result", "protocol")

    def __init__(self, sid: str, init_result: dict | None, protocol: str):
        self.sid = sid
        self.init_result = init_result
        self.protocol = protocol


class OcutRelay:
    """Threaded HTTP relay. ``start()`` raises ``OSError`` when the port is taken."""

    def __init__(
        self,
        listen_port: int = 5198,
        upstream: str = "http://127.0.0.1:5199",
        log: Callable[[str], None] | None = None,
        upstream_host: str | None = None,
        timeout: float = 600.0,
    ):
        u = urlsplit(upstream)
        self.listen_port = int(listen_port)
        self.up_host = u.hostname or "127.0.0.1"
        self.up_port = u.port or 80
        # OpenChatCut checks the Host header; the Cloudflare tunnel sends localhost:<port>.
        self.host_header = upstream_host or f"localhost:{self.up_port}"
        self.timeout = timeout
        self._log = log or (lambda line: None)
        self._lock = threading.Lock()
        self._session: UpstreamSession | None = None
        self._server: ThreadingHTTPServer | None = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self.stats = {
            "started_at": None,
            "calls": 0,
            "last_call": None,
            "last_call_at": None,
            "last_error": None,
            "last_error_at": None,
            "upstream_online": None,
        }

    # ----- lifecycle -----
    def log(self, msg: str) -> None:
        self._log(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}")

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def session_id(self) -> str | None:
        s = self._session
        return s.sid if s else None

    def start(self) -> None:
        if self._server:
            return
        relay = self

        class Handler(_Handler):
            pass

        Handler.relay = relay
        server = _Server(("127.0.0.1", self.listen_port), Handler)
        self._server = server
        self._stop = stop = threading.Event()
        self.stats["started_at"] = time.time()
        t = threading.Thread(target=server.serve_forever, name="ocut-relay", daemon=True)
        t.start()
        m = threading.Thread(
            target=self._monitor, args=(stop,), name="ocut-relay-monitor", daemon=True
        )
        m.start()
        self._threads = [t, m]
        self.log(
            f"中转已启动：127.0.0.1:{self.listen_port} → http://{self.up_host}:{self.up_port}{MCP_PATH}"
        )

    def stop(self) -> None:
        server, self._server = self._server, None
        self._stop.set()
        if server:
            server.shutdown()
            server.server_close()
            self.log("中转已停止")
        self._session = None
        self.stats["started_at"] = None
        self.stats["upstream_online"] = None

    def _monitor(self, stop: threading.Event) -> None:
        while not stop.is_set():
            online = self.upstream_online()
            if online != self.stats["upstream_online"]:
                self.stats["upstream_online"] = online
                self.log("OpenChatCut 在线" if online else "OpenChatCut 连不上（没打开？）")
                if not online:
                    self._session = None
            stop.wait(3.0)

    def upstream_online(self) -> bool:
        try:
            with socket.create_connection((self.up_host, self.up_port), timeout=0.5):
                return True
        except OSError:
            return False

    def snapshot(self) -> dict:
        return {**self.stats, "running": self.running, "session": self.session_id}

    # ----- upstream -----
    def _conn(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.up_host, self.up_port, timeout=self.timeout)

    def _post(self, headers: dict, body: bytes) -> tuple[int, dict, bytes]:
        c = self._conn()
        try:
            c.request("POST", MCP_PATH, body=body, headers={**headers, "Host": self.host_header})
            r = c.getresponse()
            data = r.read()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, data
        finally:
            c.close()

    def ensure_session(
        self, auth: str | None, init_msg: dict | None = None, force: bool = False
    ) -> UpstreamSession:
        with self._lock:
            if self._session and not force:
                return self._session
            msg = dict(
                init_msg
                or {
                    "jsonrpc": "2.0",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": DEFAULT_PROTOCOL,
                        "capabilities": {},
                        "clientInfo": {"name": "tgmcp-desk-ocut-relay", "version": "1.0"},
                    },
                }
            )
            msg["id"] = INIT_ID
            base = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if auth:
                base["Authorization"] = auth
            status, headers, data = self._post(base, json.dumps(msg).encode())
            sid = headers.get("mcp-session-id")
            if status >= 400 or not sid:
                raise RuntimeError(
                    f"OpenChatCut 握手失败：HTTP {status} {data[:200].decode('utf-8', 'replace')}"
                )
            rpc = next(
                (m for m in parse_rpc(data, headers.get("content-type")) if m.get("id") == INIT_ID),
                None,
            )
            result = rpc.get("result") if rpc else None
            protocol = (result or {}).get("protocolVersion") or DEFAULT_PROTOCOL
            note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
            self._post(
                {**base, "Mcp-Session-Id": sid, "Mcp-Protocol-Version": protocol},
                note,
            )
            self._session = UpstreamSession(sid, result, protocol)
            self.log(f"新的上游会话 {sid}")
            return self._session

    def drop_session(self, sid: str) -> None:
        with self._lock:
            if self._session and self._session.sid == sid:
                self._session = None

    def note_error(self, msg: str) -> None:
        self.stats["last_error"] = msg
        self.stats["last_error_at"] = time.time()
        self.log("出错：" + msg)

    def note_call(self, name: str | None) -> None:
        self.stats["calls"] += 1
        self.stats["last_call"] = name
        self.stats["last_call_at"] = time.time()
        self.log(f"调用 {name}")


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        out = bytearray()
        while True:
            line = handler.rfile.readline()
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return bytes(out)
            out += handler.rfile.read(size)
            handler.rfile.readline()
    n = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(n) if n > 0 else b""


class _Handler(BaseHTTPRequestHandler):
    relay: OcutRelay
    protocol_version = "HTTP/1.0"  # close after each reply: lets SSE stream without framing
    server_version = "ocut-relay"

    def log_message(self, format, *args):  # noqa: A002 - silence default stderr logging
        pass

    def _send_json(self, status: int, obj: dict, extra: dict | None = None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _empty(self, status: int, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _path(self) -> str:
        return urlsplit(self.path).path

    # ----- verbs -----
    def do_GET(self):
        if self._path() == MCP_PATH:
            return self._empty(405, {"Allow": "POST, DELETE"})  # no server push stream
        self._passthrough()

    def do_DELETE(self):
        if self._path() == MCP_PATH:
            return self._empty(200)  # gateway closing its transport: keep ours
        self._passthrough()

    def do_PUT(self):
        self._passthrough()

    def do_PATCH(self):
        self._passthrough()

    def do_OPTIONS(self):
        self._passthrough()

    def do_POST(self):
        if self._path() != MCP_PATH:
            return self._passthrough()
        relay = self.relay
        try:
            raw = _read_body(self)
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = None
            auth = self.headers.get("Authorization")
            single = isinstance(msg, dict)
            if single and msg.get("method") == "initialize":
                s = relay.ensure_session(auth, msg)
                result = {**(s.init_result or {}), "protocolVersion": s.protocol}
                return self._send_json(
                    200,
                    {"jsonrpc": "2.0", "id": msg.get("id"), "result": result},
                    {"Mcp-Session-Id": s.sid},
                )
            if single and msg.get("method") == "notifications/initialized":
                return self._empty(202)
            tool = None
            if single and msg.get("method") == "tools/call":
                tool = (msg.get("params") or {}).get("name")
                relay.note_call(tool)
            self._forward(raw, auth, retry=True, tool=tool)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001 - report every failure to the caller
            relay.note_error(str(e))
            try:
                self._send_json(
                    502,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32000, "message": "ocut-relay: " + str(e)},
                    },
                )
            except OSError:
                pass

    def _forward(self, raw: bytes, auth: str | None, retry: bool, tool: str | None = None) -> None:
        relay = self.relay
        s = relay.ensure_session(auth)
        headers = {
            "Host": relay.host_header,
            "Content-Type": self.headers.get("Content-Type") or "application/json",
            "Accept": self.headers.get("Accept") or "application/json, text/event-stream",
            "Mcp-Session-Id": s.sid,
            "Mcp-Protocol-Version": s.protocol,
        }
        if auth:
            headers["Authorization"] = auth
        c = relay._conn()
        try:
            c.request("POST", MCP_PATH, body=raw, headers=headers)
            r = c.getresponse()
            if r.status in (400, 404) and retry:
                err = r.read()
                if r.status == 404 or b"session" in err.lower():
                    relay.log(f"上游会话失效（HTTP {r.status}），重新握手")
                    relay.drop_session(s.sid)
                    c.close()
                    return self._forward(raw, auth, retry=False, tool=tool)
                self.send_response(r.status)
                self.send_header("Content-Type", r.getheader("Content-Type") or "text/plain")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            buffered = None
            if retry and tool and tool.endswith("target_project"):
                # A project opened in the browser after an offline binding: OpenChatCut asks for
                # a new MCP session. Start one ourselves and retry, instead of failing forever.
                buffered = r.read()
                if STALE_HINT in buffered:
                    relay.log("工程已在编辑器打开，换一条新的上游会话重新绑定")
                    relay.drop_session(s.sid)
                    c.close()
                    return self._forward(raw, auth, retry=False, tool=tool)
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in HOP_BY_HOP and k.lower() != "mcp-session-id":
                    self.send_header(k, v)
            self.send_header("Mcp-Session-Id", s.sid)
            self.send_header("Connection", "close")
            self.end_headers()
            if buffered is not None:
                self.wfile.write(buffered)
            else:
                self._pipe(r)
        finally:
            c.close()

    def _pipe(self, r: http.client.HTTPResponse) -> None:
        while True:
            chunk = r.read1(65536)
            if not chunk:
                break
            self.wfile.write(chunk)
            self.wfile.flush()

    def _passthrough(self) -> None:
        relay = self.relay
        try:
            body = _read_body(self)
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            headers["Host"] = relay.host_header
            c = relay._conn()
            try:
                c.request(self.command, self.path, body=body or None, headers=headers)
                r = c.getresponse()
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in HOP_BY_HOP:
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self._pipe(r)
            finally:
                c.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            relay.note_error(str(e))
            try:
                self._send_json(502, {"error": "ocut-relay: " + str(e)})
            except OSError:
                pass
