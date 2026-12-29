"use strict";

const drafts = new Map();
const emptyPart = () => ({ text: "", motion: "", face: "" });
const emptyTravel = () => ({ text: "" });
const WAIT_MARK = /【\s*(?:等待|停顿)\s*(\d+(?:\.\d+)?)\s*秒\s*】/g;
const readableSeconds = ms => `${Math.round(ms / 100) / 10} 秒`;
const speechDuration = text => {
  let pause = 0;
  const spoken = text.replace(WAIT_MARK, (_, seconds) => { pause += Number(seconds) * 1000; return ""; });
  return Math.ceil(Array.from(spoken.replace(/\s/g, "")).length * 250) + pause;
};
const filled = part => part.text.trim() || part.motion || part.face;
const travelLines = plan => {
  const lines = (plan.travelParts || []).map(line => (line.text || "").trim()).filter(Boolean);
  if (lines.length) return lines;
  return (plan.travelText || "").trim() ? [plan.travelText.trim()] : [];
};
const hasGuide = plan => travelLines(plan).length > 0 || plan.parts.some(filled);
// Older saves only carry travelText; editing normalises to the multi-line travelParts list.
function preparePlan(plan) {
  if (!Array.isArray(plan.travelParts)) plan.travelParts = [];
  const hasLines = plan.travelParts.some(line => (line.text || "").trim());
  if (!hasLines && (plan.travelText || "").trim())
    plan.travelParts = [{ text: plan.travelText.trim() }];
  plan.travelText = "";
  if (!plan.travelParts.length) plan.travelParts.push(emptyTravel());
  return plan;
}
let guideTask = null;
let guideBusy = false;
let travelMode = false;
let library = { motion: [], face: [] };
let loadingAssets = false;
let assetRevision = 0;

function samePoint(a, b) {
  return ["id", "name", "type", "u", "v"].every(key => a[key] === b[key]);
}

function canReplaceGuides() {
  if (guideBusy || touring.busy || !canDiscardProgram()) return false;
  return !Array.from(drafts.values()).some(d => d.dirty) || confirm("切换地图会丢弃未保存的讲解草稿，继续吗？");
}

window.addEventListener("beforeunload", event => {
  if (touring.dirty || Array.from(drafts.values()).some(d => d.dirty)) {
    event.preventDefault();
    event.returnValue = "";
  }
});

function openGuides() {
  drafts.clear();
  assetRevision++;
  loadingAssets = false;
  library = {motion: [], face: []};
  if (isRobotMap()) {
    for (const point of snapshot.points) {
      if (!navigableTypes.has(point.type)) continue;
      const record = snapshot.guides[point.id];
      const plan = preparePlan(record ? structuredClone(record.plan) : {travelText: "", parts: []});
      if (!plan.parts.length) plan.parts.push(emptyPart());
      drafts.set(point.id, {plan, index: 0, travelIndex: 0, dirty: false, feedback: ""});
    }
    loadAssets();
    const first = snapshot.points.find(p => p.type === "NaviPointType_NAVI_POINT") ||
      snapshot.points.find(p => drafts.has(p.id));
    if (first) selectPoint(first);
  }
  showEditor();
}

async function loadAssets() {
  if (!isRobotMap() || loadingAssets) return;
  const revision = ++assetRevision;
  loadingAssets = true;
  $("assets").hidden = true;
  $("refresh-assets").disabled = true;
  try {
    const result = await request("/api/guide/resources", { address: mapAddress });
    if (revision !== assetRevision) return;
    library = result;
    for (const items of Object.values(library)) items.sort((a,b) => a.name.localeCompare(b.name, "zh-CN"));
  } catch (error) {
    if (revision === assetRevision) {
      $("assets").textContent = error.message;
      $("assets").hidden = false;
    }
  } finally {
    if (revision === assetRevision) {
      loadingAssets = false;
      $("refresh-assets").disabled = false;
      showEditor();
    }
  }
}

function currentDraft() {
  if (touring.page === "compose") return editingStop();
  return selection && drafts.get(selection.id);
}

