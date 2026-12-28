"""Web front end for the on-site screen check. Standard library only, loopback only."""
import json
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import hall_test as hall

PAGE = Path(__file__).resolve().parent / "展厅屏幕测试网页" / "index.html"
METHODS = {"pause": "视频暂停", "play": "视频播放"}
STATUSES = ("正确", "异常", "未核实")
# The workbench's screen catalogue holds the page names verified on site. Read it; never copy it.
CATALOG = Path(__file__).resolve().parent / "screens.local.json"
armed = False
recent = deque(maxlen=50)
file_lock = threading.Lock()


def checked(number):
    if type(number) is not int or number not in hall.SCREENS:
        raise ValueError("屏号无效。")
    return hall.SCREENS[number]


def send(number, page, media=None):
    """The direct frame and destination of hall_test.command, without its prompts."""
    if not armed:
        raise ValueError("指令发送已关闭，请先打开页面上的「允许发送」。")
    name, ip, port = checked(number)
    packet = hall.frame(page, media)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.connect((ip, port))
        sock.send(packet)
        local = sock.getsockname()[0]
    entry = dict(time=datetime.now().isoformat(timespec="seconds"), number=number, name=name, ip=ip, port=port,
                 page=page, method=METHODS.get(media, "直连"),
                 dest={"prev": "上一页", "next": "下一页"}.get(page, f"第 {page} 页"), local=local)
    recent.append(entry)
    return entry


def record(number, page, method, status, title):
    """Rows share hall_test.record's schema, so the CLI `sync` imports them unchanged."""
    media = {label: key for key, label in METHODS.items()}.get(method)
    if (method != "直连" and media is None) or status not in STATUSES:
        raise ValueError("记录类型或结果无效。")
    name, ip, port = checked(number)
    hall.frame(page, media)
    row = dict(time=datetime.now().isoformat(timespec="seconds"), method=method, number=number, name=name, ip=ip,
               port=port, page=page, status=status, title=str(title or "").strip()[:80])
    with file_lock, hall.RESULTS.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def forget(index):
    with file_lock:
        rows = hall.readings()
        if type(index) is not int or not 0 <= index < len(rows):
            raise ValueError("这条记录已变化，请刷新后再试。")
        del rows[index]
        temp = hall.RESULTS.with_suffix(".tmp")
        temp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        temp.replace(hall.RESULTS)
    return rows


def ping(number):
    done = subprocess.run(["ping", "-n", "1", "-w", "1500", checked(number)[1]], capture_output=True)
    # Wall time is mostly ping.exe starting up. Report the reply time it measured instead.
    found = re.search(r"(?:时间|time)[=<](\d+)ms", done.stdout.decode("mbcs", "ignore"), re.IGNORECASE)
    return dict(number=number, ok=done.returncode == 0, ms=int(found[1]) if found else None)


def ping_all():
    rows = {}

    def run(number):
        rows[number] = ping(number)

    threads = [threading.Thread(target=run, args=(number,)) for number in hall.SCREENS]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [rows[number] for number in hall.SCREENS]


def hints(number):
    """Page chips follow the workbench catalogue, so a rename there shows up here."""
    ip = hall.SCREENS[number][1]
    try:
        return [dict(page=page["number"], note=page["name"])
                for screen in json.loads(CATALOG.read_text(encoding="utf-8"))["screens"] if screen["ip"] == ip
                for page in screen["pages"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def state():
    return dict(armed=armed, screens=[dict(number=n, name=v[0], ip=v[1], port=v[2], hints=hints(n))
                                      for n, v in hall.SCREENS.items()],
                recent=list(recent), results=hall.readings())


def arm(data):
    global armed
    if type(data.get("armed")) is not bool:
        raise ValueError("请选择打开或关闭。")
    armed = data["armed"]
    return state()


def log(line):
    """A console paused by a click blocks writes. Serving and replies never wait for it."""
    threading.Thread(target=print, args=(line,), kwargs={"flush": True}, daemon=True).start()


def send_route(data):
    entry = send(data.get("number"), data.get("page"), data.get("media"))
    log(f"已发送 · {entry['number']} 号 {entry['name']} · {entry['method']} {entry['dest']}"
        f" · 本机出口 IP {entry['local']}")
    return {"sent": entry, "recent": list(recent)}


def record_route(data):
    row = record(data.get("number"), data.get("page"), data.get("method"), data.get("status"), data.get("title"))
    return {"result": row, "results": hall.readings()}


def forget_route(data):
    return {"results": forget(data.get("index"))}


ROUTES = {"/api/arm": arm, "/api/ping": lambda data: {"pings": [ping(data["number"])] if data.get("number") is not None
                                                      else ping_all()},
          "/api/send": send_route, "/api/record": record_route, "/api/results/delete": forget_route}


class Handler(BaseHTTPRequestHandler):
    server_version = "HallCheck"

    def log_message(self, *args):
        pass

    def reply(self, data, status=200, content_type="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.reply(PAGE.read_bytes(), content_type="text/html; charset=utf-8")
        elif self.path == "/api/state":
            self.reply(state())
        else:
            self.reply({"detail": "没有这个地址。"}, 404)

    def do_POST(self):
        try:
            # Only this page may drive the hall. Other sites in the browser must not.
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}:
                raise PermissionError
            if self.headers.get_content_type() != "application/json":
                raise ValueError("只接受本页面的请求。")
            route = ROUTES.get(self.path)
            if route is None:
                return self.reply({"detail": "没有这个地址。"}, 404)
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("请求内容无效。")
            self.reply(route(data))
        except PermissionError:
            self.reply({"detail": "只接受本页面的请求。"}, 403)
        except ValueError as exc:
            self.reply({"detail": str(exc)}, 400)
        except OSError:
            self.reply({"detail": "本机文件或网络操作失败，请检查后重试。"}, 500)


class Server(ThreadingHTTPServer):
    # On Windows, address reuse lets a second process share the port. Refuse instead.
    allow_reuse_address = False
    daemon_threads = True


def announce(url, open_browser):
    if open_browser:
        webbrowser.open(url)
    log(f"展厅屏幕测试网页 · {url}\n启动不会发指令。保持此窗口打开，关闭即停止。")


def main(*, port=8014, open_browser=True):
    try:
        server = Server(("127.0.0.1", port), Handler)
    except OSError:
        print(f"端口 {port} 已被占用，可能已经开着一个测试网页。请先关闭它。", file=sys.stderr)
        return 1
    threading.Thread(target=announce, args=(f"http://127.0.0.1:{server.server_port}/", open_browser),
                     daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8014))
