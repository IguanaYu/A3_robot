"use strict";

// All edits and playback live in this tab. Durations are from the archived resource list.
const motions = {
  "点头认可": 2.52, "双手讲解1": 5, "双手讲解2": 6.52, "右手挥手": 13.05,
  "右手点赞": 6.8, "鞠躬感谢": 10, "讲解告别": 13.36
};
const faces = {"讲话中": 9.07, "已唤醒": 8.57, "工作中": 3.07};
const saved = [
  {name: "导览起点", x: 104, y: 291, auto: true, parts: [
    {text: "各位来宾，欢迎来到七层展厅。我是今天的导览员，接下来请跟我一起参观。", motion: "右手挥手", face: "已唤醒"}
  ]},
  {name: "机器人展区", x: 267, y: 243, auto: true,
    travelText: "请跟我往前走。接下来，我们将一起看看人形机器人怎样为参观者带路。",
    parts: [
    {text: "大家请看右侧的人形机器人。它可以听懂讲解指令，也能在展厅里自主带路。", motion: "双手讲解1", face: "讲话中"},
    {text: "接下来，我们一起去看看互动体验区。", motion: "点头认可", face: ""}
  ]},
  {name: "互动体验区", x: 460, y: 230, auto: false, parts: [
    {text: "", motion: "", face: ""}
  ]}
];
const drafts = structuredClone(saved);
const variants = {A: "地图选点", B: "点位总表", C: "分段脚本"};
const query = new URLSearchParams(location.search);
const initial = location.hash.slice(1) || query.get("variant");
let variant = Object.hasOwn(variants, initial) ? initial : "A";
let point = 1;
let stage = "arrival";
const selected = [0, 0, 0];
const $ = id => document.getElementById(id);
const dialog = $("player");
const workspace = $("workspace");
const seconds = n => `${Number(n.toFixed(1))} 秒`;
const hasContent = part => Boolean(part.text.trim() || part.motion || part.face);
const dirty = i => JSON.stringify(saved[i]) !== JSON.stringify(drafts[i]);