function renderSelect(kind, value, placeholder) {
  const field = $(kind);
  field.replaceChildren(new Option(placeholder, ""));
  for (const item of library[kind]) {
    const option = new Option(`${item.name} · ${item.duration ? readableSeconds(item.duration) : "时长未知"}`, item.key);
    option.disabled = !item.duration;
    field.add(option);
  }
  if (value && !library[kind].some(item => item.key === value)) {
    const name = currentDraft()?.labels?.[value] || snapshot.guides[selection.id]?.labels?.[value] || "已选资源";
    field.add(new Option(`${name}（待核对）`, value));
  }
  field.value = value;
}

function showEditor() {
  const draft = currentDraft();
  $("guide-name").textContent = selection?.name || "选择地图点位";
  $("editor").hidden = !draft;
  $("guide-empty").hidden = Boolean(draft);
  $("guide-actions").hidden = !draft;
  $("save-guide").hidden = touring.page === "compose";
  $("refresh-assets").hidden = !draft || travelMode;
  window.studio?.script();
  if (!draft) {
    $("guide-empty").textContent = isRobotMap() ? "请选择可导航的地图点位。" : "读取机器人的地图后，可编辑讲解。";
    return;
  }
  const {plan, index} = draft;
  const part = plan.parts[index];
  const travel = plan.travelParts || [];
  const travelIndex = Math.max(0, Math.min(draft.travelIndex || 0, travel.length - 1));
  draft.travelIndex = travelIndex;
  $("travel-tab").setAttribute("aria-pressed", String(travelMode));
  $("arrival-tab").setAttribute("aria-pressed", String(!travelMode));
  $("arrival-fields").hidden = travelMode;
  $("part-tabs").hidden = false;
  $("speech-label").textContent = travelMode
    ? `前往${selection.name}途中${travel.length > 1 ? ` · 第 ${travelIndex+1} 段` : ""}`
    : touring.page==="compose" ? `第 ${index+1} 段 · 讲解词` : "语音播报";
  $("speech").value = travelMode ? (travel[travelIndex]?.text || "") : part.text;
  $("try-part").textContent = travelMode ? "原地试播途中语音" : "原地试播本段";
  $("try-station").hidden = travelMode || plan.parts.length < 2;
  $("part-tabs").replaceChildren();
  if (travelMode) {
    for (let j = 0; j < travel.length; j++) {
      const button = document.createElement("button");
      button.className = "button";
      button.textContent = `第 ${j + 1} 段`;
      button.setAttribute("aria-pressed", String(j === travelIndex));
      button.onclick = () => { draft.travelIndex = j; showEditor(); };
      $("part-tabs").append(button);
    }
  } else {
    for (let j = 0; j < plan.parts.length; j++) {
      const button = document.createElement("button");
      button.className = "button";
      button.textContent = `第 ${j + 1} 段`;
      button.setAttribute("aria-pressed", String(j === index));
      button.onclick = () => { draft.index = j; showEditor(); };
      $("part-tabs").append(button);
    }
  }
  const add = document.createElement("button");
  add.className = "link";
  add.textContent = "＋ 加一段";
  add.onclick = () => {
    const compose=touring.page==="compose";
    if (travelMode) {
      draft.travelIndex = compose ? travelIndex+1 : travel.length;
      plan.travelParts.splice(draft.travelIndex,0,emptyTravel());
      changed();
      showEditor();
      $("speech").focus();
      return;
    }
    const fresh = emptyPart();
    if (compose && plan.parts[index]?.display)
      fresh.display = structuredClone(plan.parts[index].display);
    draft.index = compose ? index+1 : plan.parts.length;
    plan.parts.splice(draft.index,0,fresh);
    travelMode=false;
    changed();
    showEditor();
    $("speech").focus();
  };
  $("part-tabs").append(add);
  const activeIndex = travelMode ? travelIndex : index;
  const activeLength = travelMode ? travel.length : plan.parts.length;
  $("earlier").disabled = !activeIndex;
  $("later").disabled = activeIndex === activeLength - 1;
  $("remove-part").textContent = activeLength === 1 ? "清空本段" : "删除本段";
  renderSelect("motion", part.motion, "不做动作");
  renderSelect("face", part.face, "沿用默认表情");
  window.hallUI?.editor(part);
  renderDraft();
}

