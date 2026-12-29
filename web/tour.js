"use strict";

// The browser edits a draft. All playback decisions and checkpoints live on the server.
const touring = {
  page: "map", live: null, supported: false, busy: false, dirty: false, program: null,
  index: -1, order: null, pick: null, route: true, roster: false, message: "", error: false,
};
const safe = value => String(value).replaceAll("&","&amp;").replaceAll("<","&lt;")
  .replaceAll(">","&gt;").replaceAll('"',"&quot;");
const tourButton = (action, text, cls="button", disabled=false) =>
  `<button type="button" class="${cls}" data-tour="${safe(action)}" ${disabled?"disabled":""}>${text}</button>`;
const tourText = (id, html) => {
  const node = $(id);
  if (node.lastHTML !== html) { node.innerHTML = html; node.lastHTML = html; }
};
const onTourMap = () => touring.live && snapshot?.source === "robot" &&
  touring.live.address === snapshot.address && touring.live.map_id === snapshot.id;
const programList = () => snapshot?.programs || [];
const mapPoint = id => snapshot?.points.find(p => p.id === id);
const isRunningOther = () => guideTask?.active || (navigationTask?.active && !touring.live?.active);
// Editing needs a map read from the robot; starting playback also needs the robot to be on it.
const tourBlocked = () => touring.busy || busy || navigationBusy || guideBusy || !isRobotMap() || !touring.supported;
const editingStop = () => !touring.order && touring.program?.stops[touring.index];
const atEnd = live => ["finished","ended"].includes(live.phase);
const liveCursor = live => live.single || live.main;
const liveStop = live => liveCursor(live).extra || live.program.stops[liveCursor(live).index];
const partLabel = p => p === null ? "前往途中" : `到点第 ${p+1} 段`;
const mainLabel = live => atEnd(live) ? "本场已结束" :
  `第 ${live.main.index+1} 站 · ${safe(live.program.stops[live.main.index].point.name)} · ${partLabel(live.main.part)}`;

function notifyTour(text="", error=false) {
  touring.message = text;
  touring.error = error;
  $("tour-feedback").hidden = !text && !navPollError;
  $("tour-feedback").textContent = navPollError || text;
  $("tour-feedback").classList.toggle("error", Boolean(error || navPollError));
}

function canDiscardProgram() {
  return !touring.dirty || confirm("放弃本次未保存的节目修改？当前播放场次不受影响。");
}

function resetTourView() {
  Object.assign(touring, {page:"map", program:null, order:null, index:-1, pick:null, dirty:false, roster:false});
  notifyTour();
}

function programChanged() {
  touring.dirty = true;
  notifyTour();
  renderTour();
}

function makeStop(source) {
  const stop = structuredClone(source);
  preparePlan(stop.plan);
  if (!stop.plan.parts.length) stop.plan.parts.push(emptyPart());
  return {...stop, index:0, travelIndex:0, feedback:"", dirty:false};
}

function copyDefault(point) {
  const record = snapshot.guides[point.id];
  const valid = record && samePoint(point, record.point);
  return makeStop(valid ? record : {point, plan:{travelText:"",parts:[]}});
}

function openTourPage(page, source=null, copy=false) {
  if (touring.busy || guideBusy || !canDiscardProgram()) return;
  if (page !== "map" && (!isRobotMap() || !touring.supported)) {
    notifyTour(touring.supported ? "请先读取机器人的地图，再编排或载入节目。" : "请确认本机服务已升级并重新加载页面。", true);
    return;
  }
  resetTourView();
  touring.page = page;
  travelMode = false;
  if (page === "compose") {
    touring.program = source ? {...source, stops:source.stops.map(makeStop)} :
      {id:"", revision:"", name:"", stops:[]};
    if (copy) {
      Object.assign(touring.program,{id:"", revision:"", name:(source.name.slice(0,75)+" 副本")});
      touring.dirty = true;
    }
    $("program-name").value = touring.program.name;
    if (touring.program.stops.length) selectStop(0);
    else if (selection && !drafts.has(selection.id)) selection = null;
  }
  showEditor();
  renderNavigation();
  if (page !== "library") resetView();
}

function selectStop(index) {
  const stop = touring.program.stops[index];
  selectPoint(mapPoint(stop.point.id) || stop.point, index);
}