function escapeHtml(value) {
  return value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function speechTime(text) {
  const characters = Array.from(text.replace(/\s/g, "")).length;
  return characters ? Math.max(1, characters / 4) : 0;
}

function durations(part) {
  const voice = speechTime(part.text);
  const motion = motions[part.motion] || 0;
  const face = faces[part.face] || 0;
  return {voice, motion, face, total: Math.max(voice, motion, face)};
}

function arrivalSummary(station) {
  const parts = station.parts.filter(hasContent);
  const length = parts.reduce((sum, part) => sum + durations(part).total, 0);
  if (!length) return "到点后无讲解";
  return `${station.auto ? "到点自动" : "到点手动"} · ${parts.length} 段 · 约 ${seconds(length)}`;
}

function summary(station) {
  const travel = speechTime(station.travelText || "");
  const count = station.parts.filter(hasContent).length;
  if (!travel) return count ? arrivalSummary(station) : "仅导航";
  const arrival = station.auto ? "到点自动" : "到点手动";
  const after = count ? `${arrival} ${count} 段` : "到点结束";
  return `途中约 ${seconds(travel)} · ${after}`;
}

function operation(op, title, i, j = 0, cls = "plain", disabled = false) {
  return `<button class="${cls}" data-op="${op}" data-point="${i}" data-part="${j}"
    ${disabled ? "disabled" : ""}>${title}</button>`;
}

function automatic(i) {
  return `<label class="pill-toggle">
    <input type="checkbox" role="switch" data-point="${i}" data-field="auto"
      ${drafts[i].auto ? "checked" : ""} aria-label="${drafts[i].name}到点自动播放">到点自动播放
  </label>`;
}

function inputs(i, j) {
  const part = drafts[i].parts[j];
  const field = key => `data-point="${i}" data-part="${j}" data-field="${key}"`;
  const label = `${drafts[i].name}第${j + 1}段`;
  function options(pool, key, title, empty) {
    const list = Object.entries(pool).map(([name, duration]) =>
      `<option value="${name}" ${part[key] === name ? "selected" : ""}>${name} · ${seconds(duration)}</option>`);
    return `<select ${field(key)} aria-label="${label}${title}">
      <option value="">${empty}</option>${list.join("")}</select>`;
  }
  return {
    speech: `<textarea rows="4" ${field("text")} aria-label="${label}讲解词"
      placeholder="输入机器人要说的话，留空则跳过语音">${escapeHtml(part.text)}</textarea>`,
    motion: options(motions, "motion", "动作", "不做动作"),
    face: options(faces, "face", "表情", "沿用默认表情")
  };
}

function editorFields(i, j) {
  const fields = inputs(i, j);
  return `<div>
    <label class="speech">
      <span class="input-name">语音播报 <small id="estimate-${i}-${j}"></small></span>
      ${fields.speech}
    </label>
    <div class="media-fields">
      <label class="motion"><span class="input-name">动作</span>${fields.motion}</label>
      <label class="face"><span class="input-name">面屏表情</span>${fields.face}</label>
    </div>
  </div>`;
}

function partActions(i, j) {
  const last = drafts[i].parts.length - 1;
  return `<div class="tools">
    <div class="row">
      ${operation("preview", "▷ 预演本段", i, j, "button compact")}
      ${last > 0 ? operation("up", "前移", i, j, "plain", j === 0) + operation("down", "后移", i, j, "plain", j === last) : ""}
    </div>
    ${operation("remove", last ? "删除本段" : "清空本段", i, j, "plain danger")}
  </div>`;
}

function travelInput(i) {
  const station = drafts[i];
  return `<textarea rows="4" data-point="${i}" data-field="travelText"
    aria-label="前往${station.name}的途中讲解词" placeholder="输入去往该点时要说的话，留空则跳过">${escapeHtml(station.travelText || "")}</textarea>`;
}

function travelEditor(i) {
  return `<div class="travel-editor">
    <label class="speech">
      <span class="input-name">前往${drafts[i].name}途中 <small id="travel-time-${i}"></small></span>
      ${travelInput(i)}
    </label>
    <p class="timing">导航开始行进后自动播一次。提前到达时，先说完这段话，再开始到点讲解。</p>
    ${operation("travelPreview", "▷ 预演途中播报", i, 0, "button compact")}
  </div>`;
}

function pointHeader(i, showAuto = true) {
  return `<header class="editor-head line">
    <div><p class="subheading">点位 ${i + 1}</p><h2>${drafts[i].name}</h2></div>
    ${showAuto ? automatic(i) : ""}
  </header>`;
}

function pointFooter(i) {
  return `<footer class="foot">
    <div class="small" id="status-${i}"></div>
    <div class="row">
      ${operation("journey", "模拟行程", i, 0, "button")}
      ${operation("save", "保存此点", i, 0, "button primary")}
    </div>
  </footer>`;
}

function mapVariant() {
  const station = drafts[point];
  const index = selected[point];
  const pins = drafts.map((item, i) => `<button class="pin" data-op="choose" data-point="${i}"
    aria-pressed="${point === i}" style="left:${100 * item.x / 581}%;top:${100 * item.y / 394}%">
    ${i + 1}<span>${item.name}</span></button>`);
  const rows = drafts.map((item, i) => `<button class="station" data-op="choose" data-point="${i}"
    aria-pressed="${point === i}"><span class="station-number">0${i + 1}</span>
    <strong>${item.name}</strong><small id="summary-${i}"></small></button>`);
  const tabs = station.parts.map((part, j) =>
    `<button class="button" data-op="tab" data-point="${point}" data-part="${j}"
      aria-pressed="${index === j}">第 ${j + 1} 段</button>`);
  return `<div class="split">
    <section class="panel">
      <header class="line map-title">
        <h2>地图 11</h2><span class="source">历史底图 · 模拟点位</span>
      </header>
      <div class="map-viewport">
        <div class="floor"><img src="../sample/map.png" alt="A3U 历史地图 11">${pins.join("")}</div>
      </div>
      <div class="roster">${rows.join("")}</div>
    </section>
    <section class="panel" id="editor">
      ${pointHeader(point, stage === "arrival")}
      <div class="editor-body">
        <div class="stages" role="group" aria-label="讲解时机">
          <button data-op="travelTab" aria-pressed="${stage === "travel"}">前往途中 <small id="travel-label"></small></button>
          <button data-op="arrivalTab" aria-pressed="${stage === "arrival"}">到点后 <small id="arrival-label"></small></button>
        </div>
        ${stage === "travel" ? travelEditor(point) : `
          <div class="segments">${tabs.join("")}${operation("add", "＋ 加一段", point)}</div>
          ${editorFields(point, index)}
          <p class="timing" id="timing"></p>
          ${partActions(point, index)}`}
      </div>
      ${pointFooter(point)}
    </section>
  </div>`;
}

function sheetVariant() {
  const groups = drafts.map((station, i) => {
    const travelRow = `<tr class="travel-row">
      <th scope="rowgroup" rowspan="${station.parts.length + 1}">${station.name}
        ${automatic(i)}
        <div class="small" id="status-${i}"></div>
        <div>${operation("add", "＋ 加一段", i)} ${operation("journey", "模拟行程", i)}</div>
      </th>
      <td>前往途中</td>
      <td data-label="途中讲解词">${travelInput(i)}</td>
      <td colspan="2"><span class="small">行进时仅播语音 · <span id="travel-time-${i}"></span></span></td>
      <td>${operation("travelPreview", "预演", i)}</td>
    </tr>`;
    const lines = station.parts.map((part, j) => {
      const fields = inputs(i, j);
      return `<tr>
        <td>到点 · 第 ${j + 1} 段</td>
        <td data-label="语音播报">${fields.speech}</td>
        <td data-label="动作">${fields.motion}</td>
        <td data-label="面屏表情">${fields.face}</td>
        <td>${operation("preview", "预演", i, j)}
          ${operation("remove", station.parts.length === 1 ? "清空" : "删除", i, j, "plain danger")}</td>
      </tr>`;
    });
    return `<tbody>${travelRow}${lines.join("")}</tbody>`;
  });
  return `<section class="panel">
    <header class="line list-header">
      <h2>全部点位</h2>
      <div class="row"><span class="small" id="changes"></span>${operation("saveAll", "保存全部", point, 0, "button primary")}</div>
    </header>
    <div class="sheet"><table>
      <thead><tr><th>点位</th><th>段落</th><th style="width:34%">语音播报</th><th>动作</th><th>面屏表情</th><th>操作</th></tr></thead>
      ${groups.join("")}
    </table></div>
    <div class="sheet-foot small">途中有讲解词就随导航播一次。到点后按段落顺序播放，留空项跳过。</div>
  </section>`;
}

function tracks(part) {
  const {voice, motion, face, total} = durations(part);
  function track(key, title, length) {
    return `<div class="track ${key}"><span>${title}</span>
      <div><i style="width:${total ? 100 * length / total : 0}%"></i></div>
      <small>${length ? seconds(length) : "—"}</small></div>`;
  }
  return track("speech", "语音（估算）", voice) +
    track("motion", part.motion || "不做动作", motion) +
    track("face", part.face || "默认表情", face);
}

function scriptVariant() {
  const choices = drafts.map((item, i) =>
    `<button class="button" aria-pressed="${i === point}" data-op="choose" data-point="${i}">${item.name}</button>`);
  const scenes = drafts[point].parts.map((part, j) => `<article class="panel scene">
    <div class="scene-info">
      <div class="line"><h3>到点后 · 第 ${j + 1} 段</h3><span class="small" id="range-${j}"></span></div>
      <div class="tracks" id="tracks-${j}"></div>
      ${partActions(point, j)}
    </div>
    ${editorFields(point, j)}
  </article>`);
  return `<div class="script">
    <div class="choose">${choices.join("")}</div>
    <section class="panel">${pointHeader(point)}</section>
    <section class="panel scene">
      <div class="scene-info">
        <h3>前往途中 · 边走边说</h3>
        <div class="tracks" id="travel-tracks"></div>
        <p class="small">以下各段从停稳且途中播报结束后开始计时。</p>
      </div>
      ${travelEditor(point)}
    </section>
    ${scenes.join("")}
    <div style="margin-top:14px">${operation("add", "＋ 加一段", point, 0, "button")}</div>
    ${pointFooter(point)}
  </div>`;
}

function refresh() {
  let changeCount = 0;
  drafts.forEach((station, i) => {
    const changed = dirty(i);
    if (changed) changeCount++;
    const travel = speechTime(station.travelText || "");
    const length = travel ? `约 ${seconds(travel)}` : "未设置";
    if ($(`travel-time-${i}`)) $(`travel-time-${i}`).textContent = length;
    if (point === i && $("travel-label")) {
      $("travel-label").textContent = length;
      const count = station.parts.filter(hasContent).length;
      $("arrival-label").textContent = count ? `${count} 段` : "未设置";
    }
    if (point === i && $("travel-tracks")) {
      $("travel-tracks").innerHTML = `<div class="track speech"><span>途中语音</span>
        <div><i style="width:${travel ? 100 : 0}%"></i></div><small>${travel ? seconds(travel) : "—"}</small></div>`;
    }
    for (const id of [`summary-${i}`, `status-${i}`]) {
      if (!$(id)) continue;
      $(id).textContent = (changed ? "未保存 · " : "") + summary(station);
      $(id).classList.toggle("modified", changed);
    }
    let offset = 0;
    station.parts.forEach((part, j) => {
      const {voice, total} = durations(part);
      const estimate = $(`estimate-${i}-${j}`);
      if (estimate) estimate.textContent = voice ? `约 ${seconds(voice)}` : "跳过语音";
      if (point !== i) return;
      if ($("timing") && j === selected[i]) {
        const mode = voice && (part.motion || part.face) ? "开口时同步触发所选内容" : "到点停稳后按段播放";
        $("timing").textContent = total ? `${mode}，本段预计 ${seconds(total)}。` : "本段留空，播放时跳过。";
      }
      if ($(`tracks-${j}`)) {
        $(`tracks-${j}`).innerHTML = tracks(part);
        $(`range-${j}`).textContent = `预计 ${seconds(offset)} – ${seconds(offset + total)}`;
      }
      offset += total;
    });
  });
  if ($("changes")) $("changes").textContent = changeCount ? `${changeCount} 个点位未保存` : "已保存";
  workspace.querySelectorAll('[data-op="preview"]').forEach(button => {
    button.disabled = !hasContent(drafts[button.dataset.point].parts[button.dataset.part]);
  });
  workspace.querySelectorAll('[data-op="travelPreview"]').forEach(button => {
    button.disabled = !drafts[button.dataset.point].travelText?.trim();
  });
}

function render() {
  $("variant").textContent = `${variant}　${variants[variant]}`;
  workspace.innerHTML = {A: mapVariant, B: sheetVariant, C: scriptVariant}[variant]();
  refresh();
}

function cycle(step) {
  const keys = Object.keys(variants);
  variant = keys[(keys.indexOf(variant) + step + keys.length) % keys.length];
  const url = new URL(location.href);
  url.searchParams.set("variant", variant);
  url.hash = "";
  try {
    history.replaceState(null, "", url);
  } catch {
    location.hash = variant;
  }
  render();
  document.querySelector(".page").scrollTop = 0;
}

let noticeTimer;
function notify(message) {
  clearTimeout(noticeTimer);
  $("notice").textContent = message;
  $("notice").hidden = false;
  noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 2400);
}

