"""云端入口。一个进程监听 HTTP，工具处理与本地 stdio 相同。"""
from __future__ import annotations

import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from linkeemem.auth import load_gate
from linkeemem.http_transport import MAX_BODY, HttpTransport, read_settings
from linkeemem.paths import prepare_environment
from linkeemem.server import build_app


class LinKeeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    transport: HttpTransport


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: LinKeeHTTPServer

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_DELETE(self) -> None:
        self._serve()

    def do_OPTIONS(self) -> None:
        self._serve()

    def _serve(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length > MAX_BODY:
            self.close_connection = True
            body = b""
        elif length > 0:
            body = self.rfile.read(length)
        else:
            body = b""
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

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"LinKeeMem: {self.address_string()} {fmt % args}", file=sys.stderr)


def serve(transport: HttpTransport, host: str, port: int) -> None:
    try:
        httpd = LinKeeHTTPServer((host, port), Handler)
    except OSError as exc:
        print(f"LinKeeMem: 无法监听 {host}:{port}：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    httpd.transport = transport
    print(f"LinKeeMem HTTP 正在监听 http://{host}:{port}/mcp", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("LinKeeMem HTTP 已停止", file=sys.stderr)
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
        print(f"LinKeeMem: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if gate is not None:
        os.environ["LINKEE_AUTH_MODE"] = "jwt"
    serve(HttpTransport(build_app(), token, origins, gate=gate), host, port)


if __name__ == "__main__":
    main()
