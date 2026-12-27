"""Deterministic spoken commands. Only catalogue and loaded-show references can be selected."""
import re
from dataclasses import dataclass

from navigation import NavigationError
from screens import Binding
from voice import point_key


@dataclass(frozen=True)
class Passage:
    station: int
    first: int
    end: int
    ref: Binding | None


@dataclass(frozen=True)
class Intent:
    action: str
    ref: Binding | None = None
    passage: Passage | None = None
    message: str = ""


def passages(live):
    """An occurrence of a page is local to a stop, not just a page ID."""
    for i, stop in enumerate(live.program.stops):
        parts = stop.plan.parts
        n = 0
        while n < len(parts):
            first, ref = n, parts[n].display
            n += 1
            while ref and n < len(parts) and parts[n].display == ref:
                n += 1
            yield Passage(i, first, n, ref)


def key(text):
    return re.sub(r"[，。！？、,.!?\s「」“”‘’]", "", point_key(text)).replace("专精特精", "专精特新")


def names(item):
    return [k for name in [item.name, *re.split(r"[,，、/;；|]", item.alias)] if (k := key(name))]


def mentions(text, item):
    # The alias '1号屏' must not resolve an unknown '11号屏'.
    return any(re.search((r"(?<!\d)" if n[0].isdigit() else "") + re.escape(n) +
                         (r"(?!\d)" if n[-1].isdigit() else ""), text) for n in names(item))


BASIC = {
    "pause": {"暂停", "暂停节目", "先暂停", "先停", "停下", "停下来", "停", "停止", "等一下", "等一等",
              "暂停讲解", "停止讲解", "等会儿", "先别讲了", "等下", "暂停一下", "先停一下", "停一下", "先停下"},
    "cancel": {"取消导航", "取消带路", "停止导航", "别走了"},
    "stop": {"结束节目", "结束导览", "结束本场"},
    "resume": {"继续", "继续讲", "继续播放", "继续讲解", "接着讲", "接着说", "往下讲", "继续说", "恢复播放",
               "继续插播", "继续刚才的插播", "继续刚才插播的部分", "接着往下讲"},
    "main": {"继续原节目", "继续主线", "回到主线", "继续原来的讲解", "继续原来的节目", "回到原来的节目",
             "回到原节目", "继续刚才的节目", "继续刚才的讲解", "继续原来的导览", "返回主线", "继续节目"},
    "next_part": {"下一段", "下段", "讲下一段", "跳到下一段", "跳过这段", "跳过本段", "这段先跳过讲下一段"},
    "prev_part": {"上一段", "上段", "讲上一段", "返回上一段", "回到上一段", "回到上一段再讲一遍"},
    "repeat": {"重讲", "重讲本段", "重讲这段", "重复这段", "再讲一遍", "再说一遍", "再讲一次", "重复一遍",
               "这段再讲一遍", "这一段再讲一遍", "再讲一遍这段", "重新讲这一段", "重播本段", "重播这段"},
}
COMMANDS = {key(phrase): action for action, phrases in BASIC.items() for phrase in phrases}


