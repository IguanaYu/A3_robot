"""Exercise signed HTTP requests without platform credentials or network access."""
import hashlib
import hmac
import json
import unittest
from unittest.mock import Mock, patch

import httpx

from lingxin_kb import KnowledgeError, LingxinKnowledge
from voice import load_settings


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.endpoint = Mock(return_value=httpx.Response(200, json={"code": 0, "data": []}))
        self.kb = LingxinKnowledge("app", "ak-test", "sk-private", agent_code="AI_AGENT_demo",
                                   kb_names=["展厅"], transport=httpx.MockTransport(self.endpoint))

    def test_signed_request_and_probe(self):
        path = "/api/V1/open-portal/app/retriever/search/agent_kb"
        nonce = "0123456789abcdef" * 2
        signed = f"POST\n{path}\n1700000000125\n{nonce}"
        expected = hmac.digest(b"sk-private", signed.encode(), hashlib.sha256).hex()
        with patch("lingxin_kb.time.time", return_value=1700000000.125), \
                patch("lingxin_kb.secrets.token_hex", return_value=nonce) as random:
            self.assertEqual(self.kb.search(" 公司有哪些知识产权？ "), [])
        random.assert_called_once_with(16)
        req, = self.endpoint.call_args.args
        self.assertEqual(req.method, "POST")
        self.assertEqual(str(req.url), "https://open.agibot.com" + path)
        self.assertEqual(req.headers["Content-Type"], "application/json")
        self.assertEqual(req.headers["X-App-Id"], "app")
        self.assertEqual(req.headers["X-App-Key"], "ak-test")
        self.assertEqual(req.headers["X-Timestamp"], "1700000000125")
        self.assertEqual(req.headers["X-Nonce"], nonce)
        self.assertEqual(req.headers["X-Signature"], expected)
        self.assertNotIn("X-App-User-Id", req.headers)
        self.assertNotIn("sk-private", str(req.headers))
        self.assertEqual(req.extensions["timeout"]["connect"], 3)
        self.assertEqual(req.extensions["timeout"]["read"], 10)
        self.assertEqual(json.loads(req.content), dict(
            agent_code="AI_AGENT_demo", query="公司有哪些知识产权？", kb_names=["展厅"],
            top_k=5, rerank=True, check_qa_first=True, score_threshold=0.2))
        self.assertIsNone(self.kb.check_connection())
        self.assertEqual(json.loads(self.endpoint.call_args.args[0].content)["top_k"], 1)

    def test_documents_qa_threshold_and_budget(self):
        data = [
            dict(score=0.199, content="无关"),
            dict(score=0.2, filename="企业.docx", content=" 正文 ", question=None, answer=None),
            dict(score=0.99, id="Q1", question="有哪些资质？", answer="示例认证", content="重复"),
            dict(score=1, filename="空白", content=" "),
            dict(score=0.8, filename="条目", content="字" * 1000, metadata={"private": "不外发"}),
        ]
        self.endpoint.return_value = httpx.Response(200, json={"code": 0, "data": data})
        rows = self.kb.search("资质")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], "《企业.docx》正文")
        self.assertEqual(rows[1], "《问答Q1》问：有哪些资质？\n答：示例认证")
        self.assertTrue(rows[2].startswith("《条目》字"))
        self.assertEqual(len("".join(rows)), 800)
        self.assertNotIn("不外发", str(rows))

    def test_code_and_invalid_responses_are_not_misses(self):
        for body in ({"success": True, "data": []}, {"code": False, "data": []},
                     {"code": 1001, "success": True, "message": "private"},
                     {"code": 0, "data": {}}, {"code": 0, "data": [None]},
                     {"code": 0, "data": [{"score": "private", "content": "test"}]}):
            with self.subTest(body=body):
                self.endpoint.return_value = httpx.Response(200, json=body)
                with self.assertRaises(KnowledgeError) as caught:
                    self.kb.search("公司")
                self.assertNotIn("private", str(caught.exception))

    def test_errors_are_sanitized_and_redirects_are_blocked(self):
        for result, hint in (
            (httpx.Response(200, json={"code": 4290, "message": "private"}), "频繁"),
            (httpx.Response(429, text="private"), "频繁"),
            (httpx.Response(307, headers={"Location": "https://other.invalid/private"}), "307"),
            (httpx.Response(200, text="private"), "格式"),
            (httpx.ConnectError("private"), "网络"),
            (httpx.ReadTimeout("private"), "超时"),
        ):
            with self.subTest(hint=hint):
                self.endpoint.reset_mock()
                self.endpoint.side_effect = [result]
                with self.assertRaisesRegex(KnowledgeError, hint) as caught:
                    self.kb.check_connection()
                self.assertNotIn("private", str(caught.exception))
                self.endpoint.assert_called_once()

    def test_config_preserves_scope_and_requires_credentials(self):
        config = dict(app_id="app", app_key="key", app_secret="sk", knowledge={"agent_code": " demo "})
        path = Mock()
        path.read_text.return_value = json.dumps(config)
        client = LingxinKnowledge.from_config(load_settings(path))
        self.assertEqual((client.agent_code, client.kb_names, client.top_k, client.score_threshold),
                         ("demo", [], 5, 0.2))
        for field in config:
            self.assertIsNone(LingxinKnowledge.from_config({**config, field: " "}))
        for options in ({}, {"agent_code": " "}, {"agent_code": "demo", "kb_names": "one"},
                        {"agent_code": "demo", "kb_names": [""]}, {"agent_code": "demo", "top_k": 0},
                        {"agent_code": "demo", "score_threshold": "x"}):
            self.assertIsNone(LingxinKnowledge.from_config(dict(config, knowledge=options)))
