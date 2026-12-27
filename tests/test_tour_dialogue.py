"""Shared SDK and offline dialogue path with deterministic audio, navigation and screens."""
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import app
from guide import GuideRun
from screens import Catalog
from tour import TourController
from virtual_robot import DEVICE, Robot, sandbox
from voice import VoiceSession


class DialogueTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.robot = Robot()
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.tour = sandbox(self.stack, self.robot, self.root)
        self.memory = self.tour.dialogue
        self.client = self.stack.enter_context(TestClient(app.app))
        wait = GuideRun.wait
        self.stack.enter_context(patch.object(GuideRun, "wait", lambda run, *args: wait(run, .005)))
        self.stack.enter_context(patch.object(app.app.state, "offline", True, create=True))
        self.sent = []

        def show(catalog, ref):
            s, p = catalog.resolve(ref)
            self.sent.append((s.id, p.number))
            return s.name + " · " + p.name

        self.stack.enter_context(patch.object(Catalog, "send", show))
        self.catalog = Catalog(mode="delay", screens=[
            dict(id="a", name="企业屏", alias="一号屏、荣誉屏", ip="127.0.0.2", pages=[
                dict(id="p1", name="企业概况", number=6),
                dict(id="p2", name="专精特新企业", alias="小巨人、小巨人企业", number=12),
                dict(id="p3", name="智能产线", number=4),
                dict(id="p4", name="参观提示", number=9)]),
            dict(id="b", name="产品屏", alias="二号屏", ip="127.0.0.3", pages=[
                dict(id="p1", name="企业概况", number=3),
                dict(id="p2", name="产品参数", number=5)])])
        self.tour.screens.save(self.catalog)
        self.points = self.client.post("/api/map", json=DEVICE).json()["points"]
        self.load()

    def load(self, order=(0, 0, 1, 1, 2, 2)):
        a, b = self.catalog.screens
        self.lines = ["讲稿" + str(i) for i in range(len(order))]
        parts = [dict(text=self.lines[n], display=a.pages[p].binding(a) if p is not None else None)
                 for n, p in enumerate(order)]
        show = app.Program(name="企业参观", stops=[
            dict(point=self.points[0], plan=dict(travelText="前方是展厅", parts=parts)),
            dict(point=self.points[1], plan=dict(parts=[dict(text="下一站", display=b.pages[1].binding(b))]))])
        self.tour.load(**DEVICE, program=show)
        self.robot.hold = set(self.lines)

    def control(self, action, index=None, part=None):
        with app.dispatch:
            self.tour.control(action, index, part=part)

    def until(self, condition):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.003)
        self.fail(str((self.tour.live.phase, self.tour.live.message,
                       self.robot.speech, self.sent, self.memory.status())))

    def start(self, n=5):
        self.control("start_part", 0, n)
        self.until(lambda: self.robot.speech and self.memory.recent and self.robot.speech[-1] == self.lines[n])

    def say(self, text):
        r = self.client.post("/api/tour/simulate", json=dict(text=text, session_id=self.tour.live.id))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_pause_step_repeat_and_resume(self):
        self.start(2)
        self.say("等一下")
        self.assertEqual(self.tour.live.phase, "paused")
        self.assertEqual(len(self.robot.stopped), 1)
        for phrase, step in [("继续讲解", 2), ("下一段", 3), ("再讲一遍这段", 3), ("上一段", 2)]:
            n = len(self.robot.speech)
            self.say(phrase)
            self.until(lambda: len(self.robot.speech) > n)
            self.assertEqual(self.robot.speech[-1], self.lines[step])
        self.assertEqual(self.robot.goals, [1])
        self.assertFalse(self.tour.live.skipped_parts)

    def test_travel_interruption_and_cancel(self):
        self.robot.walk = 5000
        self.control("resume")
        self.until(lambda: self.tour.live.main.travel_done)
        self.say("你是谁？")
        self.assertEqual(self.robot.canceled, [1])
        self.say("继续")
        self.until(lambda: len(self.robot.goals) == 2)
        self.assertEqual(self.robot.speech.count("前方是展厅"), 1)
        self.say("取消导航")
        self.assertIn("确认", self.say("继续")["reply"])
        self.assertEqual(self.robot.goals, [1, 1])

    def test_show_previous_replay_group_and_return(self):
        self.start()
        self.assertEqual(self.say("看看上一页")["action"], "show")
        self.assertEqual(self.sent[-1], ("a", 12))
        self.assertEqual(self.tour.live.main.part, 5)
        self.assertEqual(len(self.memory.recent), 1)
        self.robot.hold = {self.lines[5]}
        self.say("这页再讲一遍")
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.robot.speech, ["讲稿5", "讲稿2", "讲稿3"])
        self.assertEqual(self.tour.live.phase, "waiting")
        self.say("继续原节目")
        self.until(lambda: len(self.robot.speech) == 4)
        self.assertEqual(self.robot.speech[-1], "讲稿5")
        self.assertEqual(self.sent[-1], ("a", 4))
        self.assertEqual(self.robot.goals, [1])

    def test_topic_history_and_screen_are_distinct(self):
        self.start(2)
        self.say("下一页")
        self.until(lambda: self.memory.current.page == "p3" and len(self.memory.recent) == 2)
        result = self.say("刚才的小巨人企业叫什么？")
        self.assertIn("专精特新", result["topic"])
        self.assertIn("专精特新", self.say("它主要做什么？")["topic"])
        self.assertIn("智能产线", self.say("这页讲了什么？")["topic"])
        self.assertEqual(self.memory.current.page, "p3")
        self.assertEqual(self.tour.live.main.part, 4)
        self.say("切到荣誉屏的企业概况")
        self.assertEqual(self.sent[-1], ("a", 6))
        self.say("回到刚才讲的那一页")
        self.assertEqual(self.sent[-1], ("a", 4))
        self.say("看看刚才讲的上一页")
        self.assertEqual(self.sent[-1], ("a", 12))
        self.assertEqual(len(self.memory.recent), 2)
        self.load()
        self.assertFalse(self.memory.recent)
        self.assertFalse(self.memory.turns)
        self.assertIsNone(self.memory.current)

    def test_insert_can_be_interrupted_and_resumed(self):
        self.start()
        self.say("再讲一遍小巨人那页")
        self.until(lambda: self.robot.speech[-1] == "讲稿2")
        self.say("暂停")
        restored = TourController(self.tour.path, app.navigation, app.dispatch)
        self.assertEqual(restored.live.single.end_part, 4)
        self.assertEqual(restored.live.main.part, 5)
        self.robot.hold = {"讲稿5"}
        self.say("继续")
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.robot.speech[-2:], ["讲稿2", "讲稿3"])
        self.say("继续")
        self.until(lambda: self.robot.speech[-1] == "讲稿5")

    def test_abort_interlude_for_main_and_from_here(self):
        self.start()
        self.say("讲讲专精特精企业那一页")
        self.until(lambda: len(self.robot.speech) == 2)
        self.say("回到原来的节目")
        self.until(lambda: len(self.robot.speech) == 3)
        self.assertIsNone(self.tour.live.single)
        self.assertEqual(self.robot.speech[-1], "讲稿5")
        self.say("看看上一页")
        self.say("从这页往下讲")
        self.until(lambda: len(self.robot.speech) == 4)
        self.assertIsNone(self.tour.live.single)
        self.assertEqual(self.tour.live.main.part, 2)

    def test_history_is_not_catalog_order_or_future(self):
        self.load([0, 2, 1, 0])
        self.start(0)
        self.say("下一段")
        self.until(lambda: len(self.memory.recent)==2)
        self.say("看看刚才讲的上一页")
        self.assertEqual(self.sent[-1], ("a", 6))
        self.say("继续")
        self.until(lambda: len(self.robot.speech)==3)
        self.say("看看上一页")
        self.assertEqual(self.sent[-1], ("a", 12))
        self.assertIn("还没有讲过", self.say("再讲一遍刚才的小巨人")["reply"])

    def test_non_contiguous_page_replays_only_that_visit(self):
        self.load([0, 0, 1, 0, 2])
        self.start(3)
        self.say("下一段")
        self.until(lambda: len(self.memory.recent) == 2)
        self.robot.hold = {"讲稿4"}
        self.say("重讲刚才讲过的上一页")
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.robot.speech, ["讲稿3", "讲稿4", "讲稿3"])
        self.assertEqual(self.tour.live.main.part, 4)

    def test_web_page_uses_group_and_preserves_main(self):
        self.start()
        self.robot.hold = {"讲稿5"}
        live = self.tour.live
        result = self.client.post("/api/tour/control", json=dict(
            **DEVICE, action="play_page", session_id=live.id, version=live.version, index=0, part=3))
        self.assertEqual(result.status_code, 200, result.text)
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.robot.speech, ["讲稿5", "讲稿2", "讲稿3"])
        self.assertEqual(self.tour.live.phase, "waiting")
        self.assertEqual(self.tour.live.main.part, 5)

    def test_stopped_before_audio_is_not_treated_as_spoken(self):
        self.start(0)
        self.tour.live.station.plan.parts[1].text = "尚未出现的名词"
        self.assertIn("没找到", self.say("重讲刚才的名词")["reply"])
        self.assertEqual(self.robot.speech, ["讲稿0"])

    def test_no_implicit_navigation_or_random_targets(self):
        self.start()
        for phrase in ("下一段", "翻到不存在那页", "不要切到小巨人", "讲讲产品参数", "去迎宾点",
                       "看看企业概况", "切到99号屏的智能产线", "把1号屏切到第11页", "切到11号屏的智能产线"):
            self.say(phrase)
        self.assertEqual(self.robot.goals, [1])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.tour.live.main.part, 5)
        self.say("下一页")
        self.assertEqual(self.sent[-1], ("a", 9))
        self.assertEqual(self.tour.live.phase, "paused")

    def test_cross_screen_display_does_not_interrupt(self):
        self.start()
        self.say("把二号屏切到产品参数")
        self.assertEqual(self.sent[-1], ("b", 5))
        self.assertEqual(self.memory.current.screen, "a")
        self.assertEqual(self.memory.screens["b"]["ref"].page, "p2")
        self.assertTrue(self.tour.active)
        self.assertFalse(self.robot.stopped)

    def test_display_gate_is_not_speaking_history(self):
        self.tour.screens.catalog.mode="manual"
        self.control("start_part", 0, 2)
        self.until(lambda: self.memory.current)
        token = self.tour.run.status["display"]["token"]
        self.say("暂停")
        self.assertFalse(self.memory.recent)
        self.assertEqual(self.client.post("/api/screens/confirm",json={"token":token}).status_code, 409)
        self.assertEqual(self.robot.speech, [])

    def test_skip_and_pose_guard(self):
        self.start()
        self.control("skip_part", 0, 2)
        self.say("重讲小巨人那一页")
        self.until(lambda: len(self.robot.speech)==2)
        self.assertEqual(self.robot.speech[-1], "讲稿3")
        self.say("停下")
        self.robot.offset = 5
        self.say("继续")
        self.until(lambda: not self.tour.active)
        self.assertEqual(self.tour.live.phase, "error")
        self.assertEqual(self.robot.goals, [1])

    def test_old_chat_never_interrupts_web_takeover(self):
        self.start(3)
        started, release, send = Event(), Event(), Mock()
        def chat(text):
            started.set()
            release.wait(2)
            return "下一段"
        worker = Thread(target=self.memory.handle, args=("你好", self.tour.live.id),
                        kwargs=dict(chat=chat, send=send))
        worker.start()
        self.assertTrue(started.wait(2))
        self.control("resume")
        release.set()
        worker.join(2)
        self.until(lambda: len(self.robot.speech)==2)
        send.assert_not_called()
        self.assertEqual(self.tour.live.main.part, 3)

    def test_new_utterance_supersedes_pending_question(self):
        self.start(0)
        started, release, send = Event(), Event(), Mock()
        def chat(text):
            started.set()
            release.wait(2)
            return "继续"
        worker = Thread(target=self.memory.handle, args=("你好", self.tour.live.id),
                        kwargs=dict(chat=chat, send=send))
        worker.start()
        self.assertTrue(started.wait(2))
        self.say("下一段")
        release.set()
        worker.join(2)
        self.until(lambda: len(self.robot.speech) == 2)
        send.assert_not_called()
        self.assertEqual(self.robot.speech[-1], "讲稿1")
        self.assertEqual(len(self.memory.turns), 1)

    def test_failed_stop_blocks_new_display(self):
        self.start()
        self.robot.refuse_stop = True
        response = self.client.post("/api/tour/simulate",json={
            "text":"看看上一页","session_id": self.tour.live.id})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.tour.live.phase, "error")
        self.assertEqual(self.sent, [("a", 4)])

    def test_live_route_requires_opt_in_and_correct_agent(self):
        self.start()
        app.app.state.offline=False
        session = VoiceSession(None, None, None)
        session.auth(0)
        session.robot_state("a3",True,"小智")
        session.robot_state("web",True)
        app.voice = session
        config = {"robot_address":DEVICE["address"]}
        data = dict(**DEVICE, session_id=self.tour.live.id)
        self.assertEqual(self.client.post("/api/tour/simulate",json=dict(**data,text="暂停")).status_code,403)
        with patch.object(app,"load_settings",return_value=config):
            result = self.client.post("/api/voice/program",json=dict(**data,enabled=True,agent_id="a3"))
        self.assertEqual(result.status_code,200,result.text)
        send, interrupt = Mock(), Mock()
        session.receive("web","event","暂停",send,interrupt)
        self.assertTrue(self.tour.active)
        session.receive("a3","event","小智，等一下",send,interrupt)
        self.until(lambda: send.called)
        self.assertEqual(self.tour.live.phase,"paused")
        interrupt.assert_called_once()
        session.receive("a3","event","继续",send,interrupt)
        self.assertFalse(self.tour.active)
        session.receive("a3","new","继续",send,interrupt)
        self.until(lambda: len(self.robot.speech)==2)
        send.assert_called_once()
        self.assertEqual(interrupt.call_count,2)
        session.robot_state("a3",False)
        self.assertFalse(session.status()["program"])
