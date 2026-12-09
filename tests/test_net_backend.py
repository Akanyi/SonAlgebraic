from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

import pytest

from conftest import compile_c, requires_c_compiler, requires_native_compiler
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.backend.native import generate_native_llvm_ir
from sonalgebraic.driver.compiler import build_exe
from sonalgebraic.frontend.parser import parse_program
from sonalgebraic.packaging.module_compiler import compile_project
from sonalgebraic.packaging.slib import build_slib
from sonalgebraic.packaging.toolchain import host_target


class _NetHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/hello":
            body = b"hello net"
            self.send_response(200)
        else:
            body = b"missing"
            self.send_response(404)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = self.rfile.read(length)
        if self.path == "/post":
            body = b"post:" + payload
        elif self.path == "/request":
            body = b"request:POST:" + payload
        else:
            body = b"missing"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *args: object) -> None:
        return


@contextmanager
def local_http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _NetHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def net_source(port: int) -> str:
    base = f"http://127.0.0.1:{port}"
    return f'''10 USE SYS.NET AS N
20 USE SYS.STRING AS S
30 DIM body AS STRING AS VAR
40 DIM status AS NUM AS LONG AS VAR
50 DIM posted AS STRING AS VAR
60 DIM requested AS STRING AS VAR
70 DIM request_status AS NUM AS LONG AS VAR
80 DIM encoded AS STRING AS VAR
90 DIM headers AS STRING AS VAR
100 DIM error AS STRING AS VAR
110 DIM failed AS STRING AS VAR
120 DIM has_headers AS BOOL AS VAR
130 DIM has_error AS BOOL AS VAR
140 SUB main AS PUBLIC AS VOID
150 body = N.GET("{base}/hello")
160 status = N.STATUS("{base}/hello")
170 posted = N.POST("{base}/post", "payload", "text/plain")
180 requested = N.REQUEST_TIMEOUT("POST", "{base}/request", "abc", "X-Test: yes\\r\\n", 5000)
190 request_status = N.REQUEST_STATUS_TIMEOUT("POST", "{base}/request", "abc", "", 5000)
200 headers = N.LAST_HEADERS()
210 has_headers = S.FIND(headers, "Content-Type") >= 0
220 encoded = N.URLENCODE("a b+c")
230 failed = N.REQUEST_TIMEOUT("GET", "not-a-url", "", "", 100)
240 error = N.LAST_ERROR()
250 has_error = S.LENGTH(error) > 0
260 PRINT F"status={{status}}"
270 PRINT body
280 PRINT F"post={{posted}}"
290 PRINT F"request={{requested}}"
300 PRINT F"request_status={{request_status}}"
310 PRINT F"has_headers={{has_headers}}"
320 PRINT F"has_error={{has_error}}"
330 PRINT F"encoded={{encoded}}"
340 .ENDSUB
350 CALL main
360 END
'''


_EXPECTED = [
    "status=200",
    "hello net",
    "post=post:payload",
    "request=request:POST:abc",
    "request_status=200",
    "has_headers=1",
    "has_error=1",
    "encoded=a%20b%2Bc",
]


