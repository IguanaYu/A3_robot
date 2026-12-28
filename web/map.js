"use strict";

const $ = (id) => document.getElementById(id);
const address = $("address");
const viewport = $("viewport");
const layer = $("map-layer");
const markers = $("markers");
const pointList = $("point-list");
const pointButtons = new Map();
const markerButtons = new Map();
const view = { fit: 1, zoom: 1, x: 0, y: 0 };
let snapshot = null;
let mapAddress = "";
let busy = false;
let drag = null;
let selection = null;
let navigationTask = null;
let navigationBusy = false;
let navigationPending = "";
let navError = "";
let navPollError = "";
let pollTimer;
let navRevision = 0;
let voiceSession = null;
let simulationChat = null;
let switchingVoice = false;
let voiceError = "";
let checkingChat = false;
let poseTimer;
let poseRevision = 0;
let posePending = false;
let poseHeading = null;
let mapChoices = [];
let workingMap = "";
let chosenMap = savedChoice();

const POSE_INTERVAL_MS = 1000;
const POSE_RETRY_MS = 3000;

const navigableTypes = new Set(["NaviPointType_NAVI_POINT", "NaviPointType_STANDBY_POINT", "NaviPointType_CHARGE_POINT"]);

function savedAddress() {
  try {
    return localStorage.getItem("a3u-map-address");
  } catch {
    return null;
  }
}

function rememberAddress() {
  try {
    localStorage.setItem("a3u-map-address", address.value.trim());
  } catch {
    // The input remains usable when browser storage is disabled.
  }
}

function savedChoice() {
  try {
    return localStorage.getItem("a3u-map-choice") || "";
  } catch {
    return "";
  }
}

function rememberChoice(id) {
  try {
    if (id) localStorage.setItem("a3u-map-choice", id);
    else localStorage.removeItem("a3u-map-choice");
  } catch {
    // The selector still works when browser storage is disabled.
  }
}

address.value = savedAddress() || address.value;

async function request(path, data) {
  const options = { cache: "no-store" };
  if (data) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("无法访问本机地图服务，请确认服务正在运行。");
  }
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(typeof result.detail === "string" ? result.detail : "请求失败，请检查输入。");
    error.status = response.status;
    throw error;
  }
  return result;
}

function setStatus(id, state, label) {
  const indicator = $(id);
  indicator.dataset.state = state;
  if (indicator.textContent !== label) indicator.textContent = label;
}

function setSource(state, label) {
  const source = $("source");
  source.dataset.state = state;
  source.textContent = label;
  source.hidden = false;
  $("read-pose").hidden = state !== "robot";
  if (state !== "robot") clearPose();
  renderMapNotice();
  renderMapChoice();
  renderNavigation();
}

// Editing needs a map that was read from the robot. Moving also needs the robot to be working on it.
function isRobotMap() {
  return snapshot?.source === "robot" && ["robot", "other"].includes($("source").dataset.state) &&
    address.value.trim() === mapAddress;
}

function renderMapNotice() {
  const away = snapshot?.source === "robot" && $("source").dataset.state === "other";
  $("map-notice").hidden = !away;
  if (!away) return;
  $("map-notice").textContent = `机器人当前在「${workingMap || "另一张地图"}」。这里可以查看地图、编排和载入节目；` +
    "试播、前往和播放，要先用遥控器把机器人定位到这张地图，再重新读取。";
}

function renderMapChoice() {
  const select = $("map-choice");
  const shown = snapshot?.source === "robot" && $("source").dataset.state !== "stale" ? snapshot.id : "";
  $("map-choice-wrap").hidden = !mapChoices.length;
  if (mapChoices.length) {
    select.replaceChildren(new Option("跟随机器人当前地图", ""),
      ...mapChoices.map(m => new Option(m.name + (m.current ? "（机器人当前）" : ""), m.id)));
    select.value = chosenMap = mapChoices.some(m => m.id === shown) ? shown : "";
    const picked = mapChoices.find(m => m.id === select.value);
    $("read").textContent = picked && !picked.current ? "读取所选地图" : "读取当前地图";
  }
  select.disabled = busy || !mapChoices.length;
}

