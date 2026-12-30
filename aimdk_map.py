"""Device map and localization adapter for the Day 1 RobotDevHelper API."""

import base64
import binascii
import struct
from datetime import datetime, timezone

import httpx

import runlog


CURRENT_MAP = "mm.get_current_working_map"
WHOLE_MAP = "mm.get_2d_whole_map"
MAP_METADATA = "mm.get_2d_whole_map_meta"
TOPOLOGY = "mm.get_topo_msgs"
STORED_MAPS = "mm.get_stored_map_names"
MAP_ENDPOINTS = {CURRENT_MAP, WHOLE_MAP, TOPOLOGY}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class MapError(Exception):
    """An error that the map viewer can show to the operator."""


def map_id(value):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        if digits:
            return digits
    raise MapError("没有读到有效编号，请在 AimMaster 确认当前地图。")


def map_image(png):
    if len(png) < 33 or not png.startswith(PNG_MAGIC) or png[8:16] != b"\x00\x00\x00\rIHDR":
        raise MapError("设备返回的地图不是有效的 PNG。")
    width, height = struct.unpack_from(">II", png, 16)
    if not width or not height:
        raise MapError("地图尺寸无效。")
    encoded = base64.b64encode(png).decode("ascii")
    return {"width": width, "height": height, "image": f"data:image/png;base64,{encoded}"}


def map_points(data, width, height):
    records = data.get("points")
    if not isinstance(records, list):
        raise MapError("设备没有返回点位列表。")
    points = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            raise MapError("设备返回了无效点位。")
        try:
            point_id = map_id(record.get("point_id"))
        except MapError as exc:
            raise MapError("设备返回了无效的点位编号。") from exc
        if point_id in seen:
            raise MapError(f"设备返回了重复的点位编号 {point_id}。")
        seen.add(point_id)
        pixel = record.get("pixel_pose")
        position = pixel.get("position") if isinstance(pixel, dict) else None
        u, v = (position.get("u"), position.get("v")) if isinstance(position, dict) else (None, None)
        if not (valid_pixel(u, width) and valid_pixel(v, height)):
            u = v = None
        name = record.get("name")
        point_type = record.get("point_type")
        points.append({
            "id": point_id,
            "name": (name.strip() if isinstance(name, str) else "") or f"点位 {point_id}",
            "type": point_type if isinstance(point_type, str) else "",
            "u": u,
            "v": v,
        })
    return sorted(points, key=lambda point: int(point["id"]))


def valid_pixel(value, size):
    return type(value) in (int, float) and 0 <= value < size