_SOCKET_SOURCE = '''10 USE SYS.NET AS N
20 USE SYS.BINARY AS B
30 USE SYS.STRING AS S
40 DIM listener AS HANDLE AS TCP_LISTENER AS VAR
50 DIM client AS HANDLE AS NET_STREAM AS VAR
70 DIM udp_receiver AS HANDLE AS UDP_SOCKET AS VAR
80 DIM udp_sender AS HANDLE AS UDP_SOCKET AS VAR
90 DIM udp_connected AS HANDLE AS UDP_SOCKET AS VAR
100 DIM packet AS HANDLE AS BUFFER AS VAR
110 DIM received AS HANDLE AS BUFFER AS VAR
120 DIM udp_packet AS HANDLE AS BUFFER AS VAR
130 DIM port AS NUM AS LONG AS VAR
140 DIM sent AS NUM AS LONG AS VAR
150 DIM reply AS STRING AS VAR
160 DIM udp_text AS STRING AS VAR
170 DIM dns AS STRING AS VAR
180 DIM ok AS BOOL AS VAR
190 SUB main AS PUBLIC AS VOID
191 DIM server AS MANAGED HANDLE AS NET_STREAM
200 listener = N.TCP_LISTEN("127.0.0.1", 0, 4)
210 port = N.LOCAL_PORT(listener)
220 client = N.TCP_CONNECT("127.0.0.1", port, 5000)
230 server = N.TCP_ACCEPT(listener, 5000)
231 PRINT F"{N.STREAM_LOCAL_PORT(NULL)}:{N.LAST_ERROR()}"
233 SCOPE
234 DIM view AS MANAGED HANDLE AS NET_STREAM
235 view f= server
236 PRINT F"{N.STREAM_LOCAL_PORT(view) = port AND port > 0}:{N.LAST_ERROR()}"
238 .ENDSCOPE
240 packet = B.HEX_DECODE("004100FF7F80")
250 sent = N.STREAM_SEND_BUFFER(client, packet, 0, B.LENGTH(packet))
260 received = N.STREAM_RECV_BUFFER(server, 32)
270 PRINT F"tcp={B.HEX_ENCODE(received)} sent={sent} peer={N.LAST_PEER_HOST()} peer_port={N.LAST_PEER_PORT() > 0}"
280 sent = N.STREAM_SEND(server, "pong")
290 reply = N.STREAM_RECV(client, 32)
300 PRINT F"reply={reply} sent={sent} port={port > 0}"
310 ok = N.STREAM_CLOSE(server)
320 ok = N.STREAM_CLOSE(client)
321 PRINT ok
322 PRINT N.STREAM_LOCAL_PORT(client)
323 PRINT N.LAST_ERROR()
330 ok = N.TCP_LISTENER_CLOSE(listener)
340 udp_receiver = N.UDP_OPEN()
350 udp_sender = N.UDP_OPEN()
360 ok = N.UDP_BIND(udp_receiver, "127.0.0.1", 0)
370 port = N.UDP_LOCAL_PORT(udp_receiver)
380 sent = N.UDP_SEND_BUFFER_TO(udp_sender, "127.0.0.1", port, packet, 0, B.LENGTH(packet))
390 udp_packet = N.UDP_RECV_BUFFER(udp_receiver, 32)
400 PRINT F"udp={B.HEX_ENCODE(udp_packet)} sent={sent} peer={N.LAST_PEER_HOST()} peer_port={N.LAST_PEER_PORT() > 0}"
410 udp_connected = N.UDP_OPEN()
420 ok = N.UDP_CONNECT(udp_connected, "127.0.0.1", port)
430 sent = N.UDP_SEND(udp_connected, "hello udp")
440 udp_text = N.UDP_RECV(udp_receiver, 32)
450 dns = N.DNS("localhost")
460 PRINT F"udp_text={udp_text} dns={S.LENGTH(dns) > 0} port={port > 0}"
470 ok = N.UDP_CLOSE(udp_connected)
480 ok = N.UDP_CLOSE(udp_sender)
490 ok = N.UDP_CLOSE(udp_receiver)
500 ok = B.CLOSE(udp_packet)
510 ok = B.CLOSE(received)
520 ok = B.CLOSE(packet)
530 .ENDSUB
540 CALL main
550 END
'''


_SOCKET_EXPECTED = [
    "-1:invalid or closed NET_STREAM handle",
    "1:",
    "tcp=004100FF7F80 sent=6 peer=127.0.0.1 peer_port=1",
    "reply=pong sent=4 port=1",
    "1",
    "-1",
    "invalid or closed NET_STREAM handle",
    "udp=004100FF7F80 sent=6 peer=127.0.0.1 peer_port=1",
    "udp_text=hello udp dns=1 port=1",
]


_TLS_SOURCE = '''10 USE SYS.NET AS N
20 DIM stream AS HANDLE AS NET_STREAM AS VAR
30 DIM ok AS BOOL AS VAR
40 SUB main AS PUBLIC AS VOID
50 stream = N.TLS_CONNECT("example.com", 443, 5000)
60 IF stream <> NULL THEN
70 ok = N.STREAM_CLOSE(stream)
80 .ENDIF
90 .ENDSUB
100 CALL main
110 END
'''


