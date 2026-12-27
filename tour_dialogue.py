"""Per-show speech context. Commands use the same dispatch lock and player as the web UI."""
from collections import deque
from threading import Event

from deepseek_client import DeepSeekError
from navigation import NavigationError
from tour_intent import Intent, classify, key, passages


class TourDialogue:
    def __init__(self, tour):
        self.tour = tour
        self.turn = 0
        self.reset()

    def invalidate(self):
        """Invalidate pending replies on operator takeover, not on automatic checkpoints."""
        self.turn += 1

    def reset(self):
        self.screens = {}
        self.entries = deque(maxlen=128)
        self.current = None
        self.browsing = False
        self.clear_conversation()
        self.paused_trip = None

    @property
    def recent(self):
        return [group for group, _, _ in self.entries]

    def heard_parts(self, group):
        return [n for g, n, _ in self.entries if g == group]

    def clear_conversation(self):
        self.invalidate()
        self.topic = self.current
        self.topic_group = None
        self.turns = deque(maxlen=8)

    def paused(self, live):
        if live.cursor.part is None:
            self.paused_trip = (live.id, live.cursor.index, live.station.point.id, bool(live.single))

    def displayed(self, ref, state):
        with self.tour.lock:
            self.note_display(ref, state)

    def note_display(self, ref, state, *, browsing=False, other=False):
        self.screens[ref.screen] = {"ref": ref, "state": state}
        if not other:
            self.current = ref
            self.browsing = browsing

    def spoken(self, part):
        """Only audio start/end evidence reaches here, never the earlier checkpoint."""
        with self.tour.lock:
            live = self.tour.live
            cursor = live.cursor
            if cursor.extra or cursor.part != part:
                return
            item = next(p for p in passages(live)
                        if p.station == cursor.index and p.first <= part < p.end)
            self.entries.append((item, part, bool(live.single)))
            self.topic, self.topic_group = item.ref, item
            self.browsing = False

    def label(self, ref):
        if not ref:
            return ""
        try:
            s, p = self.tour.screens.catalog.resolve(ref)
            return f"{s.name} · {p.name}"
        except NavigationError:
            return "页面配置已变化"

    def status(self):
        return {
            "screen": self.label(self.current), "topic": self.label(self.topic),
            "screens": [{"label": self.label(row["ref"]), **row} for row in self.screens.values()],
            "history": [{"station": p.station, "first": p.first, "end": p.end, "part": n,
                         "single": single, "label": self.label(p.ref)} for p, n, single in list(self.entries)[-12:]],
            "turns": list(self.turns),
        }

    def _play(self, action, index=None, part=None):
        tour, live = self.tour, self.tour.live
        target = live.transition(action, index=index, part=part)
        point = target.station.point
        traveling = target.cursor.part is None
        # Only resuming the interrupted leg can authorize travel. Approval of
        # a different station is a web operation, never inferred from a phrase.
        original = (live.id, target.cursor.index, point.id, bool(target.single))
        if traveling and self.paused_trip != original:
            raise NavigationError("需要出发，请工作人员在播放台确认。")
        if not traveling and (not tour.anchor or tour.anchor[0] != point):
            raise NavigationError(f"需要前往{point.name}，请工作人员在播放台确认。")
        tour.control(action, index=index, part=part, spoken=True, require_anchor=not traveling)
        self.paused_trip = None
        self.browsing = False

    def _apply(self, intent, heard):
        tour, action = self.tour, intent.action
        live = tour.live
        cursor = live.cursor
        if action in {"pause", "cancel", "stop"}:
            return {"pause": "已暂停，可以继续提问。", "cancel": "节目已暂停，不会自动重发导航。", "stop": "本场节目已结束。"}[action]
        if action == "clarify":
            return intent.message
        if action in {"resume", "main"}:
            if live.phase not in {"paused", "waiting"}:
                raise NavigationError("当前没有暂停的讲解。")
            self._play("resume_main" if action == "main" and live.single else "resume")
            return "继续原节目" if not tour.live.single else "继续插播"
        if action in {"next_part", "prev_part", "repeat"}:
            if cursor.part is None or live.phase != "paused":
                raise NavigationError("当前没有正在讲解的到站段落。")
            n = cursor.part
            if action != "repeat":
                step = 1 if action == "next_part" else -1
                end = cursor.end_part or len(live.station.plan.parts)
                skipped = live.skipped_parts.get(cursor.index, ())
                n += step
                while n in skipped:
                    n += step
                if cursor.only_part or not cursor.first_part <= n < end:
                    raise NavigationError("已到本次讲解的边界，请说“继续”或指定页面。")
            self._play("play_from", index=n)
            return f"播放第 {n+1} 段"
        if action == "show":
            label = tour.screens.catalog.send(intent.ref)
            self.note_display(intent.ref, "已发送，画面未核实", browsing=True,
                              other=tour.active and self.current and self.current.screen != intent.ref.screen)
            return f"已发送切页请求，{label}。{intent.message}"
        item = intent.passage
        if action == "ask":
            self.topic, self.topic_group = intent.ref, item
            label = self.label(intent.ref)
            if not item:
                return f"{label}，这页没有配置讲稿。"
            if any(w in key(heard) for w in ("哪年", "几个", "多少", "为什么", "何时", "哪些企业")):
                return f"正在讨论{label}，还没有接入展项知识库，暂时查不到这项资料。"
            parts = live.program.stops[item.station].plan.parts
            said = self.heard_parts(item)
            excerpt = parts[said[-1]].text if said else next(
                (p.text for p in parts[item.first:item.end] if p.text), "")
            return f"{label}。{excerpt[:100]}" if excerpt else f"{label}，这页没有文字讲稿。"
        if action == "page":
            self._play("play_page", item.station, item.first)
            return f"临时重讲{self.label(intent.ref)}，第 {item.first+1} 至 {item.end} 段"
        if action == "start":
            first = next((n for n in range(item.first, item.end)
                          if n not in live.skipped_parts.get(item.station, ())), None)
            if first is None:
                raise NavigationError("这一页的讲稿已全部跳过。")
            self._play("start_part", item.station, first)
            return f"从第 {first+1} 段继续主线"
        raise NavigationError("请说出要执行的操作。")

    def handle(self, text, session_id, *, abort=None, chat=None, interrupt=None, send=None,
               available=None, source="offline"):
        """Shared entry for an authorized SDK event or a local-only simulation.
        Never join the player or call an external model with dispatch held.
        """
        tour = self.tour
        abort = abort or Event()
        with tour.lock:
            live = tour.live
            if not live or live.id != session_id or abort.is_set():
                raise NavigationError("场次已更换，请重新核对。")
            if live.phase in {"ended", "finished", "ready", "error"} and not tour.active:
                raise NavigationError("请工作人员先在播放台启动或恢复节目。")
            if available and not tour.active:
                available()
            if tour.pending and tour.pending.phase != "paused":
                raise NavigationError("正在切换节目，请稍后再试。")
            self.invalidate()
            turn = self.turn
            try:
                intent = classify(text, live, tour.screens.catalog, self)
            except NavigationError as exc:
                intent = Intent("clarify", message=str(exc))
            action = intent.action
            other = (action == "show" and tour.active and self.current and
                     intent.ref.screen != self.current.screen and not tour.pending)
            if action in {"resume", "main"} and tour.active and not tour.pending and not (
                    action == "main" and live.single):
                return {"action": action, "reply": "节目正在播放。"}
            if action == "stop":
                tour.control("stop", spoken=True)
            elif tour.active and not other and not tour.pending:
                tour.control("pause", spoken=True)
            if action in {"cancel", "stop"}:
                self.paused_trip = None
            worker = tour.thread if tour.pending else None

        def stale():
            return self.turn != turn or abort.is_set() or tour.live.id != session_id

        if interrupt and not other:
            interrupt()
        if worker:
            worker.join(timeout=30)
        with tour.lock:
            if stale():
                return None
            if tour.pending or tour.live.phase == "error":
                raise NavigationError("停止结果未确认，请工作人员核对。")
            if not tour.active and available:
                available()
            if action == "question":
                reply = None
            else:
                try:
                    reply = self._apply(intent, text)
                except NavigationError as exc:
                    reply = str(exc)
            version = tour.live.version

        if reply is None:
            if chat:
                try:
                    reply = chat(text)
                except DeepSeekError:
                    reply = "暂时没能回答，请稍后再问。"
            else:
                reply = "讲解已暂停。可以说“继续”、问“这页讲了什么”，或指定要回看的页面。"
        with tour.lock:
            if stale() or (action == "question" and tour.live.version != version):
                return None
            result = dict(heard=text[:160], action=action, reply=reply, source=source,
                          target=self.label(intent.ref), topic=self.label(self.topic))
            self.turns.append(result)
            # New narration itself is the acknowledgement. Do not speak over it.
            if send and not tour.active and not other:
                send(reply)
            return result
