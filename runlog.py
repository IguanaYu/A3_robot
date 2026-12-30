"""Append-only run log for field demos: timestamped events, timed spans and a probe on every device request."""

import json
import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("uvicorn.error")

RETENTION_DAYS = 30
MAX_FILE_BYTES = 50 * 1024 * 1024
SLOW_MS = 1000.0
BOOT = "boot"
FILE_NAME = re.compile(r"(\d{8})-(\d{6})(?:-(\d+))?_([a-z]+)\.jsonl")

# Event names that the file list and the page rely on.
EV_LOAD, EV_START, EV_STOP, EV_SHUTDOWN = "载入节目", "开始播放", "播放结束", "服务关闭"

# Span names. The two column tables group them into the page's breakdown rows.
STATION, PRECHECK, NAV_START, NAV_CONFIRM, TRAVEL = "本站流程", "下一站预检", "下发导航", "等设备确认出发", "前往下一站"
TRAVEL_SPEECH, ARRIVAL, ARRIVAL_SETTLE, DEPART_SETTLE, SETTLE_JOIN = "途中语音", "到站处理", "到站停稳检测", "出发前停稳检测", "汇合到站停稳"
PART, SPEECH_REQUEST, WAIT_START, SPEAKING, PAUSE, TAIL, ACTIONS = "段落讲解", "请求播报", "等开口", "播报中", "停顿", "动作表情时长等待", "发动作表情"
STATION_CHECK, CHECKPOINT, CANCEL_TRIP, SETTLE_MOTION, ABORT = "站位核对", "写断点", "取消本行程", "停止后停稳", "停止清理"
DISPLAY, DISPLAY_WAIT, DIALOGUE, DEEPSEEK, KNOWLEDGE = "切屏", "等切页", "语音对话", "DeepSeek", "知识库检索"
INTERRUPTS = (CANCEL_TRIP, SETTLE_MOTION, ABORT)
# Exceptions the player uses to unwind a station on purpose. They end a step, they do not fail it.
CONTROL_FLOW = {"Stopped", "SettleCancelled"}

TRANSITION_COLUMNS = [
    ("tail", "末段收尾", (TAIL, PAUSE)),
    ("settle", "出发前停稳", (DEPART_SETTLE,)),
    ("join", "汇合停稳", (SETTLE_JOIN,)),
    ("checkpoint", "写断点", (CHECKPOINT,)),
    ("precheck", "下一站预检", (PRECHECK,)),
    ("send", "下发导航", (NAV_START,)),
    ("confirm", "等设备确认出发", (NAV_CONFIRM,)),
    ("travel", "行走", (TRAVEL,)),
    ("arrival", "到站处理", (ARRIVAL,)),
    ("speak", "等开口", (SPEECH_REQUEST, WAIT_START)),
]
GAP_COLUMNS = [
    ("tail", "末段收尾", (TAIL, PAUSE)),
    ("check", "站位核对", (STATION_CHECK,)),
    ("display", "切屏", (DISPLAY, DISPLAY_WAIT)),
    ("speak", "等开口", (SPEECH_REQUEST, WAIT_START)),
]


def thread_label():
    name = threading.current_thread().name
    return "http-worker" if name.startswith("AnyIO worker thread") else name


