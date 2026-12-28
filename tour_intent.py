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


def page_passage(live, ref):
    """Prefer the exact visit at the cursor. Never guess between repeated visits."""
    options = [g for g in passages(live) if g.ref == ref]
    local = [g for g in options if g.station == live.cursor.index]
    if live.cursor.part is not None:
        for group in local:
            if group.first <= live.cursor.part < group.end:
                return group
    choices = local or options
    if len(choices) > 1:
        raise NavigationError("这页有多组讲稿，请指定站次，或说“刚才讲过的那页”。")
    return choices[0] if choices else None


# point_key converts 一 to 1 before these expressions run.
CURRENT = re.compile(
    r"(?:这(?:1?[个块张面台])?|本|该|当前的?|现在的?|目前的?)"
    r"(?:1?页(?:面)?|屏(?:幕)?|大屏幕?|画面|界面|张)|"
    r"^(?:屏幕|大屏幕?|画面|页面)(?:上面?|里|中|内容|信息|显示)|"
    r"(?:当前|现在|目前|这里)(?:正?在)?(?:讲|展示|显示|介绍|说)(?:解|的|了|到)?(?:是)?(?:什么|啥|哪里|哪儿|哪了)"
)
SCREEN_INFO = re.compile(
    r"(?:哪(?:1?[个块台面])?|几号|什么)(?:大?屏(?:幕)?|页面|画面)(?:了|呀|啊|呢|吗)?$|"
    r"(?:屏幕|画面|页面)(?:上|里)?(?:现在|当前)?(?:显示|展示)(?:的)?(?:是)?(?:什么|啥)[呀啊呢吗]?$|"
    r"(?:大?屏(?:幕)?|画面|页面|这1?页|本页)(?:的?(?:名字|名称|标题|屏号))?(?:是|叫|为)(?:什么|哪个|几号|啥)(?:名字|名称)?[呀啊呢吗]?$|"
    r"^(?:当前|现在|目前|这个|这块)(?:的)?(?:屏幕|画面|页面)(?:信息|名称|名字|标题)?呢?$"
)
SUMMARY = re.compile(
    r"(?:主要|正在|现在|当前|目前|在|是|都|上面|上|讲解|介绍|说|展示|显示|讲|有|了|的|关于)*"
    r"(?:什么|啥)(?:内容|信息|东西)?[呀啊呢吗]?$"
)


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


