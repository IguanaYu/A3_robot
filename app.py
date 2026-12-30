"""Local A3U map viewer."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool

from aimdk_map import AimDKMap, MapError, map_id, map_image, map_points
from deepseek_client import DeepSeekClient
from lingxin_kb import LingxinKnowledge
from localization import project_pose, read_torso_pose
from navigation import Navigation, NavigationError
from guide import GuideRun, GuideStore, Plan, Point, Segment, resolve, resources
from voice import VoiceSession, load_settings
from tour import Program, ProgramStore, Station, TourController
from screens import Binding, Catalog
import runlog


ROOT = Path(__file__).resolve().parent
navigation = Navigation(ROOT / "navigation-task.json")
guides = GuideStore(ROOT / "point-guides.json")
dispatch = Lock()
programs = ProgramStore(ROOT / "tour-programs.json")
tour = TourController(ROOT / "tour-progress.json", navigation, dispatch)
current: GuideRun | None = None
voice_lifecycle = Lock()
voice: VoiceSession | None = None


@asynccontextmanager
async def lifespan(app):
    # Only a real server start opens the workbench's own log; importing this module writes nothing.
    if runlog.ensure(ROOT / "runlogs", mode="live"):
        runlog.event("system", "服务启动", data={"mode": runlog.active().mode})
    yield
    runlog.event("system", runlog.EV_SHUTDOWN)
    tour.shutdown()
    stop_voice()
    if current and current.status["active"]:
        current.stop.set()
        current.thread.join(timeout=20)
    if runlog.active():
        runlog.active().close()


app = FastAPI(title="A3U 地图工作台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/web", StaticFiles(directory=ROOT / "web"), name="web")


@app.exception_handler(NavigationError)
async def conflict(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(MapError)
async def device_error(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=502)


class Device(BaseModel):
    address: str

    def url(self):
        address = self.address.strip()
        if "://" not in address:
            address = f"http://{address}"
        try:
            url = urlsplit(address)
            if (
                url.scheme in {"http", "https"}
                and url.hostname
                and url.path in {"", "/"}
                and not any(char.isspace() or char in "\\?#@" for char in address)
                and url.port != 0
            ):
                return f"{url.scheme}://{url.netloc}"
        except ValueError:
            pass
        raise HTTPException(422, "请输入 RobotDevHelper 的地址和端口，例如 10.8.0.213:9001。")

    def client(self):
        return httpx.Client(base_url=self.url(), timeout=httpx.Timeout(18, connect=3), trust_env=False)


class PoseRequest(Device):
    map_id: str


class MapRequest(Device):
    map_id: str = ""


@app.post("/api/maps")
def list_maps(device: Device):
    """Maps saved on the robot, so programs can be edited before the robot is moved onto one."""
    try:
        with device.client() as client:
            robot = AimDKMap(client)
            current, maps = robot.current_id(), robot.stored()
    except MapError as exc:
        raise HTTPException(502, str(exc)) from exc
    for item in maps:
        item["current"] = item["id"] == current
    if current not in {item["id"] for item in maps}:
        maps.insert(0, dict(id=current, name=f"地图 {current}", points=None, current=True))
    return {"current": current, "maps": maps}


class NavigationRequest(PoseRequest):
    point_id: str
    point_name: str
    guide_revision: str = ""


class GuideRequest(PoseRequest):
    point: Point
    plan: Plan
    revision: str = ""


class GuideControl(BaseModel):
    run_id: str


class CancelRequest(BaseModel):
    task_id: str


class ProgramSave(PoseRequest):
    program: Program


class ProgramRef(PoseRequest):
    program_id: str = ""
    revision: str = ""


class TourCommand(ProgramRef):
    action: str
    session_id: str = ""
    version: str = ""
    index: int | None = None
    part: int | None = Field(default=None, strict=True, ge=0)
    point: Point | None = None


class ChatControl(BaseModel):
    enabled: StrictBool


class VoiceProgram(PoseRequest):
    enabled: StrictBool
    session_id: str
    agent_id: str = ""


class SimulatedUtterance(BaseModel):
    session_id: str
    text: str = Field(min_length=1, max_length=240)


@app.get("/")
def index():
    return FileResponse(ROOT / "web" / "index.html")


@app.get("/api/sample")
def sample():
    image = map_image((ROOT / "sample" / "map.png").read_bytes())
    with (ROOT / "sample" / "map.json").open(encoding="utf-8") as file:
        snapshot = json.load(file)
    return {
        **image,
        "id": None,
        "name": snapshot["name"],
        "source": "sample",
        "captured_on": snapshot["captured_on"],
        "points": map_points(snapshot, image["width"], image["height"]),
    }


@app.post("/api/connection")
def check_connection(device: Device):
    try:
        with device.client() as client:
            AimDKMap(client).check_connection()
    except MapError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True}


@app.post("/api/map")
def read_map(device: MapRequest):
    try:
        selected = map_id(device.map_id) if device.map_id else None
    except MapError as exc:
        raise HTTPException(422, "地图编号无效，请重新选择地图。") from exc
    try:
        with device.client() as client:
            snapshot = AimDKMap(client).read(selected)
            snapshot["guides"] = guides.read(device.url(), snapshot["id"])
            snapshot["programs"] = programs.read(device.url(), snapshot["id"])
            snapshot["address"] = device.url()
            return snapshot
    except MapError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/pose")
def read_pose(device: PoseRequest):
    try:
        viewed_id = map_id(device.map_id)
        with device.client() as client:
            robot = AimDKMap(client)
            if robot.current_id() != viewed_id:
                raise HTTPException(409, "当前地图已更换，请先重新读取地图。")
            metadata, topology = robot.projection(viewed_id)
            pose = project_pose(read_torso_pose(robot), metadata, topology)
            if robot.current_id() != viewed_id:
                raise HTTPException(409, "当前地图已更换，请先重新读取地图。")
            return {"map_id": viewed_id, **pose}
    except MapError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/navigation/task")
def read_task():
    with dispatch:
        run = current
        simulation_chat = getattr(app.state, "simulation_chat", None)
        # The worker polls PNC during a guided trip, independent of browser tabs.
        task = navigation.task if tour.active or (run and run.status["active"]) else navigation.read()
        session = voice
        return {"task": task, "guide": run.status if run else None, "guide_version": 4, "tour": tour.status(),
                "offline": getattr(app.state, "offline", False),
                "simulation_chat": simulation_chat.status() if simulation_chat else None,
                "voice": session.status() if session else None}


@app.post("/api/guide/resources")
def read_resources(device: Device):
    with device.client() as client:
        robot = AimDKMap(client)
        return {
            kind: [{k: item[k] for k in ("key", "name", "duration")}
                   for item in resources(robot, kind).values()]
            for kind in ("motion", "face")
        }


@app.post("/api/guide/save")
def save_guide(device: GuideRequest):
    active_map = map_id(device.map_id)
    plan = device.plan.clean()
    with device.client() as client:
        robot = AimDKMap(client)
        device.point.check(robot, active_map, require_current=False)
        assets = resolve(robot, plan)
    labels = {key: item["name"] for key, item in assets.items()}
    try:
        return guides.save(device.url(), active_map, device.point, plan, device.revision, labels)
    except OSError as exc:
        raise HTTPException(500, "未能保存到本机，请检查目录权限和磁盘空间。") from exc


def ensure_available():
    if tour.active:
        raise NavigationError("节目正在运行，请先暂停节目。")
    if current and current.status["active"]:
        raise NavigationError("已有讲解任务，请先结束或停止当前讲解。")
    if navigation.task and navigation.task["active"]:
        raise NavigationError("已有导航任务，请先确认结果或取消。")


@app.post("/api/guide/preview")
def preview_guide(device: GuideRequest):
    global current
    with dispatch:
        ensure_available()
        active_map = map_id(device.map_id)
        plan = device.plan.clean()
        if not plan.parts or plan.travel_lines():
            raise NavigationError("请先选择要原地试播的内容。")
        with device.client() as client:
            robot = AimDKMap(client)
            device.point.check(robot, active_map)
            assets = resolve(robot, plan)
        current = GuideRun(navigation, device.url(), active_map, device.point, plan, assets)
        current.thread.start()
        return current.status


@app.post("/api/guide/control")
def control_guide(command: GuideControl):
    with dispatch:
        if not current or not current.status["active"] or current.status["id"] != command.run_id:
            raise NavigationError("本次讲解已结束或任务已变更。")
        current.stop.set()
        return current.status


@app.post("/api/navigation/start")
def start_navigation(device: NavigationRequest):
    global current
    with dispatch:
        ensure_available()
        address = device.url()
        active_map = map_id(device.map_id)
        point_id = map_id(device.point_id)
        if device.guide_revision:
            record = guides.read(address, active_map).get(point_id)
            if not record or record["revision"] != device.guide_revision:
                raise NavigationError("讲解版本已更新，请重新读取当前地图。")
            point = Point(**record["point"])
            plan = Plan(**record["plan"]).clean()
            with device.client() as client:
                robot = AimDKMap(client)
                point.check(robot, active_map)
                assets = resolve(robot, plan)
        task = navigation.start(address, active_map, point_id, device.point_name)
        current = None
        if device.guide_revision and task["active"] and task["id"]:
            current = GuideRun(navigation, address, active_map, point, plan, assets, task["id"])
            current.thread.start()
        return task


@app.post("/api/navigation/cancel")
def cancel_navigation(request: CancelRequest):
    with dispatch:
        return cancel_trip(request.task_id)


def cancel_trip(task_id):
    if tour.active:
        task = navigation.task
        if not task or task["id"] != task_id or task.get("source") != "tour":
            raise NavigationError("任务已变化，请重新核对进度。")
        tour.control("pause")
        return task
    if current and current.task_id == task_id and current.status["active"]:
        current.stop.set()
    return navigation.cancel(task_id)


def voice_command(session, target, abort):
    global current
    # Cancellation can wait for a pending submission to return its task ID.
    # Destination requests must never start later when another operation finishes.
    if not dispatch.acquire(blocking=target is None):
        return "工作台正在处理任务，请稍后再说。"
    try:
        if session is not voice or abort.is_set():
            return "已撤销本次请求。"
        if target is None:
            task = navigation.task
            if not (task and task["active"] and task.get("source") == "voice"
                    and task["address"] == session.address and task["map_id"] == session.map_id):
                return "当前没有可取消的语音导航。"
            if not task["id"]:
                return "任务编号未确认，请在工作台核对导航状态。"
            result = cancel_trip(task["id"])
            if result["state"] == "canceled":
                return "导航已取消。"
            return result["message"]

        task = navigation.task
        if task and task["active"]:
            if task["state"] == "unknown":
                return "上一趟导航的结果还未确认，请在工作台核对。"
            if task["cancel_requested"]:
                return "正在取消上一趟导航，请稍候。"
            return f"当前的目的地是{task['name']}，请等这趟导航结束。"
        ensure_available()
        point = Point(**target)
        task = navigation.start(
            session.address, session.map_id, point.id, point.name, source="voice",
            before_send=lambda topo: session.check_goal(target, topo, abort),
        )
        if not task["active"] or not task["id"]:
            return task["message"]
        # A spoken destination should not trigger a saved performance or extra motion.
        plan = Plan(parts=[Segment(text=f"已经到达{point.name}。")])
        current = GuideRun(navigation, session.address, session.map_id, point, plan, {}, task["id"])
        current.thread.start()
        return f"好的，目的地是{point.name}，请跟我来。"
    finally:
        dispatch.release()


@app.get("/api/voice/status")
def voice_status():
    session = voice
    return session.status() if session else {"enabled": False}


def connect_session(session, settings):
    global voice
    if voice is not None:
        previous, voice = voice, None
        previous.close()
    voice = session
    try:
        session.connect(settings)
    except Exception:
        voice = None
        raise
    return session.status()


@app.post("/api/voice/connect")
def connect_voice():
    """Connect for Q&A while the workbench reads the robot map."""
    with voice_lifecycle:
        if voice is not None:
            return voice.status()
        settings = load_settings(ROOT / "voice.local.json")
        session = VoiceSession(None, None, None,
                               chat_client=DeepSeekClient.from_config(settings["deepseek"]),
                               knowledge_client=LingxinKnowledge.from_config(settings))
        return connect_session(session, settings)


class VoiceStart(PoseRequest):
    automatic: StrictBool = False


@app.post("/api/voice/start")
def start_voice(device: VoiceStart):
    with voice_lifecycle:
        if device.automatic and (voice is None or not voice.auto_guide or not voice.connection_only):
            return voice_status()
        if voice is not None and not voice.connection_only:
            raise NavigationError("语音带路已经开启，请先关闭当前连接。")
        settings = load_settings(ROOT / "voice.local.json")
        address = device.url()
        if not settings["robot_address"]:
            raise NavigationError("请在 voice.local.json 填写语音带路的机器人地址 robot_address。")
        if address != Device(address=settings["robot_address"]).url():
            raise NavigationError("当前地址与语音带路配置的机器人不一致。")
        with device.client() as client:
            snapshot = AimDKMap(client).read()
        if snapshot["id"] != map_id(device.map_id):
            raise NavigationError("工作地图已变化，请重新读取地图。")
        if voice is not None:
            voice.set_guidance(address, snapshot, voice_command)
            return voice.status()
        session = VoiceSession(address, snapshot, voice_command,
                               chat_client=DeepSeekClient.from_config(settings["deepseek"]),
                               knowledge_client=LingxinKnowledge.from_config(settings))
        return connect_session(session, settings)


@app.post("/api/voice/unguided")
def disable_guidance():
    with voice_lifecycle:
        if voice is not None:
            voice.set_guidance()
        return voice_status()


@app.post("/api/voice/check")
def check_chat():
    session = voice
    if session is not None:
        session.check_chat()
    return voice_status()


@app.post("/api/voice/chat")
def toggle_chat(command: ChatControl):
    with voice_lifecycle:
        if voice is None:
            raise NavigationError("请先连接灵心。")
        voice.set_chat(command.enabled)
        return voice.status()


@app.post("/api/voice/knowledge")
def toggle_knowledge(command: ChatControl):
    with voice_lifecycle:
        if voice is None:
            raise NavigationError("请先连接灵心。")
        voice.set_knowledge(command.enabled)
        return voice.status()


@app.post("/api/voice/stop")
def stop_voice():
    global voice
    with voice_lifecycle:
        session, voice = voice, None
        if session:
            session.close()
        return {"enabled": False}


@app.post("/api/voice/program")
def bind_program(command: VoiceProgram):
    """Only operator opt-in binds one online agent to one loaded session."""
    with voice_lifecycle, dispatch:
        if voice is None:
            raise NavigationError("请先连接灵心。")
        if command.enabled:
            address = command.url()
            live = tour.live
            if (not live or live.id != command.session_id or live.address != address
                    or live.map_id != map_id(command.map_id)):
                raise NavigationError("请先在当前地图载入节目。")
            settings = load_settings(ROOT / "voice.local.json")
            if not settings["robot_address"] or Device(address=settings["robot_address"]).url() != address:
                raise NavigationError("当前节目与语音配置的机器人地址不一致。")
            if not command.agent_id:
                raise NavigationError("请选择现场机器人对应的智能体。")
            voice.set_program(command.agent_id, live.id, handle_tour_speech)
        else:
            voice.set_program()
        tour.dialogue.clear_conversation()
        return voice.status()


def handle_tour_speech(text, session_id, **kwargs):
    return tour.dialogue.handle(text, session_id, available=ensure_available, **kwargs)


@app.post("/api/tour/simulate")
def simulate_utterance(command: SimulatedUtterance):
    if not getattr(app.state, "offline", False):
        raise HTTPException(403, "仅离线工作台支持模拟语音。")
    if not command.text.strip():
        raise NavigationError("请输入一句模拟语音。")
    model = getattr(app.state, "simulation_chat", None)
    with dispatch:
        chat = model.answer if model and model.enabled else None
        knowledge = model.search if chat and model.knowledge_enabled else None
        knowledge_abort = model.knowledge_abort if knowledge else None
    return handle_tour_speech(command.text.strip(), command.session_id, chat=chat,
                              knowledge=knowledge, knowledge_abort=knowledge_abort)


@app.post("/api/tour/simulate/chat")
def switch_simulation_chat(command: ChatControl):
    model = getattr(app.state, "simulation_chat", None)
    if not getattr(app.state, "offline", False) or not model:
        raise HTTPException(403, "仅模拟工作台支持独立问答。")
    with dispatch:
        model.switch(command.enabled)
        return model.status()


@app.post("/api/tour/simulate/knowledge")
def switch_simulation_knowledge(command: ChatControl):
    model = getattr(app.state, "simulation_chat", None)
    if not getattr(app.state, "offline", False) or not model:
        raise HTTPException(403, "仅模拟工作台支持独立知识库问答。")
    with dispatch:
        model.switch_knowledge(command.enabled)
        return model.status()


@app.post("/api/navigation/review")
def review_navigation():
    try:
        with dispatch:
            if tour.active:
                raise NavigationError("正在停止节目，请稍候。")
            return navigation.review()
    except NavigationError as exc:
        raise HTTPException(409, str(exc)) from exc
    except MapError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.exception_handler(OSError)
async def storage_error(request, exc):
    return JSONResponse({"detail": "本机文件写入失败，请检查目录权限和磁盘空间。"}, status_code=500)


@app.get("/api/screens")
def screen_catalog():
    return tour.screens.catalog


@app.post("/api/screens/save")
def save_screen_catalog(catalog: Catalog):
    with dispatch:
        if tour.active:
            raise NavigationError("请暂停节目再修改屏幕连接。")
        programs.check_removed_pages(tour.screens.catalog, catalog)
        saved = tour.screens.save(catalog)
        tour.dialogue.invalidate()
        return saved


@app.post("/api/screens/trial")
def trial_screen_page(target: Binding):
    with dispatch:
        if tour.active:
            raise NavigationError("节目播放期间不能试切。")
        label = tour.screens.catalog.send(target)
        tour.dialogue.invalidate()
        tour.dialogue.note_display(target, "试切已发送，画面未核实", browsing=True)
        return {"state": "sent", "label": label}


class ScreenApproval(BaseModel):
    token: str


@app.post("/api/screens/confirm")
def approve_screen(approval: ScreenApproval):
    with dispatch:
        run = tour.run
        event = (run.status.get("display") if run else None) or {}
        if (not tour.active or tour.pending or not event.get("waiting")
                or event["token"] != approval.token or run.display_confirmed.is_set()):
            raise NavigationError("节目进度已变化，请核对当前屏幕。")
        run.display_confirmed.set()
        return {"confirmed": True}


@app.post("/api/tour/save")
def save_program(device: ProgramSave):
    address, active_map, program = device.url(), map_id(device.map_id), device.program
    with device.client() as client:
        program.validate_robot(AimDKMap(client), active_map)
    with dispatch:
        tour.screens.catalog.check_program(program)
        items = programs.change(address, active_map, program.id, program.revision, program)
    return {"programs": items, "id": program.id}


@app.post("/api/tour/delete")
def delete_program(device: ProgramRef):
    items = programs.change(device.url(), map_id(device.map_id), device.program_id, device.revision)
    return {"programs": items}


@app.post("/api/tour/control")
def control_tour(command: TourCommand):
    global current
    address, active_map, action = command.url(), map_id(command.map_id), command.action
    with dispatch:
        tour.verify(command.session_id, command.version, action)
        if action == "load":
            ensure_available()
            program = programs.get(address, active_map, command.program_id, command.revision)
            tour.screens.catalog.check_program(program)
            tour.load(address, active_map, program)
            if voice:
                voice.set_program()
        else:
            if not tour.live or (address, active_map) != (tour.live.address, tour.live.map_id):
                raise NavigationError("当前场次绑定了其他设备或地图，请重新读图。")
            if not tour.active and action not in {"stop", "pause", "end_single", "mark", "skip_part", "restore_part"}:
                ensure_available()
            extra = None
            if command.point:
                if action not in {"single", "play_part"} or command.index is not None:
                    raise NavigationError("请选择单个插播点。")
                point = command.point
                record = guides.read(address, active_map).get(point.id)
                if (not record or record["revision"] != command.revision or
                        Point(**record["point"]) != point):
                    raise NavigationError("请先保存该点的默认讲解，或重新读图核对。")
                extra = Station(**record)
                if not (extra.plan.travel_lines() or extra.plan.parts):
                    raise NavigationError("这个点位尚未配置默认讲解。")
            tour.control(action, command.index, extra, command.part)
        if tour.active:
            current = None
        return {"tour": tour.status(), "task": navigation.task}


# Run log. Read-only views of the JSONL files the workbench appends to during a demo.

def _runlog_directory(name):
    log = runlog.active()
    if log is None:
        raise HTTPException(404, "运行日志未开启。")
    if not runlog.valid_name(name) or not (log.directory / name).is_file():
        raise HTTPException(404, "日志文件不存在。")
    return log.directory


@app.get("/api/runlog/files")
def runlog_files():
    log = runlog.active()
    return {"mode": log.mode if log else None, "retention_days": runlog.RETENTION_DAYS, "slow_ms": runlog.SLOW_MS,
            "files": runlog.files(log.directory) if log else []}


@app.get("/api/runlog/events")
def runlog_events(file: str, session: str | None = None, after: int = 0, limit: int = 3000):
    return {"events": runlog.events(_runlog_directory(file), file, session or None, after, max(1, min(limit, 5000)))}


@app.get("/api/runlog/summary")
def runlog_summary(file: str, session: str | None = None):
    return runlog.summary(_runlog_directory(file), file, session or None)


@app.get("/api/runlog/download")
def runlog_download(file: str, session: str | None = None):
    rows = runlog.download(_runlog_directory(file), file, session or None)
    stem = Path(file).stem + (f"_{session}" if session else "")
    body = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    return Response(content=body.encode("utf-8"), media_type="application/x-ndjson",
                    headers={"Content-Disposition": f'attachment; filename="{stem}.jsonl"'})

