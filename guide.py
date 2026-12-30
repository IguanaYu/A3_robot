"""Point narratives, live RobotDevHelper resources and one local playback worker."""

import json
import logging
import math
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Literal
from threading import Event, Lock, Thread

from pydantic import BaseModel, Field

from aimdk_map import AimDKMap, MapError
from localization import read_torso_pose
from navigation import ACCEPTED, FAILED, POINT_TYPES, STATE, TERMINAL, NavigationError
from screens import Binding
import runlog

logger = logging.getLogger("uvicorn.error")
TTS_STARTED = {"TTSStatusType_Begin", "TTSStatusType_Playing"}
TTS_FINISHED = {"TTSStatusType_End", "TTSStatusType_NOTInQue"}
TTS_QUEUED = "TTSStatusType_InQue"
SETTLE_TIMEOUT = 3.0
SETTLE_GAP = 0.2
SETTLE_POLL = 0.25
SETTLE_DISTANCE = 0.10
SETTLE_ALIGNMENT = 0.995
WAIT_PATTERN = re.compile(r"【\s*(?:等待|停顿)\s*(\d+(?:\.\d+)?)\s*秒\s*】")
WAIT_LOOKS_LIKE = re.compile(r"【[^】]*(?:等待|停顿)[^】]*】")
MAX_WAIT_SECONDS = 60.0


def speech_chunks(text):
    """Split a narration at 【等待N秒】 marks into (spoken_text, pause_seconds_after)."""
    chunks = []
    position = 0
    for match in WAIT_PATTERN.finditer(text):
        chunks.append((text[position:match.start()].strip(), float(match.group(1))))
        position = match.end()
    tail = text[position:].strip()
    if tail or not chunks:
        chunks.append((tail, 0.0))
    return chunks


def check_waits(text):
    for match in WAIT_PATTERN.finditer(text):
        wait = float(match.group(1))
        if wait <= 0 or wait > MAX_WAIT_SECONDS:
            raise NavigationError(f"停顿时间需大于 0 且不超过 {int(MAX_WAIT_SECONDS)} 秒。")
    bad = WAIT_LOOKS_LIKE.search(WAIT_PATTERN.sub("", text))
    if bad:
        raise NavigationError(f"停顿写法有误：{bad.group(0)}，请写成【等待3秒】。")


class Cue(BaseModel):
    """Reserved metadata only. No SDK invocation or executable payload."""
    when: Literal["start", "phrase", "end"]
    event: str
    phrase: str = ""


class Segment(BaseModel):
    display: Binding | None = None
    text: str = ""
    motion: str = ""
    face: str = ""
    cues: list[Cue] = Field(default_factory=list)


class TravelLine(BaseModel):
    text: str = ""


class Plan(BaseModel):
    travelText: str = ""
    travelParts: list[TravelLine] = Field(default_factory=list)
    parts: list[Segment] = Field(default_factory=list)

    def travel_lines(self):
        lines = [line.text.strip() for line in self.travelParts if line.text.strip()]
        if lines:
            return lines
        text = self.travelText.strip()
        return [text] if text else []

    def clean(self):
        self.travelText = self.travelText.strip()
        if self.travelText:
            check_waits(self.travelText)
        for line in self.travelParts:
            line.text = line.text.strip()
            if line.text:
                check_waits(line.text)
        self.travelParts = [line for line in self.travelParts if line.text]
        for part in self.parts:
            part.text = part.text.strip()
            if part.text:
                check_waits(part.text)
            if part.display and not (part.text or part.motion or part.face):
                raise NavigationError("已关联屏幕的空段落需要补充讲稿、动作或表情，或解除关联。")
        self.parts = [part for part in self.parts if part.text or part.motion or part.face]
        return self