async function refreshMapChoices() {
  const target = mapAddress;
  try {
    const result = await request("/api/maps", { address: target });
    if (mapAddress !== target) return;
    mapChoices = result.maps;
    workingMap = result.maps.find(m => m.current)?.name || "";
  } catch {
    // Older helpers cannot list maps; the working map can still be read.
    mapChoices = [];
    workingMap = "";
  }
  renderMapNotice();
  renderMapChoice();
}

async function run(button, pendingText, action, deviceRequest = false) {
  if (busy) return;
  busy = true;
  renderNavigation();
  const originalText = button.textContent;
  button.textContent = pendingText;
  const inputs = [address, $("check"), $("read"), $("read-pose"), $("map-choice")];
  inputs.forEach((input) => { input.disabled = true; });
  $("device-error").textContent = "";
  try {
    await action();
    return true;
  } catch (error) {
    if (deviceRequest) {
      setStatus("connection", "error", "未确认在线");
      if (snapshot?.source === "robot") setSource("stale", "上次读取");
    }
    $("device-error").textContent = error.message;
    if (!snapshot) {
      $("map-name").textContent = "尚未读取地图";
      $("placeholder").textContent = "未能读取地图，请在右上角设置中重试。";
      $("placeholder").hidden = false;
    }
  } finally {
    button.textContent = originalText;
    inputs.forEach((input) => { input.disabled = false; });
    busy = false;
    $("read-pose").disabled = posePending;
    renderMapChoice();
    schedulePose();
    renderNavigation();
  }
}

function pointKind(type) {
  if (type === "NaviPointType_NAVI_POINT") return ["navigation", "导航点"];
  if (type === "NaviPointType_STANDBY_POINT") return ["station", "待机点"];
  if (type === "NaviPointType_CHARGE_POINT") return ["station", "充电点"];
  return ["other", "其他点位"];
}

function selectPoint(point, stationIndex) {
  if (pickTourPoint(point, stationIndex)) return;
  selection = point;
  showEditor();
  if (!navigationTask?.active) navError = "";
  renderNavigation();
  pointButtons.forEach((button, id) => button.setAttribute("aria-pressed", String(id === point.id)));
  markerButtons.forEach((button, id) => button.setAttribute("aria-pressed", String(id === point.id)));
  if (touring.page === "play" && matchMedia("(max-width:920px)").matches)
    $("tour-side").scrollIntoView({block:"nearest"});
  if (point.u === null) return;
  const scale = view.zoom * view.fit;
  const x = view.x + point.u * scale;
  const y = view.y + point.v * scale;
  if (x < 18 || x > viewport.clientWidth - 18 || y < 18 || y > viewport.clientHeight - 55) {
    view.x = viewport.clientWidth / 2 - point.u * scale;
    view.y = viewport.clientHeight / 2 - point.v * scale;
    renderView();
  }
}

function renderPoints() {
  pointButtons.clear();
  markerButtons.clear();
  markers.replaceChildren();
  pointList.replaceChildren();
  $("point-count").textContent = snapshot.warning ? "—" : snapshot.points.length;
  const message = snapshot.warning || (snapshot.points.length ? "" : "当前地图没有已录点位。");
  $("points-status").textContent = message;
  $("points-status").hidden = !message;
  for (const point of snapshot.points) {
    const [kind, typeLabel] = pointKind(point.type);
    const row = document.createElement("button");
    row.className = "point-row";
    row.type = "button";
    row.setAttribute("aria-pressed", "false");
    row.addEventListener("click", () => selectPoint(point));
    const dot = document.createElement("span");
    dot.className = "point-dot";
    dot.dataset.kind = kind;
    const name = document.createElement("span");
    name.className = "point-name";
    name.textContent = point.name;
    row.append(dot, name);
    const item = document.createElement("li");
    item.append(row);
    pointList.append(item);
    pointButtons.set(point.id, row);

    if (point.u === null || point.v === null) continue;
    const marker = document.createElement("button");
    marker.className = "map-marker";
    marker.type = "button";
    marker.dataset.kind = kind;
    marker.style.left = `${point.u / snapshot.width * 100}%`;
    marker.style.top = `${point.v / snapshot.height * 100}%`;
    marker.classList.toggle("label-left", point.u > snapshot.width * 0.65);
    marker.setAttribute("aria-label", `${point.name} · ${typeLabel}`);
    marker.setAttribute("aria-pressed", "false");
    marker.textContent = point.id.length <= 2 ? point.id : "•";
    const label = document.createElement("span");
    label.textContent = point.name;
    label.setAttribute("aria-hidden", "true");
    marker.append(label);
    marker.addEventListener("click", () => selectPoint(point));
    markers.append(marker);
    markerButtons.set(point.id, marker);
  }
}