function pickTourPoint(point, index) {
  if (touring.page === "map" || touring.page === "library") return false;
  if (touring.busy) return true;
  if (!navigableTypes.has(point.type) && index === undefined) {
    notifyTour("该点位不可导航。", true);
    return true;
  }
  const edit = touring.page === "compose";
  const program = edit ? touring.program : touring.live?.program;
  if (!program) return true;
  if (touring.order) {
    const k = program.stops.findIndex((s,i) => s.point.id === point.id && !touring.order.includes(i));
    if (k<0) { notifyTour("该点没有待重排的站。",true); return true; }
    touring.order.push(k);
    notifyTour();
    renderTour();
    return true;
  }
  const i = index ?? program.stops.findIndex(s => s.point.id === point.id);
  if (edit) {
    touring.index = i;
    travelMode = false;
  } else touring.pick = {i,point,part:0};
  notifyTour();
  return false;
}

function editRoute(action, value) {
  const {program, index, order} = touring;
  const list = program.stops;
  let next = index, note = "";
  if (action === "order") touring.order = [];
  else if (action === "undo") order.pop();
  else if (action === "cancelOrder") touring.order = null;
  else {
    if (action === "apply") {
      if (order.length !== list.length) return;
      program.stops = order.map(i=>list[i]);
      touring.order = null;
      next = 0;
    } else if (action === "append" || action === "again") {
      const stop = action === "again" ? makeStop(list[index]) : copyDefault(selection);
      next = list.push(stop)-1;
    } else if (action === "remove") {
      list.splice(index,1);
      next = Math.min(index,list.length-1);
    } else if (action === "replace") {
      list[index].point = structuredClone(mapPoint(list[index].point.id));
    } else if (action === "point") {
      // Rebind this stop to another point on the map; the plan travels with it unchanged.
      const target = mapPoint(String(value));
      if (!target || target.id === list[index].point.id) return;
      list[index].point = structuredClone(target);
      note = `第 ${index+1} 站已换到「${target.name}」，讲稿保持不变，保存节目后生效。`;
    } else if (action === "move") {
      if (value<0 || value>=list.length) return;
      list.splice(value,0,list.splice(index,1)[0]);
      next = value;
    }
    touring.dirty = true;
    if (next>=0) selectStop(next);
    else touring.index = -1;
  }
  notifyTour(note);
  showEditor();
  renderNavigation();
}

function repeatedStops(stops, point, index) {
  const matches = stops.flatMap((s,i) => s.point.id === point.id ? [i] : []);
  if (matches.length<2) return "";
  return '<div class="tour-row">多次到访 '+matches.map(i=>tourButton("visit:"+i, "第 "+(i+1)+" 站",
    i===index?"button tint":"button")).join("")+"</div>";
}

function renderStation() {
  const {program,index,order} = touring;
  const list = program.stops;
  const button = tourButton;
  let html;
  if (order) {
    html = `<b>按新的讲解顺序点选地图 · ${order.length} / ${list.length}</b>
      <p>${order.map(i=>safe(list[i].point.name)).join(" → ") || "请选择第一站，同一地点可按到访次数重复选择。"}</p>
      <div class="tour-row">${button("undo","撤回","button",!order.length)}${button("cancelOrder","取消")}
      ${button("apply","应用顺序","button primary",order.length!==list.length)}</div>`;
  } else if (index<0) {
    const canAdd = selection && drafts.has(selection.id);
    const saved = canAdd && snapshot.guides[selection.id];
    html = `<p>${canAdd ? (saved && samePoint(saved.point,selection) ? "将复制本站已保存的默认讲稿，后续修改仅用于本节目。" :
      "将添加空白讲解站，可单独配置途中语音和到点讲稿。") : "在地图上选择一个目标点。"}</p>
      ${button("append","＋ 加入节目末尾","button primary",!canAdd || tourBlocked())}`;
  } else {
    const p = list[index].point, live = mapPoint(p.id);
    const invalid = !live || !samePoint(p, live);
    const points = snapshot.points.filter(q => navigableTypes.has(q.type));
    html = repeatedStops(list,p,index)+`
     <div class="tour-row"><label>点位 <select id="station-point" aria-label="更换本站点位">${
       live ? "" : `<option value="${safe(p.id)}" selected>${safe(p.name)}（已失效）</option>`}${
       points.map(q=>`<option value="${safe(q.id)}" ${q.id===p.id?"selected":""}>${safe(q.name)}</option>`).join("")}</select></label></div>
     <div class="tour-row spread"><label>站序 <select id="station-order" aria-label="调整本站顺序">${list.map((_,k)=>
       `<option value="${k}" ${k===index?"selected":""}>第 ${k+1} 站</option>`).join("")}</select></label>
     <div class="tour-row">${button("move:"+(index-1),"前移","link",!index)}${button("move:"+(index+1),"后移","link",index===list.length-1)}
     ${button("again","再访","link")}${button("remove","移除","link danger")}</div></div>
     ${invalid?`<p class="warn">点位已变化，请核对新位置或移除此站。${live&&drafts.has(live.id)?button("replace","使用新位置","link"):""}</p>`:""}`;
  }
  tourText("station-controls", html);
  $("guide-empty").hidden = true;
}