class Point(BaseModel):
    id: str
    name: str
    type: str
    u: float | None
    v: float | None

    def check(self, robot, map_id, *, require_current=True):
        # Editing may target any stored map. Playback needs the robot to be working on it.
        if require_current and robot.current_id() != map_id:
            raise NavigationError("工作地图已变化，请重新读图。")
        self.check_topology(robot.call("mm.get_topo_msgs", {"map_id": int(map_id)}))

    def check_topology(self, data):
        matches = [p for p in data.get("points") or [] if str(p.get("point_id")) == self.id]
        if len(matches) != 1 or self.type not in POINT_TYPES:
            raise NavigationError("点位不存在或不可导航，请重新读图。")
        raw = matches[0]
        name = (raw.get("name") or "").strip() or f"点位 {self.id}"
        pixel = (raw.get("pixel_pose") or {}).get("position") or {}
        if (name != self.name or raw.get("point_type") != self.type
                or (pixel.get("u"), pixel.get("v")) != (self.u, self.v)):
            raise NavigationError("点位名称、类型或坐标已变化，请重新读图并核对讲解。")


class GuideStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = Lock()
        self.data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def read(self, address, map_id):
        with self.lock:
            return self.data.get(address, {}).get(map_id, {}).copy()

    def save(self, address, map_id, point, plan, revision, labels):
        record = dict(point=point.model_dump(), plan=plan.model_dump(), revision=uuid.uuid4().hex, labels=labels)
        with self.lock:
            device = self.data.get(address, {})
            points = device.get(map_id, {})
            if points.get(point.id, {}).get("revision", "") != revision:
                raise NavigationError("其他窗口已更新此点位，请重新读图后核对修改。")
            updated = {**self.data, address: {**device, map_id: {**points, point.id: record}}}
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.path)
            self.data = updated
        return record


def resources(robot, kind):
    resource_type = "RESOURCE_TYPE_MOTION" if kind == "motion" else "RESOURCE_TYPE_EMOTICON"
    result = robot.call("resource.get_resource_list", {"resource_type": resource_type})
    if not isinstance(result.get("resources"), list):
        raise MapError("未读到资源列表。")
    items = {}
    for row in result["resources"]:
        path = row.get("resource_path") or ""
        if not path.startswith("/") or row.get("resource_type") != resource_type:
            continue
        # Two face styles can have the same numerical resource_id.
        key = row.get("resource_uuid") or path
        extra = row.get("motion_extra_info" if kind == "motion" else "emoticon_extra_info") or {}
        name = (extra.get("display_name") or {}).get("zh_CN") or row.get("resource_name") or key
        duration = row.get("duration")
        if not isinstance(duration, (float, int)) or not math.isfinite(duration) or duration < 0:
            duration = 0
        if key in items:
            raise MapError(f"设备返回重复的资源标识，请核对「{name}」。")
        items[key] = dict(key=key, name=name, duration=math.ceil(duration),
                          path=path, id=row.get("resource_id"))
    return items


def resolve(robot, plan):
    selected = {}
    for kind in ("motion", "face"):
        keys = {getattr(part, kind) for part in plan.parts if getattr(part, kind)}
        if not keys:
            continue
        options = resources(robot, kind)
        if not keys.issubset(options):
            raise NavigationError("动作或表情资源已变化，请刷新资源并重新选择。")
        for key in keys:
            item = options[key]
            if item["duration"] <= 0:
                raise NavigationError(f"「{item['name']}」缺少播放时长，请选择其他资源。")
            selected[key] = item
    return selected


def send_motion(robot, item=None):
    result = robot.call("mc.send_motion_command", {
        "motion_id": item["path"] if item else "",
        "duration_ms": item["duration"] if item else 10000,
        "cmd_end": True, "cmd_pause": False, "cmd_reset": item is None,
    })
    if result.get("state") != ACCEPTED:
        raise MapError(f"动作指令未获确认。{result.get('info') or result.get('state') or ''}")


def send_face(robot, item):
    reply = robot.publish_face(item["id"], item["path"])
    if reply.get("published") != 1 or reply.get("canceled"):
        raise MapError("表情发布未确认，请核对面屏。")


class Stopped(Exception):
    pass


class SettleCancelled(Exception):
    pass


class ArrivalSettle:
    """Result holder for the background arrival settle check."""

    def __init__(self):
        self.done = Event()
        self.pose = None
        self.last_pose = None
        self.error = None
        self.stopped = False


