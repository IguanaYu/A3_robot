"""The hall web front end shares the CLI's frames, devices and result log. Nothing is sent."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import hall_test as hall
import hall_web as web


class HallWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patchers = [patch.object(hall, "RESULTS", Path(tmp.name) / "hall-results.jsonl"),
                    patch.object(web, "armed", True), patch.object(web, "recent", deque(maxlen=50))]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = web.Server(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def call(self, path, data=None, type="application/json", raw=False, **headers):
        body = data.encode() if raw else None if data is None else json.dumps(data).encode()
        request = urllib.request.Request(self.url + path, body, {"Content-Type": type, **headers})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    @contextmanager
    def wire(self):
        # Only hall_web's socket is faked; the test client keeps the real one.
        with patch.object(web, "socket") as module:
            sock = module.socket.return_value.__enter__.return_value
            sock.getsockname.return_value = ("10.7.157.96", 5000)
            yield module, sock

    def test_send_uses_the_cli_frame_and_device(self):
        with self.wire() as (_, sock), patch.object(web, "log"):
            for number, (name, ip, port) in hall.SCREENS.items():
                for page, media in [(2, None), ("next", None), ("prev", None), (6, "pause"), (6, "play")]:
                    with self.subTest(screen=name, page=page, media=media):
                        status, data = self.call("/api/send", dict(number=number, page=page, media=media))
                        self.assertEqual(status, 200)
                        self.assertEqual((data["sent"]["name"], data["sent"]["local"]), (name, "10.7.157.96"))
                        sock.connect.assert_called_with((ip, port))
                        sock.send.assert_called_with(hall.frame(page, media))
                        self.assertEqual((data["sent"]["number"], data["sent"]["method"]),
                                         (number, web.METHODS.get(media, "直连")))
            self.assertEqual(len(data["recent"]), 35)

    def test_bad_or_unarmed_sends_never_reach_a_socket(self):
        bad = [dict(number=99, page=2), dict(number="1", page=2), dict(number=1, page=0), dict(number=1, page=70000),
               dict(number=1, page="five"), dict(number=1, page=True), dict(number=1, page="next", media="pause"),
               dict(number=1, page=6, media="stop"), dict(number=1)]
        with self.wire() as (module, _):
            for data in bad:
                with self.subTest(data=data):
                    self.assertEqual(self.call("/api/send", data)[0], 400)
            with patch.object(web, "armed", False):
                self.assertEqual(self.call("/api/send", dict(number=1, page=2))[0], 400)
            self.assertEqual(self.call("/api/send", dict(number=1, page=2), Origin="http://evil.example")[0], 403)
            self.assertEqual(self.call("/api/send", dict(number=1, page=2), type="text/plain")[0], 400)
            self.assertEqual(self.call("/api/send", "{not json", raw=True)[0], 400)
            self.assertEqual(self.call("/api/send", "[1, 2]", raw=True)[0], 400)
            module.socket.assert_not_called()
            self.assertEqual(self.call("/api/state")[1]["recent"], [])

    def test_records_feed_the_cli_sync_and_results(self):
        rows = [(1, 6, "直连", "正确", "公司简介"), (1, 5, "直连", "正确", ""), (1, 7, "直连", "异常", "黑屏"),
                (1, "next", "直连", "正确", ""), (1, 6, "视频暂停", "未核实", "画面停住"),
                (7, 2, "直连", "正确", "未来展望首页")]
        for number, page, method, status, title in rows:
            self.assertEqual(self.call("/api/record", dict(number=number, page=page, method=method,
                                                           status=status, title=title))[0], 200)
        readings = hall.readings()
        self.assertEqual(len(readings), len(rows))
        self.assertEqual(readings[0], dict(time=readings[0]["time"], method="直连", number=1, name="公司介绍",
                                           ip="10.7.101.245", port=19059, page=6, status="正确", title="公司简介"))
        # Only verified absolute direct pages reach the workbench; the last verdict wins.
        self.assertEqual(hall.approved(readings), {(1, 5): "第 5 页", (1, 6): "公司简介", (7, 2): "未来展望首页"})
        for data in [dict(number=1, page=6, method="直连", status="也许", title=""),
                     dict(number=1, page="next", method="视频播放", status="正确", title=""),
                     dict(number=1, page=6, method="播放", status="正确", title="")]:
            self.assertEqual(self.call("/api/record", data)[0], 400)
        self.assertEqual(len(hall.readings()), len(rows))
        with patch.object(web, "armed", False):
            self.assertEqual(self.call("/api/record", dict(number=1, page=9, method="直连", status="正确", title=""))[0], 200)
        status, data = self.call("/api/results/delete", {"index": 2})
        self.assertEqual((status, [r["page"] for r in data["results"]]), (200, [6, 5, "next", 6, 2, 9]))
        self.assertEqual([r["page"] for r in hall.readings()], [6, 5, "next", 6, 2, 9])
        self.assertEqual(self.call("/api/results/delete", {"index": 99})[0], 400)
        self.assertEqual(self.call("/api/results/delete", {"index": "2"})[0], 400)

    def test_state_arm_ping_and_page(self):
        with patch.object(web, "armed", False):
            self.assertFalse(self.call("/api/state")[1]["armed"])
            self.assertEqual(self.call("/api/arm", {"armed": "yes"})[0], 400)
            self.assertTrue(self.call("/api/arm", {"armed": True})[1]["armed"])
            self.assertFalse(self.call("/api/arm", {"armed": False})[1]["armed"])
        outputs = iter([Mock(returncode=0, stdout="时间<1ms".encode("gbk")), Mock(returncode=0, stdout=b"time=6ms TTL=60"),
                        Mock(returncode=1, stdout=b"")])
        run = Mock(side_effect=lambda *a, **k: next(outputs))
        with patch.object(web.subprocess, "run", run):
            self.assertEqual(self.call("/api/ping", {"number": 1})[1]["pings"], [dict(number=1, ok=True, ms=1)])
            self.assertEqual(self.call("/api/ping", {"number": 7})[1]["pings"], [dict(number=7, ok=True, ms=6)])
            self.assertEqual(self.call("/api/ping", {"number": 1})[1]["pings"], [dict(number=1, ok=False, ms=None)])
            self.assertEqual(self.call("/api/ping", {"number": 70})[0], 400)
            self.assertEqual(sorted(c.args[0][-1] for c in run.call_args_list),
                             ["10.7.101.245", "10.7.101.245", "10.7.101.247"])
        with urllib.request.urlopen(self.url + "/", timeout=5) as response:
            page = response.read().decode("utf-8")
        self.assertIn("展厅屏幕测试", page)
        with tempfile.TemporaryDirectory() as folder:
            catalog = Path(folder) / "catalog.json"
            catalog.write_text(json.dumps({"screens": [dict(ip="10.7.101.245", pages=[
                dict(number=2, name="公司荣誉")])]}), encoding="utf-8")
            with patch.object(web, "CATALOG", catalog):
                # Chips come from the workbench catalogue, one playback computer at a time.
                self.assertEqual([s["hints"] for s in self.call("/api/state")[1]["screens"]][:2],
                                 [[dict(page=2, note="公司荣誉")], []])
            catalog.write_text("{not json", encoding="utf-8")
            with patch.object(web, "CATALOG", catalog):
                self.assertEqual(self.call("/api/state")[1]["screens"][0]["hints"], [])
        self.assertEqual(self.call("/api/nothing", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