def net_temp(prefix: str) -> TemporaryDirectory[str]:
    root = Path("build") / "net-tests"
    root.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=root)


def test_socket_api_generates_c_and_native_ir() -> None:
    checked = check_program(parse_program(_SOCKET_SOURCE))
    c = compile_c(_SOCKET_SOURCE)
    ir = generate_native_llvm_ir(checked)
    assert "sa_net_tcp_listen" in c
    assert "sa_net_udp_send_buffer_to" in c
    assert "declare i64 @sa_net_tcp_accept(i64, i64)" in ir
    assert "declare i64 @sa_net_udp_recv_buffer(i64, i64)" in ir


def test_tls_stream_enables_dedicated_runtime_feature() -> None:
    checked = check_program(parse_program(_TLS_SOURCE))
    c = compile_c(_TLS_SOURCE)
    ir = generate_native_llvm_ir(checked)
    assert "#define SA_ENABLE_NET" in c
    assert "#define SA_ENABLE_TLS" in c
    assert "sa_net_tls_connect" in c
    assert "declare i64 @sa_net_tls_connect(ptr, i64, i64)" in ir


def test_net_null_handle_lowers_to_integer_zero() -> None:
    source = '''10 USE SYS.NET AS N
20 DIM sent AS NUM AS LONG AS VAR
30 SUB main AS PUBLIC AS VOID
40 sent = N.STREAM_SEND(NULL, "x")
50 .ENDSUB
60 CALL main
70 END
'''
    checked = check_program(parse_program(source))
    c = compile_c(source)
    ir = generate_native_llvm_ir(checked)
    assert 'sa_net_stream_send(0, "x")' in c
    assert "call i64 @sa_net_stream_send(i64 0" in ir