function renderDraft() {
  const {plan, index, dirty, feedback} = currentDraft();
  const part = plan.parts[index];
  const duration = speechDuration($("speech").value);
  $("estimate").textContent = duration ? `约 ${readableSeconds(duration)}` : "跳过语音";
  const tracks = $("tracks");
  tracks.replaceChildren();
  if (!travelMode) {
    const times = [
      ["语音", duration, "speech"],
      ["动作", library.motion.find(item => item.key === part.motion)?.duration, "motion"],
      ["表情", library.face.find(item => item.key === part.face)?.duration, "face"]
    ];
    const total = Math.max(...times.map(([, ms]) => ms || 0));
    for (const [label, ms, kind] of times) {
      if (!ms) continue;
      const row = document.createElement("div");
      row.className = "track " + kind;
      const rail = document.createElement("span");
      const fill = document.createElement("i");
      fill.style.width = `${100 * ms / total}%`;
      rail.append(fill);
      row.append(label, rail, readableSeconds(ms));
      tracks.append(row);
    }
  }
  const record = touring.page === "compose" ? editingStop() : snapshot.guides[selection.id];
  const relocated = record && !samePoint(record.point, selection);
  const hint = $("draft-state");
  hint.textContent = relocated ? "点位已变化，请核对后重新保存。" : feedback;
  hint.hidden = !hint.textContent;
  $("save-guide").textContent = dirty ? "保存修改" : "保存此点";
  renderGuideControls();
}

function changed() {
  const draft = currentDraft();
  draft.dirty = true;
  if (touring.page === "compose") programChanged();
  draft.feedback = "";
  renderDraft();
}

function movePart(delta) {
  const draft = currentDraft();
  if (travelMode) {
    const lines = draft.plan.travelParts;
    const current = draft.travelIndex;
    const next = current + delta;
    if (next < 0 || next >= lines.length) return;
    [lines[next], lines[current]] = [lines[current], lines[next]];
    draft.travelIndex = next;
  } else {
    const {plan, index} = draft;
    const next = index + delta;
    [plan.parts[next], plan.parts[index]] = [plan.parts[index], plan.parts[next]];
    draft.index = next;
  }
  changed();
  showEditor();
}

$("earlier").onclick = () => movePart(-1);
$("later").onclick = () => movePart(1);
$("remove-part").onclick = () => {
  const draft = currentDraft();
  const list = travelMode ? draft.plan.travelParts : draft.plan.parts;
  const current = travelMode ? draft.travelIndex : draft.index;
  list.splice(current, 1);
  if (!list.length) list.push(travelMode ? emptyTravel() : emptyPart());
  const next = Math.min(current, list.length - 1);
  if (travelMode) draft.travelIndex = next; else draft.index = next;
  changed();
  showEditor();
};
$("speech").oninput = event => {
  const draft = currentDraft();
  const {plan,index} = draft;
  if (travelMode) {
    const at = Math.max(0, Math.min(draft.travelIndex || 0, plan.travelParts.length - 1));
    draft.travelIndex = at;
    plan.travelParts[at].text = event.target.value;
  } else plan.parts[index].text = event.target.value;
  changed();
};
$("insert-pause").onclick = () => {
  if (!currentDraft()) return;
  const entered = prompt("停顿几秒？（大于 0，不超过 60）", "3");
  if (entered === null) return;
  const seconds = entered.trim();
  if (!/^\d+(?:\.\d+)?$/.test(seconds) || Number(seconds) <= 0 || Number(seconds) > 60) {
    alert("请输入大于 0 且不超过 60 的秒数，例如 3 或 1.5。");
    return;
  }
  const mark = `【等待${seconds}秒】`;
  const box = $("speech");
  const start = box.selectionStart ?? box.value.length;
  const end = box.selectionEnd ?? start;
  box.value = box.value.slice(0, start) + mark + box.value.slice(end);
  box.focus();
  box.setSelectionRange(start + mark.length, start + mark.length);
  box.dispatchEvent(new Event("input", { bubbles: true }));
};
for (const kind of ["motion","face"]) {
  $(kind).onchange = event => {
    const {plan,index} = currentDraft();
    plan.parts[index][kind] = event.target.value;
    changed();
  };
}
$("refresh-assets").onclick = loadAssets;
$("travel-tab").onclick = () => { travelMode = true; showEditor(); };
$("arrival-tab").onclick = () => { travelMode = false; showEditor(); };

