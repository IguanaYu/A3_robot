"""Shared simulated device and isolated storage for offline development and tests."""
import base64
from pathlib import Path
from unittest.mock import patch

import httpx

import app
from aimdk_map import AimDKMap, CURRENT_MAP, WHOLE_MAP, TOPOLOGY, MAP_METADATA, STORED_MAPS, MapError
from guide import GuideStore
from localization import Transform
from navigation import ACCEPTED, CANCEL, FAILED, GOAL, IDLE, RUNNING, STATE, SUCCESS, Navigation
from tour import ProgramStore, TourController
import runlog
from runlog import RunLog


DEVICE = {"address": "http://offline.invalid", "map_id": "22"}


class Robot:
    def __init__(self):
        self.map_id = "22"
        self.points = [
            dict(point_id=i, name=name, point_type="NaviPointType_NAVI_POINT",
                 pixel_pose={"position": {"u": x, "v": y}})
            for i, (name, x, y) in enumerate([
                ("迎宾点", 132, 45), ("1号屏", 126, 140), ("2号屏", 122, 230),
                ("3号屏", 250, 235), ("4号屏", 380, 239), ("5号屏", 518, 245),
                ("体验台", 111, 329)], 1)
        ]
        self.image = base64.b64encode((app.ROOT / "sample/map.png").read_bytes()).decode()
        # Other maps saved on the robot, by id. They can be read while the robot works elsewhere.
        self.maps = {}
        self.goals, self.speech, self.canceled, self.stopped = [], [], [], []
        self.resources, self.motions = {}, []
        self.target = 1
        self.task_id = 0
        self.state = IDLE
        self.polls = 0
        self.walk = 1
        self.hold = set()
        self.refuse_cancel = self.refuse_stop = self.fail = False
        self.trace = ""
        self.stamp = 0
        self.offset = 0

    def pose(self, robot):
        self.stamp += 1
        uv = self.points[self.target-1]["pixel_pose"]["position"]
        return Transform((uv["u"] / 30 + self.offset, -uv["v"] / 30, 0), (0,0,0,1), self.stamp)

    def call(self, endpoint, params):
        wanted = str(params.get("map_id", self.map_id))
        if endpoint == STORED_MAPS:
            return {"map_lists": [
                dict(map_id=self.map_id, map_name="展厅 · 离线联调", points=self.points, map_index=1),
                *[dict(map_id=key, map_name=item["name"], points=item["points"], map_index=n + 2)
                  for n, (key, item) in enumerate(sorted(self.maps.items()))]]}
        if endpoint == CURRENT_MAP:
            return {"map_id": self.map_id}
        if endpoint in (WHOLE_MAP, TOPOLOGY) and wanted != self.map_id and wanted not in self.maps:
            raise MapError("地图不存在")
        if endpoint == WHOLE_MAP:
            return dict(map_id=wanted, map_name="展厅 · 离线联调" if wanted == self.map_id else self.maps[wanted]["name"],
                        map_data=self.maps.get(wanted, {}).get("image", self.image))
        if endpoint == MAP_METADATA:
            return dict(map_id=self.map_id, width=581,height=394,origin_x=0,origin_y=0,resolution=30)
        if endpoint == TOPOLOGY:
            return {"points": self.points if wanted == self.map_id else self.maps[wanted]["points"]}
        if endpoint == "resource.get_resource_list":
            return {"resources": self.resources.get(params.get("resource_type"), [])}
        if endpoint == "mc.send_motion_command":
            self.motions.append(params.get("motion_id"))
            return {"state": ACCEPTED}
        if endpoint == GOAL:
            self.task_id += 1
            self.target = params["target_id"]
            self.goals.append(self.target)
            self.state = RUNNING
            self.polls = 0
            return dict(state=ACCEPTED,task_id=self.task_id)
        if endpoint == CANCEL:
            self.canceled.append(params["task_id"])
            if self.refuse_cancel:
                raise MapError("取消超时")
            self.state = IDLE
            return {"state": ACCEPTED}
        if endpoint == STATE:
            if self.state == RUNNING:
                self.polls += 1
                if self.polls > self.walk:
                    self.state = FAILED if self.fail else SUCCESS
            return dict(task_id=self.task_id, state=self.state,
                        info="task_canceled" if self.task_id and self.state == IDLE else "")
        if endpoint == "agent.play_tts":
            self.trace = params["trace_id"]
            self.speech.append(params["text"])
            return {"is_sucess":True,"trace_id":self.trace}
        if endpoint == "agent.stop_tts":
            if self.refuse_stop:
                raise MapError("停播超时")
            self.stopped.append(params["trace_id"])
            self.trace = ""
            return {}
        if endpoint == "agent.get_audio_status":
            status = "Playing" if self.trace and self.speech[-1] in self.hold else "End"
            return dict(tts_status=dict(trace_id=params["trace_id"],tts_status="TTSStatusType_"+status))
        raise AssertionError(endpoint)


def sandbox(stack, robot, directory, *, log=False):
    """Isolated storage for tests and the offline workbench. `log` records a run log into the sandbox."""
    root = Path(directory)
    navigation = Navigation(root / "navigation.json")
    controller = TourController(root / "progress.json", navigation, app.dispatch)
    def offline(*args, **kwargs):
        def reject(request):
            raise AssertionError("unexpected external request")
        return httpx.Client(transport=httpx.MockTransport(reject))
    # Server start-up must not open the workbench's own log inside a sandbox.
    stack.enter_context(patch.object(runlog, "_suppressed", True))
    stack.enter_context(patch.object(runlog, "_active", RunLog(root / "runlogs", "offline") if log else None))
    stack.enter_context(patch.multiple(app, navigation=navigation, tour=controller, current=None, voice=None,
                                      guides=GuideStore(root / "guides.json"), programs=ProgramStore(root / "programs.json")))

    def call(_self, endpoint, params):
        # The simulated device answers in memory, but still passes the run log's request probe.
        with runlog.http(f"/api/call {endpoint}"):
            return robot.call(endpoint, params)

    stack.enter_context(patch.object(AimDKMap, "call", new=call))
    stack.enter_context(patch.object(app.Device, "client", offline))
    stack.enter_context(patch.object(Navigation, "_client", offline))
    for module in ("guide", "app", "tour"):
        stack.enter_context(patch(module+".read_torso_pose", new=robot.pose))
    return controller
