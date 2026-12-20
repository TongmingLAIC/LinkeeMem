"""云端入口。一个进程监听 HTTP，工具处理与本地 stdio 相同。"""
from __future__ import annotations

import os
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from linkeemem.auth import load_gate
from linkeemem.http_transport import MAX_BODY, HttpTransport, read_settings
from linkeemem.paths import prepare_environment
from linkeemem.server import build_app


class LinKeeHTTPServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 不拦重复绑定：两个进程能同时"成功"监听同一个端口，请求被随意分给其中一个。
    # 那里改用独占绑定，端口被占就直接报错。别的系统上 SO_REUSEADDR 只管 TIME_WAIT，照旧开着。
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    # 等待接受的连接排队上限。标准库默认只有 5，前面挂着反向代理、多个客户端同时握手时容易堆积后被丢弃。
    request_queue_size = 128
    transport: HttpTransport

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # 一条空闲的持久连接最多等这么久；手机切网、客户端休眠留下的半开连接不会一直占着线程。
    timeout = 60
    server: LinKeeHTTPServer

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_PUT(self) -> None:
        # 管理平台对齐授权和吊销记录用的是 PUT /admin/policy。以前没有这个方法，标准库会直接回 501。
        self._serve()

    def do_DELETE(self) -> None:
        self._serve()

    def do_OPTIONS(self) -> None:
        self._serve()

    def _read_body(self) -> bytes | None:
        """读完整的请求体；超过上限时返回 None。

        定长请求按 Content-Length 读。分块传输（Transfer-Encoding: chunked）的请求没有 Content-Length，
        按 HTTP/1.1 的块格式读：反向代理和部分客户端会用这种方式发请求体，以前一律回 411。
        """
        encoding = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if "chunked" in encoding:
            return self._read_chunked()
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        if length > MAX_BODY:
            return None
        return self.rfile.read(length)

    def _read_chunked(self) -> bytes | None:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(1024)
            if not line:
                break
            size_text = line.split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError:
                return b""
            if size == 0:
                # 读掉结尾的拖杂数据和空行，连接才能继续复用。
                while True:
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"", b"\r\n", b"\n"):
                        break
                break
            total += size
            if total > MAX_BODY:
                # 读完剩下的块再回绝，免得残余数据留在连接上被当成下一个请求。
                remaining = size
                while remaining > 0:
                    skipped = self.rfile.read(min(remaining, 65536))
                    if not skipped:
                        break
                    remaining -= len(skipped)
                self.rfile.readline(1024)
                while True:
                    line = self.rfile.readline(1024)
                    if not line:
                        break
                    try:
                        nxt = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError:
                        break
                    if nxt == 0:
                        self.rfile.readline(1024)
                        break
                    to_skip = nxt
                    while to_skip > 0:
                        skipped = self.rfile.read(min(to_skip, 65536))
                        if not skipped:
                            break
                        to_skip -= len(skipped)
                    self.rfile.readline(1024)
                return None
            data = self.rfile.read(size)
            if len(data) < size:
                return b""
            chunks.append(data)
            self.rfile.readline(1024)
        return b"".join(chunks)

    def _serve(self) -> None:
        body = self._read_body()
        if body is None:
            # 请求体太大。数据已经读完，直接回绝，连接可以继续复用。
            payload = b'{"error": "body too large"}'
            self.send_response(413)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(payload)
            return
        # 查询串要一起交给 transport：/admin/experiences?workspace=... 靠它取团队名。
        parts = urlsplit(self.path)
        path = f"{parts.path}?{parts.query}" if parts.query else parts.path
        result = self.server.transport.handle(self.command, path, self.headers, body)
        self.send_response(result.status)
        for key, value in result.headers.items():
            # The SDK response is buffered; this handler owns HTTP framing.
            if key.lower() in {"content-length", "transfer-encoding"}:
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(result.body)))
        self.end_headers()
        if result.body:
            self.wfile.write(result.body)

    def handle_one_request(self) -> None:
        # 客户端中途断开、连接超时都是正常现象，不该在日志里刷一堆回溯，也不能拖垮工作线程。
        try:
            super().handle_one_request()
        except (TimeoutError, socket.timeout, ConnectionError):
            self.close_connection = True

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"LinkeeMem: {self.address_string()} {fmt % args}", file=sys.stderr)


def open_server(transport: HttpTransport, host: str, port: int) -> LinKeeHTTPServer:
    """建好监听，不进入服务循环。端口被占用时抛 OSError，由调用方决定怎么办。"""
    httpd = LinKeeHTTPServer((host, port), Handler)
    httpd.transport = transport
    return httpd


def page_url(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in {"0.0.0.0", ""} else f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}/"


def serve(transport: HttpTransport, host: str, port: int) -> None:
    try:
        httpd = open_server(transport, host, port)
    except OSError as exc:
        print(f"LinkeeMem: 无法监听 {host}:{port}：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"LinkeeMem HTTP 正在监听 http://{host}:{port}/mcp", file=sys.stderr)
    print(f"LinkeeMem: 内置页面 {page_url(host, port)}（打开后粘贴令牌）", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("LinkeeMem HTTP 已停止", file=sys.stderr)
    finally:
        httpd.server_close()


def main() -> None:
    prepare_environment()
    # 这个进程对外提供 HTTP。路径类工具会关掉，导入也只允许团队自己的数据目录。
    os.environ["LINKEE_REMOTE"] = "1"
    try:
        host, port, token, origins = read_settings(os.environ)
        gate = load_gate(os.environ)
    except ValueError as exc:
        print(f"LinkeeMem: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if gate is not None:
        os.environ["LINKEE_AUTH_MODE"] = "jwt"
    app = build_app()
    app.default_tool_profile = "compact"
    try:
        if not app.core_mode:
            app.tidy.start()
        serve(HttpTransport(app, token, origins, gate=gate), host, port)
    finally:
        app.close()
        app.evolution.close()


if __name__ == "__main__":
    main()