workspace.addEventListener("input", event => {
  const input = event.target;
  const {field, point: i, part: j} = input.dataset;
  if (!field) return;
  point = Number(i);
  if (field === "auto") {
    drafts[i].auto = input.checked;
  } else if (field === "travelText") {
    stage = "travel";
    drafts[i].travelText = input.value;
  } else {
    stage = "arrival";
    selected[i] = Number(j);
    drafts[i].parts[j][field] = input.value;
  }
  refresh();
});

function savePoint(i) {
  const station = drafts[i];
  station.parts = station.parts.filter(hasContent);
  if (!station.parts.length) {
    station.parts.push({text: "", motion: "", face: ""});
    station.auto = false;
  }
  selected[i] = Math.min(selected[i], station.parts.length - 1);
  saved[i] = structuredClone(station);
}

// This silent preview shows timing and cancellation without calling the robot.
let playback;
let timer;
function preview(i, j, mode) {
  const journey = mode === "journey";
  const station = journey ? saved[i] : drafts[i];
  const travelOnly = mode === "travelPreview";
  const part = travelOnly ? {text: station.travelText} : station.parts[j];
  const parts = journey ? station.parts.filter(hasContent) : [part];
  playback = {parts, index: 0, point: i, journey, travelOnly};
  $("play-title").textContent = station.name;
  dialog.showModal();
  if (!journey) {
    $("play-mode").textContent = travelOnly ? "预演途中播报 · 当前草稿" : `预演到点第 ${j + 1} 段 · 当前草稿`;
    playPart();
    return;
  }
  $("play-mode").textContent = "模拟行程 · 已保存版本";
  const travel = speechTime(station.travelText || "");
  $("play-body").innerHTML = `<p>前往途中 · ${travel ? `播报约 ${seconds(travel)}` : "静默行进"}</p>
    <p>${arrivalSummary(station)}</p>
    ${dirty(i) ? "<p class='modified'>本次使用已保存的内容，草稿可单独预演。</p>" : ""}`;
  $("play-actions").innerHTML = operation("close", "返回", i, 0, "button") +
    (travel ? operation("depart", "开始模拟导航", i, 0, "button primary")
      : operation("arrive", "模拟到达并停稳", i, 0, "button primary"));
}

