"""Saved show programs and the single, device-bound A3U playback session."""

import json
import logging
import math
import time
import uuid
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal

from pydantic import BaseModel, Field

from aimdk_map import AimDKMap, MapError
from guide import GuideRun, Plan, Point, Stopped, resolve
from localization import read_torso_pose
from navigation import NavigationError
from screens import ScreenStore
from tour_dialogue import TourDialogue
import runlog

log = logging.getLogger("uvicorn.error")


def uid():
    return uuid.uuid4().hex


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


class Station(BaseModel):
    point: Point
    plan: Plan
    labels: dict[str, str] = Field(default_factory=dict)


class Program(BaseModel):
    id: str = ""
    revision: str = ""
    name: str = Field(min_length=1, max_length=80)
    stops: list[Station] = Field(min_length=1)

    def validate_robot(self, robot, map_id):
        # A program may be saved for any stored map. Starting playback checks the working map again.
        topo = robot.call("mm.get_topo_msgs", {"map_id": int(map_id)})
        for stop in self.stops:
            stop.point.check_topology(topo)
            stop.plan.clean()
        assets = resolve(robot, Plan(parts=[part for s in self.stops for part in s.plan.parts]))
        for stop in self.stops:
            stop.labels = {key: assets[key]["name"] for p in stop.plan.parts for key in (p.motion, p.face) if key}


class ProgramStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = Lock()
        self.data = json.loads(path.read_text("utf-8")) if path.exists() else {}

    def read(self, address, map_id):
        with self.lock:
            return list(self.data.get(address, {}).get(map_id, {}).values())

    def get(self, address, map_id, program_id, revision):
        record = next((p for p in self.read(address, map_id) if p["id"] == program_id), None)
        if not record or record["revision"] != revision:
            raise NavigationError("节目已更新或被移除，请重新读取地图。")
        return Program.model_validate(record)

    def check_removed_pages(self, current, proposed):
        def keys(catalog):
            return {(s.id, p.id) for s in catalog.screens for p in s.pages}

        removed = keys(current) - keys(proposed)
        if not removed:
            return
        with self.lock:
            for maps in self.data.values():
                for map_id, items in maps.items():
                    for record in items.values():
                        for stop in record["stops"]:
                            for part in stop["plan"]["parts"]:
                                ref = part.get("display")
                                if ref and (ref["screen"], ref["page"]) in removed:
                                    raise NavigationError(
                                        f"地图 {map_id} 的节目「{record['name']}」仍在使用该页面，请先解除关联。")

    def change(self, address, map_id, program_id, revision, program=None):
        with self.lock:
            maps = self.data.get(address, {})
            items = maps.get(map_id, {}).copy()
            old = items.get(program_id)
            if program_id or revision or not program:
                if not old or old["revision"] != revision:
                    raise NavigationError("节目已更新或被移除，请重新读取地图。")
            if program:
                program.name = program.name.strip()
                if not program.name:
                    raise NavigationError("请填写节目名称。")
                if any(p["name"] == program.name and k != program_id for k, p in items.items()):
                    raise NavigationError("同一地图中已有同名节目，请换一个名称。")
                program.id = program_id or uid()
                program.revision = uid()
                items[program.id] = program.model_dump()
            else:
                del items[program_id]
            updated = {**self.data, address: {**maps, map_id: items}}
            write_json(self.path, updated)
            self.data = updated
            return list(items.values())


class Cursor(BaseModel):
    index: int
    # None denotes a journey. Zero denotes the first arrival paragraph.
    part: int | None = None
    travel_done: bool = False
    only_part: bool = False
    # A temporary page uses original station indices, with an exclusive end.
    first_part: int = 0
    end_part: int | None = None
    extra: Station | None = None