async function showSnapshot(data, deviceAddress = "") {
  const image = new Image();
  image.src = data.image;
  await image.decode().catch(() => { throw new Error("地图图片无法显示，请重新读取。"); });
  snapshot = data;
  mapAddress = deviceAddress;
  resetTourView();
  selection = null;
  clearPose();
  const isSample = data.source === "sample";
  // "other": read from the robot, but the robot is working on a different map.
  const away = data.source === "robot" && data.current === false;
  $("map-name").textContent = data.name;
  $("map-image").src = data.image;
  $("placeholder").hidden = true;
  layer.hidden = false;
  $("map-controls").hidden = false;
  viewport.classList.add("ready");
  setSource(isSample ? "sample" : away ? "other" : "robot",
    isSample ? "历史样例" : away ? "机器人不在此地图" : "机器人当前地图");
  renderPoints();
  openGuides();
  resetView();
}

function clearPose() {
  poseRevision += 1;
  clearTimeout(poseTimer);
  hidePoseMarker();
  $("read-pose").removeAttribute("title");
}

function hidePoseMarker() {
  $("robot-pose").hidden = true;
  $("robot-pose").dataset.tracking = "false";
  arrangeTourLabels();
  poseHeading = null;
}

function showPose(pose) {
  if (pose.map_id !== snapshot.id || pose.width !== snapshot.width || pose.height !== snapshot.height) {
    throw new Error("定位坐标与已显示的底图不匹配，请重新读取地图。");
  }
  const marker = $("robot-pose");
  marker.dataset.tracking = String(!marker.hidden);
  marker.style.left = `${pose.u / snapshot.width * 100}%`;
  marker.style.top = `${pose.v / snapshot.height * 100}%`;
  const heading = pose.heading_degrees;
  // Keep the short turn when successive samples cross ±180°.
  poseHeading = poseHeading === null ? heading : poseHeading + ((heading - poseHeading) % 360 + 540) % 360 - 180;
  marker.style.setProperty("--heading", `${poseHeading}deg`);
  marker.hidden = false;
  arrangeTourLabels();
  $("read-pose").removeAttribute("title");
}

function canRefreshPose() {
  return isCurrentMap() && !document.hidden && !posePending && !busy;
}

function schedulePose(delay = 0) {
  clearTimeout(poseTimer);
  if (canRefreshPose()) poseTimer = setTimeout(refreshPose, delay);
}

async function refreshPose() {
  clearTimeout(poseTimer);
  if (!canRefreshPose()) return;
  posePending = true;
  $("read-pose").disabled = true;
  const revision = poseRevision;
  const start = performance.now();
  let nextDelay = POSE_RETRY_MS;
  try {
    const pose = await request("/api/pose", { address: mapAddress, map_id: snapshot.id });
    if (revision === poseRevision) {
      showPose(pose);
      setStatus("connection", "online", "已连接");
      nextDelay = Math.max(0, POSE_INTERVAL_MS - (performance.now() - start));
    }
  } catch (error) {
    if (revision === poseRevision) {
      if (error.status === 409) setSource("stale", "上次读取");
      setStatus("connection", "error", "未确认在线");
      hidePoseMarker();
      $("read-pose").title = error.message;
    }
  } finally {
    posePending = false;
    $("read-pose").disabled = busy;
    schedulePose(revision === poseRevision ? nextDelay : 0);
  }
}