function renderLibrary() {
  const programs = programList();
  const active = onTourMap() && !atEnd(touring.live);
  const blocked = tourBlocked() || isRunningOther() || touring.live?.active;
  const cards = programs.map((program,i)=>{
    const count = program.stops.reduce((n,s)=>n+s.plan.parts.length,0);
    return `<article class="panel program-card"><h3>${safe(program.name)}</h3>
     <div class="hint">${program.stops.length} 站 · ${count} 段到点讲解</div>
     <p>${program.stops.map(s=>safe(s.point.name)).join(" → ")}</p>
     <div class="tour-row">${tourButton("edit:"+i,"编排","link")}${tourButton("copy:"+i,"复制","link")}
     ${tourButton("delete:"+i,"删除","link danger",tourBlocked())}
     ${tourButton("load:"+i,"载入播放台","button primary",blocked)}</div></article>`;
  }).join("");
  tourText("tour-library",(active?`<div class="panel tour-row spread current-show"><div>当前场次 · <b>${safe(touring.live.program.name)}</b>
    <p class="hint">${mainLabel(touring.live)}</p></div>${tourButton("console","返回播放台")}</div>`:"")+
    (cards?`<div class="program-grid">${cards}</div>`:`<div class="panel empty-library"><h3>这张地图还没有节目</h3>
    <p>新建节目后，按参观顺序在地图上添加讲解站。</p>${tourButton("new","新建节目","button primary",tourBlocked())}</div>`));
}

function tourPhase(live) {
  if (!live.switching && live.guide?.display?.waiting) return "等待核对画面";
  if (!live.switching && live.guide?.phase==="display") return "正在切页";
  const states = {ready:"待出发", playing:"播放中", paused:"已暂停", waiting:"等待继续",
    error:"已中断", ended:"已结束", finished:"已完成"};
  return live.switching ? "正在确认停止" : states[live.phase];
}

