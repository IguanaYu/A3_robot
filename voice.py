"""LinkSoul ASR text commands for a single map and a single A3U."""

import json
import logging
import re
import ssl
import time
import unicodedata
from collections import OrderedDict
from threading import BoundedSemaphore, Event, Lock, Thread

from aimdk_map import MapError, map_points
from deepseek_client import ChatFallback, DeepSeekError
from lingxin_kb import KnowledgeError
from navigation import NavigationError, POINT_TYPES


GATEWAY = "wss://open.agibot.com/api/V1/open-portal/app/wss/agent-sdk"
logger = logging.getLogger("uvicorn.error")
GO = re.compile(
    r"(?:麻烦你|麻烦|请你|请|你能不能|能不能|可以|你能|你可以)?"
    r"(?:带(?:我|我们)(?:一起)?(?:前往|去|到)|我(?:想|要|想要)去|导航到|导航去|前往|去)"
    r"(.+?)(?:好不好|好吗|可以吗|谢谢你|谢谢|吧|吗)?"
)
STOP = {"取消导航", "停止导航", "终止导航", "取消带路", "停止带路", "停下", "停下来", "别走了", "停止", "停"}
LIST = {"有哪些点位", "你能去哪里", "可以去哪里"}
ASK_DESTINATIONS = re.compile(r"你?(?:能|可以)?带我(?:们)?去(?:哪里|哪儿?)(?:呀|呢|啊)?")
DIGITS = str.maketrans("〇零一二两三四五六七八九", "001223456789")


def compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def point_key(name):
    key = compact(name).translate(DIGITS)
    key = re.sub(r"(?<!\d)(\d?)十(\d?)(?!\d)", lambda m: (m[1] or "1") + (m[2] or "0"), key)
    return re.sub(r"^(\d+)号导航点$", r"导航点\1", key)


def parse(text, wake_word=""):
    # Only a complete utterance can request motion. Never search a sentence for a point.
    phrase = compact(text).strip("，,。.!！?？")
    wake = compact(wake_word)
    if wake:
        phrase = phrase.removeprefix(wake).lstrip(",，。!")
    if phrase.removeprefix("请") in STOP:
        return "cancel", ""
    if phrase in LIST or ASK_DESTINATIONS.fullmatch(phrase):
        return "list", ""
    match = GO.fullmatch(phrase)
    if match and not re.search(r"[,，。!?、;；]|不要|不去|还是|或者|然后|再去|取消|停止", phrase):
        return "go", point_key(match[1])
    # Ambiguous or negated directions stay local, as do point names on their own.
    if phrase and not match and not re.search(
        r"带(?:我|我们)(?:一起)?(?:去|到|前往)|导航[去到]|(?:取消|停止)导航|停下|别走|不去|不要去|前往",
        phrase,
    ):
        return "question", point_key(phrase)
    return "help", ""


def destination(points, key):
    matches = [p for p in points if p["type"] in POINT_TYPES and point_key(p["name"]) == key]
    if not matches:
        raise NavigationError("这张地图上没有找到这个目的地。请说出完整点位名。")
    if len(matches) != 1:
        raise NavigationError("有多个点位读音相同，请在工作台选点。")
    return matches[0]


def load_settings(path):
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise NavigationError("请复制 voice.example.json 为 voice.local.json，填写灵心配置。") from None
    except (OSError, ValueError):
        raise NavigationError("无法读取 voice.local.json，请检查文件和 JSON 格式。") from None
    fields = ("app_id", "app_key", "app_secret")
    if not isinstance(settings, dict) or any(
        not isinstance(settings.get(k), str) or not settings[k].strip() for k in fields
    ):
        raise NavigationError("请在 voice.local.json 填写灵心应用的 app_id、app_key 和 app_secret。")
    result = {k: settings[k].strip() for k in fields}
    address = settings.get("robot_address")
    result["robot_address"] = address.strip() if isinstance(address, str) else ""
    result["deepseek"] = settings.get("deepseek")
    result["knowledge"] = settings.get("knowledge")
    return result


