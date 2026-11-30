"""stdio 进程顺带开的本机页面。

每个智能体客户端都会起一个 linkeemem 进程，它们打开的是同一份数据，页面只需要一个进程来提供。
启动时先看 HTTP 入口的端口上是不是已经有同一份数据的页面，有就直接用它的地址；没有就从本机页面的
端口起往后找，被别的程序或别的数据实例占着就换下一个。提供页面的进程退出后，其余的进程会发现并接管。

这个监听只提供页面、/health 和 /admin，不提供 /mcp：stdio 用法原本不对外开任何接口，
这里只多一个看页面的入口。设 LINKEE_LOCAL_CONSOLE=0 可以关掉。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping
from contextlib import closing
from typing import Any

from linkeemem.http_server import LinKeeHTTPServer, open_server
from linkeemem.http_transport import HttpTransport, load_token

HOST = "127.0.0.1"
HTTP_PORT = 8765
DEFAULT_PORT = 8766
PORT_SPAN = 10
PROBE_SECONDS = 15.0
PROBE_TIMEOUT = 1.5
# 探本机端口不走系统代理。
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def enabled(environ: Mapping[str, str]) -> bool:
    value = str(environ.get("LINKEE_LOCAL_CONSOLE", "1")).strip().lower()
    return value not in {"0", "false", "off", "no"}


def ports(environ: Mapping[str, str]) -> tuple[int, list[int]]:
    """HTTP 入口的端口和本机页面可以用的端口。前者只探不占，那个位置留给 linkeemem-http。"""
    http_port = _port(environ.get("LINKEE_HTTP_PORT"), HTTP_PORT)
    first = _port(environ.get("LINKEE_LOCAL_CONSOLE_PORT"), DEFAULT_PORT)
    available = [port for port in range(first, first + PORT_SPAN) if 1 <= port <= 65535]
    return http_port, available


def _port(raw: Any, default: int) -> int:
    try:
        value = int(str(raw).strip() or default)
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


def sibling(base: str, instance: str) -> bool:
    """这个地址上是不是有同一份数据的页面在跑。"""
    try:
        with closing(_opener.open(base + "/health", timeout=PROBE_TIMEOUT)) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("ok") is True and payload.get("instance") == instance


class LocalConsole:
    def __init__(self, server: Any, token: str, http_port: int, console_ports: list[int], *, probe_seconds: float = PROBE_SECONDS) -> None:
        self._transport = HttpTransport(server, token, set(), allow_mcp=False)
        self._http_port = http_port
        self._console_ports = console_ports
        self._probe_seconds = probe_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.ready = threading.Event()
        self._httpd: LinKeeHTTPServer | None = None
        self.url = ""

    @property
    def serving(self) -> bool:
        return self._httpd is not None

    def ensure(self) -> str:
        """让页面可访问：确认有同伴在提供，或者自己起监听。返回页面地址，找不到端口时是空串。"""
        with self._lock:
            self._ensure_locked()
            return self.url

    def _ensure_locked(self) -> None:
        if self._httpd is not None:
            return
        shared = f"http://{HOST}:{self._http_port}"
        if sibling(shared, self._transport.instance):
            self.url = shared + "/"
            return
        for port in self._console_ports:
            base = f"http://{HOST}:{port}"
            try:
                httpd = open_server(self._transport, HOST, port)
            except OSError:
                # 监听是独占的，到这儿说明端口上已经有别人：同一份数据的页面就跟上，否则换下一个。
                if sibling(base, self._transport.instance):
                    self.url = base + "/"
                    return
                continue
            self._httpd = httpd
            self.url = base + "/"
            threading.Thread(target=httpd.serve_forever, name="linkee-console", daemon=True).start()
            return
        self.url = ""

    def check(self) -> None:
        """看一眼：自己没在提供、同伴也不在了，就接管。一时找不到端口的也在这时重试。"""
        with self._lock:
            if self._httpd is not None:
                return
            if not self.url or not sibling(self.url.rstrip("/"), self._transport.instance):
                self._ensure_locked()

    def run(self) -> None:
        """先把页面弄到可访问，报一行地址，然后守着。探一个没人听的端口在 Windows 上要一两秒，
        所以这件事放在后台线程里做，不拖慢 stdio 的握手。"""
        url = self.ensure()
        if self.serving:
            print(f"LinkeeMem: 本机页面 {url}（打开后粘贴令牌）", file=sys.stderr)
        elif url:
            print(f"LinkeeMem: 本机页面由另一个 LinkeeMem 进程提供：{url}", file=sys.stderr)
        else:
            ports = self._console_ports
            print(f"LinkeeMem: 本机页面在 {ports[0]}–{ports[-1]} 上没有找到可用端口，这次不提供页面", file=sys.stderr)
        self.ready.set()
        if self._stop.is_set():
            return
        while not self._stop.wait(self._probe_seconds):
            self.check()
            if self._httpd is not None:
                return

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            httpd = self._httpd
            self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()


def start(server: Any, environ: Mapping[str, str] | None = None) -> LocalConsole | None:
    """stdio 入口调用。关着、或者出了任何问题，都不影响 MCP 本身，最多是没有页面。"""
    environ = os.environ if environ is None else environ
    if not enabled(environ):
        return None
    try:
        http_port, console_ports = ports(environ)
        console = LocalConsole(server, load_token(environ), http_port, console_ports)
    except (OSError, ValueError) as exc:
        print(f"LinkeeMem: 本机页面没有启动：{exc}", file=sys.stderr)
        return None
    threading.Thread(target=console.run, name="linkee-console", daemon=True).start()
    return console
