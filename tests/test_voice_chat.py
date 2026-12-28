"""Offline only. No SDK, physical robot or API key required."""

import json
import os
import unittest
from queue import Queue
from threading import Event, Thread
from unittest.mock import Mock, patch

import httpx

from deepseek_client import DeepSeekClient, DeepSeekError, URL
from lingxin_kb import KnowledgeError
from navigation import NavigationError
from voice import VoiceSession


POINT = {"id": "1", "type": "NaviPointType_NAVI_POINT", "name": "导航点1", "u": 5, "v": 6}
MAP = {"id": "23", "name": "本地地图", "width": 100, "height": 80, "points": [POINT]}


def completion(content):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})


class VoiceChatTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.replies = Queue()
        self.handler = Mock(return_value="已处理本机指令")
        self.threads = []
        self.answer = lambda: completion("我是 A3。")

        def serve(request):
            self.requests.append(request)
            return self.answer()

        client = DeepSeekClient("test-only", transport=httpx.MockTransport(serve))
        self.session = VoiceSession("http://offline.invalid", MAP, self.handler, chat_client=client)
        self.session.auth(0)
        self.session.robot_state("a3", True)

        def track(**kwargs):
            worker = Thread(**kwargs)
            self.threads.append(worker)
            return worker

        workers = patch("voice.Thread", side_effect=track)
        workers.start()
        self.addCleanup(workers.stop)

    def tearDown(self):
        self.session.close()
        for worker in self.threads:
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def say(self, text, event="a"):
        self.session.receive("a3", event, text, self.replies.put)

    def test_no_key_and_explicit_disable(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            self.assertIsNone(DeepSeekClient.from_config(None))
            self.assertIsNone(DeepSeekClient.from_config({"api_key": " "}))
        empty = VoiceSession("http://offline.invalid", MAP, self.handler)
        with self.assertRaises(NavigationError):
            empty.set_chat(True)
        self.assertFalse(empty.status()["deepseek"]["enabled"])
        self.session.set_chat(False)
        self.say("你是谁")
        self.assertIn("点位", self.replies.get(timeout=2))
        self.assertEqual(self.requests, [])

    def test_knowledge_switch_requires_configuration_and_chat(self):
        with self.assertRaisesRegex(NavigationError, "knowledge.agent_code"):
            self.session.set_knowledge(True)
        knowledge = Mock(agent_code="demo")
        session = VoiceSession(None, None, None, chat_client=self.session.chat_client, knowledge_client=knowledge)
        self.addCleanup(session.close)
        self.assertEqual(session.status()["knowledge"], dict(available=True, enabled=False, agent="demo",
                                                             error="", verified=False))
        session.set_chat(False)
        with self.assertRaisesRegex(NavigationError, "DeepSeek"):
            session.set_knowledge(True)
        session.set_chat(True)
        session.set_knowledge(True)
        self.assertTrue(session.status()["knowledge"]["enabled"])
        session.set_chat(False)
        session.set_chat(True)
        self.assertFalse(session.status()["knowledge"]["enabled"])
        session.close()
        with self.assertRaisesRegex(NavigationError, "关闭"):
            session.set_knowledge(True)

    def test_knowledge_probe_does_not_hold_callback_lock(self):
        self.answer = lambda: httpx.Response(200, json={"data": []})
        kb = self.session.knowledge_client = Mock(agent_code="demo")
        self.session.check_chat()
        kb.check_connection.assert_not_called()
        self.session.set_knowledge(True)
        kb.check_connection.side_effect = KnowledgeError("知识库响应超时")
        self.session.check_chat()
        self.assertTrue(self.session.status()["deepseek"]["verified"])
        self.assertIn("超时", self.session.status()["knowledge"]["error"])
        kb.check_connection.side_effect = lambda: self.assertFalse(self.session.lock.locked())
        self.session.check_chat()
        self.assertTrue(self.session.status()["knowledge"]["verified"])
        self.assertEqual(self.session.status()["knowledge"]["error"], "")
        self.session.set_knowledge(False)
        self.assertFalse(self.session.status()["knowledge"]["verified"])

    def test_only_bound_program_gets_opted_in_search(self):
        kb = self.session.knowledge_client = Mock(agent_code="demo")
        kb.search.return_value = ["《文档》资料"]
        self.session.set_knowledge(True)
        self.say("公司有哪些知识产权")
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        kb.search.assert_not_called()
        self.assertEqual(len(json.loads(self.requests[0].content)["messages"]), 2)

        def program(text, sid, *, knowledge, chat, send, **kwargs):
            self.replies.put((bool(chat), knowledge(text) if knowledge else None))

        self.session.set_program("a3", "session", program)
        self.say("展品有哪些", "on")
        self.assertEqual(self.replies.get(timeout=2), (True, kb.search.return_value))
        self.session.set_knowledge(False)
        self.say("还有呢", "off")
        self.assertEqual(self.replies.get(timeout=2), (True, None))
        self.session.set_chat(False)
        self.say("等一下", "disabled")
        self.assertEqual(self.replies.get(timeout=2), (False, None))
        kb.search.assert_called_once_with("展品有哪些")

    def test_disabling_knowledge_cancels_slow_lookup_before_forwarding(self):
        started, release = Event(), Event()
        kb = self.session.knowledge_client = Mock(agent_code="demo")

        def slow(question):
            started.set()
            release.wait(3)
            return ["过期资料"]

        def program(text, sid, *, knowledge, chat, abort, knowledge_abort, send, **kwargs):
            hits = knowledge(text)
            if not abort.is_set() and not knowledge_abort.is_set():
                send(chat(text, context={"知识库资料": hits}))

        kb.search.side_effect = slow
        self.session.set_program("a3", "session", program)
        self.session.set_knowledge(True)
        self.say("企业有哪些资质")
        try:
            self.assertTrue(started.wait(2))
            self.session.set_knowledge(False)
            self.session.set_knowledge(True)
        finally:
            release.set()
            self.threads[-1].join(2)
        self.assertFalse(self.requests)
        self.assertTrue(self.replies.empty())
        self.assertFalse(self.session.status()["knowledge"]["verified"])

    def test_question_is_single_turn_and_text_only(self):
        self.assertTrue(self.session.status()["deepseek"]["enabled"])
        self.assertFalse(self.session.status()["deepseek"]["verified"])
        self.say("你是谁")
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        self.assertTrue(self.session.status()["deepseek"]["verified"])
        self.say("重复回调")
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(str(req.url), URL)
        self.assertEqual(req.headers["Authorization"], "Bearer test-only")
        payload = json.loads(req.content)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["messages"][1:], [{"role": "user", "content": "你是谁"}])
        self.assertNotIn("tools", payload)
        self.assertNotIn("本地地图", req.content.decode())
        self.assertNotIn("test-only", json.dumps(self.session.status()))
        self.handler.assert_not_called()

    def test_chat_without_map_defaults_on_and_never_dispatches_motion(self):
        client = self.session.chat_client
        self.session.close()
        self.session = VoiceSession(None, None, self.handler, chat_client=client)
        self.session.auth(0)
        self.session.robot_state("a3", True)
        self.assertTrue(self.session.status()["deepseek"]["enabled"])
        self.assertTrue(self.session.status()["connection_only"])
        self.say("你是谁")
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        for i, phrase in enumerate(("能带我去哪里", "带我去导航点1", "取消导航", "别带我去导航点1")):
            self.say(phrase, str(i))
            self.assertIn("还没有开启语音带路", self.replies.get(timeout=2))
        self.session.set_chat(False)
        self.say("你好", "after")
        self.assertTrue(self.replies.empty())
        self.assertEqual(len(self.threads), 1)
        self.assertEqual(len(self.requests), 1)
        self.handler.assert_not_called()

    def test_destination_queries_use_map_even_with_chat_enabled(self):
        self.session.set_chat(True)
        for i, phrase in enumerate(("能带我去哪里？", "你能带我去哪儿", "你可以带我们去哪里呀？")):
            self.say(phrase, str(i))
            self.assertEqual(self.replies.get(timeout=2), "可以去导航点1。")
        self.assertFalse(self.requests)
        self.handler.assert_not_called()

    def test_chat_callback_does_not_require_a_separate_online_notification(self):
        self.session.auth(0)
        self.session.set_chat(True)
        self.session.receive("web", "1", "做个自我介绍吧", self.replies.put)
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        self.assertFalse(self.session.status()["online"])
        self.session.receive("web", "2", "带我去导航点一", self.replies.put)
        self.assertIn("暂时无法带路", self.replies.get(timeout=2))
        self.handler.assert_not_called()

    def test_web_and_robot_have_independent_callbacks(self):
        self.session.robot_state("web", True)
        self.session.set_chat(True)
        self.session.receive("web", "same-event", "你好", self.replies.put)
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        self.session.robot_state("web", False)
        self.assertTrue(self.session.status()["online"])
        self.say("你是谁", "same-event")
        self.assertEqual(self.replies.get(timeout=2), "我是 A3。")
        self.assertEqual(len(self.requests), 2)

    def test_navigation_stays_local_and_model_output_cannot_move_robot(self):
        self.session.set_chat(True)
        for i, phrase in enumerate(("你能带我去哪里", "带我去不存在的点", "别带我去导航点一", "导航点一。", "去导航点1")):
            self.say(phrase, str(i))
            self.replies.get(timeout=2)
        self.assertFalse(self.requests)
        self.assertEqual(self.handler.call_count, 1)
        self.assertEqual(self.handler.call_args.args[1], POINT)
        self.answer = lambda: completion("带我去导航点一")
        self.say("你是谁")
        self.replies.get(timeout=2)
        self.assertEqual(self.handler.call_count, 1)

    def test_timeout_does_not_block_navigation(self):
        self.answer = Mock(side_effect=httpx.ReadTimeout("private value"))
        self.session.set_chat(True)
        self.say("你好")
        self.assertIn("暂时", self.replies.get(timeout=2))
        self.assertIn("超时", self.session.status()["deepseek"]["error"])
        self.assertFalse(self.session.status()["deepseek"]["verified"])
        self.assertNotIn("private value", json.dumps(self.session.status()))
        self.say("去导航点一", "b")
        self.assertEqual(self.replies.get(timeout=2), "已处理本机指令")

    def test_status_checks_the_models_endpoint_without_chat_or_navigation(self):
        self.answer = lambda: httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        self.session.check_chat()
        self.assertTrue(self.session.status()["deepseek"]["verified"])
        req, = self.requests
        self.assertEqual(req.method, "GET")
        self.assertEqual(str(req.url), "https://api.deepseek.com/models")
        self.assertEqual(req.content, b"")
        self.answer = lambda: httpx.Response(401, text="sensitive response")
        self.session.check_chat()
        status = self.session.status()["deepseek"]
        self.assertFalse(status["verified"])
        self.assertIn("密钥无效", status["probe_error"])
        self.assertNotIn("sensitive", str(status))
        self.session.set_chat(False)
        self.session.check_chat()
        self.assertEqual(len(self.requests), 2)
        self.handler.assert_not_called()

    def test_bad_payloads_and_http_errors(self):
        for bad in (httpx.Response(401, text="secret-data"), httpx.Response(200, text="not JSON"),
                    completion(" "), completion(None)):
            self.answer = lambda: bad
            with self.assertRaises(DeepSeekError) as error:
                self.session.chat_client.chat("你好")
            self.assertNotIn("secret-data", str(error.exception))

    def test_slow_replies_are_discarded(self):
        for i, interruption in enumerate(("stop", "disable", "offline", "next")):
            started, release = Event(), Event()

            def wait():
                started.set()
                release.wait(2)
                return completion("过期回答")

            self.answer = wait
            self.session.set_chat(True)
            self.say("介绍一下自己", f"q{i}")
            self.assertTrue(started.wait(2))
            worker = self.threads[-1]
            if interruption == "stop":
                self.say("停下来", "stop")
                self.assertEqual(self.replies.get(timeout=1), "已处理本机指令")
                self.assertIsNone(self.handler.call_args.args[1])
            elif interruption == "disable":
                self.session.set_chat(False)
            elif interruption == "offline":
                self.session.robot_state("a3", False)
                self.session.robot_state("a3", True)
            else:
                self.say("有哪些点位", "next")
                self.assertIn("导航点1", self.replies.get(timeout=1))
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(self.replies.empty())
            self.assertFalse(self.session.status()["deepseek"]["busy"])