class GuideRun:
    """One immutable plan per mission. Only the worker issues playback commands."""

    def __init__(self, navigation, address, map_id, point, plan, assets, task_id=None,
                 *, stop=None, checkpoint=None, first_part=0, screens=None, only_part=False,
                 end_part=None, on_display=None, on_spoken=None):
        self.navigation = navigation
        self.address = address
        self.map_id = map_id
        self.point = point
        self.plan = plan
        self.assets = assets
        self.task_id = task_id
        self.stop = stop or Event()
        self.checkpoint = checkpoint
        self.first_part = first_part
        self.only_part = only_part
        self.end_part = end_part
        self.on_display = on_display
        self.on_spoken = on_spoken
        self.screens = screens
        self.display_confirmed = Event()
        self.last_display = None
        self.station_pose = None
        self.cleanup_error = ""
        self.trace = None
        self.motion_active = False
        self.face_until = 0
        self._arrival_settle = None
        self._last_motion_sent = False
        self.status = dict(id=uuid.uuid4().hex, task_id=task_id, name=point.name, active=True,
                           phase="starting", message="准备讲解…", voice="", motion="", face="")
        self.thread = Thread(target=self.execute, name="a3u-guide", daemon=True)

    def update(self, **values):
        self.status = {**self.status, **values}

    def check(self):
        if self.stop.is_set():
            raise Stopped

    def wait(self, seconds=0.32):
        if self.stop.wait(seconds):
            raise Stopped

    def execute(self):
        with self.navigation._client(self.address) as client:
            self.robot = AimDKMap(client)
            try:
                if self.task_id:
                    self.follow_navigation()
                    self.check()
                # Arrival starts display, station check and settle detection together.
                arrival = self.task_id is not None
                settle = self.task_id is not None
                end = self.first_part + 1 if self.only_part else self.end_part or len(self.plan.parts)
                for index in range(self.first_part, end):
                    part = self.plan.parts[index]
                    if self.checkpoint and self.checkpoint(index) is False:
                        continue
                    if arrival:
                        arrival = False
                        self.prepare_arrival(part)
                        self.play_part(part, index)
                    else:
                        if settle or (not self.task_id and part.motion):
                            self.wait_until_still()
                        self.play_segment(part, index)
                    settle = self._last_motion_sent
                # A tour may set off again immediately, including after a motion-only stop.
                if self.checkpoint and settle:
                    self.wait_until_still()
                self.finish_arrival_settle()
                self.check()
                self.update(phase="done", message="本次讲解流程已结束。")
            except Stopped:
                runlog.event("guide", "本站中止", data={"reason": "已停止"})
                self.cancel_arrival_settle()
                self.abort("已停止后续讲解。", "stopped")
            except (MapError, NavigationError) as exc:
                runlog.event("guide", "本站出错", level="error", data={"error": str(exc)})
                self.cancel_arrival_settle()
                self.abort(str(exc), "error")
            except Exception as exc:
                logger.exception("点位讲解异常")
                runlog.event("guide", "本站异常", level="error", data={"error": str(exc) or type(exc).__name__})
                self.cancel_arrival_settle()
                self.abort("讲解异常，请核对机器人状态。", "error")
            finally:
                self.cancel_arrival_settle()
                self.update(active=False)

    def prepare_arrival(self, part):
        """Start settle in the background, switch the screen immediately and check the station meanwhile."""
        with runlog.span("station", runlog.ARRIVAL, page=part.display.target if part.display else None):
            self.start_arrival_settle()
            gate = self.begin_display(part.display)
            self.check_station()
            # A manual gate can wait a long time, so check the station again after confirmation.
            self.finish_display(gate, check_station=bool(gate and gate["manual"]))
            self.check()

    def start_arrival_settle(self):
        task = ArrivalSettle()
        cancel = Event()

        def worker():
            try:
                with self.navigation._client(self.address) as client:
                    robot = AimDKMap(client)
                    with runlog.span("settle", runlog.ARRIVAL_SETTLE) as log:
                        task.pose = self.sample_still(robot, cancel=cancel, on_pose=lambda pose: setattr(task, "last_pose", pose))
                        log["still"] = True
            except Stopped:
                task.stopped = True
            except SettleCancelled:
                pass
            except (MapError, NavigationError) as exc:
                task.error = str(exc)
            except Exception:
                logger.exception("到站停稳检测异常")
                task.error = "到站停稳检测异常，请核对现场定位。"
            finally:
                task.done.set()

        thread = Thread(target=worker, name="a3u-arrival-settle", daemon=True)
        thread.start()
        self._arrival_settle = (task, cancel, thread)

    def _collect_settle(self):
        task, cancel, thread = self._arrival_settle
        while not task.done.is_set():
            self.wait(0.05)
        thread.join()
        self._arrival_settle = None
        if task.pose is not None:
            self.station_pose = task.pose
        elif task.last_pose is not None and self.station_pose is None:
            self.station_pose = task.last_pose
        return task

    def finish_arrival_settle(self):
        if not self._arrival_settle:
            return
        with runlog.span("settle", runlog.SETTLE_JOIN):
            task = self._collect_settle()
        if task.stopped:
            raise Stopped
        if task.error:
            logger.warning("到站停稳未确认：%s", task.error)

    def arrival_settled(self):
        """Wait for the arrival settle result before a body motion. False means skip the motion."""
        if not self._arrival_settle:
            return True
        task = self._collect_settle()
        if task.stopped:
            raise Stopped
        if task.error:
            logger.warning("到站停稳未确认，跳过动作：%s", task.error)
            return False
        return task.pose is not None

    def cancel_arrival_settle(self):
        if not self._arrival_settle:
            return
        task, cancel, thread = self._arrival_settle
        cancel.set()
        thread.join()
        self._arrival_settle = None
        if self.station_pose is None:
            self.station_pose = task.pose or task.last_pose

    def sample_still(self, robot, *, cancel=None, on_pose=None):
        deadline = time.monotonic() + SETTLE_TIMEOUT
        previous = None
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise SettleCancelled
            self.check()
            try:
                pose = read_torso_pose(robot)
            except MapError:
                previous = None
            else:
                self.check()
                if cancel is not None and cancel.is_set():
                    raise SettleCancelled
                if on_pose:
                    on_pose(pose)
                if previous is not None and pose.stamp - previous.stamp >= SETTLE_GAP:
                    distance = math.dist(previous.position[:2], pose.position[:2])
                    alignment = abs(sum(a*b for a, b in zip(previous.rotation, pose.rotation)))
                    if distance <= SETTLE_DISTANCE and alignment >= SETTLE_ALIGNMENT:
                        return pose
                    previous = pose
                elif previous is None:
                    previous = pose
            self.wait(SETTLE_POLL)
        raise NavigationError("定位未能确认机身停稳，已中止自动讲解。请核对现场定位。")

    def wait_until_still(self, label=runlog.DEPART_SETTLE):
        self.update(phase="settling", message="正在检测停稳，随后自动播放…")
        with runlog.span("settle", label):
            self.station_pose = self.sample_still(self.robot)

    def say(self, text):
        self.check()
        self.update(voice="正在请求播报")
        with runlog.span("tts", runlog.SPEECH_REQUEST, chars=len(text)):
            reply = self.robot.call("agent.play_tts", {
                "text": text, "priority_level": "INTERACTION_L6", "domain": "a3u_guide",
                "trace_id": "a3u-" + uuid.uuid4().hex, "is_interrupted": False,
            })
        if reply.get("is_sucess") is not True or not reply.get("trace_id"):
            raise MapError(reply.get("error_message") or "播报未获确认，请核对现场声音。")
        self.trace = reply["trace_id"]
        self.deadline = time.monotonic() + max(45, len(text) + 20)
        self.update(voice="语音已受理")
        self.check()

    def voice_status(self):
        result = self.robot.call("agent.get_audio_status", {"trace_id": self.trace})
        status = result.get("tts_status") or {}
        if not isinstance(status, dict):
            raise MapError("语音状态格式异常。")
        if status.get("trace_id") != self.trace or status.get("error_message"):
            raise MapError(status.get("error_message") or "语音回包与播报编号不符。")
        state = status.get("tts_status")
        if state in TTS_FINISHED:
            self.trace = None
            self.update(voice="语音已结束")
        elif state in TTS_STARTED:
            self.update(voice="语音播报中")
        elif state == TTS_QUEUED:
            self.update(voice="语音排队中")
        else:
            raise MapError(f"语音状态未确认（{state}）。")
        if self.trace and time.monotonic() > self.deadline:
            raise MapError("等待语音结束超时。")
        return state

    def stop_voice(self):
        self.robot.call("agent.stop_tts", {"trace_id": self.trace})
        for _ in range(4):
            if self.voice_status() in TTS_FINISHED:
                self.update(voice="语音已停")
                return
            time.sleep(0.15)
        raise MapError("停播结果未确认。")

    def abort(self, reason, phase):
        with runlog.span("tour", runlog.ABORT, reason=reason[:80], phase=phase):
            self._abort(reason, phase)

    def _abort(self, reason, phase):
        self.update(phase="stopping", message=reason + "正在核对停止结果…")
        if self.trace:
            try:
                self.stop_voice()
            except MapError:
                self.cleanup_error = "未能确认停播，请核对机器人声音。"
                self.update(voice="语音停播未确认")
        if self.motion_active:
            try:
                send_motion(self.robot)
                self.update(motion="动作停止请求已受理，请确认停稳")
            except MapError:
                self.cleanup_error += "动作停止未确认，请现场接管。"
                self.update(motion="动作停止未确认，请现场接管")
        if time.monotonic() < self.face_until:
            self.update(face="表情单次播放，等待自然结束")
        self.update(phase="error" if self.cleanup_error else phase, message=reason + self.cleanup_error)

    def follow_navigation(self):
        with runlog.span("nav", runlog.TRAVEL, point=self.point.name) as log:
            self._follow_navigation(log)

    @staticmethod
    def _close(context, *exc_info):
        # Ends a span that a poll loop closes by hand once it observes a state.
        try:
            if context is not None:
                context.__exit__(*exc_info)
        except Exception:
            pass
        return None

    def _follow_navigation(self, log):
        chunks = [chunk for line in self.plan.travel_lines() for chunk in speech_chunks(line)]
        chunks = [(text, pause) for text, pause in chunks if text or pause]
        spoken_total = sum(1 for text, _ in chunks if text)
        spoken_done = 0
        position = 0
        resume_at = 0.0
        pending_pause = 0.0
        finished = not chunks
        log["speech"] = spoken_total
        self.update(phase="travel", message="等待导航开始…")
        confirm = runlog.open_span("nav", runlog.NAV_CONFIRM)
        speech = None
        try:
            while True:
                self.check()
                task = self.navigation.read()
                if not task or task["id"] != self.task_id or task["cancel_requested"]:
                    raise NavigationError("导航已取消或任务已变更，本次讲解结束。")
                state = task["state"]
                if state not in {"submitted", "running", "paused", "arrived"}:
                    raise NavigationError("导航失败、中断或状态未知，本次讲解结束。")
                if self.robot.current_id() != self.map_id:
                    raise NavigationError("工作地图已变更，讲解停止。")
                self.check()
                if state in {"running", "arrived"}:
                    confirm = self._close(confirm)
                now = time.monotonic()
                if state == "running":
                    if not finished and not self.trace and now >= resume_at:
                        while position < len(chunks) and not chunks[position][0]:
                            resume_at = max(now, resume_at) + chunks[position][1]
                            position += 1
                        now = time.monotonic()
                        if position < len(chunks) and now >= resume_at:
                            text, pause = chunks[position]
                            position += 1
                            pending_pause = pause
                            spoken_done += 1
                            self.update(message=f"途中语音 {spoken_done} / {spoken_total}")
                            speech = runlog.open_span("tts", runlog.TRAVEL_SPEECH, n=spoken_done)
                            self.say(text)
                        elif position >= len(chunks):
                            finished = True
                            if self.checkpoint:
                                self.checkpoint(None)
                    if not self.trace and not finished:
                        self.update(message="前往目的地途中")
                    elif finished and not self.trace:
                        self.update(message="途中语音结束，继续导航。")
                elif state == "paused":
                    self.update(message="导航暂停，等待恢复…")
                    if self.trace:
                        self.stop_voice()
                    if not finished and (position or pending_pause or resume_at > now):
                        position = 0
                        pending_pause = 0.0
                        resume_at = 0.0
                if self.trace:
                    voice = self.voice_status()
                    if state == "arrived" and voice == TTS_QUEUED:
                        self.stop_voice()
                    elif state == "arrived" and self.trace:
                        self.update(message="已到达，等待途中语音播完…")
                    elif state == "running" and not self.trace:
                        self.update(message="途中语音结束，继续导航。")
                    if not self.trace and voice in TTS_FINISHED:
                        if pending_pause > 0:
                            resume_at = time.monotonic() + pending_pause
                        pending_pause = 0.0
                        if position >= len(chunks) and not finished:
                            finished = True
                            if self.checkpoint:
                                self.checkpoint(None)
                if not self.trace:
                    speech = self._close(speech)
                if state == "arrived" and not self.trace:
                    if task.get("remaining") is not None:
                        log["remaining"] = task["remaining"]
                    return
                self.wait(0.4)
        finally:
            failed = sys.exc_info()
            self._close(confirm, *failed)
            self._close(speech, *failed)

    def check_station(self):
        with runlog.span("nav", runlog.STATION_CHECK):
            self.check()
            self.point.check(self.robot, self.map_id)
            state = self.robot.call(STATE, {"task_id": 0})
            if state.get("state") not in TERMINAL:
                raise NavigationError("机器人仍在导航或状态未知，已停止讲解。")
            if self.task_id and (
                state["state"] == FAILED or str(state.get("task_id", 0)) not in {"0", self.task_id}
                or state.get("info") in {"task_canceled", "task_cancelled", "task_id_mismatch"}
            ):
                raise NavigationError("导航任务已变更或取消，已停止自动讲解。")
            self.check()

    def begin_display(self, target):
        if not target or not self.screens:
            self.last_display = None
            self.update(display=None)
            return None
        if target == self.last_display:
            self.update(display={**self.status["display"], "state": "同页沿用"})
            return None
        self.check()
        with runlog.span("screen", runlog.DISPLAY, target=target.target) as log:
            label = self.screens.send(target)
            log["label"] = label
        sent_at = time.monotonic()
        manual = self.screens.mode == "manual"
        self.display_confirmed.clear()
        info = dict(label=label, token=uuid.uuid4().hex, waiting=manual,
                    state="已发送，待人工核对" if manual else "已发送，等待切页")
        self.update(phase="display", display=info, message=info["state"], voice="", motion="", face="")
        if self.on_display:
            self.on_display(target, info["state"])
        return dict(target=target, info=info, manual=manual, sent_at=sent_at)

    def finish_display(self, gate, *, check_station=True):
        if not gate:
            return
        manual, target, info = gate["manual"], gate["target"], gate["info"]
        with runlog.span("screen", runlog.DISPLAY_WAIT, mode="人工核对" if manual else f"延时 {self.screens.delay_ms} 毫秒"):
            if manual:
                while not self.display_confirmed.is_set():
                    self.wait(0.1)
            else:
                remaining = self.screens.delay_ms / 1000 - (time.monotonic() - gate["sent_at"])
                if remaining > 0:
                    self.wait(remaining)
        if check_station:
            self.check_station()
        self.check()
        self.update(display={**info, "waiting": False,
                             "state": "已人工核对" if manual else "已发送，画面未核实"})
        self.last_display = target
        if self.on_display:
            self.on_display(target, self.status["display"]["state"])

    def sync_display(self, target):
        self.finish_display(self.begin_display(target))

    def wait_started(self, part, index):
        with runlog.span("tts", runlog.WAIT_START, part=index + 1):
            while self.trace:
                self.check()
                state = self.voice_status()
                if self.on_spoken and state in TTS_STARTED | {"TTSStatusType_End"}:
                    self.on_spoken(index)
                if state in TTS_STARTED:
                    return
                if not self.trace and (part.motion or part.face):
                    raise MapError("未捕获开口状态，本段动作和表情已跳过，请核对。")
                if self.trace:
                    self.wait(0.15)

    def wait_voice_finished(self):
        with runlog.span("tts", runlog.SPEAKING):
            next_check = time.monotonic() + 1
            while self.trace:
                self.wait()
                if self.trace:
                    self.voice_status()
                if time.monotonic() >= next_check:
                    self.check_station()
                    next_check = time.monotonic() + 1

    def start_actions(self, part):
        with runlog.span("motion", runlog.ACTIONS,
                         motion=self.assets[part.motion]["name"] if part.motion else None,
                         face=self.assets[part.face]["name"] if part.face else None) as log:
            return self._start_actions(part, log)

    def _start_actions(self, part, log):
        motion_until = 0
        face_until = 0
        if part.motion or part.face:
            self.check_station()
        if part.motion:
            if not self.arrival_settled():
                self.update(motion="未确认停稳，动作已跳过")
                log["settled"] = False
            else:
                log["settled"] = True
                item = self.assets[part.motion]
                self.update(motion=f"「{item['name']}」下发结果待确认")
                send_motion(self.robot, item)
                self.motion_active = True
                self._last_motion_sent = True
                motion_until = time.monotonic() + item["duration"] / 1000
                self.update(motion=f"「{item['name']}」已受理")
        if part.face:
            self.check()
            item = self.assets[part.face]
            send_face(self.robot, item)
            self.face_until = face_until = time.monotonic() + item["duration"] / 1000
            self.update(face=f"「{item['name']}」已发布")
        return motion_until, face_until

    def wait_pause(self, seconds):
        if seconds <= 0:
            return
        self.update(voice=f"停顿 {seconds:g} 秒")
        with runlog.span("tts", runlog.PAUSE, seconds=seconds):
            self.wait(seconds)
        self.update(voice="停顿结束")

    def begin_segment(self, part):
        self.check_station()
        self.sync_display(part.display)
        self.check()

    def play_segment(self, part, index):
        self.begin_segment(part)
        self.play_part(part, index)

    def play_part(self, part, index):
        assets = self.assets
        with runlog.span("tts", runlog.PART, index=index + 1, text=part.text[:40],
                         motion=assets[part.motion]["name"] if part.motion else None,
                         face=assets[part.face]["name"] if part.face else None,
                         page=part.display.target if part.display else None):
            self._play_part(part, index)

    def _play_part(self, part, index):
        self.check()
        self._last_motion_sent = False
        label = f"第 {index + 1} / {len(self.plan.parts)} 段"
        self.update(phase="playing", message=label, voice="", motion="", face="")
        chunks = speech_chunks(part.text) if part.text else []
        speech_started = False
        motion_until = 0
        face_until = 0
        for text, pause in chunks:
            if text:
                self.say(text)
                if not speech_started:
                    self.wait_started(part, index)
                    speech_started = True
                    motion_until, face_until = self.start_actions(part)
                self.wait_voice_finished()
            if pause:
                self.wait_pause(pause)
        if not speech_started:
            motion_until, face_until = self.start_actions(part)
        if max(motion_until, face_until) > time.monotonic():
            with runlog.span("motion", runlog.TAIL):
                next_check = time.monotonic() + 1
                while time.monotonic() < max(motion_until, face_until):
                    self.wait()
                    if time.monotonic() >= next_check:
                        self.check_station()
                        next_check = time.monotonic() + 1
        if part.face:
            self.update(face="表情标注时长已到")
        if part.motion:
            self.update(motion="动作标注时长已到")
            self.motion_active = False

