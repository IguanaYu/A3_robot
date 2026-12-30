"use strict";

// Read-only view of the run log. Nothing here talks to the robot or changes any setting.
const $ = id => document.getElementById(id);
const safe = value => String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const CATEGORY = { all: "全部", nav: "导航", tts: "语音", settle: "停稳", motion: "动作表情", screen: "屏幕",
  tour: "场次控制", dialogue: "对话", error: "错误" };
const FILTERS = Object.keys(CATEGORY);
const CAT_OF = { nav: "nav", station: "nav", tts: "tts", motion: "motion", screen: "screen", settle: "settle",
  tour: "tour", guide: "tour", system: "tour", dialogue: "dialogue" };
const THREAD = { "a3u-tour": "播放线程", "a3u-guide": "讲解线程", "a3u-arrival-settle": "后台停稳",
  "http-worker": "网页请求", "a3u-voice": "语音回调", "a3u-dialogue": "对话线程", MainThread: "主线程" };
const OUTCOME = { finished: ["已讲完", "ok"], ended: ["已结束", "other"], paused: ["已暂停", "other"],
  error: ["出错", "error"], waiting: ["等候中", "other"], ready: ["未开始", "other"], playing: ["播放中", "ok"] };
const LABEL = { index: "站序", point: "点位", journey: "需要前往", speech: "途中语音条数", remaining: "到站剩余距离",
  text: "讲稿", motion: "动作", face: "表情", page: "目标页", chars: "字数", part: "段", n: "序号", seconds: "秒",
  mode: "模式", target: "目标", label: "画面", settled: "停稳确认", still: "已停稳", action: "动作", source: "来源",
  phase: "阶段", program: "节目", map_id: "地图", address: "设备地址", stations: "站数", queued: "排队执行",
  resumed: "继续播放", message: "消息", error: "错误", reason: "原因", heard: "听到", reply: "回复",
  deepseek: "DeepSeek", delivery: "送达", origin: "来源", knowledge: "知识库", state: "状态" };
const STATION = "本站流程";
const WARN_MS = 1000, BAD_MS = 3000, PAGE = 5000, TOP_REQUESTS = 8;

const view = {
  files: [], name: "", session: null, following: false, events: [], lastSeq: 0, summary: null, slowMs: WARN_MS,
  filter: "all", slow: false, http: false, expanded: new Set(), items: null, busy: false, timer: null, stamp: "",
};

async function get(path) {
  const response = await fetch(path, { cache: "no-store" });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || `请求失败（HTTP ${response.status}）`);
  return body;
}

