"""Simulated hardware with optional text-only Q&A. Never run on the robot service."""
import json
import time
from contextlib import ExitStack
from threading import BoundedSemaphore, Event
from unittest.mock import patch

import uvicorn
from fastapi.responses import JSONResponse

import app
from aimdk_map import AimDKMap, map_points
from deepseek_client import ChatFallback, DeepSeekClient
from lingxin_kb import KnowledgeError, LingxinKnowledge
from navigation import ACCEPTED, NavigationError
from screens import Catalog
from tour import Program, write_json
from virtual_robot import DEVICE, Robot, sandbox


class SimulationChat:
    """An explicit per-workbench opt-in, independent of the AgentSDK connection."""
    def __init__(self, root, config):
        self.path = root / "simulation-chat.json"
        self.knowledge_path = root / "simulation-knowledge.json"
        try:
            settings = json.loads(config.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            settings = {}
        options = settings.get("deepseek") if isinstance(settings, dict) else None
        options = options if isinstance(options, dict) else {}
        self.client = DeepSeekClient.from_config(options)
        self.knowledge_client = LingxinKnowledge.from_config(settings)
        self.slots = BoundedSemaphore(2)
        self.enabled = self.client is not None and self._saved(self.path)
        self.knowledge_enabled = (self.enabled and self.knowledge_client is not None
                                  and self._saved(self.knowledge_path))
        self.knowledge_abort = Event()
        self.knowledge_error = ""
        self.knowledge_verified = False

    @staticmethod
    def _saved(path):
        try:
            return json.loads(path.read_text(encoding="utf-8")) is True
        except (OSError, ValueError):
            return False

    def status(self):
        return dict(available=self.client is not None, enabled=self.enabled,
                    model=self.client.model if self.client else "",
                    knowledge=dict(available=self.knowledge_client is not None, enabled=self.knowledge_enabled,
                                   error=self.knowledge_error, verified=self.knowledge_verified,
                                   agent=self.knowledge_client.agent_code if self.knowledge_client else ""))

    def switch(self, enabled):
        if enabled and not self.client:
            raise NavigationError("请配置 DeepSeek API Key 后重新启动模拟工作台。")
        if not enabled:
            self.switch_knowledge(False)
        write_json(self.path, enabled)
        self.enabled = enabled

    def switch_knowledge(self, enabled):
        if enabled and not self.knowledge_client:
            raise NavigationError("请配置灵心应用凭证和 knowledge.agent_code 后重新启动模拟工作台。")
        if enabled and not self.enabled:
            raise NavigationError("请先开启 DeepSeek 问答。")
        write_json(self.knowledge_path, enabled)
        if not enabled:
            self.knowledge_abort.set()
            self.knowledge_abort = Event()
        self.knowledge_enabled = enabled
        self.knowledge_error = ""
        self.knowledge_verified = False

    def search(self, text):
        with app.dispatch:
            if not self.knowledge_enabled or not self.slots.acquire(blocking=False):
                raise KnowledgeError("知识库暂不可用")
            abort = self.knowledge_abort
        error = ""
        try:
            return self.knowledge_client.search(text)
        except KnowledgeError as exc:
            error = str(exc)
            raise
        finally:
            self.slots.release()
            with app.dispatch:
                if not abort.is_set():
                    self.knowledge_error = error
                    self.knowledge_verified = not error

    def answer(self, text, *, context=None):
        if not self.enabled or not self.slots.acquire(blocking=False):
            return ChatFallback("问答暂不可用，请稍后再试。", "未调用 · 问答暂不可用")
        try:
            reply = self.client.chat(text, context=context)
            if not self.enabled:
                return ChatFallback("问答已关闭。", "已调用 · 问答已关闭，未采用回答")
            return reply
        finally:
            self.slots.release()


class DemoRobot(Robot):
    assets = {"motion": ["挥手欢迎", "左手引导", "双手介绍", "点头致意"],
              "face": ["微笑", "专注", "开心"]}

    def __init__(self):
        super().__init__()
        self.walk = 3
        self.until = 0
        # A second stored map, so the offline workbench can practise choosing a map the robot is not on.
        self.maps["23"] = dict(name="二楼 · 离线示例", points=[
            dict(point_id=1, name="二楼门口", point_type="NaviPointType_NAVI_POINT", pixel_pose={"position": {"u": 300, "v": 110}}),
            dict(point_id=2, name="沙盘", point_type="NaviPointType_NAVI_POINT", pixel_pose={"position": {"u": 430, "v": 290}})])

    def call(self, endpoint, params):
        if endpoint == "resource.get_resource_list":
            kind = params["resource_type"]
            key = "motion" if kind == "RESOURCE_TYPE_MOTION" else "face"
            return {"resources": [
                dict(resource_type=kind, resource_name=name, resource_uuid=key+str(i),
                     resource_path=f"/demo/{key}/{i}", resource_id=i, duration=1550)
                for i, name in enumerate(self.assets[key], 1)]}
        if endpoint == "mc.send_motion_command":
            return {"state": ACCEPTED}
        if endpoint == "agent.play_tts":
            self.until = time.monotonic() + min(10, 1.5 + len(params["text"])/6)
            self.hold = {params["text"]}
        if endpoint == "agent.get_audio_status" and time.monotonic() >= self.until:
            self.hold.clear()
        return super().call(endpoint, params)


def simulate_switch(catalog, ref):
    if catalog.mode == "off":
        raise NavigationError("模拟切页已关闭。")
    screen, page = catalog.resolve(ref)
    return f"模拟 · {screen.name} · {page.name} · 第 {page.number} 页"


def seed(robot):
    if app.programs.path.exists() or app.tour.screens.path.exists():
        return
    points = map_points({"points": robot.points}, 581, 394)
    def screen(i, name, point, pages):
        return dict(id=f"s{i}", name=name, point=point, ip=f"127.0.0.{i+1}",
                    pages=[dict(id=f"p{j}", number=j, name=n) for j, n in enumerate(pages, 1)])
    catalog = Catalog(mode="delay", screens=[
        screen(1, "数字孪生大屏", "2号屏", ["园区总览", "安防管理", "出行监测"]),
        screen(2, "互动展示屏", "4号屏", ["体验介绍", "应用案例"])])
    def line(text, i, j, motion="", face=""):
        return dict(text=text, motion=motion, face=face, display={
            "screen": f"s{i}", "page": f"p{j}", "target": f"127.0.0.{i+1}:19059/{j}"})
    program = Program(name="一楼展厅 · 标准接待", stops=[
        dict(point=points[0], plan=dict(parts=[
            dict(text="欢迎来到智慧展厅。今天由我带大家参观，请跟我来。", motion="motion1", face="face1")])),
        dict(point=points[2], plan=dict(travelText="前方是数字孪生展示区，请大家看左侧的大屏。", parts=[
            line("这里展示的是整个园区的三维模型。", 1, 1, "motion3", "face1"),
            line("从这个视角，可以看到各栋建筑和道路的分布。", 1, 1),
            line("请看左侧的安防管理界面，图中的标记对应园区内的重点区域。", 1, 2, "motion2", "face2"),
            line("点击一个标记，就能查看这个区域的巡检记录。", 1, 2),
            line("接下来，我们来看看园区内的车辆通行情况。", 1, 3, "motion3")])),
        dict(point=points[4], plan=dict(travelText="请随我前往互动体验区。", parts=[
            line("大家可以在这块屏幕上选择感兴趣的场景。", 2, 1, "motion2", "face1"),
            line("这就是今天的参观内容，感谢大家的到来。", 2, 2, "motion4", "face3")]))])
    with app.Device(address=DEVICE["address"]).client() as client:
        program.validate_robot(AimDKMap(client), DEVICE["map_id"])
    catalog.check_program(program)
    app.tour.screens.save(catalog)
    app.programs.change(DEVICE["address"], DEVICE["map_id"], "", "", program)


def main(*, root=None, port=8013):
    root = root or app.ROOT / ".offline"
    root.mkdir(exist_ok=True)
    robot = DemoRobot()
    with ExitStack() as stack:
        # The simulation records its own run log under .offline, apart from the workbench's.
        sandbox(stack, robot, root, log=True)
        stack.enter_context(patch.object(AimDKMap, "check_connection", lambda self: None))
        stack.enter_context(patch.object(AimDKMap, "publish_face", lambda *args: {"published": 1}))
        stack.enter_context(patch.object(Catalog, "send", simulate_switch))
        app.app.state.offline = True
        app.app.state.simulation_chat = SimulationChat(root, app.ROOT / "voice.local.json")

        @app.app.middleware("http")
        async def block_voice(request, call_next):
            if request.url.path.startswith("/api/voice/"):
                return JSONResponse({"detail": "离线模拟不连接语音服务。"}, status_code=403)
            return await call_next(request)

        seed(robot)
        uvicorn.run(app.app, host="127.0.0.1", port=port, access_log=False)


if __name__ == "__main__":
    main()