def classify(text, live, catalog, memory, evidence=None):
    # Keep the trace on the caller so a rejected or ambiguous command also has evidence.
    if evidence is None:
        evidence = {}
    rules = evidence["rules"] = []
    phrase = re.sub(r"^(?:好了|好的|好|行了|麻烦你|请你|请|能不能|可以帮我|帮我|我想|给我)+", "", key(text))
    phrase = re.sub(r"(?:好吗|吧|谢谢你|谢谢|可以吗)$", "", phrase)
    evidence["phrase"] = phrase
    if phrase in COMMANDS:
        rules.append(f"「{phrase}」完整匹配播放指令")
        return Intent(COMMANDS[phrase])
    if m := re.search(r"不要|别切|别翻|别去|不想|不去|不讲|不看|别讲|别动|别播|不切|(?<!是)不是|或者|还是说|然后|并且", phrase):
        rules.append(f"「{m[0]}」含否定或多个操作")
        return Intent("clarify", message="请一次说一个操作，例如“看看上一页”。")
    if m := re.match(r"(?:去|带我|前往|导航到|上1站|下1站|跳站)", phrase):
        rules.append(f"「{m[0]}」涉及更改行程，需人工确认")
        return Intent("clarify", message="更改行程请工作人员在播放台选站确认。")

    def match(pattern, reason):
        found = re.search(pattern, phrase)
        if found:
            rules.append(f"「{found[0]}」{reason}")
        return bool(found)

    delta = -1 if re.search("上1?页|(?<!当)前1?页", phrase) else 1 if re.search("下1?页|后1?页", phrase) else 0
    if delta:
        rules.append("上一页" if delta < 0 else "下一页")
    historical = match("刚才|之前|前面讲|上次|刚刚|讲过", "查找已讲记录")
    this_page = match(CURRENT, "指向当前画面")
    by_topic = bool(re.match("^(?:把|给我|再讲1遍|重讲|讲讲|看看|切到|切回|回到|介绍1下)?(?:它|那家|那个|那页|那1页|该企业|那块屏)", phrase)) and not this_page
    view = bool(re.search(r"^看|看看|看1下|看1眼|看上|看下|只看|想看|要看|切到|切回|切换到|调出|调到|只切|换到|翻到|打开|展示|显示|回到|第\d+页$", phrase))
    start = bool(re.search("往下讲|接着讲|开始讲|开始播放|继续播放|开始往下|从这.*讲", phrase))
    replay = bool(re.search(r"重讲|再讲|讲1遍|讲讲|重播|复述|重复讲|重新讲|介绍1下|^讲|再说1遍|再介绍|重新介绍|重新说", phrase))
    ask = match("什么|啥|多少|哪年|哪家|哪1年|怎么|如何|谁|哪些|几个|吗$|呢$|哪1页|哪里|哪儿|含义|作用|是不是|解释|总结|概括|干嘛", "命中提问规则")
    if ask and not (replay and this_page and phrase.endswith("吗") and not re.search("什么|怎么|为什么|如何", phrase)):
        action = "ask"
    elif start:
        rules.append("指定主线起点")
        action = "start"
    elif replay:
        rules.append("按页面重讲")
        action = "page"
    elif view or historical or (delta and memory.browsing):
        rules.append("只切换画面")
        action = "show"
    elif delta:
        action = "start"
    else:
        action = "ask"

    screens = [s for s in catalog.screens if mentions(phrase, s) or
               (re.fullmatch(r"\d+号屏幕?", key(s.point)) and re.search(r"(?<!\d)" + key(s.point), phrase))]
    if len(screens) > 1:
        raise NavigationError("请说出一块屏幕的完整名称。")
    if not screens and re.search(r"\d+号屏", phrase):
        raise NavigationError("没有找到这块屏，请核对屏幕名称或别名。")
    screen = screens[0] if screens else None
    current = memory.current
    if screen:
        rules.append(f"匹配屏幕「{screen.name}」")
        current = memory.screens.get(screen.id, {}).get("ref")
    # A page number is a fact about the last screen command, not the narration cursor.
    if not historical and not delta and re.search(
            r"第几页|页码(?:是|为)?(?:多少|几)|(?:现在|当前|这|目前|这1?页|本页|屏幕|画面)"
            r"(?:是|到|在|显示|显示的|显示的是|讲到|到了)?(?:哪1?页|几页)(?:了|啊|呀|呢|吗)?$", phrase):
        rules.append("查询目标屏幕最近一次记录的页码")
        if not current:
            return Intent("clarify", message="还没有切换过页面，暂时不知道当前页码。")
        catalog.resolve(current)
        return Intent("page_number", current)
    count = re.search(r"(?:共有|有|共)(?:几|多少)页", phrase)
    if not historical and not delta and (SCREEN_INFO.search(phrase) or count):
        rules.append("按指定屏幕或当前画面查询屏幕信息")
        if not current:
            return Intent("clarify", message="这块屏还没有画面记录。" if screen else "目前还没有正在讲解的画面。")
        catalog.resolve(current)
        return Intent("page_count" if count else "screen_info", current)
    history = [p for p in memory.recent if p.ref and (not screen or p.ref.screen == screen.id)]
    hits = []
    page_number = re.search(r"第(\d+)页", phrase)
    scope = screens or catalog.screens
    if not screen and current and not historical and (this_page or page_number):
        scope = [catalog.resolve(current)[0]]
    for s in scope:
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
    if ref:
        rules.append(f"匹配页面「{catalog.resolve(ref)[1].name}」")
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
        rules.append("沿用上一个话题")
        ref, occurrence = memory.topic, memory.topic_group
    elif not ref and (this_page or (screen and action in {"ask", "page"})):
        ref = current

    if ref is None:
        if this_page and not current:
            return Intent("clarify", message="这块屏还没有画面记录。" if screen else "目前还没有正在讲解的画面。")
        if this_page or view or replay or start or screen or by_topic or "页" in phrase:
            return Intent("clarify", message="请说出要看的屏幕或页面名称。")
        rules.append("未匹配播放指令或具体页面，按普通提问处理")
        return Intent("question")
    catalog.resolve(ref)
    if historical:
        old = [p for p in history if p.ref == ref]
        if not old:
            raise NavigationError("这页还没有讲过。")
        occurrence = occurrence or (old[0] if "第1次" in phrase else old[-1])
    if not occurrence and action != "show":
        occurrence = page_passage(live, ref)
    if action == "ask" and ref == memory.current and not historical and ask:
        subject = CURRENT.sub("", phrase)
        if subject and not SUMMARY.fullmatch(subject):
            rules.append("结合当前画面回答追问")
            action = "page_question"
    if action in {"page", "start"} and not occurrence:
        return Intent("show", ref, message="这页没有配置讲稿。")
    if action == "start" and delta and occurrence.station != live.cursor.index:
        raise NavigationError("已经到本站的讲解边界，您可以说“只看下一页”。")
    return Intent(action, ref, occurrence)