@pytest.mark.skipif(shutil.which("zig") is None, reason="POSIX 严格 C11 语法检查需要 zig")
def test_posix_net_runtime_compiles_as_strict_c11() -> None:
    source = '''10 USE SYS.NET AS N
20 DIM address AS STRING AS VAR
30 SUB main AS PUBLIC AS VOID
40 address = N.DNS("localhost")
50 .ENDSUB
60 CALL main
70 END
'''
    with net_temp("sonalgebraic-posix-syntax-") as temp:
        c_path = Path(temp) / "net.c"
        c_path.write_text(compile_c(source), encoding="utf-8")
        proc = subprocess.run(
            ["zig", "cc", "-target", "x86_64-linux-gnu", "-std=c11", "-c", "net.c", "-o", "net.o"],
            cwd=temp,
            text=True,
            capture_output=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_user_module_propagates_tls_runtime_feature() -> None:
    module_source = '''10 USE SYS.NET AS N
20 SUB connect(host AS STRING, port AS NUM AS LONG) AS PUBLIC AS HANDLE AS NET_STREAM
30 RETURN N.TLS_CONNECT(host, port, 5000)
40 .ENDSUB
'''
    main_source = '''10 USE TLSLIB AS T
20 DIM stream AS HANDLE AS NET_STREAM AS VAR
30 SUB main AS PUBLIC AS VOID
40 stream = CALL T.connect("example.com", 443)
50 .ENDSUB
60 CALL main
70 END
'''
    with net_temp("sonalgebraic-tls-module-") as temp:
        root = Path(temp)
        (root / "tlslib.sa").write_text(module_source, encoding="utf-8")
        main = root / "main.sa"
        main.write_text(main_source, encoding="utf-8")
        plan = compile_project(main, root / "out")
        runtime = plan.runtime_c.read_text(encoding="utf-8")
        assert "#define SA_ENABLE_NET" in runtime
        assert "#define SA_ENABLE_TLS" in runtime
        assert plan.modules["tlslib"].runtime_features == ["net", "tls"]
        if "windows" in host_target():
            assert "secur32" in plan.link_libs
            assert "ws2_32" in plan.link_libs
        else:
            assert "ssl" in plan.link_libs
            assert "crypto" in plan.link_libs


def test_source_slib_preserves_tls_runtime_feature() -> None:
    module_source = '''10 USE SYS.NET AS N
20 SUB connect(host AS STRING, port AS NUM AS LONG) AS PUBLIC AS HANDLE AS NET_STREAM
30 RETURN N.TLS_CONNECT(host, port, 5000)
40 .ENDSUB
'''
    main_source = '''10 USE TLSLIB AS T
20 DIM stream AS HANDLE AS NET_STREAM AS VAR
30 SUB main AS PUBLIC AS VOID
40 stream = CALL T.connect("example.com", 443)
50 .ENDSUB
60 CALL main
70 END
'''
    with net_temp("sonalgebraic-tls-slib-") as temp:
        root = Path(temp)
        module = root / "tlslib.sa"
        module.write_text(module_source, encoding="utf-8")
        build_slib(module, root / "tlslib.slib", module_name="TLSLIB")
        module.unlink()
        main = root / "main.sa"
        main.write_text(main_source, encoding="utf-8")
        plan = compile_project(main, root / "out")
        runtime = plan.runtime_c.read_text(encoding="utf-8")
        assert "#define SA_ENABLE_TLS" in runtime
        assert plan.modules["tlslib"].runtime_features == ["net", "tls"]
        if "windows" in host_target():
            assert "secur32" in plan.link_libs
        else:
            assert "ssl" in plan.link_libs
            assert "crypto" in plan.link_libs


def _run_socket_program(temp: str, backend: str) -> list[str]:
    src = Path(temp) / "socket.sa"
    src.write_text(_SOCKET_SOURCE, encoding="utf-8")
    exe = Path(temp) / f"socket_{backend}.exe"
    build_exe(src, exe, keep_c=False, backend=backend)
    proc = subprocess.run([str(exe)], text=True, capture_output=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.splitlines()


@requires_c_compiler
def test_c_backend_sys_net_get_and_status() -> None:
    with local_http_server() as port, net_temp("sonalgebraic-net-c-") as temp:
        src = Path(temp) / "net.sa"
        src.write_text(net_source(port), encoding="utf-8")
        exe = Path(temp) / "net_c.exe"
        build_exe(src, exe, keep_c=False, backend="c")
        proc = subprocess.run([str(exe)], text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == _EXPECTED


@requires_native_compiler
def test_native_backend_sys_net_get_and_status() -> None:
    with local_http_server() as port, net_temp("sonalgebraic-net-native-") as temp:
        src = Path(temp) / "net.sa"
        src.write_text(net_source(port), encoding="utf-8")
        exe = Path(temp) / "net_native.exe"
        build_exe(src, exe, keep_c=False, backend="native")
        proc = subprocess.run([str(exe)], text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == _EXPECTED


@requires_c_compiler
def test_c_backend_tcp_udp_loopback() -> None:
    with net_temp("sonalgebraic-socket-c-") as temp:
        assert _run_socket_program(temp, "c") == _SOCKET_EXPECTED


@requires_native_compiler
def test_native_backend_tcp_udp_loopback() -> None:
    with net_temp("sonalgebraic-socket-native-") as temp:
        assert _run_socket_program(temp, "native") == _SOCKET_EXPECTED


@pytest.mark.e2e
@pytest.mark.skipif(sys.platform not in {"win32", "linux"}, reason="需要已知的 IPv4 回环广播路由")
@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
def test_udp_wildcard_receives_ipv4_broadcast(backend: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender, net_temp("udp-broadcast-") as temp:
        sender.bind(("127.0.0.1", 0))
        sender.settimeout(8)
        sender_port = sender.getsockname()[1]
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        broadcast = "127.255.255.255"
        if sys.platform == "win32":
            # Scope the limited broadcast to loopback (IP_UNICAST_IF from ws2ipdef.h).
            ip_unicast_if = 31
            loopback = socket.if_nametoindex("loopback_0")
            sender.setsockopt(socket.IPPROTO_IP, ip_unicast_if, loopback.to_bytes(4, "big"))
            broadcast = "255.255.255.255"

        source = Path(temp) / "broadcast.sa"
        source.write_text(f'''10 USE SYS.NET AS N
20 USE SYS.BINARY AS B
25 USE SYS.IO AS I
30 SUB main AS PUBLIC AS VOID
40 DIM host AS STRING
60 I.INPUT "", host
70 DIM receiver AS MANAGED HANDLE AS UDP_SOCKET = N.UDP_OPEN()
80 IF NOT N.UDP_BIND(receiver, host, 0) THEN
90 PRINT N.LAST_ERROR()
100 RETURN
110 .ENDIF
120 DIM ready AS MANAGED HANDLE AS UDP_SOCKET = N.UDP_OPEN()
130 DIM sent AS NUM AS LONG = N.UDP_SEND_TO(ready, "127.0.0.1", {sender_port}, STRING(N.UDP_LOCAL_PORT(receiver)))
140 PRINT N.UDP_RECV(receiver, 64)
150 DIM packet AS MANAGED HANDLE AS BUFFER = N.UDP_RECV_BUFFER(receiver, 64)
160 PRINT B.HEX_ENCODE(packet)
170 PRINT N.LAST_PEER_HOST()
180 PRINT N.LAST_PEER_PORT()
190 .ENDSUB
200 CALL main
210 END
''', encoding="utf-8")
        exe = source.with_suffix(".exe")
        build_exe(source, exe, keep_c=False, backend=backend)
        for host in ("", "0.0.0.0"):
            with subprocess.Popen([str(exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as process:
                try:
                    process.stdin.write(host + "\n")
                    process.stdin.close()
                    process.stdin = None
                    port_text, _ = sender.recvfrom(16)
                    port = int(port_text)
                    assert port > 0
                    destination = (broadcast, port)
                    sender.sendto(b"broadcast", destination)
                    sender.sendto(b"\x00\xff", destination)
                    stdout, stderr = process.communicate(timeout=8)
                finally:
                    if process.poll() is None:
                        process.kill()
            assert process.returncode == 0, stderr
            text, encoded, peer, peer_port = stdout.splitlines()
            assert (text, encoded, int(peer_port)) == ("broadcast", "00FF", sender_port), host
            assert peer in ({"127.0.0.1", "::ffff:127.0.0.1"} if not host else {"127.0.0.1"})


@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
def test_async_accept_records_peer_on_completion(backend: str) -> None:
    source = '''10 USE SYS.NET AS N
20 SUB main AS PUBLIC AS VOID
30 DIM listener AS HANDLE AS TCP_LISTENER
40 DIM client AS HANDLE AS NET_STREAM
50 DIM server AS HANDLE AS NET_STREAM
60 DIM port AS NUM AS LONG
70 DIM client_port AS NUM AS LONG
80 listener = N.TCP_LISTEN("127.0.0.1", 0, 4)
90 port = N.LOCAL_PORT(listener)
100 client = SYNC N.CONNECT_ASYNC("127.0.0.1", port)
110 client_port = N.STREAM_LOCAL_PORT(client)
120 SCOPE
130 DIM cancelled AS PROMISE OF HANDLE AS NET_STREAM
140 cancelled = N.ACCEPT_ASYNC(listener)
150 .ENDSCOPE
160 PRINT N.LAST_PEER_HOST() = ""
170 PRINT N.LAST_PEER_PORT() = 0
180 server = SYNC N.ACCEPT_ASYNC(listener)
190 PRINT server <> NULL
200 PRINT N.LAST_PEER_HOST()
210 PRINT N.LAST_PEER_PORT() = client_port AND client_port > 0
220 PRINT N.STREAM_CLOSE(server)
230 PRINT N.STREAM_CLOSE(client)
240 PRINT N.TCP_LISTENER_CLOSE(listener)
250 .ENDSUB
260 CALL main
270 END
'''
    with net_temp(f"sonalgebraic-async-accept-{backend}-") as temp:
        src = Path(temp) / "accept.sa"
        exe = src.with_suffix(".exe")
        src.write_text(source, encoding="utf-8")
        build_exe(src, exe, keep_c=False, backend=backend)
        proc = subprocess.run([str(exe)], text=True, capture_output=True, timeout=15)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == ["1", "1", "1", "127.0.0.1", "1", "1", "1", "1"]


@requires_c_compiler
def test_c_backend_tls_stream_links() -> None:
    with net_temp("sonalgebraic-tls-c-") as temp:
        src = Path(temp) / "tls.sa"
        src.write_text(_TLS_SOURCE, encoding="utf-8")
        build_exe(src, Path(temp) / "tls_c.exe", keep_c=False, backend="c")


@requires_native_compiler
def test_native_backend_tls_stream_links() -> None:
    with net_temp("sonalgebraic-tls-native-") as temp:
        src = Path(temp) / "tls.sa"
        src.write_text(_TLS_SOURCE, encoding="utf-8")
        build_exe(src, Path(temp) / "tls_native.exe", keep_c=False, backend="native")


# --- examples/network/http_server.sa 端到端 ----------------------------------------

_WEB_SERVER_EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "network" / "http_server.sa"
_WEB_SERVER_LISTEN = 'N.TCP_LISTEN("127.0.0.1", 8080, 16)'


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def web_server_source(port: int) -> str:
    """把 example 里写死的 8080 换成空闲端口。

    example 面向的是人——端口固定，跑起来直接用浏览器开就行。测试要的是别和本机
    已有服务撞车，所以这里改写。断言 replace 生效，免得 example 改了写法之后测试
    悄悄退化成「测另一个端口上的陌生服务」。
    """
    source = _WEB_SERVER_EXAMPLE.read_text(encoding="utf-8")
    patched = source.replace(_WEB_SERVER_LISTEN, f'N.TCP_LISTEN("127.0.0.1", {port}, 16)')
    assert patched != source, f"example 里找不到 `{_WEB_SERVER_LISTEN}`，端口替换失效"
    return patched


def _http_get(port: int, path: str) -> tuple[int, bytes]:
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _http_get_when_ready(port: int, path: str, proc: subprocess.Popen) -> tuple[int, bytes]:
    """重试首个请求直到 server 起来。

    不能用「先探测一次连接再发请求」的写法：探测连接会被 accept 掉，server 日志里
    就多出一条来路不明的记录，后面的输出断言全废。所以直接拿真实请求来重试。
    """
    deadline = time.monotonic() + 20
    last: OSError | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server 提前退出，returncode={proc.returncode}")
        try:
            return _http_get(port, path)
        except OSError as exc:
            last = exc
            time.sleep(0.1)
    raise AssertionError(f"20 秒内没连上 server: {last}")


def _run_web_server_example(temp: str, backend: str) -> None:
    port = _free_port()
    src = Path(temp) / "web_server.sa"
    src.write_text(web_server_source(port), encoding="utf-8")
    exe = Path(temp) / f"web_server_{backend}.exe"
    build_exe(src, exe, keep_c=False, backend=backend)

    proc = subprocess.Popen(
        [str(exe)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        assert _http_get_when_ready(port, "/hello", proc) == (200, b"hello from SonAlgebraic")
        assert _http_get(port, "/") == (200, b"index: try /hello or /quit")
        assert _http_get(port, "/nope") == (404, b"no such path")
        # /quit 让 accept 循环收尾，进程自己退出——测试不靠 kill 也能拿到完整 stdout
        assert _http_get(port, "/quit") == (200, b"bye")
        stdout, stderr = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 0, stderr
    assert stdout.splitlines() == [
        f"listening on http://127.0.0.1:{port}",
        "127.0.0.1 /hello",
        "127.0.0.1 /",
        "127.0.0.1 /nope",
        "127.0.0.1 /quit",
        "server stopped",
    ]


@requires_c_compiler
def test_c_backend_web_server_example() -> None:
    with net_temp("sonalgebraic-web-c-") as temp:
        _run_web_server_example(temp, "c")


@requires_native_compiler
def test_native_backend_web_server_example() -> None:
    with net_temp("sonalgebraic-web-native-") as temp:
        _run_web_server_example(temp, "native")


def test_web_server_example_routes_are_covered() -> None:
    """example 增删路由时，上面那个端到端测试必须跟着改。"""
    source = _WEB_SERVER_EXAMPLE.read_text(encoding="utf-8")
    assert sorted(re.findall(r'IF path = "([^"]+)"', source)) == ["/", "/hello", "/quit"]
