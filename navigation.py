"""Navigate to an existing point and track the robot's task ID."""

import json
import math
from threading import Lock

import httpx

from aimdk_map import AimDKMap, MapError, map_id
import runlog


GOAL = "pnc.planning_navi_to_goal"
STATE = "pnc.action_get_state"
CANCEL = "pnc.action_cancel"
POINT_TYPES = {"NaviPointType_NAVI_POINT", "NaviPointType_STANDBY_POINT", "NaviPointType_CHARGE_POINT"}
RUNNING = "PncServiceState_RUNNING"
PAUSED = "PncServiceState_PAUSED"
SUCCESS = "PncServiceState_SUCCESS"
FAILED = "PncServiceState_FAILED"
IDLE = "PncServiceState_IDLE"
TERMINAL = {SUCCESS, FAILED, IDLE}
ACCEPTED = "CommonState_SUCCESS"


class NavigationError(Exception):
    """The requested command cannot be sent."""


class Navigation:
    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        self.task = None
        if path.exists():
            with path.open(encoding="utf-8") as file:
                self.task = json.load(file)

    def _save(self, **updates):
        task = {**(self.task or {}), **updates}
        if task == self.task:
            return task
        if task.get("state") != (self.task or {}).get("state"):
            runlog.event("nav", "导航状态", data={"state": task.get("state"), "message": task.get("message"),
                                                "remaining": task.get("remaining"), "source": task.get("source")})
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)
        self.task = task
        return task

    def start(self, address, expected_map, point_id, point_name, *, source="web", before_send=None):
        with runlog.span("nav", runlog.NAV_START, point=point_name, source=source):
            return self._start(address, expected_map, point_id, point_name, source=source, before_send=before_send)

    def _start(self, address, expected_map, point_id, point_name, *, source="web", before_send=None):
        with self.lock, self._client(address) as client:
            if self.task and self.task["active"]:
                raise NavigationError("已有导航任务，请先确认任务结果或取消。")
            robot = AimDKMap(client)
            expected_map = map_id(expected_map)
            point_id = map_id(point_id)
            self._check_map(robot, expected_map)
            topo = robot.call("mm.get_topo_msgs", {"map_id": int(expected_map)})
            points = topo.get("points")
            if not isinstance(points, list):
                raise NavigationError("未能核对地图点位，请重新读取地图。")
            matches = [
                point for point in points
                if isinstance(point, dict) and str(point.get("point_id")) == point_id
            ]
            if len(matches) != 1 or matches[0].get("point_type") not in POINT_TYPES:
                raise NavigationError("所选点位已变化或无法导航，请重新读取地图。")
            point = matches[0]
            name = point.get("name")
            name = (name.strip() if isinstance(name, str) else "") or f"点位 {point_id}"
            if name != point_name:
                raise NavigationError("所选点位名称已变化，请重新读取地图。")
            if robot.call(STATE, {"task_id": 0}).get("state") not in TERMINAL:
                raise NavigationError("机器人正在处理导航或状态未知，请先在设备上核对。")
            self._check_map(robot, expected_map)
            if before_send:
                before_send(topo)

            # Record the in-flight dispatch before sending it. A lost response cannot trigger a retry.
            self._save(
                address=address, map_id=expected_map, point_id=point_id, name=name, id=None, source=source,
                state="unknown", active=True, cancel_requested=False, remaining=None,
                message="导航下发结果未确认，请在 AimMaster 核对机器人状态。",
            )
            try:
                result = robot.call(GOAL, {
                    "map_id": int(expected_map), "target_id": int(point_id), "task_id": 0,
                    "guide_line_id": 0, "ackerman_mode": False,
                })
                state = result.get("state")
                if isinstance(state, str) and state and state != ACCEPTED:
                    return self._save(state="failed", active=False, message=f"设备拒绝了导航请求（{state}）。")
                task_id = map_id(result.get("task_id"))
            except MapError as exc:
                return self._save(message=f"导航下发结果未确认。{exc}")
            return self._save(id=task_id, state="submitted", message="机器人已受理，正在确认任务状态。")

    def read(self):
        with self.lock:
            if self.task and self.task["active"] and self.task["id"]:
                with self._client(self.task["address"]) as client:
                    return self._poll(AimDKMap(client))
            return self.task

    def cancel(self, task_id):
        with self.lock:
            if not self.task or not self.task["active"] or not self.task["id"] or self.task["id"] != task_id:
                raise NavigationError("当前没有可取消的对应任务。")
            with self._client(self.task["address"]) as client:
                robot = AimDKMap(client)
                try:
                    result = robot.call(CANCEL, {"task_id": int(task_id)})
                except MapError as exc:
                    return self._save(state="unknown", message=f"取消结果未确认。{exc}")
                if result.get("state") != ACCEPTED:
                    return self._save(state="unknown", message="机器人未确认取消请求，请核对任务状态。")
                self._save(cancel_requested=True, state="canceling", message="已请求取消，正在确认结果。")
                return self._poll(robot)

    def review(self):
        with self.lock:
            if not self.task or not self.task["active"] or self.task["state"] != "unknown":
                raise NavigationError("当前没有待核对的任务。")
            with self._client(self.task["address"]) as client:
                state = AimDKMap(client).call(STATE, {"task_id": 0}).get("state")
                if state not in TERMINAL:
                    raise NavigationError("机器人仍在导航或状态未知，请在 AimMaster 核对。")
            return self._save(active=False, state="closed", message="已核对机器人当前没有进行中的导航。")

    def _poll(self, robot):
        task = self.task
        try:
            result = robot.call(STATE, {"task_id": int(task["id"])})
            state, info = result.get("state"), result.get("info")
            if str(result.get("task_id")) != task["id"] or info == "task_id_mismatch":
                raise MapError("机器人回报的任务与网页记录不一致。")
        except MapError as exc:
            return self._save(state="unknown", message=f"任务状态未确认。{exc}")

        remaining = result.get("remaining_distance")
        remaining = remaining if type(remaining) in (float, int) and math.isfinite(remaining) and remaining >= 0 else None
        if state == SUCCESS:
            update = {"state": "arrived", "active": False, "message": "机器人回报已到达。"}
        elif state in (IDLE, FAILED) and info in ("task_canceled", "task_cancelled"):
            update = {"state": "canceled", "active": False, "message": "机器人已确认取消导航。"}
        elif state == FAILED:
            update = {"state": "failed", "active": False, "message": "机器人回报导航失败。"}
        elif state in (RUNNING, PAUSED) and not task["cancel_requested"]:
            update = {"state": "running" if state == RUNNING else "paused", "message": "导航进行中。" if state == RUNNING else "导航已暂停。"}
        elif state in (RUNNING, PAUSED):
            update = {"state": "canceling", "message": "已请求取消，机器人尚未确认。"}
        else:
            update = {"state": "unknown", "message": "机器人未确认到达或取消，请核对现场状态。"}
        return self._save(remaining=remaining, **update)

    @staticmethod
    def _check_map(robot, expected_map):
        if robot.current_id() != expected_map:
            raise NavigationError("机器人已切换地图，请重新读取地图。")

    @staticmethod
    def _client(address):
        return httpx.Client(base_url=address, timeout=httpx.Timeout(8, connect=2), trust_env=False)