def _short(value, limit=200):
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _plain(data):
    """Keep log lines small and JSON-safe whatever the caller passes."""
    if not data:
        return None
    clean = {}
    for key, value in data.items():
        if value is None or isinstance(value, (bool, int, float, str)):
            clean[key] = _short(value) if isinstance(value, str) else value
        else:
            try:
                clean[key] = _short(json.dumps(value, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                clean[key] = _short(value)
    return clean


class Span:
    __slots__ = ("id", "cat", "name", "parent", "start", "data", "count", "total", "peak")

    def __init__(self, cat, name, parent, start, data):
        self.id, self.cat, self.name, self.parent, self.start, self.data = uuid.uuid4().hex[:12], cat, name, parent, start, data
        self.count, self.total, self.peak = 0, 0.0, 0.0

    def note(self, ms):
        self.count += 1
        self.total += ms
        self.peak = max(self.peak, ms)

    def summary(self):
        return {"n": self.count, "ms": round(self.total, 1), "max": round(self.peak, 1)} if self.count else None


class _SpanContext:
    def __init__(self, log, cat, name, data):
        self.log, self.cat, self.name, self.data, self.span = log, cat, name, data, None

    def __enter__(self):
        self.log._begin(self)
        return self.data

    def __exit__(self, *exc_info):
        self.log._end(self, *exc_info)
        return False


class _Null:
    """Stands in when no log is attached. Callers may still treat it as a data dict."""

    def __enter__(self):
        return {}

    def __exit__(self, *exc_info):
        return False


NULL = _Null()


class RunLog:
    def __init__(self, directory, mode="live"):
        self.directory = Path(directory)
        self.mode = mode
        self.lock = threading.Lock()
        self.local = threading.local()
        self.session = BOOT
        self.seq = 0
        self.handle = self.path = None
        self.failures = 0

    # Writing. Nothing here may raise into playback code.

    def _warn(self, text):
        if self.failures <= 3:
            logger.warning("运行日志：%s", text)
        self.failures += 1

    def close(self):
        # Windows cannot delete an open file; a later event simply opens a new one.
        with self.lock:
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None

    def _open(self):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._clean()
            now = datetime.now()
            self.path = self.directory / f"{now:%Y%m%d-%H%M%S}_{self.mode}.jsonl"
            self.handle = self.path.open("a", encoding="utf-8")
            return True
        except Exception:
            self.handle = None
            self._warn("无法创建日志文件")
            return False

    def _clean(self):
        cutoff = time.time() - RETENTION_DAYS * 86400
        for path in self.directory.glob("*.jsonl"):
            if FILE_NAME.fullmatch(path.name) and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    def _line(self, record, now=None):
        with self.lock:
            if self.handle is None and not self._open():
                return
            try:
                if self.handle.tell() >= MAX_FILE_BYTES:
                    self.handle.close()
                    self.path = self.path.with_name(f"{datetime.now():%Y%m%d-%H%M%S}-2_{self.mode}.jsonl")
                    self.handle = self.path.open("a", encoding="utf-8")
                self.seq += 1
                line = {"t": datetime.now().isoformat(timespec="milliseconds"),
                        "m": round(time.monotonic() if now is None else now, 3),
                        "seq": self.seq, "session": self.session, "th": thread_label(), **record}
                self.handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
                self.handle.flush()
            except Exception:
                self._warn("写入日志失败")

    def _stack(self):
        stack = getattr(self.local, "stack", None)
        if stack is None:
            stack = self.local.stack = []
        return stack

    def _begin(self, context):
        try:
            stack = self._stack()
            now = time.monotonic()
            span = context.span = Span(context.cat, context.name, stack[-1].id if stack else None, now, context.data)
            stack.append(span)
            self._line({"ev": "begin", "id": span.id, "cat": span.cat, "name": span.name, "parent": span.parent, "data": _plain(span.data)}, now)
        except Exception:
            self._warn("记录步骤开始失败")

    def _end(self, context, exc_type=None, exc=None, tb=None):
        try:
            span = context.span
            if span is None:
                return
            stack = self._stack()
            if span in stack:
                stack.remove(span)
            now = time.monotonic()
            stopped = exc_type is not None and exc_type.__name__ in CONTROL_FLOW
            self._line({"ev": "end", "id": span.id, "cat": span.cat, "name": span.name,
                        "dur_ms": round((now - span.start) * 1000, 1),
                        "ok": None if stopped else exc_type is None,
                        "err": None if stopped else (_short(exc or exc_type.__name__) if exc_type else None),
                        "stopped": True if stopped else None,
                        "http": span.summary(), "data": _plain(span.data)}, now)
        except Exception:
            self._warn("记录步骤结束失败")

    def set_session(self, session, cat, name, **data):
        with self.lock:
            self.session = session
        self.event(cat, name, data=data)

    def event(self, cat, name, *, level="info", data=None, **fields):
        try:
            self._line({"ev": "event", "cat": cat, "name": name, "level": level, "data": _plain({**(data or {}), **fields})})
        except Exception:
            self._warn("记录事件失败")

    def span(self, cat, name, **data):
        return _SpanContext(self, cat, name, data)

    def open_span(self, cat, name, **data):
        # For poll loops that end a span by hand once a state is observed.
        context = _SpanContext(self, cat, name, data)
        context.__enter__()
        return context

    @contextmanager
    def http(self, name):
        start = time.monotonic()
        failed = None
        try:
            yield
        except BaseException as exc:
            failed = exc
            raise
        finally:
            try:
                end = time.monotonic()
                stack = self._stack()
                span = stack[-1] if stack else None
                if span:
                    span.note((end - start) * 1000)
                self._line({"ev": "http", "cat": "http", "name": name, "dur_ms": round((end - start) * 1000, 1),
                            "ok": failed is None, "err": _short(failed or type(failed).__name__) if failed else None,
                            **({"span": span.id} if span else {})}, end)
            except Exception:
                self._warn("记录设备请求失败")


# Module-level access keeps logging free of import cycles. Tests and the offline workbench swap the instance.
_active: RunLog | None = None
_suppressed = False
_cache = {}


def attach(directory, mode="live"):
    global _active
    _active = RunLog(directory, mode)
    return _active


def ensure(directory, mode="live"):
    """Server start-up. A sandbox that owns the process keeps the workbench's own log closed."""
    global _active
    if _active is None and not _suppressed:
        _active = RunLog(directory, mode)
    return _active


def detach():
    global _active
    _active = None


def active():
    return _active


def event(cat, name, *, level="info", data=None, **fields):
    # Both `data={...}` and bare keyword fields are accepted.
    if _active is not None:
        _active.event(cat, name, level=level, data={**(data or {}), **fields})


def span(cat, name, **data):
    return _active.span(cat, name, **data) if _active is not None else NULL


def open_span(cat, name, **data):
    return _active.open_span(cat, name, **data) if _active is not None else NULL


def http(name):
    return _active.http(name) if _active is not None else NULL


def session(session_id, cat, name, **data):
    if _active is not None:
        _active.set_session(session_id, cat, name, **data)


# Reading for the page.

def _load(path):
    try:
        stat = path.stat()
    except OSError:
        return []
    key = (stat.st_size, stat.st_mtime_ns)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    rows = []
    try:
        with path.open(encoding="utf-8") as file:
            for line in file:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue  # a torn last line after a crash
    except OSError:
        pass
    if len(_cache) >= 8:
        _cache.clear()
    _cache[path] = (key, rows)
    return rows


def valid_name(name):
    return bool(name) and bool(FILE_NAME.fullmatch(name)) and ".." not in name


def describe(name):
    match = FILE_NAME.fullmatch(name)
    if not match:
        return {}
    day, clock = match.group(1), match.group(2)
    return {"started_at": f"{day[:4]}-{day[4:6]}-{day[6:]}T{clock[:2]}:{clock[2:4]}:{clock[4:]}",
            "mode": match.group(4), "part": int(match.group(3) or 1)}


def _sessions(rows):
    found = {}
    for row in rows:
        sid = row.get("session", BOOT)
        item = found.setdefault(sid, {"id": sid, "program": None, "map_id": None, "address": None, "runs": 0,
                                      "started_at": None, "ended_at": None, "outcome": None, "errors": 0, "events": 0})
        item["events"] += 1
        data = row.get("data") or {}
        if row.get("ev") == "event":
            if row.get("name") == EV_LOAD:
                item["program"], item["map_id"], item["address"] = data.get("program"), data.get("map_id"), data.get("address")
            elif row.get("name") == EV_START:
                item["runs"] += 1
                item["started_at"] = item["started_at"] or row["t"]
                item["program"] = item["program"] or data.get("program")
                item["map_id"] = item["map_id"] or data.get("map_id")
            elif row.get("name") == EV_STOP:
                item["ended_at"], item["outcome"] = row["t"], data.get("phase")
        if row.get("level") == "error" or row.get("ok") is False and row.get("ev") == "end":
            item["errors"] += 1
    return list(found.values())


def files(directory):
    rows = []
    try:
        paths = sorted(Path(directory).glob("*.jsonl"), reverse=True)
    except OSError:
        return []
    for path in paths:
        if not valid_name(path.name):
            continue
        try:
            events = _load(path)
            rows.append({"name": path.name, **describe(path.name), "size": path.stat().st_size, "events": len(events),
                         "last_t": events[-1]["t"] if events else None, "sessions": _sessions(events)})
        except OSError:
            continue
    return rows


def events(directory, name, session_id=None, after=0, limit=3000):
    rows = _load(Path(directory) / name)
    if session_id:
        rows = [row for row in rows if row.get("session", BOOT) == session_id]
    rows = [row for row in rows if row.get("seq", 0) > after]
    return rows[:limit]


def download(directory, name, session_id=None):
    return [row for row in _load(Path(directory) / name) if not session_id or row.get("session", BOOT) == session_id]


# Breakdown tables.

def _spans(rows):
    spans, requests = {}, []
    for row in rows:
        kind = row.get("ev")
        if kind == "begin":
            spans[row["id"]] = {"id": row["id"], "name": row.get("name"), "cat": row.get("cat"), "parent": row.get("parent"),
                                "th": row.get("th"), "t": row["t"], "b": row["m"], "e": None, "dur_ms": 0.0, "ok": None,
                                "err": None, "http": [], "data": dict(row.get("data") or {})}
        elif kind == "end":
            span = spans.get(row["id"])
            if span:
                span.update(e=row["m"], dur_ms=row.get("dur_ms") or 0.0, ok=row.get("ok"), err=row.get("err"),
                            data={**span["data"], **(row.get("data") or {})})
        elif kind == "http":
            requests.append(row)
    for row in requests:
        span = spans.get(row.get("span"))
        if span is not None:
            span["http"].append(row)
    return [span for span in spans.values() if span["e"] is not None]


def _inside(spans, start, end):
    return [span for span in spans if start <= span["b"] and span["e"] <= end]


def _breakdown(spans, start, end, columns, thread=None):
    inside = _inside(spans, start, end)
    # Work on other threads (the background settle check) overlaps the station's own steps, so it is
    # reported next to the row instead of being added to it. The station itself is only a container.
    parallel = [span for span in inside if thread and span["th"] != thread]
    serial = [span for span in inside if (not thread or span["th"] == thread) and span["name"] != STATION]
    # Only steps at the top of the window are summed. A step nested inside another one is already part
    # of its parent's duration, for example a checkpoint written during the trip.
    ids = {span["id"] for span in serial}
    top = [span for span in serial if span["parent"] not in ids]
    steps, used = [], set()
    for key, label, names in columns:
        mine = [span for span in top if span["name"] in names]
        used.update(span["id"] for span in mine)
        # A step stopped on purpose has ok=None; it neither passes nor fails the step.
        checked = [s["ok"] for s in mine if s["ok"] is not None]
        steps.append({"key": key, "name": label, "ms": round(sum(s["dur_ms"] for s in mine), 1), "n": len(mine),
                      "ok": all(checked) if checked else None,
                      "err": next((s["err"] for s in mine if s["err"]), None),
                      "http": [{"step": key, "name": h["name"], "ms": h["dur_ms"], "ok": h["ok"], "err": h.get("err")}
                               for s in mine for h in s["http"]]})
    other = [span for span in top if span["id"] not in used]
    used.update(span["id"] for span in other)
    total = (end - start) * 1000
    steps.append({"key": "other", "name": "其他", "ms": round(sum(s["dur_ms"] for s in other), 1), "n": len(other), "ok": None,
                  "err": next((s["err"] for s in other if s["err"]), None),
                  "http": [{"step": "other", "name": h["name"], "ms": h["dur_ms"], "ok": h["ok"], "err": h.get("err")}
                           for s in other for h in s["http"]]})
    steps.append({"key": "unassigned", "name": "未归类", "ms": max(0.0, round(total - sum(s["ms"] for s in steps), 1)),
                  "n": 0, "ok": None, "err": None, "http": []})
    flagged = sorted((s for s in inside if s["name"] in INTERRUPTS), key=lambda s: s["b"])
    slowest = max((s for s in steps if s["key"] != "unassigned" and s["ms"] > 0), key=lambda s: s["ms"], default=None)
    return {"total_ms": round(total, 1), "steps": steps,
            "parallel": [{"name": s["name"], "ms": s["dur_ms"], "ok": s["ok"], "err": s["err"], "th": s["th"]} for s in parallel],
            "interrupted": [s["name"] for s in flagged],
            "slowest": {"name": slowest["name"], "ms": slowest["ms"]} if slowest else None}


def _label(span):
    data = span["data"]
    index = data.get("index")
    prefix = f"第 {index} 站" if isinstance(index, int) and index > 0 else "站点"
    return " · ".join(part for part in (prefix, data.get("point")) if part)


def transitions(rows):
    """One row per station: from the previous station's last word to this station's first word."""
    spans = _spans(rows)
    stations = [span for span in spans if span["name"] == STATION]
    starts = [row["m"] for row in rows if row.get("ev") == "event" and row.get("name") == EV_START]
    start = starts[0] if starts else min((span["b"] for span in spans), default=None)
    results, previous = [], None
    for station in stations:
        # A worker restarted after a pause: the wait before it is the operator's, not the robot's.
        resumed = [m for m in starts if start is not None and start < m <= station["b"]]
        if resumed:
            start = resumed[-1]
        inner = _inside(spans, station["b"], station["e"])
        wait = next((s for s in inner if s["name"] == WAIT_START), None)
        end = wait["e"] if wait else next((s["e"] for s in inner if s["name"] in (ACTIONS, PART)), station["e"])
        if start is not None:
            results.append({"from": "继续播放" if resumed else (_label(previous) if previous else "开始播放"),
                            "to": _label(station), "at": station["t"], "journey": bool(station["data"].get("journey")),
                            **_breakdown(spans, start, end, TRANSITION_COLUMNS, station["th"])})
        spoken = [s for s in inner if s["name"] == SPEAKING]
        parts = [s for s in inner if s["name"] == PART]
        start = spoken[-1]["e"] if spoken else parts[-1]["e"] if parts else station["e"]
        previous = station
    return results


def gaps(rows):
    """Within each station: from one paragraph's last word to the next paragraph's first word."""
    spans = _spans(rows)
    results = []
    for part in [span for span in spans if span["name"] == PART and span["parent"]]:
        inner = _inside(spans, part["b"], part["e"])
        spoken = [s for s in inner if s["name"] == SPEAKING]
        if not spoken:
            continue
        station = next((s for s in spans if s["id"] == part["parent"]), None)
        following = [s for s in spans if s["name"] == PART and s["parent"] == part["parent"] and s["b"] > part["b"]]
        following.sort(key=lambda s: s["b"])
        if not following:
            continue
        nxt = following[0]
        wait = next((s for s in _inside(spans, nxt["b"], nxt["e"]) if s["name"] == WAIT_START), None)
        end = wait["e"] if wait else nxt["e"]
        results.append({"station": _label(station) if station else "", "from_part": part["data"].get("index"),
                        "to_part": nxt["data"].get("index"), "at": part["t"],
                        **_breakdown(spans, spoken[-1]["e"], end, GAP_COLUMNS, part["th"])})
    return results


def summary(directory, name, session_id=None):
    rows = download(directory, name, session_id)
    return {"transitions": transitions(rows), "gaps": gaps(rows)}