function playTravel() {
  const i = playback.point;
  const text = saved[i].travelText;
  const voice = speechTime(text);
  const walk = 10;
  const start = performance.now();
  $("play-mode").textContent = "前往途中 · 静音模拟";
  $("play-body").innerHTML = `<div class="line"><strong>模拟导航</strong><span id="nav-state"></span></div>
    <progress aria-label="导航进度" id="walk" value="0" max="${walk}"></progress>
    <p class="quote">${escapeHtml(text)}</p>
    <div class="line"><strong>途中语音</strong><span id="voice-state"></span></div>
    <progress aria-label="途中语音进度" id="speech" value="0" max="${voice}"></progress>
    <p class="small" id="travel-note" role="status"></p>`;
  $("play-actions").innerHTML = operation("cancelTravel", "取消导航", i, 0, "button stop") +
    operation("early", "模拟提前到达", i, 0, "button");
  function tick() {
    const elapsed = (performance.now() - start) / 1000;
    const arrived = playback.early || elapsed >= walk;
    const spoken = elapsed >= voice;
    if (arrived && spoken) {
      arrive();
      return;
    }
    $("walk").value = arrived ? walk : elapsed;
    $("speech").value = Math.min(elapsed, voice);
    $("nav-state").textContent = arrived ? "已到达并停稳" : `行进中 · ${seconds(elapsed)} / ${seconds(walk)}`;
    $("voice-state").textContent = spoken ? "已播完" : `播报中 · ${seconds(elapsed)} / ${seconds(voice)}`;
    if (arrived) {
      $("travel-note").textContent = "等途中语音播完，再进入到点环节。";
      if ($("play-actions").querySelector('[data-op="early"]')) {
        $("play-actions").innerHTML = operation("stop", "停止预演", i, 0, "button stop");
      }
    } else {
      $("travel-note").textContent = spoken ? "途中播报已结束，继续前往目的地。" : "行进中仅播报语音。";
    }
  }
  timer = setInterval(tick, 100);
  tick();
}

