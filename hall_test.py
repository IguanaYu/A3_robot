"""On-site screen check. The first stage uses only Python's standard library."""
import json
import socket
import struct
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

# 展厅后台 center/config/config.yaml 中的设备编号、屏幕名、播控 IP 和 UDP 端口。
SCREENS = {
    1: ("公司介绍", "10.7.101.245", 19059),
    2: ("发展历程", "10.7.101.244", 19059),
    3: ("科技矩阵", "10.7.101.243", 19059),
    4: ("核心技术能力", "10.7.101.240", 19059),
    5: ("智慧浪潮", "10.7.101.241", 19059),
    6: ("创新生态", "10.7.101.242", 19059),
    7: ("未来展望", "10.7.101.247", 18959),
}
RESULTS = Path(__file__).with_name("hall-results.jsonl")
API = "http://127.0.0.1:8012/api/screens"


def frame(page, media=None):
    if media not in (None, "pause", "play"):
        raise ValueError("媒体操作只支持 pause 或 play。")
    if media and type(page) is not int:
        raise ValueError("请指定当前视频的实际页码。")
    if page in ("next", "prev"):
        return struct.pack("<I6HB", 0x55CC55CC, 0, 0x0101, 1, 5, 388, 1, int(page == "next"))
    if type(page) is not int or not 1 <= page <= 65536:
        raise ValueError("页码应为 1 至 65536 内的实际页码。")
    # Historical center/test/tools.py StopPage sends 133; PlayTool uses 366.
    tag = 133 if media == "pause" else 366
    return struct.pack("<I6HI", 0x55CC55CC, 0, 0x0101, page - 1, 8, tag, 4, page - 1)


def menu():
    print("\n展厅直连测试  ·  不启动机器人，不自动切页")
    for number, (name, ip, port) in SCREENS.items():
        print(f"  {number}   {ip}:{port}   {name}")
    print("""
先记住原页，确认现场允许切换。以下命令每次只作用于一块屏。
  屏号 pause 当前页码    测视频暂停（实验，需确认）
  屏号 play  当前页码    再发播放，观察续播还是重头播
  1 2       公司介绍 → 第 2 页      1 1       公司介绍 → 第 1 页
  1 next    公司介绍 → 下一页       1 prev    公司介绍 → 上一页
  5 2       智慧浪潮 → 第 2 页      5 1       智慧浪潮 → 第 1 页
  list      显示帮助               q         退出
  results   查看本机现场记录        sync      将已核实的绝对页码加入工作台
  test 1 2  通过新版工作台复测已导入页面（不直发）
""")


def readings():
    if not RESULTS.exists():
        return []
    return [json.loads(line) for line in RESULTS.read_text(encoding="utf-8").splitlines() if line.strip()]


def record(method, number, page):
    name, ip, port = SCREENS[number]
    if method == "视频暂停":
        status = input("实际反应（如暂停、无变化、黑屏）> ").strip()[:80] or "未核实"
    elif method == "视频播放":
        status = input("实际反应（如原处续播、从头重播、无变化）> ").strip()[:80] or "未核实"
    else:
        value = input("实际画面正确？y=正确，n=未变化/错屏，回车=未核实 > ").strip().lower()
        status = {"y": "正确", "n": "异常"}.get(value, "未核实")
    title = ""
    if status == "正确" and type(page) is int and method == "直连":
        title = input("实际页面名称（可直接回车）> ").strip()[:80]
    result = dict(time=datetime.now().isoformat(timespec="seconds"), method=method,
                  number=number, name=name, ip=ip, port=port, page=page, status=status, title=title)
    with RESULTS.open("a", encoding="utf-8") as out:
        out.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(f"已记录 · {status}")


def approved(rows):
    pages = {}
    # 旧记录的编号可能已指向另一块屏。按设备信息匹配，排除旧首页和端口变更的记录。
    by_device = {device: number for number, device in SCREENS.items()}
    for row in rows:
        n = by_device.get((row["name"], row["ip"], row["port"]))
        p = row["page"]
        if row["method"] != "直连" or type(p) is not int or n is None:
            continue
        frame(p)
        if row["status"] == "正确":
            pages[n, p] = row["title"] or pages.get((n, p)) or f"第 {p} 页"
        else:
            pages.pop((n, p), None)
    return pages


def api(path="", data=None):
    import httpx
    try:
        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.get(API) if data is None else client.post(API + path, json=data)
    except httpx.HTTPError as exc:
        raise ValueError("无法连接本机 8012，请先启动新版工作台。") from exc
    if r.status_code == 404:
        raise ValueError("8012 仍为旧版。先结束现场任务，再按说明重启新版工作台。记录已保留。")
    if not r.is_success:
        raise ValueError(f"工作台拒绝操作（{r.status_code}），请检查目录、连接模式和节目状态。")
    return r.json()


