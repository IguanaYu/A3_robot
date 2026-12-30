"""Per-show speech context. Commands use the same dispatch lock and player as the web UI."""
from collections import deque
from threading import Event

from deepseek_client import ChatFallback, DeepSeekError
from lingxin_kb import KnowledgeError
from navigation import NavigationError
from tour_intent import Intent, classify, key, page_passage, passages
import runlog


class TourDialogue:
    def __init__(self, tour):
        self.tour = tour
        self.turn = 0
        self.reset()

    def invalidate(self):
        """Invalidate pending replies on operator takeover, not on automatic checkpoints."""
        self.turn += 1
        self.pending_narration = None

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
            # Bind only the first confirmed line to the command that started it.
            if self.pending_narration is not None:
                self.pending_narration["narration"] = {
                    "station": cursor.index, "part": part, "text": live.station.plan.parts[part].text,
                    "single": bool(live.single)}
                self.pending_narration = None

    def label(self, ref):
        if not ref:
            return ""
        try:
            s, p = self.tour.screens.catalog.resolve(ref)
            return f"{s.name} · {p.name}"
        except NavigationError:
            return "页面配置已变化"

    def _chat_context(self, live, source):
        """Copy public display data before pausing. Never serialize a binding or a whole stop."""
        cursor = live.cursor
        context = {
            "站点": live.station.point.name,
            "模式": "插播" if live.single else "主线",
            "提问时状态": {"playing": "播放中", "paused": "已暂停", "waiting": "等待继续"}.get(live.phase, "未播放"),
            "讲解进度": f"第{cursor.part+1}段" if cursor.part is not None else "前往站点途中",
        }
        if not cursor.extra:
            context["站次"] = cursor.index + 1
        if not self.current:
            context["当前画面"] = "暂无画面记录"
            return context
        try:
            screen, page = self.tour.screens.catalog.resolve(self.current)
        except NavigationError:
            context["当前画面"] = "画面配置已变动，暂不确定"
            return context
        context["当前画面"] = {
            "屏幕": screen.name, "页面": page.name, "页码": page.number,
            "状态": "离线模拟" if source == "offline" else self.screens[screen.id]["state"],
        }
        if screen.point:
            context["当前画面"]["屏幕位置"] = screen.point
        try:
            group = page_passage(live, self.current)
        except NavigationError:
            return context  # Multiple visits with different scripts and no matching cursor.
        if group:
            parts = live.program.stops[group.station].plan.parts
            # Keep the cursor paragraph in the excerpt even on a very long page.
            indices = list(range(group.first, group.end))
            if cursor.index == group.station and cursor.part in indices:
                indices.sort(key=lambda n: abs(n - cursor.part))
            excerpt, remaining = {}, 600
            for n in indices:
                line = parts[n].text.strip()
                if line and n not in live.skipped_parts.get(group.station, ()):
                    excerpt[n] = line[:remaining]
                    remaining -= len(excerpt[n])
                    if not remaining or len(excerpt) == 8:
                        break
            if excerpt:
                context["本页讲稿摘录"] = [excerpt[n] for n in sorted(excerpt)]
        return context

    def status(self):
        return {
            "screen": self.label(self.current), "topic": self.label(self.topic),
            "screens": [{"label": self.label(row["ref"]), **row} for row in self.screens.values()],
            "history": [{"station": p.station, "first": p.first, "end": p.end, "part": n,
                         "single": single, "label": self.label(p.ref)} for p, n, single in list(self.entries)[-12:]],
            "turns": [dict(t) for t in self.turns],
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

    def _apply(self, intent, heard, detail):
        tour, action = self.tour, intent.action
        live = tour.live
        cursor = live.cursor
        if action in {"pause", "cancel", "stop"}:
            return {"pause": "已暂停，可以继续提问。", "cancel": "节目已暂停，不会自动重发导航。", "stop": "本场节目已结束。"}[action]
        if action == "clarify":
            return intent.message
        if action == "question":
            detail.update(origin="本地固定提示", deepseek="未调用 · 问答未开启")
            return "讲解已暂停。可以说“继续”、问“这页讲了什么”，或指定要回看的页面。"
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
        if action in {"page_number", "screen_info", "page_count"}:
            screen, page = tour.screens.catalog.resolve(intent.ref)
            detail["origin"] = f"切页记录 · {screen.name} · {page.name}"
            detail["page_number"] = page.number
            if action == "screen_info":
                name = f"{screen.point}「{screen.name}」" if screen.point and screen.point != screen.name else screen.name
                return f"当前是{name}，第{page.number}页「{page.name}」。"
            if action == "page_count":
                detail["origin"] = f"屏幕目录 · {screen.name}"
                return f"{screen.name}共有{len(screen.pages)}页。"
            return f"当前是第{page.number}页。"
        if action == "show":
            label = tour.screens.catalog.send(intent.ref)
            detail["screen_result"] = label
            detail["page_number"] = tour.screens.catalog.resolve(intent.ref)[1].number
            self.note_display(intent.ref, "已发送，画面未核实", browsing=True,
                              other=tour.active and self.current and self.current.screen != intent.ref.screen)
            return "正在切换页面。"
        item = intent.passage
        if action in {"ask", "page_question"}:
            detail["origin"] = "本地提示"
            self.topic, self.topic_group = intent.ref, item
            label = self.label(intent.ref)
            if not item:
                return f"{label}，这页没有配置讲稿。"
            if any(w in key(heard) for w in ("哪年", "几个", "多少", "为什么", "何时", "哪些企业")):
                return f"正在讨论{label}，暂时无法从讲稿确认这项资料。"
            parts = live.program.stops[item.station].plan.parts
            said = self.heard_parts(item)
            n = said[-1] if said else next((n for n in range(item.first, item.end) if parts[n].text), None)
            reason = "最近开讲" if said else "本页首段文字"
            if action == "page_question":
                # When offline, prefer a line containing words from the question.
                words = key(heard)
                pairs = {words[i:i+2] for i in range(len(words)-1)}
                best = 0
                for index in range(item.first, item.end):
                    if index in live.skipped_parts.get(item.station, ()):
                        continue
                    line = key(parts[index].text)
                    score = sum(pair in line for pair in pairs)
                    if score > best:
                        best, n, reason = score, index, "匹配提问关键词"
            excerpt = parts[n].text if n is not None else ""
            if excerpt:
                detail["origin"] = f"第 {item.station+1} 站 · 第 {n+1} 段（{reason}）"
                if len(excerpt) > 100:
                    detail["origin"] += " · 摘取前 100 字"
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

    def handle(self, text, session_id, *, abort=None, chat=None, knowledge=None, knowledge_abort=None,
               interrupt=None, send=None, available=None, source="offline"):
        """Shared entry for an authorized SDK event or a local-only simulation.
        Never join the player or call an external model with dispatch held.
        """
        with runlog.span("dialogue", runlog.DIALOGUE, heard=text[:60], source=source) as log:
            return self._handle(text, session_id, log, abort=abort, chat=chat, knowledge=knowledge,
                                knowledge_abort=knowledge_abort, interrupt=interrupt, send=send,
                                available=available, source=source)

    def _handle(self, text, session_id, log, *, abort=None, chat=None, knowledge=None, knowledge_abort=None,
                interrupt=None, send=None, available=None, source="offline"):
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
            detail = dict(id=turn, heard=text[:240], source=source, station=live.cursor.index,
                          point=live.station.point.name, part=live.cursor.part, single=bool(live.single),
                          main_station=live.main.index, main_part=live.main.part,
                          screen=self.label(self.current), previous_topic=self.label(self.topic),
                          deepseek="未调用", origin="本地规则", delivery="none")
            try:
                intent = classify(text, live, tour.screens.catalog, self, detail)
            except NavigationError as exc:
                intent = Intent("clarify", message=str(exc))
            action = intent.action
            detail.update(action=action, target=self.label(intent.ref), topic=self.label(self.topic))
            log.update(action=action, target=self.label(intent.ref), point=live.station.point.name,
                       part=None if live.cursor.part is None else live.cursor.part + 1)
            use_chat = chat is not None and action in {"question", "page_question"}
            use_knowledge = use_chat and knowledge is not None
            context = self._chat_context(live, source) if use_chat else None
            if intent.passage:
                p = intent.passage
                detail["passage"] = dict(station=p.station, first=p.first, end=p.end)
            other = (action == "show" and tour.active and self.current and
                     intent.ref.screen != self.current.screen and not tour.pending)
            if action in {"resume", "main"} and tour.active and not tour.pending and not (
                    action == "main" and live.single):
                detail.update(reply="节目正在播放。", effect="保持播放")
                self.turns.append(detail)
                return detail
            if action == "stop":
                tour.control("stop", spoken=True)
            elif tour.active and not other and not tour.pending:
                tour.control("pause", spoken=True)
            if action in {"cancel", "stop"}:
                self.paused_trip = None
            worker = tour.thread if tour.pending else None

        def stale():
            # A knowledge toggle cancels only model questions from the previous opt-in.
            return (self.turn != turn or abort.is_set() or tour.live.id != session_id
                    or (use_knowledge and knowledge_abort is not None and knowledge_abort.is_set()))

        def record(reply):
            # Called under the dispatch lock before a newly started player can report speech.
            detail.update(reply=reply, topic=self.label(self.topic))
            self.turns.append(detail)
            if tour.active or other:
                detail["effect"] = reply
                if not other:
                    detail.update(delivery="playback", origin="节目讲稿")
                    self.pending_narration = detail
            else:
                detail["effect"] = {"paused": "主线已暂停" if not tour.live.single else "插播已暂停",
                                    "waiting": "等待继续", "ended": "节目已结束"}.get(tour.live.phase, reply)
                if send:
                    detail["delivery"] = "failed"
                    if send(reply) is not False:
                        detail["delivery"] = "sent"
                    else:
                        detail["delivery"] = "cancelled"
                else:
                    detail["delivery"] = "simulated"
            log.update(reply=str(reply)[:80], deepseek=detail["deepseek"], delivery=detail["delivery"],
                       origin=detail["origin"], knowledge=detail.get("knowledge"))
            return dict(detail)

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
            if not use_chat:
                try:
                    reply = self._apply(intent, text, detail)
                except NavigationError as exc:
                    detail["origin"] = "本地提示"
                    reply = str(exc)
                return record(reply)
            if action == "page_question":
                self.topic, self.topic_group = intent.ref, intent.passage
            version = tour.live.version

        if use_knowledge:
            try:
                hits = knowledge(text)
                if hits:
                    context["知识库资料"] = hits
                    detail["knowledge"] = f"已检索 · 命中 {len(hits)} 条"
                else:
                    context["知识库状态"] = "没有查到相关资料"
                    detail["knowledge"] = "已检索 · 没有相关资料"
            except KnowledgeError as exc:
                context["知识库状态"] = "知识库暂时连不上"
                detail["knowledge"] = f"检索失败 · {exc}"
            # A newer utterance or operator action may have superseded this slow lookup.
            with tour.lock:
                if stale() or tour.live.version != version:
                    return None

        detail["origin"] = "本地固定提示"
        try:
            reply = chat(text, context=context)
            if isinstance(reply, ChatFallback):
                detail["deepseek"], reply = reply.status, reply.text
            else:
                detail.update(deepseek="已调用 · 已返回回答", origin="DeepSeek", model_context=context)
        except DeepSeekError:
            detail["deepseek"] = "调用失败 · 已使用本地提示"
            reply = None
        with tour.lock:
            if stale() or tour.live.version != version:
                return None
            if reply is None and action == "page_question":
                detail["deepseek"] = "调用失败 · 已改用本页讲稿"
                reply = self._apply(intent, text, detail)
            return record(reply or "暂时没能回答，请稍后再问。")