function arrive() {
  clearInterval(timer);
  const i = playback.point;
  $("play-mode").textContent = "模拟行程 · 已到达并停稳";
  if (!playback.parts.length) return finish("本站没有到点讲解，行程结束。");
  if (saved[i].auto) return playPart();
  $("play-body").innerHTML = "<p>已模拟到达并停稳，等待手动播放。</p>";
  $("play-actions").innerHTML = operation("close", "结束", i, 0, "button") +
    operation("manual", "播放本站讲解", i, 0, "button primary");
}

function finish(message) {
  clearInterval(timer);
  $("play-body").innerHTML = `<p>${message}</p>`;
  $("play-actions").innerHTML = operation("close", "返回编辑", playback.point, 0, "button primary");
}

function playPart() {
  clearInterval(timer);
  const {parts, index, journey, travelOnly} = playback;
  if (index === parts.length) {
    finish("预演完成。");
    return;
  }
  const part = parts[index];
  const {voice, motion, face, total} = durations(part);
  const channels = [["speech", "语音播报", voice, "播报中"]];
  if (!travelOnly) {
    channels.push(["motion", part.motion || "不做动作", motion, "执行中"],
      ["face", part.face || "默认表情", face, "显示中"]);
  }
  if (journey) $("play-mode").textContent = `到点停稳 · 第 ${index + 1} / ${parts.length} 段`;
  $("play-body").innerHTML = `<p class="quote">${escapeHtml(part.text.trim()) || "本段无语音"}</p>
    ${channels.map(([key, name]) => `<div class="channel ${key}" id="play-${key}">${name}<small></small></div>`).join("")}
    <progress max="${total}" value="0" id="elapsed"></progress>
    <div class="line small"><span>静音模拟 · 仅展示时序</span><span id="counter"></span></div>`;
  $("play-actions").innerHTML = operation("stop", "停止预演", point, 0, "button stop") +
    operation("skip", index + 1 === parts.length ? "跳到结束" : "下一段", point, 0, "button");
  const start = performance.now();
  function tick() {
    const elapsed = (performance.now() - start) / 1000;
    if (elapsed >= total) {
      playback.index++;
      playPart();
      return;
    }
    $("elapsed").value = elapsed;
    $("counter").textContent = `${seconds(elapsed)} / ${seconds(total)}`;
    for (const [key, , length, state] of channels) {
      const line = $(`play-${key}`);
      line.classList.toggle("active", elapsed < length);
      line.querySelector("small").textContent = !length ? "跳过" : elapsed < length ? state : "已结束";
    }
  }
  timer = setInterval(tick, 100);
  tick();
}