function renderView() {
  if (!snapshot) return;
  const width = snapshot.width * view.fit * view.zoom;
  const height = snapshot.height * view.fit * view.zoom;
  view.x = Math.min(viewport.clientWidth - 32, Math.max(32 - width, view.x));
  view.y = Math.min(viewport.clientHeight - 32, Math.max(32 - height, view.y));
  layer.style.width = `${width}px`;
  layer.style.height = `${height}px`;
  layer.style.transform = `translate(${view.x}px, ${view.y}px)`;
  arrangeTourLabels();
  $("scale").textContent = `${Math.round(view.zoom * 100)}%`;
}

function resetView() {
  if (!snapshot) return;
  const width = viewport.clientWidth;
  const height = viewport.clientHeight;
  const padding = width < 560 ? 20 : 56;
  view.fit = Math.max(0.01, Math.min((width - padding) / snapshot.width, (height - padding) / snapshot.height));
  view.zoom = 1;
  view.x = (width - snapshot.width * view.fit) / 2;
  view.y = (height - snapshot.height * view.fit) / 2;
  renderView();
}

function zoomBy(factor, x = viewport.clientWidth / 2, y = viewport.clientHeight / 2) {
  const zoom = Math.min(6, Math.max(.35, view.zoom * factor));
  const ratio = zoom / view.zoom;
  view.x = x - (x - view.x) * ratio;
  view.y = y - (y - view.y) * ratio;
  view.zoom = zoom;
  renderView();
}

new ResizeObserver(resetView).observe(viewport);
$("zoom-in").addEventListener("click", () => zoomBy(1.25));
$("zoom-out").addEventListener("click", () => zoomBy(1 / 1.25));
$("fit").addEventListener("click", resetView);
viewport.addEventListener("wheel", (event) => {
  if (!snapshot || event.target.closest(".map-controls") || event.ctrlKey || event.metaKey) return;
  event.preventDefault();
  const rect = viewport.getBoundingClientRect();
  zoomBy(event.deltaY < 0 ? 1.12 : 1 / 1.12, event.clientX - rect.left, event.clientY - rect.top);
}, { passive: false });
viewport.addEventListener("keydown", (event) => {
  if (!snapshot || event.target !== viewport || event.ctrlKey || event.metaKey) return;
  const commands = {
    "+": () => zoomBy(1.25), "=": () => zoomBy(1.25), "-": () => zoomBy(1 / 1.25), "0": resetView,
    ArrowLeft: () => { view.x -= 30; renderView(); }, ArrowRight: () => { view.x += 30; renderView(); },
    ArrowUp: () => { view.y -= 30; renderView(); }, ArrowDown: () => { view.y += 30; renderView(); },
  };
  if (Object.hasOwn(commands, event.key)) {
    event.preventDefault();
    commands[event.key]();
  }
});
viewport.addEventListener("pointerdown", (event) => {
  if (!snapshot || drag || event.button !== 0 || event.target.closest(".map-controls, button")) return;
  drag = { id: event.pointerId, x: event.clientX - view.x, y: event.clientY - view.y };
  viewport.setPointerCapture(event.pointerId);
  viewport.classList.add("dragging");
});
viewport.addEventListener("pointermove", (event) => {
  if (event.pointerId !== drag?.id) return;
  view.x = event.clientX - drag.x;
  view.y = event.clientY - drag.y;
  renderView();
});
viewport.addEventListener("lostpointercapture", (event) => {
  if (event.pointerId !== drag?.id) return;
  drag = null;
  viewport.classList.remove("dragging");
});

function showSettings(open) {
  $("settings-panel").hidden = !open;
  $("settings-toggle").setAttribute("aria-expanded", String(open));
  if (open && !window.offlineLab) checkChat();
}