def match_screen(catalog, number):
    name, ip, port = SCREENS[number]
    screen = next((s for s in catalog["screens"] if s["ip"] == ip), None)
    if screen and (screen["port"] != port or screen["name"] != name):
        raise ValueError(f"{ip} 已有不同设备名称或端口，请在工作台核对。")
    if not screen and any(s["name"] == name for s in catalog["screens"]):
        raise ValueError(f"工作台已有同名屏 {name}，请先核对 IP。")
    return screen


def sync():
    pages = approved(readings())
    if not pages:
        print("没有已核实的直连页码。用「1 2」等指定页码测试，画面正确后输入 y。")
        return
    catalog = api()
    added = []
    for (number, page), title in sorted(pages.items()):
        name, ip, port = SCREENS[number]
        screen = match_screen(catalog, number)
        if screen is None:
            screen = dict(id=uuid4().hex, name=name, alias=f"{number}号屏", ip=ip, port=port, pages=[])
            catalog["screens"].append(screen)
        if any(p["number"] == page for p in screen["pages"]):
            continue
        if any(p["name"] == title for p in screen["pages"]):
            raise ValueError(f"{name} 已有同名页面「{title}」，请先核对。未保存。")
        screen["pages"].append(dict(id=uuid4().hex, name=title, number=page))
        added.append(f"{number}号屏 {name} {ip}:{port} → 第 {page} 页「{title}」")
    if not added:
        print("所有核实的页码均已在目录中，不修改现有配置。")
        return
    print("将新增以下页面，保留原目录和连接模式，不发送指令。", *added, sep="\n")
    if input("输入 y 确认保存到工作台 > ").strip().lower() == "y":
        api("/save", catalog)
        print("已加入工作台。重新打开屏幕管理，选人工核对并保存，再输入 test 1 2 等复测指令。")
    else:
        print("已取消，未写入。")


def test_workbench(number, page):
    catalog = api()
    screen = match_screen(catalog, number)
    item = next((p for p in screen["pages"] if p["number"] == page), None) if screen else None
    if not item:
        raise ValueError("工作台目录没有此屏或页码，请先核对并导入。")
    if catalog["mode"] == "off":
        raise ValueError("请在工作台的屏幕管理选择人工核对并保存。")
    ref = dict(screen=screen["id"], page=item["id"], target=f"{screen['ip']}:{screen['port']}/{page}")
    if api("/trial", ref).get("state") != "sent":
        raise ValueError("工作台没有返回已发送状态，请现场核对。")


def command(words):
    if not words or words == ["list"]:
        menu()
        return
    if words == ["sync"]:
        return sync()
    if words == ["results"]:
        rows = readings()
        for r in rows:
            print(r["time"], r["method"], r["name"], r["page"], r["status"], r["title"])
        print(f"共 {len(rows)} 条记录 · {RESULTS}")
        return
    via = words[0] == "test"
    args = words[1:] if via else words
    media = None
    if not via and len(args) == 3 and args[1] in ("pause", "play"):
        media = args[1]
        args = [args[0], args[2]]
    if len(args) != 2 or args[0] not in {str(n) for n in SCREENS}:
        raise ValueError("格式为 屏号 页码，例如 1 2。输入 list 查看全部指令。")
    number = int(args[0])
    page = int(args[1]) if args[1].isascii() and args[1].isdecimal() else args[1]
    packet = frame(page, media)
    name, ip, port = SCREENS[number]
    method = {"pause": "视频暂停", "play": "视频播放"}.get(media, "工作台" if via else "直连")
    dest = {"prev": "上一页", "next": "下一页"}.get(page, f"第 {page} 页")
    print(f"{method} · {number} 号 {name} · {ip}:{port} → {dest}")
    if media and input("实验指令，请确认该屏正在播放此页视频。可能中断或重播，输入 y 发送 > ").strip().lower() != "y":
        print("已取消，未发送。")
        return
    if via:
        if type(page) is not int:
            raise ValueError("工作台复测请指定绝对页码。")
        test_workbench(number, page)
    else:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2)
            sock.connect((ip, port))
            sock.send(packet)
            print("本机出口 IP", sock.getsockname()[0])
    print("指令已发送，UDP 无回执。请确认目标屏和实际画面。")
    record(method, number, page)


def main():
    args = sys.argv[1:]
    if not args:
        menu()
    while True:
        try:
            words = args or input("展厅 > ").strip().lower().split()
            if words in (["q"], ["exit"]):
                return 0
            if words:
                command(words)
        except (EOFError, KeyboardInterrupt):
            print("\n退出测试。")
            return 0
        except (ValueError, OSError, ImportError, KeyError) as exc:
            print(f"请核对 · {exc}")
            if args:
                return 1
        if args:
            return 0


if __name__ == "__main__":
    sys.exit(main())