class AimDKMap:
    def __init__(self, client):
        self.client = client

    def check_connection(self):
        catalog = self._request("GET", "/api/catalog")
        modules = catalog.get("modules")
        if not isinstance(modules, list):
            raise MapError("没有读到 RobotDevHelper 接口目录，请确认服务地址。")
        available = {
            endpoint["id"]
            for module in modules
            if isinstance(module, dict) and isinstance(module.get("endpoints"), list)
            for endpoint in module["endpoints"]
            if isinstance(endpoint, dict) and isinstance(endpoint.get("id"), str)
        }
        if missing := MAP_ENDPOINTS - available:
            raise MapError(f"RobotDevHelper 缺少地图接口（{', '.join(sorted(missing))}）。")

    def stored(self):
        """Every map saved on the robot, whether or not the robot is working on it."""
        rows = self.call(STORED_MAPS, {}).get("map_lists")
        if not isinstance(rows, list):
            raise MapError("设备没有返回地图列表。")
        maps, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                identifier = map_id(row.get("map_id"))
            except MapError:
                continue
            if identifier in seen:
                continue
            seen.add(identifier)
            name = row.get("map_name")
            points = row.get("points")
            maps.append({"id": identifier, "name": (name.strip() if isinstance(name, str) else "") or f"地图 {identifier}",
                         "points": len(points) if isinstance(points, list) else None})
        return maps

    def read(self, selected=None):
        """Read the working map, or any stored map by id. `current` says whether the robot is on it."""
        target = map_id(selected) if selected else None
        for _ in range(2):
            working = self.current_id()
            target = target or working
            raw = self._call(WHOLE_MAP, target)
            if map_id(raw.get("map_id")) != target:
                continue
            encoded = raw.get("map_data")
            if not isinstance(encoded, str):
                raise MapError("设备没有返回地图图片。")
            try:
                png = base64.b64decode("".join(encoded.split()), validate=True)
            except (ValueError, binascii.Error) as exc:
                raise MapError("地图图片的 Base64 数据无效。") from exc
            image = map_image(png)
            warning = None
            try:
                topology = self._call(TOPOLOGY, target)
                points = map_points(topology, image["width"], image["height"])
            except MapError as exc:
                points = []
                warning = f"点位读取失败。{exc}"
            working = self.current_id()
            if not selected and working != target:
                continue
            name = raw.get("map_name")
            return {
                **image,
                "id": target,
                "name": (name.strip() if isinstance(name, str) else "") or f"地图 {target}",
                "points": points,
                "warning": warning,
                "current": working == target,
                "read_at": datetime.now(timezone.utc).isoformat(),
                "source": "robot",
            }
        raise MapError("读取期间工作地图发生变化，请重新读取。")

    def current_id(self):
        return map_id(self._call(CURRENT_MAP).get("map_id"))

    def projection(self, active_id):
        metadata = self._call(MAP_METADATA, active_id)
        if map_id(metadata.get("map_id")) != active_id:
            raise MapError("设备返回了另一张地图的坐标参数。请重新读取地图。")
        return metadata, self._call(TOPOLOGY, active_id)

    def tf_sample(self):
        payload = self._request("POST", "/api/ros2/probe/topic", json={
            "topic": "/tf",
            "type": "tf2_msgs/msg/TFMessage",
            "timeout_sec": 0.5,
            "qos": {"reliability": "best_effort", "durability": "volatile"},
        }, timeout=2.0, allow_probe_timeout=True)
        reply = payload.get("data")
        if not isinstance(reply, dict):
            return []
        message = reply.get("message")
        transforms = message.get("transforms") if isinstance(message, dict) else None
        return transforms if reply.get("received") is True and isinstance(transforms, list) else []

    def publish_face(self, face_id, path):
        payload = self._request("POST", "/api/ros2/publish", json={
            "topic": "/skill/pilot/face/play/pb_3Aaimdk_2Eprotocol_2EHFAEmoction",
            "type": "aimdk.protocol.HFAEmoction",
            "serialization": "pb", "count": 1,
            "qos": {"depth": 100, "reliability": "best_effort"},
            "msg": {"e_path": path, "e_id": face_id, "priority": 440, "repeat": 1, "is_stop": False},
        })
        result = payload.get("data")
        if not isinstance(result, dict) or not result.get("ok"):
            raise MapError("面屏表情发布失败，请核对 ROS2 服务。")
        return result

    def _call(self, endpoint, active_id=None):
        params = {} if active_id is None else {"map_id": int(active_id)}
        return self.call(endpoint, params)

    def call(self, endpoint, params):
        payload = self._request("POST", "/api/call", json={"id": endpoint, "params": params})
        reply = payload.get("data")
        if not isinstance(reply, dict):
            raise MapError(f"{endpoint} 没有返回设备数据。")
        header = reply.get("header")
        if isinstance(header, dict) and str(header.get("code", 0)) != "0":
            raise MapError(str(header.get("msg") or f"{endpoint} 业务码 {header['code']}。"))
        return reply.get("data") if isinstance(reply.get("data"), dict) else reply

    def _request(self, method, path, *, allow_probe_timeout=False, **options):
        # Every device request leaves through here, so the run log times them all in one place.
        body = options.get("json")
        label = f"{path} {body['id']}" if path == "/api/call" and isinstance(body, dict) and body.get("id") else path
        try:
            with runlog.http(label):
                response = self.client.request(method, path, **options)
        except httpx.TimeoutException as exc:
            raise MapError("RobotDevHelper 响应超时，请确认机器人在线。") from exc
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise MapError("无法访问 RobotDevHelper，请确认地址和 9001 端口。") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise MapError(f"RobotDevHelper 返回的内容无法解析（HTTP {response.status_code}）。") from exc
        if allow_probe_timeout and isinstance(payload, dict):
            probe = payload.get("data", payload)
            if isinstance(probe, dict) and probe.get("error") == "采样超时，未收到话题消息":
                return payload
        if not isinstance(payload, dict) or not response.is_success or payload.get("ok") is not True:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise MapError(str(error or f"RobotDevHelper 请求失败（HTTP {response.status_code}）。"))
        return payload