class Session(BaseModel):
    id: str = Field(default_factory=uid)
    version: str = Field(default_factory=uid)
    address: str
    map_id: str
    program: Program
    main: Cursor = Field(default_factory=lambda: Cursor(index=0))
    single: Cursor | None = None
    after_single: Literal["waiting", "ended", "finished"] = "waiting"
    history: list[str] = Field(default_factory=list)
    skipped_parts: dict[int, list[int]] = Field(default_factory=dict)
    phase: Literal["ready", "playing", "paused", "waiting", "finished", "ended", "error"] = "ready"
    message: str = ""

    @property
    def cursor(self):
        return self.single or self.main

    @property
    def station(self):
        return self.cursor.extra or self.program.stops[self.cursor.index]

    def move(self, index):
        self.single = None
        self.main = Cursor(index=index)
        self.history = self.history[:index] + ["skipped"] * max(0, index - len(self.history))

    def end_single(self):
        self.single = None
        self.phase = self.after_single
        self.message = "插播结束，原地等候。"

    def complete(self):
        if self.single:
            self.end_single()
        else:
            self.history.append("done")
            if len(self.history) == len(self.program.stops):
                self.phase = "finished"
                self.message = "节目已讲完。"
            else:
                self.main = Cursor(index=len(self.history))

    def transition(self, action, index=None, extra=None, part=None):
        """Compute a proposed change. It takes effect only after the old leg stops."""
        s = self.model_copy(deep=True)
        s.message = ""
        stops = s.program.stops
        if action == "play_page":
            if index is None or not 0 <= index < len(stops):
                raise NavigationError("目标站超出节目范围。")
            parts = stops[index].plan.parts
            if part is None or not 0 <= part < len(parts) or not parts[part].display:
                raise NavigationError("找不到对应的页面讲稿。")
            first, end = part, part + 1
            while first and parts[first-1].display == parts[part].display:
                first -= 1
            while end < len(parts) and parts[end].display == parts[part].display:
                end += 1
            start = next((n for n in range(first, end) if n not in s.skipped_parts.get(index, ())), None)
            if start is None:
                raise NavigationError("这一页的段落都已跳过，请先在播放台恢复。")
            s.start_single(Cursor(index=index, part=start, travel_done=True, first_part=first, end_part=end))
        elif action in {"play_part", "start_part", "skip_part", "restore_part"}:
            if extra and action == "play_part":
                index = -1
            elif index is None or not 0 <= index < len(stops):
                raise NavigationError("目标站超出节目范围。")
            parts = (extra or stops[index]).plan.parts
            if part is None or not 0 <= part < len(parts):
                raise NavigationError("请选择有效讲稿段落。")
            skipped = s.skipped_parts.get(index, [])
            if action == "play_part":
                s.start_single(Cursor(index=index, part=part, travel_done=True, only_part=True, extra=extra))
            elif action == "start_part":
                if part in skipped:
                    raise NavigationError("此段已跳过，请先恢复本段。")
                s.move(index)
                s.main.part, s.main.travel_done, s.phase = part, True, "playing"
            else:
                if s.phase in {"ended", "finished"}:
                    raise NavigationError("本场已结束。")
                s.message = self.message
                if action == "restore_part":
                    s.skipped_parts[index] = [n for n in skipped if n != part]
                elif part not in skipped:
                    s.skipped_parts[index] = sorted([*skipped, part])
                    if s.single and (index, part) == (s.single.index, s.single.part):
                        s.end_single()
                    if (not s.single and s.phase not in {"ended", "finished"}
                            and (index, part) == (s.main.index, s.main.part)):
                        following = next((n for n in range(part+1, len(parts)) if n not in skipped), None)
                        if following is None:
                            s.complete()
                        else:
                            s.main.part = following
        elif action == "pause":
            s.phase = "paused"
        elif action == "stop":
            s.phase, s.single, s.message = "ended", None, "本场次已结束。"
        elif action == "end_single" and s.single:
            s.end_single()
        elif action == "resume_main" and s.single and s.after_single == "waiting":
            s.single, s.phase = None, "playing"
        elif action == "resume" and s.phase in {"ready", "paused", "waiting", "error"}:
            s.phase = "playing"
        elif action == "restart":
            s.move(0)
            s.skipped_parts = {}
            s.phase = "playing"
        elif action in {"seek", "replay", "play_from"} and s.phase in {"paused", "playing", "error"}:
            if action == "replay":
                index = s.cursor.part
                s.phase = "playing"
            if s.cursor.part is None or index is None or not 0 <= index < len(s.station.plan.parts):
                raise NavigationError("只能在到点讲解期间选择有效段落。")
            if s.cursor.end_part is not None and not s.cursor.first_part <= index < s.cursor.end_part:
                raise NavigationError("已到本页讲稿的边界。")
            if action == "play_from":
                s.phase = "playing"
            s.cursor.part = index
            if s.phase == "error":
                s.phase = "paused"
        elif action == "single" and extra:
            s.start_single(Cursor(index=-1, extra=extra))
        elif action in {"next", "prev", "jump", "mark", "single"}:
            if action in {"next", "prev"}:
                if s.single or s.phase in {"ended", "finished"}:
                    raise NavigationError("请先结束插播或重新开始节目。")
                index = s.main.index + (1 if action == "next" else -1)
            if index is None or not 0 <= index < len(stops):
                raise NavigationError("目标站超出节目范围。")
            if action == "single":
                s.start_single(Cursor(index=index))
            else:
                s.move(index)
                s.phase = "ready" if action == "mark" else "playing"
        else:
            raise NavigationError("当前进度不支持此操作。")
        return s

    def start_single(self, cursor):
        if not self.single:
            self.after_single = self.phase if self.phase in {"ended", "finished"} else "waiting"
        self.single, self.phase = cursor, "playing"