function paintRoute(edit,play) {
  const {order,program,live,pick,index} = touring;
  const all = edit ? program.stops : play ? live.program.stops : [];
  const list = order ? order.map(i=>all[i]) : all;
  const chosen = order ? null : edit ? selection?.id : play ? pick?.point.id : null;
  const step = play ? liveStop(live).point.id : null;
  const hold = play && (live.single || live.phase==="waiting") && live.program.stops[live.main.index].point.id;
  const history = play ? live.history : [];
  const isCurrent = id => play && step===id && !atEnd(live) && live.phase!=="waiting";
  const nums = new Map();
  list.forEach(({point},i)=>{
    if (!nums.has(point.id)) nums.set(point.id,[]);
    nums.get(point.id).push(i);
  });
  let line = "";
  if ((edit || play) && touring.route) {
    // These are order hints, never the robot's planned path.
    for (let i=1;i<list.length;i++) {
      const a=list[i-1].point,b=list[i].point;
      if ([a.u,a.v,b.u,b.v].includes(null) || a.id===b.id) continue;
      const angle=Math.atan2(b.v-a.v,b.u-a.u)*180/Math.PI;
      const color=history[i-1]==="done"?"#268060":"#667e76";
      line+=`<line x1="${a.u}" y1="${a.v}" x2="${b.u}" y2="${b.v}" stroke="${color}"
        stroke-width="2.6" vector-effect="non-scaling-stroke" stroke-dasharray="6 5"/>
        <g transform="translate(${(a.u+b.u)/2} ${(a.v+b.v)/2}) rotate(${angle})">
        <path d="M-5-5L6 0-5 5-2 0Z" fill="${color}" stroke="white" stroke-width="1"/></g>`;
    }
  }
  $("tour-route").setAttribute("viewBox",`0 0 ${snapshot.width} ${snapshot.height}`);
  tourText("tour-route",line);
  for (const point of snapshot.points) {
    const id = point.id, marker = markerButtons.get(id), row = pointButtons.get(id);
    if (!row) continue;
    const visits = nums.get(id) || [];
    const label = visits.map(i=>i+1).join("·");
    const extra = !visits.length;
    const state = !edit&&!play ? "" : !drafts.has(id) ? "unavailable" :
      isCurrent(id) ? "now" : hold===id ? "held" : extra ? "extra" :
      visits.every(i=>history[i]==="done")?"done":visits.every(i=>history[i]==="skipped")?"skipped":"future";
    const name = point.name + (hold===id?" · 主线断点":"");
    const initial = point.id.length<=2 ? point.id : "•";
    const badge = edit || play ? label || (edit&&drafts.has(id)?"＋":"•") : initial;
    row.dataset.stage=state;
    row.querySelector(".point-name").textContent = (label?label+"　":"")+name;
    if (!marker) continue;
    marker.dataset.stage=state;
    marker.dataset.chosen=String(chosen===id);
    marker.firstChild.nodeValue=badge;
    marker.querySelector("span").textContent=name;
    if (edit||play) {
      marker.setAttribute("aria-pressed",String(chosen===id));
      marker.setAttribute("aria-label",(label?"第 "+label+" 站 · ":"")+name);
      marker.title=marker.getAttribute("aria-label");
      row.setAttribute("aria-pressed",String(chosen===id));
    } else {
      const tag=marker.querySelector("span");
      tag.removeAttribute("style");
      tag.classList.remove("placed");
      delete tag.dataset.prefix;
      marker.classList.remove("crowded","under-pose");
      marker.setAttribute("aria-pressed",String(selection?.id===id));
      row.setAttribute("aria-pressed",String(selection?.id===id));
      marker.removeAttribute("title");
      marker.setAttribute("aria-label",point.name+" · "+pointKind(point.type)[1]);
    }
  }
  tourText("tour-map-actions", edit||play ?
    (edit?tourButton("order","按图重排","button tint",Boolean(order)||list.length<2||touring.busy):"")+
    tourButton("links",touring.route?"隐藏连线":"显示连线","link")+
    tourButton("roster",touring.roster?"收起点位":"点位列表","link"):"");
  if (edit||play) {
    const missing = list.some(({point})=>point.u===null || !mapPoint(point.id));
    tourText("tour-legend",(play?'<span class="past">已讲</span><span class="now">当前</span><span>待讲</span><span class="skip">跳过</span>':'')+
      '<span class="choose">选中</span><b class="pose-key">➤ 机位</b>'+
      (missing?'<small class="warn">部分站点无法标记，请展开点位列表核对。</small>':'')+
      (edit&&!order?list.flatMap((s,i)=>!mapPoint(s.point.id)?[tourButton("visit:"+i,"第 "+(i+1)+" 站已失效，点此移除或核对","link danger")]:[]).join(""):""));
  }
}

function renderConsole(live) {
  const {single,program,phase,main,active,switching} = live;
  const cursor=liveCursor(live), current=liveStop(live), stopList=program.stops;
  const end=atEnd(live), wait=phase==="waiting", label=tourPhase(live);
  const busyStop=touring.busy || switching;
  // A program may be loaded for a map the robot is not on, but nothing starts there.
  const away=!isCurrentMap();
  const blocked=tourBlocked() || away || switching || isRunningOther() || Boolean(navPollError);
  const action=active?"pause":end?"restart":"resume";
  const caption=active?"暂停":end?"从头播放":wait?"继续主线":single?"继续插播":phase==="ready"?"开始播放":"继续播放";
  const moveButton = tourButton(action,caption,"button primary play-button",active?touring.busy:blocked);
  tourText("tour-transport",(away?`<p class="warn" role="status">机器人当前不在这张地图上。用遥控器把它定位到「${safe(snapshot.name)}」，再在右上角重新读取地图，就能开始播放。</p>`:"")+
    `<div><b>${single?"插播":"主线"} · ${safe(current.point.name)}</b>
    <p class="hint">${label} · ${end?"本次播放结束":phase==="ready"?"第 "+(main.index+1)+" 站":partLabel(cursor.part)}</p></div>
    <div class="tour-row">${tourButton("prev","上一站","button",blocked||end||single||!main.index)}${moveButton}
    ${tourButton("next","下一站","button",blocked||end||single||main.index>=stopList.length-1)}</div>
    <div class="tour-row">${single?tourButton("end_single","结束插播","button",busyStop):""}
    ${tourButton("stop","结束节目","button stop",end||touring.busy)}</div>`);
}

