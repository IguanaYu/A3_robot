"""Shared SDK and offline dialogue path with deterministic audio, navigation and screens."""
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

import app
from deepseek_client import ChatFallback, DeepSeekClient, DeepSeekError
from guide import GuideRun
from lingxin_kb import KnowledgeError
from offline_workbench import SimulationChat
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

    def test_turn_snapshot_preserves_page_and_exact_excerpt(self):
        self.start(3)
        result = self.say("这页讲了什么？")
        self.assertEqual(result["delivery"], "simulated")
        self.assertEqual(result["screen"], "企业屏 · 专精特新企业")
        self.assertEqual(result["reply"], "企业屏 · 专精特新企业。讲稿3")
        self.assertIn("第 4 段", result["origin"])
        self.assertEqual(result["deepseek"], "未调用")
        self.assertEqual(result["part"], 3)
        self.assertIn("这页", result["rules"][0])
        self.assertIn("什么", result["rules"][1])
        self.say("看看上一页")
        self.assertNotEqual(self.memory.status()["screen"], result["screen"])
        self.assertEqual(self.memory.status()["turns"][0], result)
        new = self.say("这页讲了什么")
        self.assertIn("本页首段文字", new["origin"])
        self.assertIn("讲稿0", new["reply"])

    def test_short_switch_reply_and_actual_catalogue_page_number(self):
        self.start(0)
        changed = self.say("切换到下一页看一下")
        self.assertEqual(changed["reply"], "正在切换页面。")
        self.assertIn("专精特新企业", changed["screen_result"])
        self.assertEqual(changed["page_number"], 12)
        self.assertEqual(self.tour.live.main.part, 0)
        for text in ("好当前是第几页", "好，当前是第几页？", "这是哪一页", "现在页码是多少", "第几页了"):
            turn = self.say(text)
            self.assertEqual(turn["action"], "page_number")
            self.assertEqual(turn["reply"], "当前是第12页。")
            self.assertEqual(turn["deepseek"], "未调用")
        self.assertEqual(self.sent, [("a", 6), ("a", 12)])
        self.assertEqual(self.say("这页讲了什么")["action"], "ask")
        self.assertIn("还没有", self.say("二号屏当前是第几页")["reply"])
        self.say("把二号屏切到产品参数")
        self.assertEqual(self.say("一号屏当前是第几页")["reply"], "当前是第12页。")
        self.assertEqual(self.say("二号屏当前是第几页")["reply"], "当前是第5页。")

    def test_switch_failure_does_not_report_success_or_change_page(self):
        self.start(0)
        self.assertIn("第一页", self.say("看看上一页")["reply"])
        with patch.object(Catalog, "send", side_effect=app.NavigationError("切页发送失败")):
            self.assertEqual(self.say("切换到下一页")["reply"], "切页发送失败")
        self.assertEqual(self.say("现在是第几页")["reply"], "当前是第6页。")

    def test_screen_identity_and_current_page_references_stay_local(self):
        self.catalog.screens[0].point = "2号屏"
        self.catalog.screens[0].alias = ""
        self.catalog.screens[1].alias = "四号屏"
        self.start(3)
        chat = Mock()
        for text in ("当前是哪个屏幕", "这是什么屏幕", "现在讲的是哪块屏", "这是几号屏", "这页叫什么",
                     "当前屏幕是什么", "2号屏当前是哪个页面"):
            with self.subTest(text=text):
                turn = self.memory.handle(text, self.tour.live.id, chat=chat)
                self.assertEqual(turn["action"], "screen_info")
                self.assertEqual(turn["reply"], "当前是2号屏「企业屏」，第12页「专精特新企业」。")
        self.assertEqual(self.say("这个屏幕一共有几页")["reply"], "企业屏共有4页。")
        for text in ("这一页主要讲了什么", "这个屏幕讲的是什么", "本页讲了什么", "现在在讲什么", "当前在介绍什么"):
            with self.subTest(text=text):
                turn = self.memory.handle(text, self.tour.live.id, chat=chat)
                self.assertIn("讲稿3", turn["reply"])
        chat.assert_not_called()
        self.assertEqual(self.sent, [("a",12)])
        self.assertEqual(self.tour.live.main.part, 3)

    def test_replay_this_screen_respects_manual_display_and_main_progress(self):
        self.start(5)
        self.say("看看上一页")
        for phrase in ("重新讲一下这个屏幕吧", "再讲一遍这块屏幕", "请重讲当前页面"):
            with self.subTest(text=phrase):
                before = len(self.robot.speech)
                result = self.say(phrase)
                self.assertEqual(result["action"], "page")
                self.until(lambda: len(self.robot.speech) > before)
                self.assertEqual(self.robot.speech[-1], "讲稿2")
                self.assertEqual(self.tour.live.main.part, 5)
        self.assertEqual(self.robot.goals, [1])

    def test_page_question_uses_display_not_cursor_for_model_and_offline(self):
        self.tour.live.station.plan.parts[3].text = "点击标记可以查看巡检记录。"
        self.start(5)
        self.say("看看上一页")
        self.assertIn("巡检记录", self.say("这页怎么查巡检记录？")["reply"])
        question = "这页的标记可以做什么？"
        chat = Mock(return_value="点击标记可以查看巡检记录。")
        result = self.memory.handle(question, self.tour.live.id, chat=chat)
        self.assertEqual(result["action"], "page_question")
        self.assertEqual(result["origin"], "DeepSeek")
        snapshot = result["model_context"]
        chat.assert_called_once_with(question, context=snapshot)
        self.assertEqual(snapshot["当前画面"]["页码"], 12)
        self.assertEqual(snapshot["本页讲稿摘录"], ["讲稿2", "点击标记可以查看巡检记录。"])
        self.assertEqual(snapshot["讲解进度"], "第6段")
        self.say("看看上一页")
        self.assertEqual(snapshot["当前画面"]["页码"], 12)
        self.assertEqual(self.tour.live.main.part, 5)

    def test_live_model_gets_bounded_current_page_data_only(self):
        self.start(3)
        self.tour.live.station.plan.parts[2].text = "材料" * 500
        requests = []
        def serve(request):
            requests.append(request)
            return httpx.Response(200, json={"choices":[{"message":{"content":"我在介绍企业。"}}]})
        model = DeepSeekClient("test-only", transport=httpx.MockTransport(serve))
        session = VoiceSession(None, None, None, chat_client=model)
        session.auth(0)
        session.robot_state("a3", True)
        session.set_program("a3", self.tour.live.id, self.memory.handle)
        sent = []
        session.receive("a3", "evt", "你在做什么", sent.append)
        self.until(lambda: sent)
        self.assertEqual(sent, ["我在介绍企业。"])
        messages = json.loads(requests[0].content)["messages"]
        self.assertEqual(messages[-1], {"role":"user", "content":"你在做什么"})
        self.assertEqual(messages[1]["role"], "user")
        ctx = json.loads(messages[1]["content"])
        self.assertEqual(ctx["站点"], self.tour.live.station.point.name)
        self.assertEqual(ctx["提问时状态"], "播放中")
        self.assertEqual(ctx["当前画面"]["屏幕"], "企业屏")
        self.assertEqual(ctx["当前画面"]["页面"], "专精特新企业")
        self.assertEqual(ctx["当前画面"]["页码"], 12)
        self.assertLessEqual(len("".join(ctx["本页讲稿摘录"])), 600)
        self.assertIn("讲稿3", ctx["本页讲稿摘录"])
        for item in ("127.0.0.", "讲稿4", "讲稿0", "产品屏", "offline.invalid", "test-only"):
            self.assertNotIn(item, messages[1]["content"])
        session.close()

    def test_simulation_chat_switch_and_local_priority(self):
        self.start(2)
        config = self.root / "local.json"
        config.write_text('{"deepseek":{"api_key":"offline-test"}}')
        model = SimulationChat(self.root, config)
        self.stack.enter_context(patch.object(app.app.state, "simulation_chat", model, create=True))
        chat = self.stack.enter_context(patch.object(model.client, "chat", return_value="测试回答"))
        endpoint = "/api/tour/simulate/chat"
        self.assertFalse(model.enabled)
        self.say("你是谁")
        self.assertTrue(self.client.post(endpoint, json={"enabled":True}).json()["enabled"])
        self.assertTrue(SimulationChat(self.root, config).enabled)
        report = self.client.get("/api/navigation/task").json()["simulation_chat"]
        self.assertEqual(set(report), {"available","enabled","model","knowledge"})
        self.assertFalse(report["knowledge"]["available"])
        self.say("好当前是第几页")
        self.say("这页讲了什么")
        self.say("看看上一页")
        chat.assert_not_called()
        result = self.say("你是谁")
        self.assertEqual(result["reply"], "测试回答")
        self.assertEqual(result["origin"], "DeepSeek")
        self.assertEqual(result["delivery"], "simulated")
        self.assertFalse(self.client.post(endpoint, json={"enabled":False}).json()["enabled"])
        self.say("再介绍一下自己好吗")
        chat.assert_called_once_with("你是谁", context=result["model_context"])
        self.assertEqual(result["model_context"]["当前画面"]["页码"], 6)
        app.app.state.offline=False
        self.assertEqual(self.client.post(endpoint, json={"enabled":True}).status_code, 403)

    def test_retrieval_only_for_model_questions(self):
        self.start(3)
        sid = self.tour.live.id
        chat = Mock(return_value="模型整理后的回答")
        search = Mock(return_value=["《企业介绍》样例资料"])
        for phrase in ("暂停", "当前是第几页", "这页讲了什么", "看看上一页", "不要切页"):
            result = self.memory.handle(phrase, sid, chat=chat, knowledge=search)
            self.assertNotIn("knowledge", result)
        chat.assert_not_called()
        self.memory.handle("公司有哪些知识产权", sid, knowledge=search)
        search.assert_not_called()
        for question, action in (("这页的标记有什么作用", "page_question"), ("公司有哪些知识产权", "question")):
            result = self.memory.handle(question, sid, chat=chat, knowledge=search)
            self.assertEqual(result["action"], action)
            search.assert_called_with(question)
            self.assertEqual(result["knowledge"], "已检索 · 命中 1 条")
            self.assertEqual(result["model_context"]["知识库资料"], search.return_value)
            chat.assert_called_with(question, context=result["model_context"])
            self.assertEqual(result["reply"], chat.return_value)
        result = self.memory.handle("公司有哪些知识产权", sid, chat=chat, knowledge=None)
        self.assertNotIn("knowledge", result)
        self.assertNotIn("知识库资料", result["model_context"])
        self.assertNotIn("知识库状态", result["model_context"])
        self.assertEqual(search.call_count, 2)

    def test_retrieval_miss_and_failure_keep_the_script(self):
        self.start(3)
        chat = Mock(return_value="根据讲稿作答")
        for search, label, state in (
            (Mock(return_value=[]), "已检索 · 没有相关资料", "没有查到相关资料"),
            (Mock(side_effect=KnowledgeError("响应超时")), "检索失败 · 响应超时", "知识库暂时连不上"),
        ):
            result = self.memory.handle("这页的标记有什么作用", self.tour.live.id, chat=chat, knowledge=search)
            self.assertEqual(result["knowledge"], label)
            self.assertEqual(result["model_context"]["知识库状态"], state)
            self.assertNotIn("知识库资料", result["model_context"])
            self.assertIn("讲稿3", result["model_context"]["本页讲稿摘录"])
            self.assertEqual(result["reply"], chat.return_value)

    def test_new_command_during_retrieval_skips_model_request(self):
        self.start(3)
        started, release, chat = Event(), Event(), Mock()

        def search(text):
            started.set()
            release.wait(3)
            return ["过期的检索结果"]

        worker = Thread(target=self.memory.handle, args=("公司有哪些资质", self.tour.live.id),
                        kwargs=dict(chat=chat, knowledge=search))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(self.say("看看上一页")["action"], "show")
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        chat.assert_not_called()
        self.assertEqual(len(self.memory.turns), 1)

    def test_simulation_knowledge_end_to_end(self):
        self.start(3)
        config = self.root / "local.json"
        config.write_text(json.dumps(dict(app_id="app", app_key="key", app_secret="sample-secret",
                                          deepseek={"api_key": "offline-test"}, knowledge={"agent_code": "demo"})))
        model = SimulationChat(self.root, config)
        self.stack.enter_context(patch.object(app.app.state, "simulation_chat", model, create=True))
        endpoint = "/api/tour/simulate/knowledge"
        self.assertFalse(model.status()["knowledge"]["enabled"])
        self.assertEqual(self.client.post(endpoint, json={"enabled": True}).status_code, 409)
        self.client.post("/api/tour/simulate/chat", json={"enabled": True})
        report = self.client.post(endpoint, json={"enabled": True}).json()
        self.assertTrue(report["knowledge"]["enabled"])
        self.assertEqual(report["knowledge"]["agent"], "demo")
        self.assertNotIn("sample-secret", str(report))
        self.assertTrue(SimulationChat(self.root, config).knowledge_enabled)
        calls = []

        def serve(request):
            calls.append(json.loads(request.content))
            if request.url.host == "open.agibot.com":
                return httpx.Response(200, json={"code": 0, "data": [
                    {"score": 0.958, "filename": "企业介绍", "content": "有软件著作权。"}]})
            return httpx.Response(200, json={"choices": [{"message": {"content": "公司拥有软件著作权。"}}]})

        model.client._transport = model.knowledge_client._transport = httpx.MockTransport(serve)
        turn = self.say("公司有哪些知识产权")
        self.assertEqual(turn["reply"], "公司拥有软件著作权。")
        self.assertEqual(calls[0]["query"], "公司有哪些知识产权")
        self.assertNotIn("讲稿3", str(calls[0]))
        ctx = json.loads(calls[1]["messages"][1]["content"])
        self.assertEqual(ctx["知识库资料"], ["《企业介绍》有软件著作权。"])
        self.assertEqual(ctx, turn["model_context"])
        self.assertNotIn("sample-secret", str(calls))
        self.assertTrue(model.status()["knowledge"]["verified"])
        self.client.post(endpoint, json={"enabled": False})
        self.assertNotIn("knowledge", self.say("公司有哪些知识产权"))
        self.assertEqual(len(calls), 3)
        self.client.post(endpoint, json={"enabled": True})
        self.client.post("/api/tour/simulate/chat", json={"enabled": False})
        self.assertFalse(json.loads(model.knowledge_path.read_text()))
        self.assertFalse(SimulationChat(self.root, config).knowledge_enabled)
        app.app.state.offline = False
        self.assertEqual(self.client.post(endpoint, json={"enabled": True}).status_code, 403)

    def test_simulation_toggle_during_search_discards_previous_results(self):
        self.start(3)
        config = self.root / "local.json"
        config.write_text(json.dumps(dict(app_id="app", app_key="key", app_secret="test",
                                          deepseek={"api_key": "test"}, knowledge={"agent_code": "demo"})))
        model = SimulationChat(self.root, config)
        self.stack.enter_context(patch.object(app.app.state, "simulation_chat", model, create=True))
        model.switch(True)
        model.switch_knowledge(True)
        started, release, results = Event(), Event(), []

        def search(text):
            started.set()
            release.wait(3)
            return ["《旧资料》不应发给模型"]

        model.knowledge_client.search = search
        model.client.chat = Mock(return_value="过期回答")
        query = app.SimulatedUtterance(text="公司有哪些资质", session_id=self.tour.live.id)
        worker = Thread(target=lambda: results.append(app.simulate_utterance(query)))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            for enabled in (False, True):
                response = self.client.post("/api/tour/simulate/knowledge", json={"enabled": enabled})
                self.assertEqual(response.status_code, 200)
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(results, [None])
        model.client.chat.assert_not_called()
        self.assertFalse(model.status()["knowledge"]["verified"])
        self.assertFalse(self.memory.turns)

    def test_playback_feedback_is_not_a_spoken_answer(self):
        self.start(2)
        missed = self.say("哦哦继续吧")
        self.assertEqual(missed["phrase"], "哦哦继续")
        self.assertEqual(missed["origin"], "本地固定提示")
        self.assertIn("未匹配", missed["rules"][-1])
        self.assertIn("未调用", missed["deepseek"])
        resumed = self.say("继续")
        self.assertEqual(resumed["delivery"], "playback")
        self.assertEqual(resumed["reply"], "继续原节目")
        self.until(lambda: self.memory.turns[-1].get("narration"))
        self.assertEqual(self.memory.turns[-1]["narration"]["text"], "讲稿2")
        unchanged = self.say("继续")
        self.assertEqual(unchanged["delivery"], "none")
        self.assertEqual(self.memory.turns[-1]["id"], unchanged["id"])
        self.say("下一段")
        self.until(lambda: self.memory.turns[-1].get("narration"))
        self.assertEqual(self.memory.turns[-1]["narration"]["text"], "讲稿3")
        self.assertEqual(self.memory.turns[1]["narration"]["text"], "讲稿2")

    def test_model_result_is_distinct_from_local_fallback_and_delivery(self):
        self.start(2)
        send = Mock(return_value=True)
        def question(chat):
            return self.memory.handle("你是谁", self.tour.live.id, chat=chat, send=send, source="a3")
        answer = question(lambda _, context: "我是导览员。")
        self.assertEqual(answer["origin"], "DeepSeek")
        self.assertEqual(answer["delivery"], "sent")
        send.assert_called_once_with("我是导览员。")
        failed = question(Mock(side_effect=DeepSeekError("timeout")))
        self.assertIn("调用失败", failed["deepseek"])
        self.assertEqual(failed["origin"], "本地固定提示")
        blocked = question(lambda _, context: ChatFallback("稍后再试", "未调用"))
        self.assertEqual(blocked["deepseek"], "未调用")
        self.assertEqual(blocked["reply"], "稍后再试")
        send.return_value = False
        self.assertEqual(question(None)["delivery"], "cancelled")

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
        other = self.say("把二号屏切到产品参数")
        self.assertEqual(other["delivery"], "none")
        self.assertEqual(other["target"], "产品屏 · 产品参数")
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
        def chat(text, *, context):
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
        def chat(text, *, context):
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

    def test_live_knowledge_route_with_simulated_sdk_and_model(self):
        self.start(3)
        app.app.state.offline = False
        switch = "/api/voice/knowledge"
        self.assertEqual(self.client.post(switch, json={"enabled": True}).status_code, 409)
        config = dict(app_id="app", app_key="key", app_secret="secret", robot_address=DEVICE["address"],
                      deepseek={"api_key": "test"}, knowledge={"agent_code": "demo"})
        with patch.object(app, "load_settings", return_value=config), patch.object(VoiceSession, "connect"):
            connected = self.client.post("/api/voice/connect").json()
            self.assertFalse(connected["knowledge"]["enabled"])
            session = app.voice
            session.auth(0)
            session.robot_state("a3", True)
            binding = dict(**DEVICE, session_id=self.tour.live.id, enabled=True, agent_id="a3")
            self.assertEqual(self.client.post("/api/voice/program", json=binding).status_code, 200)
        self.assertEqual(self.client.post(switch, json={"enabled": "true"}).status_code, 422)
        self.assertTrue(self.client.post(switch, json={"enabled": True}).json()["knowledge"]["enabled"])
        replies = []
        with patch.object(session.knowledge_client, "search", return_value=["《资料》示例资质"]) as search, \
                patch.object(session.chat_client, "chat", return_value="企业有示例资质。") as chat:
            session.receive("a3", "1", "这页有哪些资质", replies.append)
            self.until(lambda: replies)
            search.assert_called_once_with("这页有哪些资质")
            self.assertEqual(chat.call_args.kwargs["context"]["知识库资料"], search.return_value)
            self.assertEqual(replies, [chat.return_value])
            self.assertTrue(self.client.get("/api/voice/status").json()["knowledge"]["verified"])
            self.assertFalse(self.client.post(switch, json={"enabled": False}).json()["knowledge"]["enabled"])
            session.receive("a3", "2", "公司有哪些知识产权", replies.append)
            self.until(lambda: len(replies) == 2)
            self.assertNotIn("知识库资料", chat.call_args.kwargs["context"])
            self.assertEqual(search.call_count, 1)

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