$("settings-toggle").addEventListener("click", () => showSettings($("settings-panel").hidden));
document.addEventListener("click", event => {
  if (!event.target.closest(".settings")) showSettings(false);
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !$("settings-panel").hidden) {
    showSettings(false);
    $("settings-toggle").focus();
  }
});

address.addEventListener("input", () => {
  $("device-error").textContent = "";
  setStatus("connection", "", "未连接");
  if (snapshot?.source === "robot" && address.value.trim() !== mapAddress) {
    clearPose();
    setSource("stale", "上次读取");
  }
});

$("check").addEventListener("click", () => {
  if (!address.reportValidity()) return;
  run($("check"), "测试中…", async () => {
    await request("/api/connection", { address: address.value.trim() });
    rememberAddress();
    setStatus("connection", "online", "已连接");
  }, true);
});

$("device").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!canReplaceGuides()) return;
  clearPose();
  readMap();
});

$("map-choice").addEventListener("change", () => {
  chosenMap = $("map-choice").value;
  if (!canReplaceGuides()) return renderMapChoice();
  clearPose();
  readMap();
});

async function readMap() {
  const target = address.value.trim();
  const choice = chosenMap;
  const loaded = await run($("read"), "读取中…", async () => {
    let data;
    try {
      data = await request("/api/map", choice ? { address: target, map_id: choice } : { address: target });
    } catch (error) {
      // A remembered map may have been deleted. Read the working map instead.
      if (!choice) throw error;
      chosenMap = "";
      data = await request("/api/map", { address: target });
    }
    await showSnapshot(data, target);
    rememberAddress();
    rememberChoice(chosenMap);
    setStatus("connection", "online", "已连接");
    await refreshMapChoices();
  }, true);
  if (loaded && !window.offlineLab) autoStartGuide();
}

$("read-pose").addEventListener("click", refreshPose);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearPose();
  else schedulePose();
});

function loadSample() {
  if (!canReplaceGuides()) return;
  return run($("read"), "加载中…", async () => showSnapshot(await request("/api/sample")));
}

function isCurrentMap() {
  return isRobotMap() && $("source").dataset.state === "robot";
}

function setSwitch(id, checked, disabled) {
  $(id).setAttribute("aria-checked", String(Boolean(checked)));
  $(id).disabled = Boolean(disabled);
}

async function checkChat() {
  if (checkingChat || $("settings-panel").hidden || !voiceSession?.deepseek?.enabled) return;
  checkingChat = true;
  renderVoice();
  try {
    const previous = voiceSession;
    const result = await request("/api/voice/check", {});
    if (!switchingVoice && voiceSession === previous) voiceSession = result;
  } catch (error) {
    voiceError = error.message;
  } finally {
    checkingChat = false;
    renderVoice();
    schedulePoll(0);
  }
}

