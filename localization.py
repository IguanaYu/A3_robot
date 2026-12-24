"""Project the A3U torso's TF pose onto the current map PNG."""

import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from aimdk_map import MapError, valid_pixel


HEAD = "head_yaw_link"
TORSO = "torso_link"
TRACKED_EDGES = {frozenset(edge) for edge in (("map", TORSO), ("map", HEAD), (HEAD, TORSO))}
MAX_STAMP_SKEW = 0.6
MAX_POSE_AGE = 8.0


def quaternion_product(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def conjugate(q):
    x, y, z, w = q
    return -x, -y, -z, w


def rotate(q, vector):
    return quaternion_product(quaternion_product(q, (*vector, 0.0)), conjugate(q))[:3]


@dataclass(frozen=True)
class Transform:
    position: tuple[float, float, float]
    rotation: tuple[float, float, float, float]
    stamp: float

    def inverse(self):
        orientation = conjugate(self.rotation)
        return Transform(rotate(orientation, tuple(-v for v in self.position)), orientation, self.stamp)

    def compose(self, child):
        offset = rotate(self.rotation, child.position)
        return Transform(
            tuple(a + b for a, b in zip(self.position, offset)),
            quaternion_product(self.rotation, child.rotation),
            min(self.stamp, child.stamp),
        )


def finite(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def parse_transform(record):
    try:
        header = record["header"]
        parent = header["frame_id"].strip("/").casefold()
        child = record["child_frame_id"].strip("/").casefold()
        if frozenset((parent, child)) not in TRACKED_EDGES:
            return None
        stamp = header["stamp"]
        sec, nanos = finite(stamp["sec"]), finite(stamp["nanosec"])
        translation = record["transform"]["translation"]
        rotation = record["transform"]["rotation"]
        position = tuple(finite(translation[key]) for key in "xyz")
        orientation = tuple(finite(rotation[key]) for key in "xyzw")
    except (AttributeError, KeyError, TypeError):
        return None
    if None in (sec, nanos, *position, *orientation) or sec <= 0 or not 0 <= nanos < 1e9:
        return None
    norm = math.hypot(*orientation)
    if norm < 1e-8 or not math.isfinite(norm):
        return None
    stamp_seconds = sec + nanos / 1e9
    if not -3 <= time.time() - stamp_seconds <= MAX_POSE_AGE:
        return None
    return parent, child, Transform(position, tuple(v / norm for v in orientation), stamp_seconds)


def read_torso_pose(robot):
    edges = {}
    deadline = time.monotonic() + 5
    for _ in range(16):
        if time.monotonic() >= deadline:
            break
        for record in robot.tf_sample():
            parsed = parse_transform(record)
            if parsed is None:
                continue
            parent, child, transform = parsed
            previous = edges.get((parent, child))
            if previous is None or previous.stamp <= transform.stamp:
                edges[parent, child] = transform
                edges[child, parent] = transform.inverse()
        if direct := edges.get(("map", TORSO)):
            return direct
        map_head, head_torso = edges.get(("map", HEAD)), edges.get((HEAD, TORSO))
        if map_head and head_torso and abs(map_head.stamp - head_torso.stamp) <= MAX_STAMP_SKEW:
            return map_head.compose(head_torso)
    raise MapError("暂未收到有效的地图定位。请在 AimMaster 核对定位状态后重试。")


def project_pose(pose, metadata, topology):
    width, height, origin_x, origin_y, scale = (
        finite(metadata.get(key)) for key in ("width", "height", "origin_x", "origin_y", "resolution")
    )
    if None in (width, height, origin_x, origin_y, scale) or min(width, height, scale) <= 0:
        raise MapError("当前地图缺少可用的定位换算参数。")

    # A3's topology provides points in both systems. Compare them before drawing a pose.
    for point in topology.get("points") or []:
        try:
            xy = point["pose"]["position"]
            uv = point["pixel_pose"]["position"]
            x, y, u, v = map(finite, (xy["x"], xy["y"], uv["u"], uv["v"]))
        except (KeyError, TypeError):
            continue
        if None not in (x, y, u, v) and math.hypot(origin_x + x * scale - u, origin_y - y * scale - v) > 2:
            raise MapError("当前地图的点位坐标和底图像素未对齐，无法标出机器人位置。")

    x, y, _ = pose.position
    u, v = origin_x + x * scale, origin_y - y * scale
    if not (valid_pixel(u, width) and valid_pixel(v, height)):
        raise MapError("机器人定位超出当前地图范围。")
    qx, qy, qz, qw = pose.rotation
    yaw = math.atan2(2 * (qw * qz + qx * qy), 1 - 2 * (qy * qy + qz * qz))
    return {
        "width": width, "height": height, "x": x, "y": y, "u": u, "v": v,
        "yaw_degrees": math.degrees(yaw), "heading_degrees": -math.degrees(yaw),
        "sampled_at": datetime.fromtimestamp(pose.stamp, timezone.utc).isoformat(),
    }