const query = extra => new URLSearchParams({ file: view.name, ...(view.session ? { session: view.session } : {}), ...extra });
const current = () => view.files.find(file => file.name === view.name);
const ms = value => value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${Math.round(value)} ms`;
const sec = value => (value / 1000).toFixed(2);
const threadLabel = name => THREAD[name] || name || "";
const tone = item => item.runs ? (OUTCOME[item.outcome] || ["未播完", "other"])
  : (item.program ? ["未播放", "other"] : ["非播放时段", "other"]);
const failed = item => item.level === "error" || item.ok === false;

function clock(iso, precise = false) {
  if (!iso) return "—";
  const [day, time] = iso.split("T");
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  const short = time.slice(0, precise ? 12 : 8);
  return day === today ? short : `${day.slice(5)} ${short}`;
}

function fail(error) {
  $("log-error").textContent = error.message || String(error);
  $("log-error").hidden = false;
}

// Loading.

function pickSession(file) {
  const sessions = file.sessions.filter(s => s.id !== "boot" || s.events);
  return (sessions.findLast(s => s.runs) || sessions.at(-1) || { id: null }).id;
}

async function select(name, session, following = false) {
  view.name = name;
  view.following = following;
  const file = current();
  view.session = session && file?.sessions.some(s => s.id === session) ? session : (file ? pickSession(file) : null);
  view.events = [];
  view.lastSeq = 0;
  view.summary = null;
  view.expanded.clear();
  if (!name) return renderAll();
  await loadEvents();
  await loadSummary();
  renderAll();
}

async function loadFiles() {
  const body = await get("/api/runlog/files");
  const stamp = JSON.stringify(body.files);
  view.files = body.files;
  $("log-mode").textContent = body.mode === "offline" ? "离线模拟" : "实机服务";
  $("log-mode").dataset.state = body.mode === "offline" ? "other" : "online";
  $("log-retention").textContent = `保留 ${body.retention_days} 天`;
  view.slowMs = body.slow_ms || WARN_MS;
  $("log-slow-ms").textContent = Math.round(view.slowMs);
  if (!view.files.length) return select("", null);
  const newest = view.files[0];
  // Prefer the latest file that actually has a played session, so a freshly restarted service
  // does not hide the last demo behind an empty file.
  const latest = view.files.find(file => file.sessions.some(s => s.runs)) || newest;
  const file = current();
  if (!file) return select(latest.name, null, true);
  if (view.following) {
    // Follow a restarted service, and a program loaded after the one being watched has ended.
    if (view.name !== latest.name) return select(latest.name, null, true);
    const mine = file.sessions.find(s => s.id === view.session);
    const next = [...file.sessions].reverse().find(s => s.runs && s.id !== mine?.id);
    if (next && (!mine || !mine.runs || mine.ended_at)) return select(view.name, next.id, true);
  }
  if (stamp !== view.stamp) {
    view.stamp = stamp;
    renderFiles();
    renderOverview();
  }
}

async function loadEvents() {
  for (;;) {
    const body = await get(`/api/runlog/events?${query({ after: view.lastSeq, limit: PAGE })}`);
    view.events.push(...body.events);
    if (body.events.length < PAGE) break;
    view.lastSeq = body.events.at(-1).seq;
  }
  if (view.events.length) view.lastSeq = view.events.at(-1).seq;
}

async function loadSummary() {
  try {
    view.summary = view.session ? await get(`/api/runlog/summary?${query({})}`) : null;
  } catch (error) {
    if (!/不存在|未开启/.test(error.message)) throw error;
    view.summary = null;
  }
}

// Rendering.

function renderAll() {
  renderFiles();
  renderOverview();
  renderTables();
  renderTimeline();
}

function sessionButton(file, item) {
  const [text, color] = tone(item);
  const title = item.program || "非播放时段";
  const sub = item.started_at
    ? `${clock(item.started_at)}${item.ended_at ? ` → ${clock(item.ended_at)}` : ""} · ${item.runs} 次播放${item.errors ? ` · ${item.errors} 个错误` : ""}`
    : `${item.events} 条记录`;
  const pressed = file.name === view.name && view.session === item.id;
  return `<li><button type="button" class="log-session" data-file="${safe(file.name)}" data-session="${safe(item.id)}"
    aria-pressed="${pressed}" title="${safe(title)}"><b>${safe(title)}</b>
    <span class="connection" data-state="${color}">${text}</span><small>${safe(sub)}</small></button></li>`;
}

function renderFiles() {
  const list = $("log-file-list");
  if (!view.files.length) {
    list.innerHTML = `<li class="log-empty">还没有日志。服务启动并播放一次节目后，这里会出现记录。</li>`;
    return;
  }
  list.innerHTML = view.files.map(file => `<li class="log-file" aria-pressed="${file.name === view.name}">
    <div class="log-file-head"><b>${clock(file.started_at)}</b>
      <span class="count">${file.mode === "offline" ? "离线" : "实机"} · ${file.events} 条</span></div>
    <ul class="log-sessions">${[...file.sessions].reverse().map(item => sessionButton(file, item)).join("")}</ul></li>`).join("");
}

function renderOverview() {
  const item = current()?.sessions.find(s => s.id === view.session);
  const block = $("log-overview");
  if (!item) {
    block.hidden = true;
    $("log-copy").hidden = $("log-download").hidden = true;
    return;
  }
  const [text, color] = tone(item);
  block.hidden = false;
  $("log-session-title").textContent = item.program || "非播放时段";
  $("log-outcome").textContent = text;
  $("log-outcome").dataset.state = color;
  const facts = [["节目", item.program], ["地图", item.map_id], ["开始", item.started_at ? clock(item.started_at, true) : "—"],
    ["结束", item.ended_at ? clock(item.ended_at, true) : item.runs ? "进行中" : "—"], ["播放次数", item.runs],
    ["错误", item.errors ? `${item.errors} 个` : "无"]];
  $("log-facts").innerHTML = facts.map(([key, value]) => `<div><dt>${key}</dt><dd>${safe(value ?? "—")}</dd></div>`).join("");
  $("log-download").href = `/api/runlog/download?${query({})}`;
  $("log-download").hidden = $("log-copy").hidden = false;
}

function cell(step) {
  if (!step || !step.ms) return `<td class="zero">·</td>`;
  const color = failed(step) || step.ms >= BAD_MS ? "bad" : step.ms >= view.slowMs ? "warn" : "";
  const tip = [step.err || "", ...(step.http || []).map(h => `${h.name}  ${ms(h.ms)}${h.ok ? "" : ` ✗ ${h.err || ""}`}`)]
    .filter(Boolean).join("\n");
  return `<td class="${color}"${tip ? ` title="${safe(tip)}"` : ""}>${sec(step.ms)}${failed(step) ? " ✗" : ""}${step.n > 1 ? `<small>×${step.n}</small>` : ""}</td>`;
}

function table(tableId, blockId, rows, first, label) {
  const block = $(blockId);
  block.hidden = !rows.length;
  if (!rows.length) return;
  $(tableId).innerHTML = `<thead><tr><th>${first}</th>${rows[0].steps.map(s => `<th>${s.name}</th>`).join("")}<th>合计</th><th>最慢一步</th></tr></thead>
    <tbody>${rows.map(row => `<tr data-at="${safe(row.at)}" title="点击在时间线中定位">
      <td>${safe(label(row))}${row.interrupted?.length ? `<small>中途：${safe(row.interrupted.join("、"))}</small>` : ""}${row.parallel?.length ? `<small>并行：${safe(row.parallel.map(p => `${p.name} ${sec(p.ms)}`).join("、"))}</small>` : ""}</td>
      ${row.steps.map(cell).join("")}<td class="total">${sec(row.total_ms)}</td>
      <td>${row.slowest ? `${safe(row.slowest.name)} ${sec(row.slowest.ms)}` : "—"}</td></tr>`).join("")}</tbody>`;
}

function renderTables() {
  table("transition-table", "log-transitions", view.summary?.transitions || [], "从 → 到", row => `${row.from} → ${row.to}`);
  table("gap-table", "log-gaps", view.summary?.gaps || [], "站 · 段", row => `${row.station} · 第 ${row.from_part} 段 → 第 ${row.to_part} 段`);
}

// The timeline pairs begin/end lines into one row per step; device requests hang under their step.

function buildItems() {
  const open = new Map(), waiting = new Map(), items = [];
  for (const event of view.events) {
    if (event.ev === "begin") open.set(event.id, event);
    else if (event.ev === "end") {
      const begin = open.get(event.id) || event;
      open.delete(event.id);
      items.push({ kind: "span", id: event.id, t: begin.t, m: begin.m, name: event.name, cat: event.cat, th: event.th,
        dur: event.dur_ms || 0, ok: event.ok, err: event.err, http: waiting.get(event.id) || [],
        data: { ...(begin.data || {}), ...(event.data || {}) } });
      waiting.delete(event.id);
    } else if (event.ev === "http") {
      if (open.has(event.span)) {
        waiting.set(event.span, [...(waiting.get(event.span) || []), event]);
      } else {
        items.push({ kind: "http", id: `h${event.seq}`, t: event.t, m: event.m, name: event.name, cat: "http",
          th: event.th, dur: event.dur_ms || 0, ok: event.ok, err: event.err, data: {} });
      }
    } else items.push({ kind: "event", id: `e${event.seq}`, t: event.t, m: event.m, name: event.name, cat: event.cat,
      th: event.th, level: event.level, data: event.data || {} });
  }
  // A step that has begun but not ended is still running, or the service stopped inside it.
  for (const begin of open.values()) items.push({ kind: "span", running: true, id: begin.id, t: begin.t, m: begin.m,
    name: begin.name, cat: begin.cat, th: begin.th, dur: 0, ok: null, err: null, http: waiting.get(begin.id) || [], data: begin.data || {} });
  return items.sort((a, b) => a.m - b.m);
}

function groupItems(items) {
  const groups = [];
  let group = { title: "开始播放之前", items: [] }, station = null;
  for (const item of items) {
    if (item.kind === "span" && item.name === STATION) {
      groups.push(group);
      station = item;
      group = { title: `第 ${item.data.index} 站 · ${item.data.point || ""}`, items: [], station: true };
    } else if (station && group.station && item.m > station.m + station.dur / 1000) {
      groups.push(group);
      group = { title: `第 ${station.data.index} 站讲完 → 出发去下一站`, items: [] };
    }
    group.items.push(item);
  }
  groups.push(group);
  const shown = groups.filter(g => g.items.length);
  const tail = shown.at(-1);
  if (tail && tail.title.endsWith("→ 出发去下一站")) tail.title = tail.title.replace("讲完 → 出发去下一站", "之后");
  return shown;
}

function visible(item) {
  if (view.filter === "error") return item.kind === "http" ? view.http && failed(item) : failed(item);
  if (view.slow) return item.kind === "span" && item.dur >= view.slowMs;
  if (item.kind === "http") return view.http && view.filter === "all";
  return view.filter === "all" || CAT_OF[item.cat] === view.filter;
}

function requestRow(request) {
  return `<li class="${failed(request) ? "bad" : request.dur_ms >= view.slowMs ? "slow" : ""}">
    <b>${safe(request.name)}</b><span>${ms(request.dur_ms)}</span><span>${safe(threadLabel(request.th))}</span></li>`;
}

function detailHTML(item) {
  const fields = Object.entries(item.data).map(([key, value]) => {
    const shown = typeof value === "object" ? JSON.stringify(value) : typeof value === "boolean" ? (value ? "是" : "否") : value;
    return `<dt>${safe(LABEL[key] || key)}</dt><dd>${safe(shown ?? "—")}</dd>`;
  }).join("");
  const slowest = [...item.http].sort((a, b) => b.dur_ms - a.dur_ms).slice(0, TOP_REQUESTS).map(requestRow).join("");
  return `<div class="log-detail">${item.err ? `<p>✗ ${safe(item.err)}</p>` : ""}${fields ? `<dl>${fields}</dl>` : ""}
    ${item.http.length ? `<div>设备请求 ${item.http.length} 次${item.http.length > TOP_REQUESTS ? `，按耗时列出前 ${TOP_REQUESTS} 次` : ""}</div><ul>${slowest}</ul>` : ""}</div>`;
}

function rowHTML(item) {
  const time = clock(item.t, true);
  if (item.kind === "http") return `<li class="log-item${failed(item) ? " bad" : ""}" data-kind="http" data-t="${safe(item.t)}" data-m="${item.m}">
    <div class="log-row"><span class="log-time">${time}</span><span class="log-name">↳ ${safe(item.name)}</span><span></span><span class="log-dur">${ms(item.dur)}</span></div></li>`;
  const color = item.kind === "span" ? (failed(item) || item.dur >= BAD_MS ? "bad" : item.dur >= view.slowMs ? "warn" : "")
    : failed(item) ? "bad" : "";
  const expanded = view.expanded.has(item.id);
  const note = item.kind === "span" ? [threadLabel(item.th), item.running ? "进行中" : ""].filter(Boolean).join(" · ") : "";
  return `<li class="log-item ${color}" data-kind="${item.kind}" data-t="${safe(item.t)}" data-m="${item.m}" data-id="${safe(item.id)}">
    <div class="log-row" data-kind="${item.kind}"${item.kind === "span" ? ` role="button" tabindex="0" aria-expanded="${expanded}" title="点击展开明细"` : ""}>
      <span class="log-time">${time}</span><span class="log-name">${safe(item.name)}${note ? `<small>${safe(note)}</small>` : ""}</span>
      ${item.kind === "span" ? `<span class="log-bar" style="--ms:${Math.max(item.dur, 1)}"><i></i></span>` : "<span></span>"}
      <span class="log-dur">${item.kind === "span" ? (item.running ? "进行中" : ms(item.dur)) : ""}</span></div>
    ${expanded ? detailHTML(item) : ""}</li>`;
}

function renderTimeline() {
  const list = $("log-timeline");
  const top = list.scrollTop;
  const items = buildItems();
  view.items = new Map(items.map(item => [item.id, item]));
  let html = "";
  for (const group of groupItems(items)) {
    const rows = group.items.filter(visible);
    if (rows.length) html += `<li class="log-group"><b>${safe(group.title)}</b><span>${rows.length} 条</span></li>${rows.map(rowHTML).join("")}`;
  }
  list.innerHTML = html || `<li class="log-empty">${view.events.length ? "当前筛选下没有记录。" : "这个场次还没有记录。"}</li>`;
  list.scrollTop = top;
  list.style.setProperty("--max", Math.max(view.slowMs * 3, ...items.filter(i => i.kind === "span" && !i.running).map(i => i.dur)));
  $("log-count").textContent = view.events.length ? `显示 ${items.filter(visible).length} / ${items.length} 条` : "";
  $("log-live").textContent = view.events.length ? `最近事件 ${clock(view.events.at(-1).t, true)}` : "";
}

function renderFilters() {
  $("log-filters").innerHTML = FILTERS.map(key =>
    `<button type="button" data-filter="${key}" aria-pressed="${view.filter === key}">${CATEGORY[key]}</button>`).join("");
}

function markFilters() {
  for (const button of $("log-filters").querySelectorAll("[data-filter]")) {
    button.setAttribute("aria-pressed", button.dataset.filter === view.filter);
  }
}

// The text "复制诊断摘要" puts on the clipboard, for pasting into a chat.

function diagnosis() {
  const item = current()?.sessions.find(s => s.id === view.session);
  const steps = row => row.steps.filter(s => s.ms).map(s => `${s.name} ${sec(s.ms)}${failed(s) ? "✗" : ""}`).join(" | ");
  const lines = [`A3U 运行日志 · ${item?.program || "非播放时段"} · ${item?.started_at || ""}${item?.ended_at ? ` → ${item.ended_at}` : ""} · ${tone(item || {})[0]}`];
  const transitions = view.summary?.transitions || [];
  if (transitions.length) {
    lines.push("", "站间切换（秒）：上一站最后一句话讲完 → 下一站第一句开口");
    for (const row of transitions) {
      lines.push(`${row.from} → ${row.to}  合计 ${sec(row.total_ms)}  最慢：${row.slowest ? `${row.slowest.name} ${sec(row.slowest.ms)}` : "—"}${row.interrupted?.length ? `  （中途有：${row.interrupted.join("、")}）` : ""}`);
      lines.push(`    ${steps(row)}`);
      const slowest = row.steps.find(s => row.slowest && s.name === row.slowest.name);
      if (slowest?.http?.length) lines.push(`    ${slowest.name} 的设备请求：${slowest.http.map(h => `${h.name} ${ms(h.dur_ms ?? h.ms)}`).join("；")}`);
    }
  }
  const gaps = view.summary?.gaps || [];
  if (gaps.length) {
    lines.push("", "段间间隔（秒）：同一站内上一段讲完 → 下一段开口");
    for (const gap of gaps) lines.push(`${gap.station} 第 ${gap.from_part} 段 → 第 ${gap.to_part} 段  合计 ${sec(gap.total_ms)}  ${steps(gap)}`);
  }
  return lines.join("\n");
}

async function copyDiagnosis() {
  const text = diagnosis();
  const button = $("log-copy");
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  button.textContent = "已复制";
  setTimeout(() => { button.textContent = "复制诊断摘要"; }, 1500);
}

// Log times are wall-clock strings of one format, so they order as text.

function locate(at) {
  view.filter = "all";
  view.slow = false;
  view.http = true;
  $("log-slow").checked = false;
  $("log-http").checked = true;
  markFilters();
  renderTimeline();
  const target = [...$("log-timeline").querySelectorAll(".log-item")].find(node => node.dataset.t >= at);
  if (!target) return;
  target.scrollIntoView({ block: "center", behavior: "smooth" });
  target.style.outline = "3px solid #147952";
  setTimeout(() => { target.style.outline = ""; }, 2500);
}

// Expanding a row only touches that row, so the list does not jump or redraw under the pointer.

function toggleDetail(row) {
  const item = row.parentElement;
  const id = item.dataset.id;
  const detail = item.querySelector(".log-detail");
  if (detail) {
    detail.remove();
    view.expanded.delete(id);
    row.setAttribute("aria-expanded", "false");
    return;
  }
  const data = view.items?.get(id);
  if (!data) return;
  view.expanded.add(id);
  row.setAttribute("aria-expanded", "true");
  item.insertAdjacentHTML("beforeend", detailHTML(data));
}

// Wiring.

function bind() {
  $("log-file-list").addEventListener("click", event => {
    const button = event.target.closest("[data-file]");
    if (button && !view.busy) select(button.dataset.file, button.dataset.session).catch(fail);
  });
  $("log-filters").addEventListener("click", event => {
    const button = event.target.closest("[data-filter]");
    if (!button) return;
    view.filter = button.dataset.filter;
    markFilters();
    renderTimeline();
  });
  $("log-slow").addEventListener("change", event => { view.slow = event.target.checked; renderTimeline(); });
  $("log-http").addEventListener("change", event => { view.http = event.target.checked; renderTimeline(); });
  $("log-timeline").addEventListener("click", event => {
    const row = event.target.closest('.log-row[data-kind="span"]');
    if (row) toggleDetail(row);
  });
  $("log-timeline").addEventListener("keydown", event => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const row = event.target.closest('.log-row[data-kind="span"]');
    if (!row) return;
    event.preventDefault();
    toggleDetail(row);
  });
  for (const id of ["transition-table", "gap-table"]) {
    $(id).addEventListener("click", event => {
      const row = event.target.closest("tr[data-at]");
      if (row) locate(row.dataset.at);
    });
  }
  $("log-copy").addEventListener("click", copyDiagnosis);
}

// Every two seconds while following the newest file: pick up new events and redraw only when some arrived.

async function tick() {
  clearTimeout(view.timer);
  if ($("log-auto").checked && view.name && !view.busy) {
    view.busy = true;
    try {
      await loadFiles();
      if (view.name) {
        const before = view.events.length;
        await loadEvents();
        await loadSummary();
        if (view.events.length !== before) renderAll();
        $("log-error").hidden = true;
      }
    } catch (error) {
      fail(error);
    }
    view.busy = false;
  }
  view.timer = setTimeout(tick, 2000);
}

async function start() {
  renderFilters();
  bind();
  try {
    await loadFiles();
    $("log-error").hidden = true;
  } catch (error) {
    fail(error);
  }
  tick();
}

start();
