"""Exercise the production player through FastAPI without any network or robot calls."""
import base64
import copy
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import app
from aimdk_map import AimDKMap, CURRENT_MAP, WHOLE_MAP, TOPOLOGY, MAP_METADATA, MapError
from guide import GuideRun, GuideStore
from localization import Transform
from navigation import ACCEPTED, CANCEL, FAILED, GOAL, IDLE, RUNNING, STATE, SUCCESS, Navigation
from tour import ProgramStore, TourController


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
        self.goals, self.speech, self.canceled, self.stopped = [], [], [], []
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
        if endpoint == CURRENT_MAP:
            return {"map_id": self.map_id}
        if endpoint == WHOLE_MAP:
            return dict(map_id=self.map_id, map_name="展厅 · 离线联调", map_data=self.image)
        if endpoint == MAP_METADATA:
            return dict(map_id=self.map_id, width=581,height=394,origin_x=0,origin_y=0,resolution=30)
        if endpoint == TOPOLOGY:
            return {"points":self.points}
        if endpoint == "resource.get_resource_list":
            return {"resources":[]}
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


def sandbox(stack, robot, directory):
    root = Path(directory)
    navigation = Navigation(root / "navigation.json")
    controller = TourController(root / "progress.json", navigation, app.dispatch)
    def offline(*args, **kwargs):
        def reject(request):
            raise AssertionError("unexpected external request")
        return httpx.Client(transport=httpx.MockTransport(reject))
    stack.enter_context(patch.multiple(app, navigation=navigation, tour=controller, current=None, voice=None,
                                      guides=GuideStore(root / "guides.json"), programs=ProgramStore(root / "programs.json")))
    stack.enter_context(patch.object(AimDKMap, "call", side_effect=robot.call))
    stack.enter_context(patch.object(app.Device, "client", offline))
    stack.enter_context(patch.object(Navigation, "_client", offline))
    for module in ("guide", "app", "tour"):
        stack.enter_context(patch(module+".read_torso_pose", side_effect=robot.pose))
    return controller


def make_program(points):
    return {"name":"标准接待", "stops":[{"point":p, "plan":{
        "travelText":"前往"+p["name"],
        "parts":[{"text":p["name"]+"开场"},{"text":p["name"]+"详细讲解"}],
    }} for p in points[:4]]}


class TourTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.robot = Robot()
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.tour = sandbox(stack,self.robot,self.root)
        wait = GuideRun.wait
        stack.enter_context(patch.object(GuideRun,"wait",lambda run,*args:wait(run,0.006)))
        self.client = stack.enter_context(TestClient(app.app))
        self.points = self.post("map")["points"]
        self.program = self.save(make_program(self.points))
        self.control("load", program_id=self.program["id"],revision=self.program["revision"])

    def post(self, path, status=200, **values):
        result = self.client.post("/api/"+path,json={**DEVICE,**values})
        self.assertEqual(result.status_code,status,result.text[:400])
        return result.json()

    def save(self, program):
        return self.post("tour/save",program=program)["programs"][0]

    def control(self, action, index=None, status=200, **values):
        live = self.tour.live
        data = dict(action=action,index=index,session_id=live.id if live else "",version=live.version if live else "")
        return self.post("tour/control",status,**{**data,**values})

    def until(self, predicate):
        deadline = time.monotonic()+3
        while time.monotonic()<deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail(str((self.tour.live.phase,self.tour.live.message,self.robot.speech)))

    def idle(self, phase):
        self.until(lambda:not self.tour.active)
        self.assertEqual(self.tour.live.phase,phase,self.tour.live.message)

    def test_program_library_and_immutable_loaded_show(self):
        self.assertEqual(self.robot.goals,[])
        old = copy.deepcopy(self.program)
        self.program["stops"][1]["plan"]["travelText"]="新版本"
        saved=self.save(self.program)
        self.post("tour/save",409,program=old)
        self.assertNotIn("新版本",self.tour.live.program.stops[1].plan.travelText)
        self.assertEqual(ProgramStore(self.root/"programs.json").read(**DEVICE),[saved])
        self.post("tour/delete",program_id=saved["id"],revision=saved["revision"])
        self.assertFalse(self.post("map")["programs"])
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,2,3,4])
        self.assertEqual(self.robot.speech, [text for s in old["stops"] for text in
                         [s["plan"]["travelText"],*[p["text"] for p in s["plan"]["parts"]]]])

    def test_pause_during_travel_and_no_overlap(self):
        self.robot.walk=1000
        self.control("resume")
        self.until(lambda:self.tour.live.main.travel_done)
        self.post("navigation/start",409,point_id="1",point_name="迎宾点")
        self.control("pause")
        self.idle("paused")
        self.assertEqual(self.robot.canceled,[1])
        self.robot.walk=1
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,1,2,3,4])
        self.assertEqual(self.robot.speech.count("前往迎宾点"),1)

    def test_interrupted_travel_sentence_is_retried(self):
        self.robot.hold.add("前往迎宾点")
        self.robot.walk=1000
        self.control("resume")
        self.until(lambda:self.robot.speech)
        self.control("pause")
        self.idle("paused")
        self.assertFalse(self.tour.live.main.travel_done)
        self.assertEqual(len(self.robot.stopped),1)
        self.robot.hold.clear()
        self.robot.walk=1
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.speech.count("前往迎宾点"),2)

    def test_single_wait_and_return_to_interrupted_part(self):
        self.robot.hold.add("1号屏详细讲解")
        self.control("resume")
        self.until(lambda:"1号屏详细讲解" in self.robot.speech)
        self.control("single",3)
        self.idle("waiting")
        self.assertEqual(self.robot.goals,[1,2,4])
        self.assertEqual((self.tour.live.main.index,self.tour.live.main.part),(1,1))
        self.assertIsNone(self.tour.live.single)
        restarted=TourController(self.tour.path,app.navigation,app.dispatch)
        self.assertEqual(restarted.live.phase,"waiting")
        self.robot.hold.clear()
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,2,4,2,3,4])
        self.assertEqual(self.robot.speech.count("1号屏开场"),1)
        self.assertEqual(self.robot.speech.count("1号屏详细讲解"),2)
        self.assertEqual(self.robot.speech.count("前往1号屏"),1)

    def test_pause_seek_and_position_check(self):
        self.robot.hold.add("迎宾点开场")
        self.control("resume")
        self.until(lambda:self.robot.speech[-1:] == ["迎宾点开场"])
        self.control("pause")
        self.idle("paused")
        self.control("seek",1)
        self.robot.hold={"迎宾点详细讲解"}
        self.control("resume")
        self.until(lambda:"迎宾点详细讲解" in self.robot.speech)
        self.assertEqual(self.robot.goals,[1])
        self.control("pause")
        self.idle("paused")
        self.robot.offset=2
        self.robot.hold.clear()
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,1,2,3,4])

    def test_jump_mark_and_stale_clients(self):
        original = self.tour.live.version
        self.control("mark",2)
        self.control("next",status=409,version=original)
        self.control("jump",-1,409)
        self.control("resume",status=409,map_id="99")
        self.assertEqual(self.robot.goals,[])
        self.robot.walk=1000
        self.control("prev")
        self.until(lambda:self.robot.goals)
        self.robot.walk=self.robot.polls+5
        self.control("jump",2)
        self.idle("finished")
        self.assertEqual(self.robot.goals,[2,3,4])
        self.assertEqual(self.robot.canceled,[1])
        self.assertEqual(self.tour.live.history,["skipped","skipped","done","done"])

    def test_failed_cancel_blocks_next_goal(self):
        self.robot.walk=1000
        self.robot.refuse_cancel=True
        self.control("resume")
        self.until(lambda:self.robot.goals)
        self.control("jump",2)
        self.idle("error")
        self.assertEqual(self.tour.live.main.index,0)
        self.control("resume",status=409)
        self.assertEqual(self.robot.goals,[1])
        self.robot.refuse_cancel=False
        self.post("navigation/cancel",task_id="1")

    def test_wrong_map_or_changed_point_never_sent(self):
        self.robot.map_id="33"
        self.control("resume")
        self.idle("error")
        self.robot.map_id="22"
        self.robot.points[0]["pixel_pose"]["position"]["u"]+=1
        self.control("resume")
        self.idle("error")
        self.assertEqual(self.robot.goals,[])

    def test_restart_never_auto_drives(self):
        self.robot.walk=1000
        self.control("resume")
        self.until(lambda:self.tour.live.main.travel_done)
        restored=TourController(self.tour.path,app.navigation,app.dispatch)
        self.assertEqual(restored.live.phase,"paused")
        self.assertTrue(restored.live.main.travel_done)
        self.assertFalse(restored.active)
        self.assertEqual(self.robot.goals,[1])
        self.control("stop")
        self.idle("ended")

    def test_extra_point_and_single_pause(self):
        point=self.points[6]
        saved=self.post("guide/save",point=point,plan={"parts":[{"text":"临时介绍"}]})
        self.control("mark",1)
        self.robot.hold.add("临时介绍")
        self.control("single",point=point,revision=saved["revision"])
        self.until(lambda:"临时介绍" in self.robot.speech)
        self.control("pause")
        self.idle("paused")
        self.assertEqual(self.tour.live.single.extra.point.id,"7")
        self.assertEqual(self.tour.live.main.index,1)
        self.control("end_single")
        self.idle("waiting")
        self.assertEqual(self.robot.goals,[7])

    def test_replay_while_paused_and_skip_while_speaking(self):
        self.robot.hold={"迎宾点开场","迎宾点详细讲解"}
        self.control("resume")
        self.until(lambda:"迎宾点开场" in self.robot.speech)
        self.control("pause")
        self.idle("paused")
        self.control("replay")
        self.until(lambda:self.robot.speech.count("迎宾点开场")==2)
        self.control("seek",1)
        self.until(lambda:"迎宾点详细讲解" in self.robot.speech)
        self.assertEqual(self.robot.goals,[1])
        self.control("next")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,2,3,4])
        self.assertEqual(self.tour.live.history[0],"skipped")

    def test_stop_not_confirmed_leaves_original_checkpoint(self):
        self.robot.hold={"迎宾点开场"}
        self.robot.refuse_stop=True
        self.control("resume")
        self.until(lambda:"迎宾点开场" in self.robot.speech)
        self.control("jump",3)
        self.idle("error")
        self.assertIn("停播",self.tour.live.message)
        self.assertEqual(self.robot.goals,[1])
        self.assertEqual(self.tour.live.main.index,0)

    def test_repeated_stop_keeps_distinct_script(self):
        program=copy.deepcopy(self.program)
        program["stops"].append(copy.deepcopy(program["stops"][0]))
        program["stops"][-1]["plan"]={"parts":[{"text":"送客"}]}
        saved=self.save(program)
        self.control("load",program_id=saved["id"],revision=saved["revision"])
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals,[1,2,3,4,1])
        self.assertEqual(self.robot.speech[-1],"送客")

    def test_navigation_failure_stops_before_arrival_speech(self):
        self.robot.fail=True
        self.control("resume")
        self.idle("error")
        self.assertEqual(self.robot.goals,[1])
        self.assertEqual(self.robot.speech,["前往迎宾点"])

    def test_pause_supersedes_pending_jump(self):
        self.robot.walk=1000
        self.control("resume")
        self.until(lambda:self.robot.goals)
        with app.dispatch:
            self.tour.control("jump",2)
            self.tour.control("pause")
        self.idle("paused")
        self.assertEqual(self.robot.goals,[1])
        self.assertEqual(self.tour.live.main.index,0)