function renderVoice() {
  const sdk = voiceSession;
  const connected = Boolean(sdk?.enabled);
  const guiding = connected && !sdk.connection_only;
  const chat = connected && sdk.deepseek;
  const ready = isCurrentMap() && !snapshot.warning;
  const waiting = connected && !guiding && sdk.auto_guide;
  const blocked = switchingVoice || busy || window.offlineLab;
  setSwitch("sdk-toggle", connected, blocked);
  if (window.offlineLab) {
    const sim=simulationChat;
    const label=!sim?"旧版服务":!sim.available?"未配置":sim.enabled?"已开启":"已关闭";
    setSwitch("chat-toggle",sim?.enabled,switchingVoice || !sim?.available);
    setStatus("chat-state",sim?.enabled?"online":"",label);
  } else {
    setSwitch("chat-toggle",chat?.enabled,blocked || !chat?.available);
  }
  setSwitch("voice-toggle", guiding || (waiting && !ready), blocked || !connected || (!guiding && !waiting && !ready));

  const lab = window.offlineLab;
  const kb = lab ? simulationChat?.knowledge : sdk?.knowledge;
  const chatOn = lab ? simulationChat?.enabled : chat?.enabled;
  const disconnected = !lab && !sdk?.authenticated;
  setSwitch("kb-toggle", kb?.enabled, (lab ? switchingVoice : blocked) ||
    !kb?.available || !chatOn || (disconnected && !kb.enabled));
  const kbLabel = disconnected ? "未连接" : !kb?.available ? "未配置" : !kb.enabled ? "未开启" :
    checkingChat ? "检查中" : kb.error ? "连接失败" : kb.verified ? "已连接" : "已开启";
  setStatus("kb-state", disconnected || !kb?.enabled || checkingChat ? "" : kb.error ? "error" : "online", kbLabel);
  const kbError = kb?.enabled && kb.error;
  $("kb-notice").textContent = !kb ? "" : !kb.available ?
    "知识库需在 voice.local.json 配置灵心应用凭证和 knowledge.agent_code。" :
    (chatOn ? "" : "请先开启 DeepSeek 问答。") +
    "开启知识库后，节目追问会发往灵心检索，命中片段会随问题发给 DeepSeek。";

  if (!connected) setStatus("voice-state", "", switchingVoice ? "连接中" : "未连接");
  else if (sdk.authenticated) setStatus("voice-state", "online", sdk.online ? "智能体在线" : "已连接 · 待上线");
  else if (sdk.message === "正在连接灵心") setStatus("voice-state", "", "连接中");
  else setStatus("voice-state", "error", "连接异常");

  const chatNotice="使用 DeepSeek 时会发送本轮提问、当前站点、讲解进度、画面信息和本页讲稿摘录，可能产生 API 费用。";
  if (window.offlineLab) {
    $("voice-detail").textContent=!simulationChat ? "当前服务不支持模拟问答，请用新版工作台。" :
      !simulationChat.available ? "配置 DeepSeek API Key 后重新启动模拟工作台。" : chatNotice+"机器人和屏幕仍为模拟。";
    $("voice-error").textContent=[voiceError,kbError].filter(Boolean).join(" · ");
    setStatus("guide-mode","","模拟");
    return;
  }
  if (!connected) setStatus("chat-state", "", "未连接");
  else if (!chat?.available) setStatus("chat-state", "", "未配置");
  else if (!chat.enabled) setStatus("chat-state", "", "已关闭");
  else if (chat.busy) setStatus("chat-state", "online", "回答中");
  else if (checkingChat) setStatus("chat-state", "", "检查中");
  else if (chat.probe_error) setStatus("chat-state", "error", "连接失败");
  else if (chat.verified) setStatus("chat-state", "online", "已连接");
  else if (chat.error) setStatus("chat-state", "error", "请求失败");
  else setStatus("chat-state", "", "已开启 · 待验证");

  if (sdk?.program) setStatus("guide-mode", "", "节目控制优先");
  else if (guiding) setStatus("guide-mode", sdk.online ? "online" : "", sdk.online ? "已开启" : "等待上线");
  else if (waiting && !ready) setStatus("guide-mode", "", "等待读图");
  else setStatus("guide-mode", "", "已关闭");

  const sameMap = ready && sdk?.address === snapshot.address && sdk.map_id === snapshot.id;
  $("voice-detail").textContent = guiding ? (sameMap ? "带路地图 · " : "仍绑定原地图 · ") +
    sdk.map_name + " / " + new URL(sdk.address).host : "";
  if (sdk?.program && chat?.available) $("voice-detail").textContent+=" "+chatNotice;
  $("voice-error").textContent = [voiceError, connected && !sdk.authenticated && sdk.message !== "正在连接灵心" && sdk.message,
    chat?.probe_error || (chat?.error && "上次问答 · " + chat.error), kbError].filter(Boolean).join(" · ");
}

function autoStartGuide() {
  if (!busy && isCurrentMap() && !snapshot.warning && voiceSession?.enabled &&
      voiceSession.connection_only && voiceSession.auto_guide) {
    return switchVoice("start", {address: mapAddress, map_id: snapshot.id, automatic: true});
  }
}