class TourController:
    """All commands share the app's dispatch lock. Only the worker touches hardware."""

    def __init__(self, path: Path, navigation, dispatch):
        self.path, self.navigation, self.lock = path, navigation, dispatch
        self.screens = ScreenStore(path.with_name("screens.local.json"))
        self.dialogue = TourDialogue(self)
        self.require_anchor = False
        self.live = None
        self.thread = self.run = self.pending = self.anchor = None
        self.interrupt = Event()
        self.task_id = None
        self.active = False
        if path.exists():
            self.live = Session.model_validate_json(path.read_bytes())
            if self.live.phase == "playing":
                self.live.phase = "paused"
                self.live.version = uid()
                self.live.message = "上次服务中断，进度已保留。请核对设备状态后手动继续。"

    def _commit(self, state, *, bump=True):
        if bump:
            state.version = uid()
        with runlog.span("tour", runlog.CHECKPOINT):
            write_json(self.path, state.model_dump())
        self.live = state

    def status(self):
        if not self.live:
            return None
        return {**self.live.model_dump(), "active": self.active, "switching": bool(self.pending),
                "guide": self.run.status if self.run else None, "dialogue": self.dialogue.status()}

    def verify(self, session_id, version, action):
        if session_id != (self.live.id if self.live else ""):
            raise NavigationError("场次已更换，请刷新进度后重试。")
        if self.live and action not in {"pause", "stop"} and self.live.version != version:
            raise NavigationError("进度已变化，请核对当前站后重试。")

    def load(self, address, map_id, program):
        if self.active:
            raise NavigationError("请暂停当前节目再载入。")
        self._commit(Session(address=address, map_id=map_id, program=program))
        self.anchor = None
        self.dialogue.reset()
        # Each loaded program is one log session, so a demo can be reviewed on its own.
        runlog.session(uid(), "tour", runlog.EV_LOAD, program=program.name, map_id=map_id, address=address,
                       stations=len(program.stops))

    def control(self, action, index=None, extra=None, part=None, *, spoken=False, require_anchor=False):
        if not self.live:
            raise NavigationError("请先载入节目。")
        if self.pending and action not in {"pause", "stop"}:
            raise NavigationError("正在确认上一站停止，请稍候。")
        if not self.active and action == "pause":
            return
        proposed = self.live.transition(action, index, extra, part)
        runlog.event("tour", "控制指令", data={"action": action, "index": None if index is None else index + 1,
                                                "part": None if part is None else part + 1,
                                                "source": "语音" if spoken else "网页", "phase": proposed.phase,
                                                "queued": self.active})
        if not spoken:
            self.dialogue.invalidate()
            if action not in {"skip_part", "restore_part"}:
                self.dialogue.paused_trip = None
        if action == "pause" and not self.pending:
            self.dialogue.paused(self.live)
        # Editing later paragraphs must not cancel navigation, speech, or a pending display gate.
        if action in {"skip_part", "restore_part"} and proposed.cursor == self.live.cursor and proposed.phase == self.live.phase:
            self._commit(proposed)
            return
        if proposed.phase == "playing":
            self.screens.catalog.check_program(proposed.program, playing=True)
        if action == "restart":
            self.dialogue.reset()
        if self.active:
            self.pending = proposed
            self.interrupt.set()
            return
        self._commit(proposed)
        if proposed.phase == "playing":
            self.require_anchor = require_anchor
            self.interrupt = Event()
            self.active = True
            runlog.event("tour", runlog.EV_START, data={"program": self.live.program.name, "action": action,
                                                        "point": self.live.station.point.name})
            self.thread = Thread(target=self._worker, name="a3u-tour", daemon=True)
            self.thread.start()

    def shutdown(self):
        with self.lock:
            if self.active:
                self.control("pause")
            worker = self.thread
        if worker:
            worker.join(timeout=35)

    def _checkpoint(self, part):
        with self.lock:
            if self.interrupt.is_set():
                raise Stopped
            cursor = self.live.cursor
            if (part is not None and not cursor.only_part
                    and part in self.live.skipped_parts.get(cursor.index, ())):
                return False
            if self.live.cursor.travel_done and self.live.cursor.part == part:
                return
            state = self.live.model_copy(deep=True)
            state.cursor.travel_done = True
            state.cursor.part = part
            self._commit(state, bump=part is not None)

    def _still_here(self, robot, point):
        # Trust a previous arrival only in this process, on the same task and with
        # a fresh matching pose. A return from another screen must navigate first.
        if not self.anchor:
            return False
        old_point, task_id, pose = self.anchor
        task = self.navigation.task
        if not (point == old_point and task and task["id"] == task_id and task["state"] == "arrived"):
            return False
        now = read_torso_pose(robot)
        return (math.dist(pose.position[:2], now.position[:2]) <= 0.12 and
                abs(sum(a*b for a, b in zip(now.rotation, pose.rotation))) >= 0.995)

    def _play_station(self):
        s = self.live
        with runlog.span("station", runlog.STATION, index=s.cursor.index + 1, point=s.station.point.name) as log:
            self._play_station_inner(log)

    def _play_station_inner(self, log):
        s, nav = self.live, self.navigation
        point = s.station.point
        plan = s.station.plan.model_copy(deep=True)
        if s.cursor.travel_done:
            plan.travelText = ""
            plan.travelParts = []
        with nav._client(s.address) as client:
            robot = AimDKMap(client)
            with runlog.span("nav", runlog.PRECHECK, point=point.name):
                point.check(robot, s.map_id)
                assets = resolve(robot, plan)
                at_station = s.cursor.part is not None and self._still_here(robot, point)
        log["journey"] = not at_station
        if self.interrupt.is_set():
            raise Stopped
        # A voice request to speak in place must never become a new trip when
        # the pose has changed. Normal progression resumes after this station.
        if self.require_anchor and not at_station:
            raise NavigationError("站位已变化，请工作人员在播放台核对后继续。")
        self.require_anchor = False

        def check_target(topo):
            point.check_topology(topo)
            if self.interrupt.is_set():
                raise Stopped

        if at_station:
            task = nav.task
        else:
            self.anchor = None
            task = nav.start(s.address, s.map_id, point.id, point.name, source="tour",
                             before_send=check_target)
            if not task["active"] or not task["id"]:
                raise NavigationError(task["message"])
        self.task_id = task["id"]
        run = GuideRun(nav, s.address, s.map_id, point, plan, assets, self.task_id,
                       stop=self.interrupt, first_part=s.cursor.part or 0, checkpoint=self._checkpoint,
                       screens=self.screens.catalog, only_part=s.cursor.only_part,
                       end_part=s.cursor.end_part, on_display=self.dialogue.displayed,
                       on_spoken=self.dialogue.spoken)
        self.run = run
        run.execute()
        if run.station_pose:
            self.anchor = (point, self.task_id, run.station_pose)
        if run.status["phase"] == "error":
            raise NavigationError(run.status["message"])
        if run.status["phase"] == "stopped":
            raise Stopped
        if run.status["phase"] != "done":
            raise NavigationError("本站未确认完成，进度已保留。")

    def _cancel_own_trip(self):
        with runlog.span("nav", runlog.CANCEL_TRIP):
            self._cancel_own_trip_inner()

    def _cancel_own_trip_inner(self):
        nav = self.navigation
        task = nav.task
        if not task or not task["active"]:
            return
        if not self.task_id or task["id"] != self.task_id or task.get("source") != "tour":
            if not task.get("id"):
                raise NavigationError("导航下发结果未确认，请在 AimMaster 核对。")
            raise NavigationError("任务已变化，请核对导航状态。")
        task = nav.cancel(self.task_id)
        deadline = time.monotonic() + 10
        while task["state"] == "canceling" and time.monotonic() < deadline:
            time.sleep(.25)
            task = nav.read()
        if task["active"] or task["state"] not in {"arrived", "canceled"}:
            raise NavigationError("导航停止未确认，未切换目标。请核对机器人状态。")

    def _settle_motion(self):
        with runlog.span("settle", runlog.SETTLE_MOTION):
            run = self.run
            if run and run.motion_active:
                # A reset acknowledgement alone is insufficient to move on.
                run.stop = Event()
                with self.navigation._client(run.address) as client:
                    run.robot = AimDKMap(client)
                    run.wait_until_still(runlog.SETTLE_MOTION)

    def _worker(self):
        while True:
            error = ""
            try:
                self._play_station()
            except Stopped:
                pass
            except (NavigationError, MapError) as exc:
                error = str(exc)
                runlog.event("tour", "本站未完成", level="error", data={"error": str(exc)})
            except Exception as exc:
                log.exception("导览执行异常")
                runlog.event("tour", "导览异常", level="error", data={"error": str(exc) or type(exc).__name__})
                error = "导览异常，进度已保留，请核对设备及本机文件。"
            if error or self.interrupt.is_set():
                try:
                    self._cancel_own_trip()
                    self._settle_motion()
                except (NavigationError, MapError) as exc:
                    error += str(exc)
                except Exception as exc:
                    log.exception("导览停止异常")
                    runlog.event("tour", "停止异常", level="error", data={"error": str(exc) or type(exc).__name__})
                    error += "停止结果未确认，请现场核对。"
            # A command queued mid-station resumes playback as soon as it is committed.
            resuming = self.pending is not None
            with self.lock:
                try:
                    if error:
                        failed = self.live.model_copy(deep=True)
                        failed.phase, failed.message = "error", error
                        self._commit(failed)
                    elif self.pending:
                        self._commit(self.pending)
                    else:
                        state = self.live.model_copy(deep=True)
                        state.complete()
                        self._commit(state)
                except Exception as exc:
                    log.exception("导览断点保存失败")
                    runlog.event("tour", "断点保存失败", level="error", data={"error": str(exc) or type(exc).__name__})
                    self.live.phase = "error"
                    self.live.version = uid()
                    self.live.message = "断点写入失败，已停止推进。请检查磁盘空间和权限。" + error
                self.run = self.task_id = self.pending = None
                self.interrupt = Event()
                if self.live.phase != "playing":
                    runlog.event("tour", runlog.EV_STOP, level="error" if self.live.phase == "error" else "info",
                                 data={"phase": self.live.phase, "message": self.live.message})
                    self.active = False
                    return
                if resuming:
                    runlog.event("tour", runlog.EV_START, data={"resumed": True, "program": self.live.program.name,
                                                                "point": self.live.station.point.name,
                                                                "message": self.live.message})
