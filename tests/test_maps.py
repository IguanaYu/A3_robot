"""Choosing a stored map: read and edit it while the robot works on another map. Nothing ever moves there."""
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

from fastapi.testclient import TestClient

import app
from virtual_robot import DEVICE, Robot, sandbox

OTHER = "23"  # a map saved on the robot while it works on map 22


class MapChoiceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.robot = Robot()
        self.robot.maps[OTHER] = dict(name="二楼", points=[
            dict(point_id=1, name="门口", point_type="NaviPointType_NAVI_POINT", pixel_pose={"position": {"u": 90, "v": 80}}),
            dict(point_id=2, name="沙盘", point_type="NaviPointType_NAVI_POINT", pixel_pose={"position": {"u": 300, "v": 200}})])
        self.tour = sandbox(stack, self.robot, Path(stack.enter_context(tempfile.TemporaryDirectory())))
        self.client = stack.enter_context(TestClient(app.app))
        self.points = self.post("map", map_id=OTHER)["points"]
        self.program = {"name": "二楼接待", "stops": [
            {"point": self.points[0], "plan": {"travelText": "请跟我来", "parts": [{"text": "欢迎来到二楼。"}]}},
            {"point": self.points[1], "plan": {"parts": [{"text": "这是沙盘。"}]}}]}

    def post(self, path, status=200, **values):
        result = self.client.post("/api/" + path, json={**DEVICE, **values})
        self.assertEqual(result.status_code, status, result.text[:400])
        return result.json()

    def test_lists_every_stored_map_and_marks_the_working_one(self):
        listed = self.post("maps")
        self.assertEqual(listed["current"], "22")
        self.assertEqual([(m["id"], m["name"], m["current"], m["points"]) for m in listed["maps"]],
                         [("22", "展厅 · 离线联调", True, 7), (OTHER, "二楼", False, 2)])

    def test_reads_another_map_by_id(self):
        working = self.post("map")
        self.assertTrue(working["current"])
        other = self.post("map", map_id=OTHER)
        self.assertEqual((other["id"], other["name"], other["current"], other["address"]),
                         (OTHER, "二楼", False, DEVICE["address"]))
        self.assertEqual([p["name"] for p in other["points"]], ["门口", "沙盘"])
        self.assertTrue(other["image"].startswith("data:image/png;base64,"))
        self.post("map", status=422, map_id="not-a-map")
        self.post("map", status=502, map_id="99")

    def test_programs_and_guides_save_for_a_map_the_robot_is_not_on(self):
        self.assertEqual([p["name"] for p in self.post("tour/save", map_id=OTHER, program=self.program)["programs"]],
                         ["二楼接待"])
        self.assertEqual(self.post("map", map_id=OTHER)["programs"][0]["stops"][0]["point"]["name"], "门口")
        self.assertEqual(self.post("map")["programs"], [])
        self.post("guide/save", map_id=OTHER, point=self.points[1],
                  plan={"travelText": "", "parts": [{"text": "这是沙盘。"}]})
        self.assertEqual(self.post("map", map_id=OTHER)["guides"]["2"]["plan"]["parts"][0]["text"], "这是沙盘。")
        # A point from another map is still refused, by that map's own points.
        elsewhere = self.post("map")["points"][0]
        self.post("tour/save", status=409, map_id=OTHER,
                  program={"name": "走错图", "stops": [{"point": elsewhere, "plan": self.program["stops"][0]["plan"]}]})
        self.post("guide/save", status=409, map_id=OTHER, point=elsewhere, plan={"parts": [{"text": "x"}]})

    def test_the_robot_never_moves_towards_a_map_it_is_not_on(self):
        point = self.points[0]
        self.post("navigation/start", status=409, map_id=OTHER, point_id=point["id"], point_name=point["name"])
        self.post("guide/preview", status=409, map_id=OTHER, point=point, plan={"parts": [{"text": "欢迎。"}]})
        self.post("pose", status=409, map_id=OTHER)
        saved = self.post("tour/save", map_id=OTHER, program=self.program)["programs"][0]
        live = self.post("tour/control", map_id=OTHER, action="load", program_id=saved["id"],
                         revision=saved["revision"])["tour"]
        self.assertEqual(live["phase"], "ready")
        self.post("tour/control", map_id=OTHER, action="resume", session_id=live["id"], version=live["version"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.tour.live.phase != "error":
            time.sleep(.005)
        self.assertEqual(self.tour.live.phase, "error")
        self.assertIn("工作地图", self.tour.live.message)
        self.assertEqual(self.robot.goals, [])


if __name__ == "__main__":
    unittest.main()