async function switchVoice(action, data = {}) {
  if (switchingVoice) return;
  switchingVoice = true;
  voiceError = "";
  renderVoice();
  try {
    voiceSession = await request("/api/voice/" + action, data);
  } catch (error) {
    voiceError = error.message;
  } finally {
    switchingVoice = false;
    renderVoice();
    schedulePoll(0);
  }
  if (!voiceError && (action === "connect" || action === "chat" || (action === "knowledge" && data.enabled))) checkChat();
  if (action === "connect" && !voiceError) return autoStartGuide();
}

$("sdk-toggle").addEventListener("click", () => switchVoice(voiceSession?.enabled ? "stop" : "connect"));
async function switchSimulation(action, enabled) {
  if (switchingVoice) return;
  switchingVoice=true;
  voiceError="";
  renderVoice();
  try {
    simulationChat=await request("/api/tour/simulate/"+action, {enabled});
  } catch (error) {
    voiceError=error.message;
  } finally {
    switchingVoice=false;
    renderNavigation();
    schedulePoll(0);
  }
}
function toggleChat() {
  if (!window.offlineLab) return switchVoice("chat", {enabled: !voiceSession.deepseek.enabled});
  if (simulationChat?.available) return switchSimulation("chat", !simulationChat.enabled);
}
function toggleKnowledge() {
  if (!window.offlineLab) return switchVoice("knowledge", {enabled: !voiceSession.knowledge.enabled});
  if (simulationChat?.knowledge?.available) return switchSimulation("knowledge", !simulationChat.knowledge.enabled);
}
$("chat-toggle").addEventListener("click",toggleChat);
$("kb-toggle").addEventListener("click",toggleKnowledge);
$("voice-toggle").addEventListener("click", () => {
  if ($("voice-toggle").getAttribute("aria-checked") === "true") switchVoice("unguided");
  else if (isCurrentMap() && !snapshot.warning) switchVoice("start", {address: mapAddress, map_id: snapshot.id});
});

function renderNavigation() {
  renderVoice();
  const task = navigationTask;
  const onMap = isCurrentMap();
  const active = Boolean(task?.active);
  const canStart = onMap && selection && navigableTypes.has(selection.type);
  const panel = $("navigation-panel");
  const tourTrip = touring.live?.active && task?.source === "tour";
  if (active && !tourTrip && !panel.classList.contains("in-transit")) {
    panel.classList.add("in-transit");
    $("live-guide").before(panel);
    panel.scrollIntoView({block: "nearest"});
  } else if ((!active || tourTrip) && panel.classList.contains("in-transit")) {
    panel.classList.remove("in-transit");
    $("point-actions").append(panel);
  }
  $("navigation-panel").hidden = tourTrip || (!active && (touring.page !== "map" || !onMap) && !navError && !navPollError);
  $("nav-target").hidden = !active;
  $("nav-target").textContent = active ? (task.source === "voice" ? "语音带路 · " : "") + "前往 " + task.name : "";
  $("nav-start").hidden = active;
  $("nav-start").disabled = !canStart || busy || navigationBusy || guideBusy || touring.busy || touring.live?.active || Boolean(guideTask?.active);
  $("nav-cancel").hidden = !active || !task.id;
  $("nav-cancel").disabled = navigationBusy;
  $("nav-review").hidden = !active || task.state !== "unknown";
  $("nav-review").disabled = navigationBusy;
  const status = $("nav-status");
  const distance = active && task.state !== "unknown" && task.remaining !== null ? ` 剩余 ${task.remaining.toFixed(1)} m。` : "";
  const error = navError || navPollError;
  status.textContent = navigationPending || error || (active ? task.message + distance : "");
  status.dataset.state = error ? "unknown" : task?.state || "";
  status.hidden = !status.textContent;
  renderGuideControls();
  renderTour();
}

function schedulePoll(delay = 1250) {
  clearTimeout(pollTimer);
  if (!navigationBusy) pollTimer = setTimeout(pollNavigation, delay);
}

