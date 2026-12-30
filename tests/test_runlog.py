"""The run log: file format, request probe, fail-safety, and the breakdown tables the page shows."""
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import runlog
from guide import GuideRun, Stopped
from virtual_robot import DEVICE, Robot, sandbox


class Clock:
    """Every monotonic read advances 100 ms, so durations in the log are exact."""

    def __init__(self):
        self.now = 5000.0

    def monotonic(self):
        self.now += 0.1
        return self.now

    def time(self):
        return time.time()


def make_program(points):
    return {"name": "标准接待", "stops": [{"point": p, "plan": {
        "travelText": "前往" + p["name"],
        "parts": [{"text": p["name"] + "开场"}, {"text": p["name"] + "详细讲解"}],
    }} for p in points[:4]]}


class RunLogTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.log = runlog.RunLog(self.root / "runlogs", "test")
        stack.callback(self.log.close)
        stack.enter_context(patch.object(runlog, "_active", self.log))

    def lines(self):
        return runlog.download(self.root / "runlogs", self.log.path.name) if self.log.path else []

    def test_nothing_is_written_until_the_first_event(self):
        fresh = runlog.RunLog(self.root / "fresh", "live")
        self.assertFalse((self.root / "fresh").exists())
        fresh.event("tour", runlog.EV_LOAD, program="接待")
        listing = runlog.files(self.root / "fresh")
        self.assertEqual(len(listing), 1)
        self.assertEqual((listing[0]["mode"], listing[0]["events"]), ("live", 1))
        self.assertEqual(listing[0]["sessions"], [{"id": "boot", "program": "接待", "map_id": None, "address": None,
                                                   "runs": 0, "started_at": None, "ended_at": None, "outcome": None,
                                                   "errors": 0, "events": 1}])

    def test_event_line_has_time_sequence_and_thread(self):
        self.log.event("tour", "控制指令", data={"action": "pause"})
        row = self.lines()[0]
        self.assertEqual(row["ev"], "event")
        self.assertEqual((row["cat"], row["name"], row["session"], row["seq"]), ("tour", "控制指令", "boot", 1))
        self.assertEqual((row["th"], row["level"], row["data"]), ("MainThread", "info", {"action": "pause"}))
        self.assertIn("T", row["t"])

    def test_span_pairs_with_duration_and_request_summary(self):
        runlog.event("tour", runlog.EV_START)
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待", map_id="22")
        with runlog.span("nav", runlog.PRECHECK, point="1号屏") as data:
            with runlog.http("/api/call mm.get_current_working_map"):
                pass
            data["extra"] = 1
            with runlog.span("nav", runlog.NAV_START) as inner:
                inner["sent"] = True
        rows = self.lines()
        self.assertEqual([r["ev"] for r in rows], ["event", "event", "begin", "http", "begin", "end", "end"])
        self.assertEqual([r["session"] for r in rows], ["boot", "s1", "s1", "s1", "s1", "s1", "s1"])
        begin, request, nested, nested_end, end = rows[2:]
        self.assertEqual((begin["name"], begin["parent"]), (runlog.PRECHECK, None))
        self.assertEqual((request["span"], request["ok"], request["cat"]), (begin["id"], True, "http"))
        self.assertEqual(nested["parent"], begin["id"])
        self.assertEqual((end["id"], end["ok"], end["err"]), (begin["id"], True, None))
        self.assertGreaterEqual(end["dur_ms"], 0)
        self.assertEqual(end["http"], {"n": 1, "ms": request["dur_ms"], "max": request["dur_ms"]})
        self.assertEqual((end["data"], nested_end["data"]), ({"point": "1号屏", "extra": 1}, {"sent": True}))
        self.assertIsNone(nested_end["http"])

    def test_span_records_the_error_and_lets_it_through(self):
        with self.assertRaises(ValueError):
            with runlog.span("settle", runlog.DEPART_SETTLE):
                raise ValueError("未停稳")
        end = self.lines()[-1]
        self.assertEqual((end["ev"], end["ok"], end["err"]), ("end", False, "未停稳"))

    def test_request_probe_reraises_unchanged(self):
        class Boom(Exception):
            pass

        with self.assertRaises(Boom):
            with runlog.http("/api/call x"):
                raise Boom("设备无响应")
        row = self.lines()[0]
        self.assertEqual((row["ev"], row["name"], row["ok"], row["err"]), ("http", "/api/call x", False, "设备无响应"))
        self.assertNotIn("span", row)

    def test_open_span_closes_by_hand(self):
        runlog.open_span("nav", runlog.NAV_CONFIRM).__exit__()
        end = self.lines()[-1]
        self.assertEqual((end["ev"], end["name"], end["ok"]), ("end", runlog.NAV_CONFIRM, True))

    def test_detached_log_is_a_noop(self):
        with patch.object(runlog, "_active", None):
            with runlog.span("nav", "x", a=1) as data:
                data["b"] = 2
            with runlog.http("y"):
                pass
            runlog.event("tour", "z")
            runlog.session("q", "tour", runlog.EV_LOAD)
            runlog.open_span("nav", "w").__exit__()
        self.assertEqual(self.lines(), [])

    def test_unusable_directory_never_raises(self):
        blocked = self.root / "blocked"
        blocked.write_text("not a directory")
        log = runlog.RunLog(blocked / "runlogs", "live")
        log.event("tour", "控制指令")
        with log.span("nav", "x"):
            pass
        log.event("tour", "再来")
        self.assertFalse((blocked / "runlogs").exists())
        # One warning per line: two events plus the start and end of the span.
        self.assertEqual(log.failures, 4)

    def test_write_errors_never_raise(self):
        self.log.event("tour", "控制指令")
        with patch.object(self.log.handle, "write", side_effect=OSError("磁盘已满")):
            self.log.event("tour", "再来")
            with self.log.span("nav", "x"):
                pass
        self.assertEqual(len(self.lines()), 1)

    def test_files_older_than_retention_are_removed(self):
        logs = self.root / "runlogs"
        logs.mkdir()
        old = logs / "20200101-000000_live.jsonl"
        old.write_text("{}\n")
        stale = time.time() - (runlog.RETENTION_DAYS + 1) * 86400
        os.utime(old, (stale, stale))
        self.log.event("tour", "控制指令")
        self.assertFalse(old.exists())
        self.assertEqual(len(runlog.files(logs)), 1)

    def test_file_names_are_validated_before_reading(self):
        self.assertFalse(runlog.valid_name("../tour-programs.json"))
        self.assertFalse(runlog.valid_name("notes.jsonl"))
        self.assertFalse(runlog.valid_name(""))
        self.assertFalse(runlog.valid_name("20261230-101010_live.jsonl/.."))
        self.assertTrue(runlog.valid_name("20261230-101010-2_live.jsonl"))
        self.assertEqual(runlog.describe("20261230-101010-2_live.jsonl"),
                         {"started_at": "2026-12-30T10:10:10", "mode": "live", "part": 2})

    def test_failed_steps_count_as_errors_in_the_session(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        with self.assertRaises(ValueError):
            with runlog.span("settle", runlog.DEPART_SETTLE):
                raise ValueError("未停稳")
        runlog.event("tour", "本站出错", level="error", data={"error": "x"})
        s1 = runlog.files(self.root / "runlogs")[0]["sessions"][-1]
        self.assertEqual((s1["id"], s1["errors"]), ("s1", 2))


class BreakdownTests(unittest.TestCase):
    """A two-station playback as the player records it, with a hand-driven clock."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.log = runlog.RunLog(self.root / "runlogs", "test")
        stack.callback(self.log.close)
        stack.enter_context(patch.object(runlog, "_active", self.log))
        self.clock = Clock()
        stack.enter_context(patch.object(runlog, "time", self.clock))

    def rows(self):
        return runlog.download(self.root / "runlogs", self.log.path.name)

    def speech(self, index):
        with runlog.span("tts", runlog.PART, index=index):
            with runlog.span("tts", runlog.SPEECH_REQUEST):
                pass
            with runlog.span("tts", runlog.WAIT_START):
                pass
            with runlog.span("tts", runlog.SPEAKING):
                with runlog.http("/api/call agent.get_audio_status"):
                    pass

    def station(self, index, *, journey, motion=False, extra=False, background=False):
        with runlog.span("station", runlog.STATION, index=index, point=f"P{index}") as log:
            worker = None
            if background:
                def settle():
                    with runlog.span("settle", runlog.ARRIVAL_SETTLE):
                        pass
                worker = Thread(target=settle, name="a3u-arrival-settle")
            with runlog.span("nav", runlog.PRECHECK):
                with runlog.http("/api/call mm.get_current_working_map"):
                    pass
            if journey:
                with runlog.span("nav", runlog.NAV_START):
                    with runlog.http("/api/call pnc.planning_navi_to_goal"):
                        pass
                runlog.open_span("nav", runlog.NAV_CONFIRM).__exit__()
                with runlog.span("nav", runlog.TRAVEL):
                    with runlog.http("/api/call pnc.action_get_state"):
                        pass
                if worker:
                    worker.start()
                with runlog.span("station", runlog.ARRIVAL):
                    with runlog.http("UDP 切屏 P2 · 第 1 页"):
                        pass
                if worker:
                    worker.join()
            log["journey"] = journey
            self.speech(1)
            if extra:
                with runlog.span("nav", runlog.STATION_CHECK):
                    with runlog.http("/api/call mm.get_topo_msgs"):
                        pass
                with runlog.span("screen", runlog.DISPLAY_WAIT, mode="延时 500 毫秒"):
                    pass
                self.speech(2)
            if motion:
                with runlog.span("motion", runlog.TAIL):
                    pass
            if motion:
                with runlog.span("settle", runlog.DEPART_SETTLE):
                    with runlog.http("/api/ros2/probe/topic"):
                        pass
            with runlog.span("tour", runlog.CHECKPOINT):
                pass

    def test_station_changes_are_split_into_steps_that_add_up(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待", map_id="22")
        runlog.event("tour", runlog.EV_START, program="接待")
        self.station(1, journey=True, motion=True)
        self.station(2, journey=True)
        runlog.event("tour", runlog.EV_STOP, phase="finished")
        rows = self.rows()
        listing = runlog.files(self.root / "runlogs")[0]["sessions"]
        self.assertEqual([(s["id"], s["program"], s["runs"], s["outcome"], s["errors"]) for s in listing],
                         [("s1", "接待", 1, "finished", 0)])
        first, second = runlog.transitions(rows)
        self.assertEqual((first["from"], first["to"], first["total_ms"]), ("开始播放", "第 1 站 · P1", 2400.0))
        self.assertEqual({s["key"]: s["ms"] for s in first["steps"]}, {
            "tail": 0.0, "settle": 0.0, "join": 0.0, "checkpoint": 0.0, "precheck": 300.0, "send": 300.0,
            "confirm": 100.0, "travel": 300.0, "arrival": 300.0, "speak": 200.0, "other": 0.0, "unassigned": 900.0})
        self.assertEqual((second["from"], second["to"], second["total_ms"]), ("第 1 站 · P1", "第 2 站 · P2", 3400.0))
        self.assertEqual({s["key"]: s["ms"] for s in second["steps"]}, {
            "tail": 100.0, "settle": 300.0, "join": 0.0, "checkpoint": 100.0, "precheck": 300.0, "send": 300.0,
            "confirm": 100.0, "travel": 300.0, "arrival": 300.0, "speak": 200.0, "other": 0.0, "unassigned": 1400.0})
        # Every tick of the fake clock that no step covers shows up as unassigned, so a row always adds up.
        for row in (first, second):
            self.assertEqual(sum(s["ms"] for s in row["steps"]), row["total_ms"])
            self.assertEqual(row["interrupted"], [])
            self.assertEqual(row["slowest"]["ms"], 300.0)
        send = next(s for s in second["steps"] if s["key"] == "send")
        self.assertEqual([(h["name"], h["ms"], h["ok"]) for h in send["http"]], [("/api/call pnc.planning_navi_to_goal", 100.0, True)])
        settle = next(s for s in second["steps"] if s["key"] == "settle")
        self.assertEqual(settle["http"][0]["name"], "/api/ros2/probe/topic")
        arrival = next(s for s in second["steps"] if s["key"] == "arrival")
        self.assertEqual(arrival["http"][0]["name"], "UDP 切屏 P2 · 第 1 页")

    def test_paragraph_gaps_are_split_into_steps(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        self.station(1, journey=False, extra=True)
        gap, = runlog.gaps(self.rows())
        self.assertEqual((gap["station"], gap["from_part"], gap["to_part"]), ("第 1 站 · P1", 1, 2))
        self.assertEqual({s["key"]: s["ms"] for s in gap["steps"]},
                         {"tail": 0.0, "check": 300.0, "display": 100.0, "speak": 200.0, "other": 0.0, "unassigned": 600.0})

    def test_a_resumed_worker_starts_the_next_window(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        runlog.event("tour", runlog.EV_START)
        self.station(1, journey=True, motion=True)
        runlog.event("tour", runlog.EV_START, resumed=True)
        self.station(2, journey=True)
        second = runlog.transitions(self.rows())[1]
        self.assertEqual((second["from"], second["to"]), ("继续播放", "第 2 站 · P2"))
        steps = {s["key"]: s["ms"] for s in second["steps"]}
        self.assertEqual((steps["tail"], steps["settle"], steps["checkpoint"]), (0.0, 0.0, 0.0))
        self.assertEqual((steps["precheck"], steps["send"], second["total_ms"]), (300.0, 300.0, 2400.0))

    def test_an_operator_stop_ends_a_step_without_failing_it(self):
        with self.assertRaises(Stopped):
            with runlog.span("nav", runlog.TRAVEL):
                raise Stopped()
        end = self.rows()[-1]
        self.assertEqual((end["ok"], end["err"], end["stopped"]), (None, None, True))
        self.assertEqual(runlog._sessions(self.rows())[0]["errors"], 0)

    def test_an_interrupted_station_shows_its_own_steps(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        runlog.event("tour", runlog.EV_START)
        self.station(1, journey=True)
        # Station 2 stops on the way: no speech, so its window ends with the station itself.
        with self.assertRaises(Stopped), runlog.span("station", runlog.STATION, index=2, point="P2") as log:
            log["journey"] = True
            with runlog.span("nav", runlog.PRECHECK):
                pass
            with runlog.span("nav", runlog.TRAVEL):
                raise Stopped()
        second = runlog.transitions(self.rows())[1]
        steps = {s["key"]: s["ms"] for s in second["steps"]}
        self.assertEqual((steps["precheck"], steps["travel"]), (100.0, 100.0))
        self.assertEqual(steps["other"], 0.0)
        self.assertEqual(second["interrupted"], [])
        self.assertEqual(sum(s["ms"] for s in second["steps"]), second["total_ms"])

    def test_stops_inside_a_window_are_flagged(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        runlog.event("tour", runlog.EV_START)
        self.station(1, journey=True)
        with runlog.span("nav", runlog.CANCEL_TRIP):
            pass
        self.station(2, journey=True)
        second = runlog.transitions(self.rows())[1]
        self.assertEqual(second["interrupted"], [runlog.CANCEL_TRIP])
        self.assertEqual(next(s for s in second["steps"] if s["key"] == "other")["ms"], 100.0)

    def test_background_work_is_reported_beside_the_row_not_added(self):
        runlog.session("s1", "tour", runlog.EV_LOAD, program="接待")
        runlog.event("tour", runlog.EV_START)
        self.station(1, journey=True, background=True)
        first, = runlog.transitions(self.rows())
        self.assertEqual([(p["name"], p["th"], p["ok"]) for p in first["parallel"]],
                         [(runlog.ARRIVAL_SETTLE, "a3u-arrival-settle", True)])
        self.assertEqual(next(s for s in first["steps"] if s["key"] == "other")["ms"], 0.0)
        # The shared fake clock ticks for both threads; that time lands in unassigned instead of double counting.
        self.assertEqual(sum(s["ms"] for s in first["steps"]), first["total_ms"])


class StartUpTests(unittest.TestCase):
    def test_the_workbench_log_opens_only_at_server_start(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        with patch.object(runlog, "_active", None), patch.object(runlog, "_suppressed", False):
            self.assertIsNone(runlog.active())
            log = runlog.ensure(root / "runlogs", mode="live")
            self.assertIsNotNone(log)
            self.assertIs(runlog.ensure(root / "elsewhere"), log)
            self.assertFalse((root / "runlogs").exists())
            log.event("system", "服务启动")
            self.assertEqual(runlog.files(root / "runlogs")[0]["mode"], "live")
        with patch.object(runlog, "_active", None), patch.object(runlog, "_suppressed", True):
            self.assertIsNone(runlog.ensure(root / "suppressed"))
        self.assertFalse((root / "elsewhere").exists())
        self.assertFalse((root / "suppressed").exists())


class RecordedTourTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.robot = Robot()
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.tour = sandbox(stack, self.robot, self.root, log=True)
        # Windows keeps an open file locked, so close the log before the sandbox directory goes.
        stack.callback(lambda: runlog.active() and runlog.active().close())
        wait = GuideRun.wait
        stack.enter_context(patch.object(GuideRun, "wait", lambda run, seconds=0.32: wait(run, 0.006)))
        self.client = stack.enter_context(TestClient(app.app))
        self.points = self.post("map")["points"]
        self.program = self.save(make_program(self.points))
        self.control("load", program_id=self.program["id"], revision=self.program["revision"])

    def post(self, path, status=200, **values):
        result = self.client.post("/api/" + path, json={**DEVICE, **values})
        self.assertEqual(result.status_code, status, result.text[:400])
        return result.json()

    def save(self, program):
        return self.post("tour/save", program=program)["programs"][0]

    def control(self, action, index=None, status=200, **values):
        live = self.tour.live
        data = dict(action=action, index=index, session_id=live.id if live else "", version=live.version if live else "")
        return self.post("tour/control", status, **{**data, **values})

    def until(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail(str((self.tour.live.phase, self.tour.live.message)))

    def recorded(self, **params):
        listing = self.client.get("/api/runlog/files").json()
        self.assertEqual(listing["mode"], "offline")
        record, = listing["files"]
        played, = [s for s in record["sessions"] if s["runs"]]
        query = {"file": record["name"], "session": played["id"], **params}
        return played, query

    def test_playback_is_recorded_and_breakable_down(self):
        self.control("resume")
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.tour.live.phase, "finished", self.tour.live.message)
        played, query = self.recorded()
        self.assertEqual((played["program"], played["runs"], played["outcome"], played["errors"]),
                         ("标准接待", 1, "finished", 0))
        summary = self.client.get("/api/runlog/summary", params=query).json()
        self.assertEqual(len(summary["transitions"]), 4)
        self.assertEqual(len(summary["gaps"]), 4)
        first, second = summary["transitions"][:2]
        self.assertEqual((first["from"], first["to"]), ("开始播放", f"第 1 站 · {self.points[0]['name']}"))
        self.assertEqual((second["from"], second["to"]), (f"第 1 站 · {self.points[0]['name']}", f"第 2 站 · {self.points[1]['name']}"))
        self.assertTrue(second["journey"])
        steps = {s["key"]: s for s in second["steps"]}
        # The simulated device reports running at once, so "等设备确认出发" can be rounded to zero here.
        for key in ("precheck", "send", "travel", "arrival", "speak"):
            self.assertGreater(steps[key]["ms"], 0, key)
        self.assertEqual(sum(s["ms"] for s in second["steps"]), second["total_ms"])
        self.assertTrue(any("planning_navi_to_goal" in h["name"] for h in steps["send"]["http"]))
        self.assertTrue(all(h["ok"] for s in second["steps"] for h in s["http"]))
        events = self.client.get("/api/runlog/events", params=query).json()["events"]
        begun = {e["name"] for e in events if e["ev"] == "begin"}
        for name in (runlog.STATION, runlog.PRECHECK, runlog.NAV_START, runlog.NAV_CONFIRM, runlog.TRAVEL,
                     runlog.TRAVEL_SPEECH, runlog.ARRIVAL, runlog.ARRIVAL_SETTLE, runlog.PART, runlog.SPEECH_REQUEST,
                     runlog.WAIT_START, runlog.SPEAKING, runlog.CHECKPOINT):
            self.assertIn(name, begun)
        self.assertIn("a3u-arrival-settle", {e["th"] for e in events})
        self.assertEqual({e["name"] for e in events if e["ev"] == "event" and e["cat"] in {"nav", "tour"}},
                         {"导航状态", "开始播放", "播放结束", "载入节目", "控制指令"})
        later = self.client.get("/api/runlog/events", params={**query, "after": events[0]["seq"]}).json()["events"]
        self.assertEqual([e["seq"] for e in later], [e["seq"] for e in events[1:]])
        body = self.client.get("/api/runlog/download", params=query)
        self.assertEqual(len(body.text.strip().splitlines()), len(events))

    def test_commands_and_speech_simulation_are_recorded(self):
        self.robot.walk = 1000
        self.control("resume")
        self.until(lambda: self.robot.goals)
        self.control("pause")
        self.until(lambda: not self.tour.active)
        played, query = self.recorded()
        self.assertEqual(played["outcome"], "paused")
        events = self.client.get("/api/runlog/events", params=query).json()["events"]
        commands = [(e["data"]["action"], e["data"]["source"]) for e in events if e.get("name") == "控制指令"]
        self.assertEqual(commands, [("resume", "网页"), ("pause", "网页")])
        self.assertEqual(runlog.transitions(events)[0]["interrupted"], [runlog.ABORT])
        self.assertEqual(runlog.transitions(events)[0]["to"], f"第 1 站 · {self.points[0]['name']}")
        # The paused trip ended on purpose: it must not be flagged as a failed step.
        travel = next(s for s in runlog.transitions(events)[0]["steps"] if s["key"] == "travel")
        self.assertIsNone(travel["ok"])

    def test_unknown_files_are_rejected(self):
        self.assertEqual(self.client.get("/api/runlog/events", params={"file": "../tour-programs.json"}).status_code, 404)
        self.assertEqual(self.client.get("/api/runlog/summary", params={"file": "20200101-000000_live.jsonl"}).status_code, 404)
        self.assertEqual(self.client.get("/api/runlog/download", params={"file": "notes"}).status_code, 404)
