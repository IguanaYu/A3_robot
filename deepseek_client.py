"""Optional text-only answers for the LinkSoul asr2_llm callback."""

import os

import httpx


URL = "https://api.deepseek.com/chat/completions"
MODELS_URL = "https://api.deepseek.com/models"
DEFAULT_MODEL = "deepseek-flash"
SYSTEM_PROMPT = (
    "你是展厅的 A3 导览机器人。请用自然口语简短回答访客的问题，尽量在四十个汉字以内，"
    "不要使用 Markdown。不了解的展厅信息请如实说明。你只能回答问题，不能操控机器人，"
    "不得声称已经开始、停止或完成导航，也不要代替访客发出移动指令。"
)


class DeepSeekError(Exception):
    """Only a short, operator-facing diagnostic, never API payloads or credentials."""


class DeepSeekClient:
    def __init__(self, api_key, model=DEFAULT_MODEL, *, transport=None):
        self._key = api_key
        self.model = model
        self._transport = transport

    @classmethod
    def from_config(cls, config):
        options = config if isinstance(config, dict) else {}
        key = os.getenv("DEEPSEEK_API_KEY", "").strip() or options.get("api_key")
        if not isinstance(key, str) or not key.strip():
            return None
        model = options.get("model")
        return cls(key.strip(), (model.strip() if isinstance(model, str) else "") or DEFAULT_MODEL)

    def _request(self, method, url, **kwargs):
        # Both endpoints are fixed. Never follow redirects with credentials.
        try:
            with httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(10, connect=3)) as client:
                response = client.request(method, url, headers={"Authorization": f"Bearer {self._key}"}, **kwargs)
        except httpx.TimeoutException:
            raise DeepSeekError("DeepSeek 响应超时") from None
        except (httpx.HTTPError, ValueError):
            raise DeepSeekError("DeepSeek 请求失败，请检查网络和密钥") from None
        if not response.is_success:
            reason = {401: "密钥无效", 402: "余额不足", 429: "请求过于频繁"}.get(
                response.status_code, f"请求失败（HTTP {response.status_code}）")
            raise DeepSeekError(f"DeepSeek {reason}")
        try:
            return response.json()
        except ValueError:
            raise DeepSeekError("DeepSeek 返回格式异常") from None

    def check_connection(self):
        result = self._request("GET", MODELS_URL, timeout=4)
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise DeepSeekError("DeepSeek 模型列表格式异常")

    def chat(self, text):
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text.strip()},
            ],
            "max_tokens": 128,
            "thinking": {"type": "disabled"},
            "stream": False,
        }
        result = self._request("POST", URL, json=payload)
        try:
            choice = result["choices"][0]
            message = choice["message"]
            content = message["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise DeepSeekError("DeepSeek 返回格式异常") from None
        if choice.get("finish_reason") not in (None, "stop") or message.get("tool_calls"):
            raise DeepSeekError("DeepSeek 未返回完整回答")
        if isinstance(content, list):
            content = "".join(p["text"] for p in content if isinstance(p, dict)
                              and p.get("type") == "text" and isinstance(p.get("text"), str))
        if not isinstance(content, str) or not content.strip():
            raise DeepSeekError("DeepSeek 未返回可播报的文字")
        return content.strip()