dialog.addEventListener("close", () => clearInterval(timer));
document.addEventListener("keydown", event => {
  if (dialog.open || event.target.matches("input, textarea, select, [contenteditable]") ||
      event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  if (event.key === "ArrowLeft") cycle(-1);
  if (event.key === "ArrowRight") cycle(1);
});

document.addEventListener("click", event => {
  const button = event.target.closest("button[data-op]");
  if (!button) return;
  const op = button.dataset.op;
  const i = Number(button.dataset.point ?? point);
  const j = Number(button.dataset.part || 0);
  const parts = drafts[i].parts;
  switch (op) {
    case "previous": return cycle(-1);
    case "next": return cycle(1);
    case "close": return dialog.close();
    case "travelTab": stage = "travel"; break;
    case "arrivalTab": stage = "arrival"; break;
    case "preview":
    case "travelPreview":
    case "journey": return preview(i, j, op);
    case "depart": return playTravel();
    case "early": playback.early = true; return;
    case "cancelTravel":
      $("play-mode").textContent = "模拟行程 · 已取消";
      return finish("导航与途中播报已停止，本次到点讲解已取消。");
    case "arrive": return arrive();
    case "manual": return playPart();
    case "stop": return finish("已停止预演，后续段落已取消。");
    case "skip":
      playback.index++;
      return playPart();
    case "choose": break;
    case "tab": selected[i] = j; break;
    case "add":
      stage = "arrival";
      parts.push({text: "", motion: "", face: ""});
      selected[i] = parts.length - 1;
      break;
    case "remove":
      if (parts.length === 1) parts[0] = {text: "", motion: "", face: ""};
      else parts.splice(j, 1);
      selected[i] = Math.min(j, parts.length - 1);
      break;
    case "up":
    case "down": {
      const target = j + (op === "up" ? -1 : 1);
      [parts[j], parts[target]] = [parts[target], parts[j]];
      selected[i] = target;
      break;
    }
    case "save":
      savePoint(i);
      notify(`${saved[i].name}已保存在当前页面`);
      break;
    case "saveAll":
      drafts.forEach((_, id) => savePoint(id));
      notify("全部点位已保存在当前页面");
      break;
  }
  point = i;
  render();
  if (op === "add") {
    workspace.querySelector(`textarea[data-point="${i}"][data-part="${selected[i]}"]`).focus();
  } else if (op === "choose" && variant === "A" && matchMedia("(max-width: 890px)").matches) {
    $("editor").scrollIntoView({block: "start"});
  }
});

render();