class VoiceSession:
    """One SDK connection with optional map-bound guidance."""

    def __init__(self, address, snapshot, handler, *, chat_client=None, knowledge_client=None):
        self.sdk = None
        self.lock = Lock()
        self.closed = False
        self.authenticated = False
        # Day 2 passive mode uses the agent ID supplied by each SDK callback.
        self.online_agents = {}  # reported agent_id -> wake word
        self.seen = OrderedDict()
        self.pending = None
        self.pending_agent = None
        self.cancelling = False
        self.chat_client = chat_client
        self.chat_enabled = chat_client is not None
        self.chat_error = ""
        self.chat_verified = False
        self.probe_error = ""
        self.knowledge_client = knowledge_client
        self.knowledge_enabled = False
        self.knowledge_error = ""
        self.knowledge_verified = False
        self.knowledge_abort = Event()
        self.questions = {}
        self.program = None
        self.program_abort = None
        self.chat_slots = BoundedSemaphore(2)
        self.heard = self.reply = ""
        self.message = "正在连接灵心"
        self.gateway_error = ""
        self.started = time.monotonic()
        self.set_guidance(address, snapshot, handler, automatic=True)

    def set_guidance(self, address=None, snapshot=None, handler=None, *, automatic=False):
        """Change the map binding without interrupting the SDK or ongoing answers."""
        points = []
        if snapshot is not None:
            points = [p for p in snapshot["points"] if p["type"] in POINT_TYPES]
            if not points or snapshot.get("warning"):
                raise NavigationError("未读到可导航点位，请重新读取当前地图。")
        with self.lock:
            if self.pending is not None or self.cancelling:
                raise NavigationError("正在处理语音导航指令，请稍后重试。")
            self.address, self.handler = address, handler
            self.connection_only = snapshot is None
            self.auto_guide = automatic or not self.connection_only
            self.map_id = snapshot["id"] if snapshot else None
            self.map_name = snapshot["name"] if snapshot else None
            self.size = (snapshot["width"], snapshot["height"]) if snapshot else None
            self.points = points
            self.point_keys = {point_key(p["name"]) for p in points}
            if self.online_agents:
                self.message = "灵心已连接，智能体在线" if self.connection_only else "语音带路已开启"

    def status(self):
        with self.lock:
            message = self.message
            if self.gateway_error and not self.authenticated:
                message = self.gateway_error
            elif message == "正在连接灵心" and time.monotonic() - self.started > 15:
                message = "连接超时，请核对网络和灵心凭据"
            return {"enabled": not self.closed, "authenticated": self.authenticated,
                    "connection_only": self.connection_only, "auto_guide": self.auto_guide,
                    "online": bool(self.online_agents), "message": message, "address": self.address,
                    "map_id": self.map_id, "map_name": self.map_name,
                    "heard": self.heard, "reply": self.reply,
                    "program": self.program[1] if self.program else "",
                    "program_agent": self.program[0] if self.program else "",
                    "agents": list(self.online_agents),
                    "knowledge": {"available": self.knowledge_client is not None,
                                  "enabled": self.knowledge_enabled, "error": self.knowledge_error,
                                  "verified": self.knowledge_verified,
                                  "agent": self.knowledge_client.agent_code if self.knowledge_client else ""},
                    "deepseek": {"available": self.chat_client is not None, "enabled": self.chat_enabled,
                                 "busy": bool(self.questions), "error": self.chat_error,
                                 "verified": self.chat_verified, "probe_error": self.probe_error}}

    def check_chat(self):
        with self.lock:
            if self.closed or not self.chat_enabled:
                return
        # Never hold the SDK callback lock during an HTTP request.
        error = ""
        try:
            self.chat_client.check_connection()
        except DeepSeekError as exc:
            error = str(exc)
        with self.lock:
            if not self.closed and self.chat_enabled:
                self.probe_error = error
                self.chat_verified = not error
            if self.closed or not self.knowledge_enabled:
                return
            knowledge_abort = self.knowledge_abort
        error = ""
        try:
            self.knowledge_client.check_connection()
        except KnowledgeError as exc:
            error = str(exc)
        with self.lock:
            if not knowledge_abort.is_set():
                self.knowledge_error = error
                self.knowledge_verified = not error

    def _disable_knowledge(self):
        self.knowledge_enabled = self.knowledge_verified = False
        self.knowledge_error = ""
        self.knowledge_abort.set()
        self.knowledge_abort = Event()

    def set_knowledge(self, enabled):
        with self.lock:
            if self.closed:
                raise NavigationError("灵心连接已关闭。")
            if enabled and self.knowledge_client is None:
                raise NavigationError("未配置知识库，请填写 knowledge.agent_code 后重新连接灵心。")
            if enabled and not self.chat_enabled:
                raise NavigationError("请先开启 DeepSeek 问答。")
            if enabled:
                self.knowledge_enabled = True
            else:
                self._disable_knowledge()

    def set_chat(self, enabled):
        with self.lock:
            if self.closed:
                raise NavigationError("灵心连接已关闭。")
            if enabled and self.chat_client is None:
                raise NavigationError("未配置 DeepSeek API Key，请在本机配置后重新连接灵心。")
            self.chat_enabled = enabled
            self.chat_error = self.probe_error = ""
            self.chat_verified = False
            if not enabled:
                self.questions.clear()
                self._disable_knowledge()

    def _offline(self, message):
        self._unbind_program()
        self.online_agents.clear()
        self.questions.clear()
        self.message = message
        if self.pending is not None:
            self.pending.set()

    def auth(self, code):
        with self.lock:
            if self.closed:
                return
            self.authenticated = code == 0
            if self.authenticated:
                self.gateway_error = ""
            self._offline("灵心已连接，等待智能体上线" if self.authenticated else "灵心连接失败或已断开")

    def robot_state(self, agent_id, online, wake_word=""):
        with self.lock:
            if self.closed or not self.authenticated:
                return
            if not online:
                if self.program and self.program[0] == agent_id:
                    self._unbind_program()
                self.online_agents.pop(agent_id, None)
                self.questions.pop(agent_id, None)
                if self.pending is not None and self.pending_agent == agent_id:
                    self.pending.set()
                if not self.online_agents:
                    self.message = "灵心已连接，智能体已离线"
                return
            self.online_agents[agent_id] = wake_word or ""
            self.message = "灵心已连接，智能体在线" if self.connection_only else "语音带路已开启"

    def check_goal(self, point, topology, abort):
        """Called inside Navigation.start, after the final map check and before dispatch."""
        latest = map_points(topology, *self.size)
        if destination(latest, point_key(point["name"])) != point:
            raise NavigationError("点位已变化，请重新读图并开启语音带路。")
        with self.lock:
            if self.closed or not self.online_agents or abort.is_set():
                raise NavigationError("本次语音请求已撤销。")

    def _unbind_program(self):
        if self.program_abort:
            self.program_abort.set()
        self.program = self.program_abort = None

    def set_program(self, agent_id=None, session_id=None, handler=None):
        with self.lock:
            if handler and (self.closed or not self.authenticated or agent_id not in self.online_agents):
                raise NavigationError("请先确认现场智能体在线。")
            if handler and (self.pending or self.cancelling):
                raise NavigationError("请等待当前语音带路指令完成。")
            self._unbind_program()
            if handler:
                self.questions.clear()
                self.program = (agent_id, session_id, handler)

    def _program_request(self, binding, text, abort, send, interrupt):
        agent_id, session_id, handler = binding
        with self.lock:
            use_chat = self.chat_enabled
            knowledge_abort = self.knowledge_abort if use_chat and self.knowledge_enabled else None

        def search(question):
            if abort.is_set() or knowledge_abort.is_set():
                return []
            if not self.chat_slots.acquire(blocking=False):
                raise KnowledgeError("问答繁忙，请稍后重试")
            error = ""
            try:
                return self.knowledge_client.search(question)
            except KnowledgeError as exc:
                error = str(exc)
                raise
            finally:
                self.chat_slots.release()
                with self.lock:
                    if not abort.is_set() and not knowledge_abort.is_set():
                        self.knowledge_error = error
                        self.knowledge_verified = not error

        def answer(reply):
            with self.lock:
                if abort.is_set() or self.closed or self.program is not binding:
                    return False
                self.reply = reply
            send(reply)
            return True

        def chat(question, *, context=None):
            with self.lock:
                if abort.is_set() or not self.chat_enabled or not self.chat_slots.acquire(blocking=False):
                    return ChatFallback("问答暂不可用，您可以说“继续讲解”。", "未调用 · 问答暂不可用")
            try:
                reply = self.chat_client.chat(question, context=context)
                with self.lock:
                    if not self.chat_enabled:
                        return ChatFallback("问答已关闭。", "已调用 · 问答已关闭，未采用回答")
                return reply
            finally:
                self.chat_slots.release()

        try:
            if not abort.is_set():
                handler(text, session_id, abort=abort, chat=chat if use_chat else None,
                        knowledge=search if knowledge_abort else None, knowledge_abort=knowledge_abort,
                        send=answer, interrupt=interrupt, source=agent_id)
        except NavigationError as exc:
            answer(str(exc))
        except Exception:
            logger.warning("语音节目控制异常，请在播放台核对当前状态。")

    def receive(self, agent_id, event_id, text, send, interrupt=None):
        if not isinstance(text, str) or not text.strip() or not isinstance(event_id, str) or not event_id:
            return
        event = (agent_id, event_id)
        with self.lock:
            if self.closed or not self.authenticated or event in self.seen:
                return
            if self.connection_only and not self.chat_enabled and not self.program:
                return
            self.seen[event] = None
            if len(self.seen) > 2048:
                self.seen.popitem(last=False)
            if self.program:
                if agent_id != self.program[0] or agent_id not in self.online_agents:
                    return
                phrase = text.strip().removeprefix(self.online_agents[agent_id]).lstrip("，,。!！ ")
                if not phrase:
                    return
                if self.program_abort:
                    self.program_abort.set()
                self.program_abort = Event()
                self.heard, self.reply = phrase[:120], ""
                Thread(target=self._program_request, name="a3u-dialogue", daemon=True,
                       args=(self.program, phrase, self.program_abort, send, interrupt)).start()
                return
            action, key = parse(text, self.online_agents.get(agent_id, ""))
            points = self.points  # A guide switch can replace this list before the reply.
            # A newer utterance supersedes only this agent's slow answer.
            self.questions.pop(agent_id, None)
            self.heard, self.reply = text[:120], ""
            abort = Event()
            if self.connection_only and action != "question":
                # No map is bound in chat-only mode, including for stop and list requests.
                action = "no_map"
            elif action in {"go", "cancel"} and agent_id not in self.online_agents:
                action = "offline"
            elif action == "cancel":
                if self.cancelling:
                    return
                self.cancelling = True
                if self.pending is not None:
                    self.pending.set()
            elif self.pending is not None or self.cancelling:
                action = "busy"
            elif action == "go":
                self.pending = abort
                self.pending_agent = agent_id
            elif action == "question":
                if not self.chat_enabled or key in self.point_keys:
                    action = "help"
                elif self.chat_slots.acquire(blocking=False):
                    self.questions[agent_id] = event_id
                else:
                    action = "busy"

        def handle():
            diagnostic = ""
            fallback = ("暂时没能回答这个问题，请稍后再试。" if self.connection_only
                        else "暂时没能回答这个问题，您仍可以让我带路。")
            try:
                if action == "question":
                    with self.lock:
                        if self.questions.get(agent_id) != event_id:
                            return
                    # Text output goes directly to the SDK. It is never parsed as a command.
                    reply = self.chat_client.chat(text)
                elif action == "no_map":
                    reply = "当前只开启了问答，还没有开启语音带路。"
                elif action == "offline":
                    reply = "尚未收到上线通知，暂时无法带路。"
                elif action == "list":
                    names = "、".join(p["name"] for p in points[:8])
                    reply = f"可以去{names}。"
                elif action == "help":
                    reply = f"请告诉我您想去哪个点位，例如{points[0]['name']}。"
                elif action == "busy":
                    reply = "正在处理上一条指令，请稍候。"
                else:
                    point = destination(self.points, key) if action == "go" else None
                    reply = self.handler(self, point, abort)
            except DeepSeekError as exc:
                diagnostic = str(exc)
                reply = fallback
            except NavigationError as exc:
                reply = str(exc)
            except MapError:
                reply = "暂时无法核对机器人和地图，请在工作台查看。"
            except Exception:
                if action == "question":
                    diagnostic = "DeepSeek 问答异常"
                    reply = fallback
                else:
                    logger.exception("语音带路处理异常")
                    reply = "任务状态未确认，请在工作台核对。"
            finally:
                if action == "question":
                    self.chat_slots.release()
                with self.lock:
                    if self.pending is abort:
                        self.pending = None
                        self.pending_agent = None
                    if action == "cancel":
                        self.cancelling = False
            with self.lock:
                if self.closed or not self.authenticated or abort.is_set():
                    return
                if self.connection_only and not self.chat_enabled:
                    return
                if action == "question":
                    if self.questions.get(agent_id) != event_id:
                        return
                    self.questions.pop(agent_id)
                    self.probe_error = ""
                    self.chat_error = diagnostic
                    self.chat_verified = not diagnostic
                self.heard, self.reply = text[:120], reply
            try:
                send(reply)
            except Exception:
                logger.warning("灵心回复发送异常")
                with self.lock:
                    self.reply = reply + "（回复发送异常）"

        # The SDK serializes a robot's callbacks. Leave it free to receive a cancellation.
        if action in {"go", "cancel", "question"}:
            Thread(target=handle, name="a3u-voice", daemon=True).start()
        else:
            handle()

    def connect(self, settings):
        try:
            from linksoul_agentsdk import AgentAuthCallback, AgentSdk, IdGenerator
            from linksoul_agentsdk.client.linksky_client import LinkskyClient
            from linksoul_agentsdk.passive.asr2_llm import Asr2LlmCallback
        except ImportError:
            raise NavigationError("请在工作台的 Python 环境安装培训包中的灵心 AgentSDK。") from None

        session = self

        class Auth(AgentAuthCallback):
            def on_auth_state(self, app_id, code, msg):
                session.auth(code)

        class Client(LinkskyClient):
            @staticmethod
            def _build_sslopt(url):
                # The training wheel disables verification by default.
                return {"cert_reqs": ssl.CERT_REQUIRED, "check_hostname": True}

            def _on_error(self, ws, error):
                # Do not put raw handshake headers or server response bodies in logs or UI.
                code = getattr(error, "status_code", None)
                reason = f"HTTP {code}" if isinstance(code, int) else type(error).__name__
                with session.lock:
                    session.gateway_error = f"灵心连接异常（{reason}）"

            # This SDK only reports successful opens via the auth callback.
            def _on_close(self, ws, code, reason):
                session.auth(None)
                super()._on_close(ws, code, reason)

        class Callback(Asr2LlmCallback):
            def on_robot_online(self, agent_id, agent_meta):
                session.robot_state(agent_id, True, agent_meta.get_wakeup_word())

            def on_robot_offline(self, agent_id):
                session.robot_state(agent_id, False)

            def on_request(self, agent_id, event_id, text, param, response):
                interrupted = False

                def interrupt():
                    nonlocal interrupted
                    if not interrupted:
                        response.on_interrupt(event_id, "chat", None)
                        interrupted = True

                def send(reply):
                    item = IdGenerator.generate_item_id()
                    interrupt()
                    response.on_llm_item_delta(event_id, item, reply)
                    response.on_llm_item_done(event_id, item)
                    response.on_llm_done(event_id)

                session.receive(agent_id, event_id, text, send, interrupt)

        try:
            self.sdk = AgentSdk.create(url=GATEWAY, app_id=settings["app_id"],
                                       app_key=settings["app_key"], app_secret=settings["app_secret"])
            self.sdk.set_linksky_client_factory(Client)
            self.sdk.register_auth(Auth())
            self.sdk.register_asr2_llm(Callback(self.sdk))
            self.sdk.initialize()
        except Exception:
            self.close()
            raise NavigationError("灵心初始化失败，请检查 SDK 版本和本机配置。") from None

    def close(self):
        with self.lock:
            self.closed = True
            self._disable_knowledge()
            self.authenticated = False
            self._offline("语音带路已关闭")
        if self.sdk:
            self.sdk.release()