function renderGuideControls() {
  const active = Boolean(guideTask?.active);
  // Guides can be saved for any map read from the robot. Trying them needs the robot on it.
  const away = !isCurrentMap();
  const blocked = busy || guideBusy || navigationBusy || touring.busy || !isRobotMap();
  const draft = currentDraft();
  if (draft) {
    const part = draft.plan.parts[draft.index];
    const travel = draft.plan.travelParts || [];
    const travelIndex = Math.max(0, Math.min(draft.travelIndex || 0, travel.length - 1));
    const travelLine = travel[travelIndex]?.text || "";
    const locked = blocked || away || active || navigationTask?.active || touring.live?.active;
    $("try-part").disabled = locked || !(travelMode ? travelLine.trim() : filled(part));
    $("try-station").disabled = locked || !draft.plan.parts.some(filled);
    $("save-guide").disabled = blocked;
    $("try-part").title = $("try-station").title = away ? "机器人当前不在这张地图上，定位后才能试播。" : "";
  }
  $("live-guide").hidden = guideTask?.phase !== "error";
  if (!$("live-guide").hidden) $("live-guide").textContent = guideTask.name + " · " + guideTask.message;
  $("guide-stop").hidden = !active;
  $("guide-stop").textContent = navigationTask?.active ? "只停止讲解" : "停止讲解";
  $("guide-stop").disabled = guideBusy;
}

async function guideCommand(path, payload) {
  if (guideBusy) return;
  guideBusy = true;
  navRevision++;
  clearTimeout(pollTimer);
  $("error").hidden = true;
  renderNavigation();
  try {
    guideTask = await request("/api/guide/" + path, payload);
  } catch (error) {
    $("error").textContent = error.message;
    $("error").hidden = false;
    $("error").scrollIntoView({block:"nearest"});
  } finally {
    guideBusy = false;
    renderNavigation();
    schedulePoll(250);
  }
}

function pointRequest() {
  return {address: mapAddress, map_id: snapshot.id, point: selection};
}

async function saveGuide() {
  if (guideBusy || !isRobotMap()) return;
  const draft = currentDraft();
  const point = selection;
  const previous = snapshot.guides[point.id];
  const payload = {...pointRequest(), revision: previous?.revision || "", plan: structuredClone(draft.plan)};
  guideBusy = true;
  draft.feedback = "";
  renderNavigation();
  renderDraft();
  try {
    const result = await request("/api/guide/save", payload);
    snapshot.guides[point.id] = result;
    if (JSON.stringify(payload.plan) === JSON.stringify(draft.plan)) {
      draft.dirty = false;
      draft.plan = preparePlan(structuredClone(result.plan));
      if (!draft.plan.parts.length) draft.plan.parts.push(emptyPart());
      draft.index = Math.min(draft.index, draft.plan.parts.length - 1);
      draft.travelIndex = Math.min(draft.travelIndex || 0, draft.plan.travelParts.length - 1);
    }
  } catch (error) {
    draft.feedback = error.message;
    draft.dirty = true;
  } finally {
    guideBusy = false;
    showEditor();
    renderNavigation();
  }
}

$("save-guide").onclick = saveGuide;

function tryPlayback(all) {
  if (!isCurrentMap() || guideBusy) return;
  const draft = currentDraft();
  const {plan,index} = draft;
  let parts;
  if (travelMode) {
    const travel = plan.travelParts || [];
    const travelIndex = Math.max(0, Math.min(draft.travelIndex || 0, travel.length - 1));
    parts = [{text: travel[travelIndex]?.text || ""}];
  } else {
    parts = all ? plan.parts.filter(filled) : [plan.parts[index]];
  }
  guideCommand("preview", {...pointRequest(), plan: {parts}});
}

$("try-part").onclick = () => tryPlayback(false);
$("try-station").onclick = () => tryPlayback(true);
$("guide-stop").onclick = () => guideCommand("control", {run_id: guideTask.id});