function renderTour() {
  const live=touring.live;
  if (touring.session !== live?.id) {
    touring.session=live?.id;
    touring.pick=null;
  }
  const edit=touring.page==="compose", play=touring.page==="play" && onTourMap();
  const lib=touring.page==="library" || (touring.page==="play" && !play);
  document.body.dataset.workspace=edit?"compose":play?"play":lib?"library":"map";
  document.querySelectorAll(".tour-tabs button").forEach(b=>{
    const selected=b.dataset.tour===(edit?"compose":play||lib?"manage":"map");
    b.setAttribute("aria-pressed",String(selected));
    b.disabled=touring.busy || busy;
  });
  $("task-dot").hidden = !(live?.active || guideTask?.active || navigationTask?.active);
  $("tour-pause").hidden = !live?.active || play;
  $("tour-pause").disabled = touring.busy;
  $("tour-error").hidden = live?.phase !== "error";
  if (!$("tour-error").hidden) $("tour-error").textContent = live.message || "节目已中断，请打开播放台核对。";
  $("workspace").hidden=lib;
  $("tour-heading").hidden=!(edit||play||lib);
  $("tour-library").hidden=!lib;
  $("tour-transport").hidden=!play;
  $("tour-side").hidden=!play;
  $("script-panel").hidden=!edit;
  $("play-screen").hidden=!play;
  window.renderDialogue?.(play ? live : null);
  $("route-stops").hidden=!(edit||play);
  $("point-panel").hidden=Boolean(play);
  $("station-controls").hidden=!edit;
  $("tour-legend").hidden=!(edit||play);
  $("program-name").hidden=!edit;
  $("program-name").disabled=touring.busy;
  $("tour-heading").querySelector('[data-tour="library"]').hidden=lib;
  $("workspace").classList.toggle("tour-layout", Boolean(edit||play));
  $("workspace").classList.toggle("compact-roster", Boolean((edit||play)&&!touring.roster));
  $("editor").inert=touring.busy;
  $("station-controls").inert=touring.busy;
  notifyTour(touring.message,touring.error);
  if (lib) {
    $("program-title").textContent="节目库";
    tourText("tour-actions",tourButton("new","＋ 新建节目","button primary",tourBlocked()));
    renderLibrary();
    return;
  }
  if (edit) {
    $("program-title").textContent=`${touring.program.stops.length} 站${touring.dirty?" · 未保存":""}`;
    const locked=tourBlocked() || !touring.program.stops.length || touring.order;
    tourText("tour-actions",tourButton("new","新建")+tourButton("save","保存节目","button",locked)+
      tourButton("preview","保存并载入","button primary",locked||live?.active||isRunningOther()));
    renderStation();
  } else if (play) {
    $("program-title").textContent=live.program.name;
    const programIndex=programList().findIndex(p=>p.id===live.program.id);
    tourText("tour-actions", (programIndex<0?"":tourButton("edit:"+programIndex,"编辑节目","link"))+
      `<div class="tour-progress"><div class="tour-row spread">主线进度 <b>${atEnd(live)?tourPhase(live):"第 "+(live.main.index+1)+" / "+live.program.stops.length+" 站"}</b></div>
      <div>${live.program.stops.map((s,i)=>`<i class="${live.history[i]||(i===live.main.index&&!atEnd(live)?"now":"")}"></i>`).join("")}</div></div>`);
    renderConsole(live);
  }
  if (snapshot) paintRoute(edit,play);
  window.studio?.update(edit,play);
  if (edit||play) arrangeTourLabels();
}

