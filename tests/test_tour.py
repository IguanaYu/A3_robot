"""Exercise the production player through FastAPI without any network or robot calls."""
import copy
import json
import socket
import struct
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
from guide import GuideRun
from localization import Transform
from navigation import NavigationError
from tour import ProgramStore, TourController
from virtual_robot import DEVICE, Robot, sandbox

MOTION_RESOURCE = dict(
    resource_path="/motion/wave", resource_type="RESOURCE_TYPE_MOTION", resource_uuid="m1",
    resource_name="挥手", resource_id=1, duration=1.0,
    motion_extra_info={"display_name": {"zh_CN": "挥手"}},
)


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
        self.waits = []
        def fast_wait(run, seconds=0.32):
            self.waits.append(seconds)
            wait(run, 0.006)
        stack.enter_context(patch.object(GuideRun,"wait",fast_wait))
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

    def test_one_paragraph_and_continue_from_another(self):
        self.control("play_part", 2, part=1)
        self.idle("waiting")
        self.assertEqual(self.robot.speech, ["2号屏详细讲解"])
        self.assertEqual((self.tour.live.main.index, self.tour.live.main.part), (0, None))
        self.control("start_part", 2, part=1)
        self.idle("finished")
        self.assertEqual(self.robot.speech[1:], ["2号屏详细讲解", "前往3号屏", "3号屏开场", "3号屏详细讲解"])
        self.assertEqual(self.robot.goals, [3, 4])

    def test_future_skip_does_not_stop_current_part_and_survives_restart(self):
        self.robot.hold.add("迎宾点开场")
        self.control("start_part", 0, part=0)
        self.until(lambda:self.robot.speech)
        self.control("skip_part", 0, part=1)
        self.control("skip_part", 1, part=1)
        self.control("restore_part", 1, part=1)
        self.assertEqual(self.robot.stopped, [])
        self.assertTrue(self.tour.active)
        self.assertEqual(TourController(self.tour.path,app.navigation,app.dispatch).live.skipped_parts[0], [1])
        self.robot.hold.clear()
        self.idle("finished")
        self.assertNotIn("迎宾点详细讲解", self.robot.speech)
        self.assertIn("1号屏详细讲解", self.robot.speech)
        self.control("restart")
        self.idle("finished")
        self.assertEqual(self.robot.speech.count("迎宾点详细讲解"), 1)

    def test_skipping_current_advances_without_replaying(self):
        self.robot.hold.add("迎宾点开场")
        self.control("start_part", 0, part=0)
        self.until(lambda:self.robot.speech)
        self.control("skip_part", 0, part=0)
        self.idle("finished")
        self.assertEqual(len(self.robot.stopped), 1)
        self.assertEqual(self.robot.speech[:2], ["迎宾点开场", "迎宾点详细讲解"])

    def test_skip_display_and_restore_before_start(self):
        receiver, _, _ = self.screen_setup("delay")
        self.control("skip_part", 0, part=0)
        self.control("start_part", 0, part=0, status=409)
        self.control("skip_part", 0, part=1)
        self.control("play_part", 0, part=2, status=409)
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.speech, [])
        receiver.setblocking(False)
        with self.assertRaises(BlockingIOError):
            receiver.recv(40)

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

    def test_rebound_stop_keeps_plan_and_drives_to_new_point(self):
        # The compose page's 「点位」 menu moves a stop to another saved point; the plan travels with it.
        rebound = copy.deepcopy(self.program)
        rebound["stops"][0]["point"] = self.points[6]
        rebound["stops"][1]["point"] = self.points[3]
        saved = self.save(rebound)
        self.assertEqual([s["point"] for s in saved["stops"]],
                         [self.points[6], self.points[3], self.points[2], self.points[3]])
        self.assertEqual([s["plan"] for s in saved["stops"]], [s["plan"] for s in self.program["stops"]])
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.goals, [7, 4, 3, 4])
        self.assertEqual(self.robot.speech, [text for s in self.program["stops"] for text in
                         [s["plan"]["travelText"], *[p["text"] for p in s["plan"]["parts"]]]])

    def test_wait_marker_splits_speech_and_pauses(self):
        program = copy.deepcopy(self.program)
        program["stops"][0]["plan"]["parts"][0]["text"] = "第一句。【等待3秒】第二句。"
        saved = self.save(program)
        self.assertEqual(saved["stops"][0]["plan"]["parts"][0]["text"],
                         "第一句。【等待3秒】第二句。")
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.control("resume")
        self.idle("finished")
        self.assertEqual(self.robot.speech[:3], ["前往迎宾点", "第一句。", "第二句。"])
        self.assertNotIn("第一句。【等待3秒】第二句。", self.robot.speech)
        self.assertIn(3.0, self.waits)

    def test_bad_wait_markers_rejected_on_save(self):
        program = copy.deepcopy(self.program)
        program["stops"][0]["plan"]["parts"][0]["text"] = "请稍等【等待三秒】。"
        self.post("tour/save", 409, program=program)
        program["stops"][0]["plan"]["parts"][0]["text"] = "请稍等【等待61秒】。"
        self.post("tour/save", 409, program=program)

    def test_travel_parts_play_in_order_with_pauses(self):
        program = copy.deepcopy(self.program)
        program["stops"][0]["plan"]["travelText"] = ""
        program["stops"][0]["plan"]["travelParts"] = [
            {"text": "途中第一段。【等待0.05秒】"},
            {"text": "途中第二段。"},
        ]
        saved = self.save(program)
        self.assertEqual([line["text"] for line in saved["stops"][0]["plan"]["travelParts"]],
                         ["途中第一段。【等待0.05秒】", "途中第二段。"])
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.robot.walk = 1000
        self.control("resume")
        self.until(lambda: self.tour.live.main.travel_done)
        self.assertEqual(self.robot.speech, [
            "途中第一段。", "途中第二段。"])
        self.robot.walk = 1
        self.idle("finished")
        self.assertEqual(self.robot.speech[:4], [
            "途中第一段。", "途中第二段。",
            "迎宾点开场", "迎宾点详细讲解"])

    def test_travel_arrival_drops_remaining_lines(self):
        program = copy.deepcopy(self.program)
        program["stops"][0]["plan"]["travelText"] = ""
        program["stops"][0]["plan"]["travelParts"] = [{"text": "途中第一段。"}, {"text": "途中第二段。"}]
        saved = self.save(program)
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.robot.hold.add("途中第一段。")
        self.robot.walk = 1000
        self.control("resume")
        self.until(lambda: "途中第一段。" in self.robot.speech)
        self.robot.walk = 1
        self.robot.hold.clear()
        self.idle("finished")
        self.assertIn("途中第一段。", self.robot.speech)
        self.assertNotIn("途中第二段。", self.robot.speech)
        self.assertIn("迎宾点开场", self.robot.speech)

    def test_paused_travel_parts_restart_from_first_line(self):
        program = copy.deepcopy(self.program)
        program["stops"][0]["plan"]["travelText"] = ""
        program["stops"][0]["plan"]["travelParts"] = [{"text": "途中第一段。"}, {"text": "途中第二段。"}]
        saved = self.save(program)
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.robot.hold.add("途中第一段。")
        self.robot.walk = 1000
        self.control("resume")
        self.until(lambda: "途中第一段。" in self.robot.speech)
        self.control("pause")
        self.idle("paused")
        self.assertFalse(self.tour.live.main.travel_done)
        self.robot.hold.clear()
        self.robot.walk = 1000
        self.control("resume")
        self.until(lambda: self.tour.live.main.travel_done)
        self.assertEqual(self.robot.speech.count("途中第一段。"), 2)
        self.assertEqual(self.robot.speech.count("途中第二段。"), 1)
        self.robot.walk = 1
        self.idle("finished")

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

    def screen_setup(self, mode="manual"):
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(receiver.close)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1.5)
        port = receiver.getsockname()[1]
        cat = self.post("screens/save", mode=mode, delay_ms=100, screens=[
            dict(id="s", name="屏", ip="127.0.0.1", port=port, pages=[
                dict(id="p", name="画面", number=6),dict(id="q", name="下页", number=7)])])
        ref = dict(screen="s", page="p", target=f"127.0.0.1:{port}/6")
        self.program["stops"] = self.program["stops"][:1]
        plan = self.program["stops"][0]["plan"]
        plan["travelText"] = ""
        for part in plan["parts"]:
            part["display"] = ref
        self.program = self.save(self.program)
        self.control("load", program_id=self.program["id"], revision=self.program["revision"])
        return receiver, cat, ref

    def test_catalog_preserves_page_identity_and_checks_other_maps(self):
        _, cat, _ = self.screen_setup()
        screen = cat["screens"][0]
        screen.update(alias="东侧", point="迎宾点")
        screen["pages"].reverse()
        saved = self.post("screens/save", **cat)
        self.assertEqual(saved["screens"], [screen])
        self.assertEqual(saved["screens"][0]["pages"][1]["number"], 6)
        other = app.Program.model_validate(self.program)
        app.programs.change(DEVICE["address"], "23", "", "", other)
        self.post("tour/delete", program_id=self.program["id"], revision=self.program["revision"])
        saved["screens"][0]["pages"].pop()
        self.assertIn("地图 23", self.post("screens/save", status=409, **saved)["detail"])
        self.assertEqual(len(self.tour.screens.catalog.screens[0].pages), 2)

    def test_local_screen_packet_and_manual_gate(self):
        receiver, cat, ref = self.screen_setup()
        self.control("resume")
        self.assertEqual(receiver.recv(40), bytes.fromhex("cc55cc5500000101050008006e01040005000000"))
        self.until(lambda: self.tour.run.status.get("display"))
        token = self.tour.run.status["display"]["token"]
        self.post("screens/trial", status=409, **ref)
        self.post("screens/save", status=409, **cat)
        self.post("screens/confirm", status=409, token="old")
        self.assertEqual(self.robot.speech, [])
        self.post("screens/confirm", token=token)
        self.idle("finished")
        self.assertEqual(len(self.robot.speech), 2)
        receiver.settimeout(.05)
        with self.assertRaises(socket.timeout):
            receiver.recv(40)

    def test_pause_invalidates_approval_and_resends(self):
        receiver, _, _ = self.screen_setup()
        self.control("resume")
        receiver.recv(40)
        self.until(lambda: self.tour.run.status.get("display"))
        old = self.tour.run.status["display"]["token"]
        self.control("pause")
        self.idle("paused")
        self.control("seek", 1)
        self.control("resume")
        receiver.recv(40)
        self.until(lambda: self.tour.run.status.get("display"))
        self.post("screens/confirm", status=409, token=old)
        self.assertFalse(self.robot.speech)
        self.post("screens/confirm", token=self.tour.run.status["display"]["token"])
        self.idle("finished")
        self.assertEqual(self.robot.speech, ["迎宾点详细讲解"])

    def test_local_screen_delay_and_changed_page(self):
        receiver, cat, ref = self.screen_setup("delay")
        self.program["stops"][0]["plan"]["parts"][1]["display"] = dict(
            ref, page="q", target=ref["target"][:-1]+"7")
        saved = self.save(self.program)
        self.control("load", program_id=saved["id"], revision=saved["revision"])
        self.control("resume")
        for expected in (5, 6):
            self.assertEqual(struct.unpack_from("<I",receiver.recv(40),16)[0],expected)
        self.idle("finished")
        cat["screens"][0]["pages"][0]["number"]=8
        self.post("screens/save", **cat)
        self.post("screens/trial", status=409, **ref)
        self.control("restart",status=409)
        self.assertEqual(self.robot.goals,[1])

    def test_screens_off_block_before_movement(self):
        _, cat, ref = self.screen_setup("off")
        self.control("resume",status=409)
        self.post("screens/trial",status=409,**ref)
        self.assertFalse(self.robot.goals)
        cat["screens"][0]["pages"][0]["number"]=0
        self.post("screens/save",status=422,**cat)

    def test_screen_send_failure_keeps_checkpoint(self):
        receiver, _, _ = self.screen_setup("delay")
        with patch("screens.socket.socket.sendto", side_effect=OSError("offline")):
            self.control("resume")
            self.idle("error")
        self.assertIn("发送失败", self.tour.live.message)
        self.assertEqual(self.tour.live.main.part, 0)
        self.assertEqual(self.robot.speech, [])
        self.control("resume")
        self.assertEqual(len(receiver.recv(40)), 20)
        self.idle("finished")

    def test_delay_is_interruptible(self):
        receiver, cat, _ = self.screen_setup("delay")
        cat["delay_ms"] = 30000
        self.post("screens/save", **cat)
        self.control("resume")
        receiver.recv(40)
        self.control("pause")
        self.idle("paused")
        self.assertEqual(self.robot.speech, [])
        self.assertEqual(self.tour.live.main.part, 0)

    def save_motion_program(self):
        self.robot.resources["RESOURCE_TYPE_MOTION"] = [dict(MOTION_RESOURCE)]
        program = copy.deepcopy(self.program)
        program["stops"] = program["stops"][:1]
        program["stops"][0]["plan"]["travelText"] = ""
        program["stops"][0]["plan"]["parts"][0]["motion"] = "m1"
        saved = self.save(program)
        self.control("load", program_id=saved["id"], revision=saved["revision"])

    def test_arrival_screen_sent_before_settle_and_speech_not_blocked(self):
        receiver, _, _ = self.screen_setup("delay")
        release = Event()
        count = [0]

        def blocked_pose(robot):
            release.wait(2)
            count[0] += 1
            return Transform((1.0, 2.0, 0.0), (0.0, 0.0, 0.0, 1.0), float(count[0]))

        with patch("guide.read_torso_pose", blocked_pose):
            self.control("resume")
            self.assertEqual(struct.unpack_from("<I", receiver.recv(40), 16)[0], 5)
            self.until(lambda: self.robot.speech == ["迎宾点开场", "迎宾点详细讲解"])
            self.assertFalse(release.is_set())
            self.assertEqual(self.robot.goals, [1])
            release.set()
            self.idle("finished")

    def test_arrival_motion_waits_for_settle(self):
        self.save_motion_program()
        self.robot.hold.add("迎宾点开场")
        release = Event()
        count = [0]

        def blocked_pose(robot):
            release.wait(2)
            count[0] += 1
            return Transform((1.0, 2.0, 0.0), (0.0, 0.0, 0.0, 1.0), float(count[0]))

        with patch("guide.read_torso_pose", blocked_pose):
            self.control("resume")
            self.until(lambda: "迎宾点开场" in self.robot.speech)
            self.assertEqual(self.robot.motions, [])
            release.set()
            self.until(lambda: self.robot.motions)
            self.assertEqual(self.robot.motions, ["/motion/wave"])
            self.control("pause")
            self.idle("paused")

    def test_settle_timeout_skips_motion_and_keeps_speech(self):
        self.save_motion_program()
        self.robot.hold.add("迎宾点开场")
        count = [0]

        def moving_pose(robot):
            count[0] += 1
            return Transform((float(count[0]), 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), float(count[0]))

        with patch("guide.read_torso_pose", moving_pose), patch("guide.SETTLE_TIMEOUT", 0.05):
            self.control("resume")
            self.until(lambda: "迎宾点开场" in self.robot.speech)
            self.until(lambda: self.tour.run and "未确认停稳" in (self.tour.run.status.get("motion") or ""))
            self.assertEqual(self.robot.motions, [])
            self.robot.hold.clear()
            self.idle("finished")
        self.assertEqual(self.robot.speech, ["迎宾点开场", "迎宾点详细讲解"])
        self.assertEqual(self.robot.motions, [])

    def test_station_check_failure_stops_before_speech_after_screen_sent(self):
        receiver, _, _ = self.screen_setup("delay")
        error = NavigationError("机器人仍在导航或状态未知，已停止讲解。")
        with patch.object(GuideRun, "check_station", side_effect=error):
            self.control("resume")
            self.idle("error")
        self.assertIn("机器人仍在导航", self.tour.live.message)
        self.assertEqual(len(receiver.recv(40)), 20)
        self.assertEqual(self.robot.speech, [])
        self.assertEqual(self.tour.live.main.part, 0)