def classify(text, live, catalog, memory):
    phrase = re.sub(r"^(?:好了|好的|好|行了|麻烦你|请你|请|能不能|可以帮我|帮我|我想|给我)+", "", key(text))
    phrase = re.sub(r"(?:好吗|吧|谢谢你|谢谢|可以吗)$", "", phrase)
    if phrase in COMMANDS:
        return Intent(COMMANDS[phrase])
    if re.search(r"不要|别切|别翻|别去|不想|不去|不讲|不看|别讲|别动|别播|不切|不是|或者|还是说|然后|并且", phrase):
        return Intent("clarify", message="请一次说一个操作，例如“看看上一页”。")
    if re.match(r"(?:去|带我|前往|导航到|上1站|下1站|跳站)", phrase):
        return Intent("clarify", message="更改行程请工作人员在播放台选站确认。")

    delta = -1 if re.search("上1页|前1页|上页|前页", phrase) else 1 if re.search("下1页|后1页|下页", phrase) else 0
    historical = bool(re.search("刚才|之前|前面讲|上次|刚刚|讲过", phrase))
    this_page = bool(re.search("这页|这1页|这个页|本页|当前页|现在.*页|这块屏|当前画面|这张", phrase))
    by_topic = bool(re.match("^(?:把|给我|再讲1遍|重讲|讲讲|看看|切到|切回|回到|介绍1下)?(?:它|那家|那个|那页|那1页|该企业|那块屏)", phrase)) and not this_page
    view = bool(re.search(r"^看|看看|看1下|看1眼|看上|看下|只看|想看|要看|切到|切回|切换到|调出|调到|只切|换到|翻到|打开|展示|显示|回到|第\d+页$", phrase))
    start = bool(re.search("往下讲|接着讲|开始讲|开始播放|继续播放|开始往下|从这.*讲", phrase))
    replay = bool(re.search(r"重讲|再讲|讲1遍|讲讲|重播|复述|重复讲|重新讲|介绍1下|^讲|再说1遍|再介绍", phrase))
    ask = bool(re.search("什么|多少|哪年|哪家|哪1年|为什么|怎么|如何|谁|了吗|哪些|几个|吗$|呢$|哪1页", phrase))
    if ask:
        action = "ask"
    elif start:
        action = "start"
    elif replay:
        action = "page"
    elif view or historical or (delta and memory.browsing):
        action = "show"
    elif delta:
        action = "start"
    else:
        action = "ask"

    screens = [s for s in catalog.screens if mentions(phrase, s)]
    if len(screens) > 1:
        raise NavigationError("请说出一块屏幕的完整名称。")
    if not screens and re.search(r"\d+号屏", phrase):
        raise NavigationError("没有找到这块屏，请核对屏幕名称或别名。")
    screen = screens[0] if screens else None
    current = memory.current
    if screen:
        current = memory.screens.get(screen.id, {}).get("ref")
    groups = list(passages(live))
    history = [p for p in memory.recent if p.ref and (not screen or p.ref.screen == screen.id)]
    hits = []
    page_number = re.search(r"第(\d+)页", phrase)
    for s in screens or catalog.screens:
        for p in s.pages:
            ref = p.binding(s)
            if page_number:
                if p.number == int(page_number[1]):
                    hits.append(ref)
            elif mentions(phrase, p):
                hits.append(ref)
    if page_number and not hits:
        raise NavigationError("没有找到这个页码。")
    if len(hits) > 1:
        raise NavigationError("有多个同名页面，请说出屏幕和页面的完整名称。")

    occurrence = None
    ref = hits[0] if hits else None
    if historical and not ref:
        # Match an explicit term against actually narrated pages, never the full future programme.
        term = re.sub(r"刚刚|刚才|之前|前面|上次|提到|介绍|讲过|讲的|说过|说的|那个|那家|那1页|那页|"
                      r"的|再讲1遍|再讲|重讲|讲讲|回到|看1下|看看|切到|切回|把|请|给我|企业叫什么|是什么|"
                      r"讲了什么|叫什么|那块屏幕|那块屏|第1次|上1页|前1页|讲1遍|看1眼|再把", "", phrase)
        matching = []
        if len(term) >= 2:
            for item in history:
                parts = live.program.stops[item.station].plan.parts
                if any(term in key(parts[n].text) for n in memory.heard_parts(item)):
                    matching.append(item)
        if matching:
            occurrence = matching[0] if "第1次" in phrase else matching[-1]
        elif len(term) >= 2 and not delta and action in {"page", "show", "start"}:
            raise NavigationError("没找到对应的讲解记录，请说出页面名称。")
        else:
            previous = delta < 0 or "之前" in phrase or "上次" in phrase or "前面" in phrase
            occurrence = next((item for item in reversed(history)
                               if not previous or item.ref != current), None)
        if not occurrence:
            raise NavigationError("没有找到此前讲过的页面。")
        ref = occurrence.ref
    elif delta:
        if not current:
            raise NavigationError("还没有可供翻页的画面，请指定屏幕和页面。")
        s, p = catalog.resolve(current)
        n = s.pages.index(p) + delta
        if not 0 <= n < len(s.pages):
            raise NavigationError("已经是这块屏的第一页了。" if delta < 0 else "已经是这块屏的最后一页了。")
        ref = s.pages[n].binding(s)
    elif not ref and by_topic and not screen:
        ref, occurrence = memory.topic, memory.topic_group
    elif not ref and (this_page or (screen and action == "ask")):
        ref = current

    if ref is None:
        if this_page or view or replay or start or screen or by_topic or "页" in phrase:
            return Intent("clarify", message="请说出要看的屏幕或页面名称。")
        return Intent("question")
    catalog.resolve(ref)
    options = [g for g in groups if g.ref == ref]
    if historical:
        old = [p for p in history if p.ref == ref]
        if not old:
            raise NavigationError("这页还没有讲过。")
        occurrence = occurrence or (old[0] if "第1次" in phrase else old[-1])
    if not occurrence:
        local = [g for g in options if g.station == live.cursor.index]
        here = next((g for g in local if live.cursor.part is not None and
                     g.first <= live.cursor.part < g.end), None)
        choices = local or options
        occurrence = here or (choices[0] if len(choices) == 1 else None)
        if not occurrence and choices and action != "show":
            raise NavigationError("这页有多组讲稿，请指定站次，或说“刚才讲过的那页”。")
    if action in {"page", "start"} and not occurrence:
        return Intent("show", ref, message="这页没有配置讲稿。")
    if action == "start" and delta and occurrence.station != live.cursor.index:
        raise NavigationError("已经到本站的讲解边界，您可以说“只看下一页”。")
    return Intent(action, ref, occurrence)