function tourDevice() {
  return {address:mapAddress,map_id:snapshot.id};
}

async function tourRequest(operation) {
  if (touring.busy) return;
  touring.busy=true;
  navRevision++;
  clearTimeout(pollTimer);
  notifyTour();
  renderNavigation();
  let result;
  try {
    result=await operation();
  } catch(error) {
    notifyTour(error.message,true);
  } finally {
    touring.busy=false;
    renderNavigation();
    schedulePoll(100);
  }
  return result;
}

async function storeProgram(launch) {
  const program=touring.program;
  program.name=$("program-name").value.trim();
  if (!program.name) { $("program-name").focus(); return notifyTour("请填写节目名称。",true); }
  const stops=program.stops.map(({point,plan})=>({point,plan}));
  const result=await tourRequest(()=>request("/api/tour/save",{...tourDevice(),program:{...program,stops}}));
  if (!result) return;
  snapshot.programs=result.programs;
  const saved=programList().find(p=>p.id===result.id);
  Object.assign(program,{id:saved.id,revision:saved.revision});
  touring.dirty=false;
  $("program-name").value=saved.name;
  notifyTour("已保存「"+saved.name+"」。当前场次的讲稿保持不变。");
  renderTour();
  if (launch) await controlTour("load",null,saved);
}

async function controlTour(action, index=null, program=null) {
  const live=touring.live;
  const emergency=["stop","pause"].includes(action);
  if (!emergency && (tourBlocked()||navPollError)) return;
  // Loading is allowed for a map the robot is not on. Nothing may start there.
  if (!emergency && action!=="load" && !isCurrentMap())
    return notifyTour("机器人当前不在这张地图上。用遥控器定位到这张地图并重新读取后，再开始播放。",true);
  if (action==="load" && live && !atEnd(live) &&
      !confirm("载入「"+program.name+"」将替换当前场次「"+live.program.name+"」的进度。载入后等待手动开始，继续吗？")) return;
  if (action==="stop" && !confirm("结束这次导览？保留节目编排，下一次可从头播放。")) return;
  const data={...(emergency?{address:live.address,map_id:live.map_id}:tourDevice()),
    action, session_id:live?.id||"", version:live?.version||"", index};
  if (program) Object.assign(data,{program_id:program.id,revision:program.revision});
  const editingSkip=action==="skip_part" || action==="restore_part";
  if (["jump","single","play_part","play_page","start_part"].includes(action) || editingSkip) {
    const {point,i,part}=studio.focus(live);
    if(action.endsWith("_part")||action==="play_page")data.part=part;
    if(action==="play_page" && !window.offlineLab && !confirm("单独播放这一页，必要时机器人会先前往「"+point.name+"」。确认继续吗？"))return;
    if (i>=0) data.index=i;
    else if (["single","play_part"].includes(action) && snapshot.guides[point.id])
      Object.assign(data,{point, revision:snapshot.guides[point.id].revision});
    else return;
  }
  const result=await tourRequest(()=>request("/api/tour/control",data));
  if (!result) return;
  touring.live=result.tour;
  navigationTask=result.task;
  if (!editingSkip && !["pause","resume"].includes(action)) touring.pick=null;
  navError=navPollError="";
  if (action==="load") openTourPage("play");
  renderNavigation();
}

