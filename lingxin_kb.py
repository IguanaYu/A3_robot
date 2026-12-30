"""Text-only retrieval from an agent's LinkSoul knowledge bases."""

import hmac
import math
import secrets
import time

import httpx

import runlog


PATH = "/api/V1/open-portal/app/retriever/search/agent_kb"


class KnowledgeError(Exception):
    """Operator-facing message only. Never include credentials or response bodies."""


def _text(value):
    return value.strip() if isinstance(value, str) else ""


class LingxinKnowledge:
    def __init__(self, app_id, app_key, app_secret, *, agent_code, kb_names=(), top_k=5,
                 score_threshold=0.2, base_url="https://open.agibot.com", transport=None):
        self._app_id = app_id
        self._key = app_key
        self._secret = app_secret.encode()
        self.agent_code = agent_code
        self.kb_names = list(kb_names)
        self.top_k = top_k
        self.score_threshold = score_threshold
        self._url = base_url.rstrip("/") + PATH
        self._transport = transport

    @classmethod
    def from_config(cls, settings):
        options = settings.get("knowledge") if isinstance(settings, dict) else None
        if not isinstance(options, dict):
            return None
        credentials = [_text(settings.get(k)) for k in ("app_id", "app_key", "app_secret")]
        agent = _text(options.get("agent_code"))
        names = options.get("kb_names", [])
        top_k = options.get("top_k", 5)
        threshold = options.get("score_threshold", 0.2)
        # A malformed allowlist must never silently widen a search to all bases.
        if (not all(credentials) or not agent or not isinstance(names, list)
                or any(not _text(name) for name in names)
                or type(top_k) is not int or top_k < 1
                or type(threshold) not in (int, float) or not 0 <= threshold <= 1):
            return None
        return cls(*credentials, agent_code=agent, kb_names=[n.strip() for n in names],
                   top_k=top_k, score_threshold=threshold)

    def _request(self, query, top_k):
        timestamp = str(int(time.time() * 1000))
        nonce = secrets.token_hex(16)
        message = f"POST\n{PATH}\n{timestamp}\n{nonce}".encode()
        headers = {
            "Content-Type": "application/json", "X-App-Id": self._app_id, "X-App-Key": self._key,
            "X-Timestamp": timestamp, "X-Nonce": nonce,
            "X-Signature": hmac.new(self._secret, message, "sha256").hexdigest(),
        }
        payload = {
            "agent_code": self.agent_code, "query": query, "kb_names": self.kb_names,
            "top_k": top_k, "rerank": True, "check_qa_first": True,
            "score_threshold": self.score_threshold,
        }
        try:
            with httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(10, connect=3)) as client:
                with runlog.http("灵心知识库检索"):
                    response = client.post(self._url, headers=headers, json=payload)
        except httpx.TimeoutException:
            raise KnowledgeError("知识库响应超时") from None
        except (httpx.HTTPError, ValueError):
            raise KnowledgeError("知识库请求失败，请检查网络和灵心配置") from None
        if response.status_code == 429:
            raise KnowledgeError("知识库请求过于频繁")
        if not response.is_success:
            raise KnowledgeError(f"知识库请求失败（HTTP {response.status_code}）")
        try:
            result = response.json()
        except ValueError:
            raise KnowledgeError("知识库返回格式异常") from None
        if not isinstance(result, dict) or type(result.get("code")) is not int:
            raise KnowledgeError("知识库返回格式异常")
        if result["code"] == 4290:
            raise KnowledgeError("知识库请求过于频繁")
        if result["code"] != 0:
            raise KnowledgeError("知识库检索失败，请检查灵心凭证和智能体配置")
        if not isinstance(result.get("data"), list):
            raise KnowledgeError("知识库返回格式异常")
        return result["data"]

    def check_connection(self):
        self._request("公司介绍", 1)

    def search(self, query):
        hits, remaining = [], 800
        for row in self._request(query.strip(), self.top_k)[:self.top_k]:
            if not isinstance(row, dict):
                raise KnowledgeError("知识库返回格式异常")
            score = row.get("score")
            if type(score) not in (int, float) or (isinstance(score, float) and not math.isfinite(score)):
                raise KnowledgeError("知识库返回格式异常")
            if score < self.score_threshold:
                continue
            question, answer = _text(row.get("question")), _text(row.get("answer"))
            content = _text(row.get("content"))
            if answer:
                content = f"问：{question}\n答：{answer}" if question else answer
            if not content:
                continue
            name = _text(row.get("filename"))
            if not name or name == "unknown":
                name = ("问答" if answer else "知识库资料") + _text(row.get("id"))
            source = f"《{name[:120]}》"
            if remaining <= len(source):
                break
            hit = (source + content)[:remaining]
            hits.append(hit)
            remaining -= len(hit)
            if not remaining:
                break
        return hits