async function pollNavigation() {
  const revision = navRevision;
  const previousVoice = voiceSession;
  try {
    const result = await request("/api/navigation/task");
    if (revision !== navRevision || navigationBusy) return;
    // Older local workers still serve these files. Keep their running trips controllable.
    if (["8010", "8011"].includes(location.port) && (result.guide_version || 0) < 3 &&
        !result.task?.active && !result.guide?.active) {
      const upgraded = new URL(location.href);
      upgraded.port = "8012";
      location.replace(upgraded);
      return "redirect";
    }
    if (navigationTask?.active && result.task?.state === "failed") navError = result.task.message;
    navigationTask = result.task;
    guideTask = result.guide;
    touring.live = result.tour;
    touring.supported = result.guide_version >= 4;
    window.offlineLab = result.offline === true;
    if (!switchingVoice) simulationChat=result.simulation_chat;
    $("lab-badge").hidden = !window.offlineLab;
    if (!switchingVoice && voiceSession === previousVoice) voiceSession = result.voice;
    navPollError = "";
  } catch (error) {
    if (revision !== navRevision || navigationBusy) return;
    navPollError = `暂时无法读取导航状态。 ${error.message}`;
  }
  renderNavigation();
  if ((navigationTask?.active && navigationTask.id) || guideTask?.active || navPollError || touring.live?.active) schedulePoll(700);
  else if (voiceSession?.enabled) schedulePoll(1200);
  else schedulePoll(2200);
}

async function sendNavigation(path, data) {
  if (navigationBusy) return;
  navigationBusy = true;
  navigationPending = { start: "正在发送导航请求…", cancel: "正在发送取消请求…", review: "正在核对机器人状态…" }[path];
  navRevision += 1;
  clearTimeout(pollTimer);
  navError = "";
  navPollError = "";
  renderNavigation();
  try {
    navigationTask = await request(`/api/navigation/${path}`, data);
    if (navigationTask.state === "failed") navError = navigationTask.message;
  } catch (error) {
    navError = error.message;
  } finally {
    navigationBusy = false;
    navigationPending = "";
    renderNavigation();
    schedulePoll();
  }
}

$("nav-start").addEventListener("click", () => {
  if (!isCurrentMap() || !selection || !navigableTypes.has(selection.type) || navigationTask?.active) return;
  const target = { address: mapAddress, map_id: snapshot.id, point_id: selection.id, point_name: selection.name };
  const record = snapshot.guides?.[selection.id];
  if (record && samePoint(record.point, selection) && hasGuide(record.plan)) {
    target.guide_revision = record.revision;
  }
  sendNavigation("start", target);
});

$("nav-cancel").addEventListener("click", () => {
  if (navigationTask?.active && navigationTask.id) sendNavigation("cancel", { task_id: navigationTask.id });
});

$("nav-review").addEventListener("click", () => {
  sendNavigation("review", {});
});

document.addEventListener("DOMContentLoaded", async () => {
  if (await pollNavigation() === "redirect") return;
  if (window.offlineLab) {
    document.title="A3U 离线工作台"+(location.port?" · "+location.port:"");
    address.value = "offline.invalid";
    address.readOnly = true;
    await readMap();
    if (!isCurrentMap()) return;
    if (touring.live && (touring.live.active || location.hash === "#dialogue")) {
      openTourPage("play");
      if (location.hash === "#dialogue") $("dialogue-tab").click();
      return;
    }
    const example = programList()[0];
    if (!example) return openTourPage("library");
    openTourPage("compose", example);
    const focus = example.stops.findIndex(s => s.plan.parts.length > 2);
    if (focus >= 0) {
      selectStop(focus);
      editingStop().index = 2;
      showEditor();
    }
    return;
  }
  if (new URLSearchParams(location.search).get("live") === "0") return loadSample();
  if (!voiceSession?.enabled && !navPollError) switchVoice("connect");
  $("device").requestSubmit();
});