$("program-name").addEventListener("input",()=>{
  touring.program.name=$("program-name").value;
  programChanged();
});
$("station-controls").addEventListener("change",e=>{
  if (e.target.id==="station-order") editRoute("move",Number(e.target.value));
  else if (e.target.id==="station-point") editRoute("point",e.target.value);
});
document.addEventListener("click",async event=>{
  const command=event.target.closest("[data-tour]")?.dataset.tour;
  if (!command || touring.busy) return;
  const [action,arg]=command.split(":");
  const i=Number(arg), program=programList()[i];
  const live=touring.live;
  switch (action) {
    case "map": if(touring.page!=="map") openTourPage("map"); return;
    case "library": return openTourPage("library");
    case "manage": return openTourPage(onTourMap()&&!atEnd(live)&&touring.page!=="play"?"play":"library");
    case "console": return openTourPage("play");
    case "compose":
      if (touring.page==="compose") return;
      return openTourPage("compose",programList().find(p=>p.id===live?.program.id)||null);
    case "new":return openTourPage("compose");
    case "edit": case "copy":return openTourPage("compose",program,action==="copy");
    case "save": case "preview":return storeProgram(action==="preview");
    case "delete":{
      if (!confirm("从节目库删除「"+program.name+"」？当前已载入的场次仍可播放。")) return;
      const result=await tourRequest(()=>request("/api/tour/delete",{...tourDevice(),program_id:program.id,revision:program.revision}));
      if (result) snapshot.programs=result.programs;
      break;
    }
    case "load":return controlTour(action,null,program);
    case "append":case "again":case "remove":case "replace":case "move":
    case "order":case "cancelOrder":case "apply":case "undo":return editRoute(action,i);
    case "links":touring.route=!touring.route;break;
    case "roster":touring.roster=!touring.roster;break;
    case "unpick":touring.pick=null;break;
    case "visit":
      if (touring.page==="compose") selectStop(i);
      else touring.pick={i,point:live.program.stops[i].point,part:0};
      break;
    case "locate":{
      const p=liveStop(live).point;
      if (p.u===null) return notifyTour("本站缺少可显示的地图坐标。",true);
      view.x=viewport.clientWidth/2-p.u*view.zoom*view.fit;
      view.y=viewport.clientHeight/2-p.v*view.zoom*view.fit;
      return renderView();
    }
    default:return controlTour(action,arg===undefined?null:i);
  }
  renderTour();
});

// Keep the measured pose at its exact map coordinates. If it overlaps a marker,
// move the station number into the label instead of moving the robot icon.
let labelFrame;
function arrangeTourLabels() {
  cancelAnimationFrame(labelFrame);
  labelFrame=requestAnimationFrame(()=>{
    if (!$("workspace").classList.contains("tour-layout") || $("workspace").hidden) return;
    const box=viewport.getBoundingClientRect();
    const pose=$("robot-pose").hidden ? null : $("robot-pose").getBoundingClientRect();
    const taken=[$("map-controls").getBoundingClientRect()];
    const overlaps=(a,b)=>a.left<b.right+3 && b.left<a.right+3 && a.top<b.bottom+3 && b.top<a.bottom+3;
    if (pose) taken.push(pose);
    const nodes=[];
    for (const m of markerButtons.values()) {
      if (m.dataset.stage==="unavailable") continue;
      const rect=m.getBoundingClientRect(), tag=m.querySelector("span");
      taken.push(rect);
      const overlap=pose && overlaps(rect,pose);
      const key=overlap ? m.firstChild.nodeValue : "";
      const rank=m.dataset.chosen==="true"?0:overlap?1:["now","held"].includes(m.dataset.stage)?2:m.dataset.stage==="extra"?4:3;
      nodes.push({m,rect,tag,key,rank});
    }
    nodes.forEach(({m,tag,key})=>{
      tag.dataset.prefix=key?key+" · ":"";
      m.classList.toggle("under-pose",!!key);
    });
    nodes.forEach(n=>{n.w=n.tag.offsetWidth;n.h=n.tag.offsetHeight;});
    for (const {m,tag,w,h,rank,rect:r} of nodes.sort((a,b)=>a.rank-b.rank)) {
      const x=(r.left+r.right)/2,y=(r.top+r.bottom)/2;
      const top=[x-w/2,r.top-8-h],bottom=[x-w/2,r.bottom+8];
      const right=[r.right+10,y-h/2],left=[r.left-10-w,y-h/2];
      const sides=x<box.left+box.width*.33?[right,left,top,bottom]:[top,bottom,right,left];
      const placed=sides.map(([l,t])=>({left:l,top:t,right:l+w,bottom:t+h})).find(b=>
        b.left>=box.left+3 && b.right<=box.right-3 && b.top>=box.top+3 && b.bottom<=box.bottom-3 &&
        !taken.some(a=>overlaps(a,b)));
      m.classList.toggle("crowded",!placed && rank>1);
      if (placed) {
        taken.push(placed);
        tag.style.left=(placed.left-r.left-m.clientLeft)+"px";
        tag.style.top=(placed.top-r.top-m.clientTop)+"px";
      } else {
        tag.style.left="50%";
        tag.style.top="calc(100% + 9px)";
      }
      tag.classList.toggle("placed",!!placed);
    }
  });
}
