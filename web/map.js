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
let switchingVoice = false;
let switchingChat = false;
let poseTimer;
let poseRevision = 0;
let posePending = false;
let poseHeading = null;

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

function setConnection(state, label) {
  const indicator = $("connection");
  indicator.dataset.state = state;
  indicator.textContent = label;
}

function setSource(state, label) {
  const source = $("source");
  source.dataset.state = state;
  source.textContent = label;
  source.hidden = false;
  $("read-pose").hidden = state !== "robot";
  if (state !== "robot") clearPose();
  renderNavigation();
}

async function run(button, pendingText, action, deviceRequest = false) {
  if (busy) return;
  busy = true;
  renderNavigation();
  const originalText = button.textContent;
  button.textContent = pendingText;
  const inputs = [address, $("check"), $("read"), $("read-pose"), $("sample")];
  inputs.forEach((input) => { input.disabled = true; });
  $("error").hidden = true;
  try {
    await action();
  } catch (error) {
    if (deviceRequest) {
      setConnection("error", "未确认在线");
      if (snapshot?.source === "robot") setSource("stale", "上次读取");
    }
    $("error").textContent = error.message;
    $("error").hidden = false;
    if (!snapshot) {
      $("map-name").textContent = "尚未读取地图";
      $("placeholder").textContent = "连接 RobotDevHelper 后读取当前地图，或加载历史样例。";
      $("placeholder").hidden = false;
    }
  } finally {
    button.textContent = originalText;
    inputs.forEach((input) => { input.disabled = false; });
    busy = false;
    $("read-pose").disabled = posePending;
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
  $("map-name").textContent = data.name;
  $("map-image").src = data.image;
  $("placeholder").hidden = true;
  layer.hidden = false;
  $("map-controls").hidden = false;
  viewport.classList.add("ready");
  setSource(data.source, isSample ? "历史样例" : "机器人当前地图");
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
      nextDelay = Math.max(0, POSE_INTERVAL_MS - (performance.now() - start));
    }
  } catch (error) {
    if (revision === poseRevision) {
      if (error.status === 409) setSource("stale", "上次读取");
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

address.addEventListener("input", () => {
  setConnection("", "未连接");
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
    setConnection("online", "已连接");
  }, true);
});

$("device").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!canReplaceGuides()) return;
  clearPose();
  run($("read"), "读取中…", async () => {
    const target = address.value.trim();
    const data = await request("/api/map", { address: target });
    await showSnapshot(data, target);
    rememberAddress();
    setConnection("online", "已连接");
  }, true);
});

$("read-pose").addEventListener("click", refreshPose);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearPose();
  else schedulePose();
});

function loadSample() {
  if (!canReplaceGuides()) return;
  return run($("sample"), "加载中…", async () => showSnapshot(await request("/api/sample")));
}

function isCurrentMap() {
  return snapshot?.source === "robot"
    && $("source").dataset.state === "robot"
    && address.value.trim() === mapAddress;
}

function renderVoice() {
  const button = $("voice-toggle");
  const sdkButton = $("sdk-toggle");
  const connected = Boolean(voiceSession?.enabled);
  const enabled = connected && !voiceSession.connection_only;
  sdkButton.hidden = enabled;
  sdkButton.disabled = switchingVoice || switchingChat;
  sdkButton.textContent = connected ? "断开灵心" : "连接灵心";
  sdkButton.title = connected ? "断开 AgentSDK" : "仅连接 AgentSDK，不启用语音带路";
  button.disabled = switchingVoice || switchingChat || (!enabled && (busy || !isCurrentMap() || Boolean(snapshot?.warning)));
  button.setAttribute("aria-pressed", String(enabled));
  button.textContent = switchingVoice ? "处理中…" : enabled ? "关闭语音带路" : "开启语音带路";
  button.title = enabled ? "关闭语音接收，已开始的导航请用取消导航停止" : "读取当前地图后开启";
  $("voice-panel").hidden = !connected;
  if (!connected) return;
  const chat = voiceSession.deepseek;
  $("voice-panel").dataset.online = String(voiceSession.online);
  const mode = chat?.enabled ? "仅问答，未开启带路" : "仅连接，不接收对话";
  const label = voiceSession.connection_only ? voiceSession.message + " · " + mode :
    voiceSession.message + " · " + voiceSession.map_name + " · " + new URL(voiceSession.address).host;
  if ($("voice-state").textContent !== label) $("voice-state").textContent = label;
  const toggle = $("chat-toggle");
  toggle.hidden = !chat?.available;
  toggle.disabled = switchingVoice || switchingChat;
  toggle.setAttribute("aria-pressed", String(Boolean(chat?.enabled)));
  toggle.textContent = chat?.enabled ? "关闭 DeepSeek 问答" : "开启 DeepSeek 问答";
  toggle.title = "开启后，普通问题的识别文字将发给 DeepSeek";
  $("chat-error").textContent = chat?.error || "";
  $("voice-heard").textContent = voiceSession.heard ? "听到「" + voiceSession.heard + "」" : "";
  $("voice-reply").textContent = chat?.busy ? "DeepSeek 正在回答…" : voiceSession.reply;
}

$("chat-toggle").addEventListener("click", async () => {
  if (switchingVoice || switchingChat || !voiceSession?.deepseek?.available) return;
  switchingChat = true;
  $("error").hidden = true;
  renderVoice();
  try {
    voiceSession = await request("/api/voice/chat", {enabled: !voiceSession.deepseek.enabled});
  } catch (error) {
    $("error").textContent = error.message;
    $("error").hidden = false;
  } finally {
    switchingChat = false;
    renderVoice();
    schedulePoll(0);
  }
});

async function switchVoice(action) {
  if (switchingVoice || switchingChat || (action === "start" && !isCurrentMap())) return;
  switchingVoice = true;
  $("error").hidden = true;
  renderVoice();
  try {
    const data = action === "start" ? {address: mapAddress, map_id: snapshot.id} : {};
    voiceSession = await request("/api/voice/" + action, data);
  } catch (error) {
    $("error").textContent = error.message;
    $("error").hidden = false;
  } finally {
    switchingVoice = false;
    renderVoice();
    schedulePoll(0);
  }
}

$("sdk-toggle").addEventListener("click", () => switchVoice(voiceSession?.enabled ? "stop" : "connect"));
$("voice-toggle").addEventListener("click", () =>
  switchVoice(voiceSession?.enabled && !voiceSession.connection_only ? "stop" : "start"));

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
    if (!switchingVoice && !switchingChat && voiceSession === previousVoice) voiceSession = result.voice;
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

$("sample").addEventListener("click", loadSample);
document.addEventListener("DOMContentLoaded", async () => {
  if (await pollNavigation() === "redirect") return;
  if (new URLSearchParams(location.search).get("live") === "1") $("device").requestSubmit();
  else loadSample();
});
