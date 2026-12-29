"use strict";

// The map, script and target-screen panels share the existing editor/live cursor.
window.studio = (() => {
  const number = n => String(n+1).padStart(2,"0");
  const monitor = '<svg class="studio-monitor" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M12 17v4M7 21h10"/></svg>';
  const groupKey = p => p.display ? JSON.stringify([p.display.screen,p.display.page,p.display.target]) : "";
  const asset = (s,k,v) => !v ? "" : library[k].find(a=>a.key===v)?.name || s.labels?.[v] || "资源待核对";
  const planTravel = plan => {
    const lines=(plan.travelParts||[]).map(line=>(line.text||"").trim());
    if(lines.length)return lines;
    return (plan.travelText||"").trim()?[plan.travelText.trim()]:[];
  };
  function focus(live) {
    const cursor=liveCursor(live);
    const picked=touring.pick;
    const i=picked?.i??cursor.index;
    const point=picked?.point||liveStop(live).point;
    const saved=snapshot.guides[point.id];
    const station=live.program.stops[i] || (cursor.extra?.point.id===point.id ? cursor.extra :
      saved && samePoint(point,saved.point)?saved:null);
    const part=picked ? picked.part : cursor.part;
    return {i,point,station,part};
  }

  function lines(station,selected,live=null,i=-1) {
    const {parts}=station.plan;
    const cursor=live?liveCursor(live):null;
    const here=cursor && cursor.index===i && liveStop(live).point.id===station.point.id
      && !atEnd(live) && live.phase!=="waiting" && live.phase!=="ready";
    const skipped=live?.skipped_parts?.[i]||[];
    const texts=planTravel(station.plan);
    const travel=live&&!texts.length?"":texts.map((text,n)=>{
      const pressed=selected===`travel:${n}`||(selected===null&&n===0);
      const label=texts.length>1?`途中${n+1}`:"途中";
      return `<button class="script-line travel-line" data-script="travel:${n}" aria-pressed="${pressed}"><b>${label}</b><span>${safe(text||"未设置引导语")}</span></button>`;
    }).join("");
    const groups=[];
    for(let n=0;n<parts.length;n++) {
      const p=parts[n], key=groupKey(p);
      let g=groups.at(-1);
      if(!g || g.key!==key) {
        g={key,title:hallUI.label(p.display)||"不联动画面",rows:[]};
        groups.push(g);
      }
      const current=here && cursor.part===n, skip=skipped.includes(n);
      const status=current?tourPhase(live):skip?"已跳过":"";
      g.rows.push(`<button type="button" class="script-line${skip?" omitted":""}${current?" on-air":""}" data-script="${n}" aria-pressed="${selected===n}">
        <b>${number(n)}</b><span class="script-text">${safe(p.text||(p.motion||p.face?"仅动作或表情":"待填写讲解词"))}</span>
        ${status?"<em>"+safe(status)+"</em>":""}</button>`);
    }
    return `<div class="script-scroll">${travel}${groups.map(g=>`<div class="script-group"><div class="script-title">${monitor}<strong>${safe(g.title)}</strong></div>${g.rows.join("")}</div>`).join("")}</div>`;
  }

  function renderLines(id,header,station,selected,key,live,i) {
    const panel=$(id);
    const scroll=panel.dataset.station===key ? panel.querySelector(".script-scroll")?.scrollTop||0 : 0;
    const previous=panel.dataset.station===key ? panel.querySelector('[aria-pressed="true"]')?.dataset.script : null;
    panel.dataset.station=key;
    tourText(id,`<div class="studio-header">${header}</div>`+lines(station,selected,live,i));
    const box=panel.querySelector(".script-scroll"), active=box.querySelector('[aria-pressed="true"]');
    box.scrollTop=scroll;
    if(active && previous!==active.dataset.script) {
      const dy=active.getBoundingClientRect().top-box.getBoundingClientRect().top;
      if(dy<0 || dy+active.offsetHeight>box.clientHeight)box.scrollTop+=dy-48;
    }
  }
  function script() {
    if(touring.page!=="compose")return;
    const station=editingStop(), panel=$("script-panel");
    panel.inert=touring.busy;
    if(!station) {
      tourText("script-panel",'<div class="studio-header"><h2>本站讲稿</h2></div><p class="studio-empty">'+
        (touring.order?"按顺序点选地图上的站点，再应用新站序。":"请在地图上选点，加入节目后即可编排讲稿和画面。")+'</p>');
      return;
    }
    const selected=travelMode?`travel:${station.travelIndex||0}`:station.index;
    renderLines("script-panel",`<h2>本站讲稿 <span class="count">${station.plan.parts.length} 段</span></h2>
      <button class="link" data-script="add">＋ 新增一段</button>`,station,selected,String(touring.index));
  }
  $("script-panel").onclick=e=>{
    const value=e.target.closest("[data-script]")?.dataset.script;
    if(value===undefined || !editingStop())return;
    if(value==="add")return $("part-tabs").lastElementChild.click();
    if(value.startsWith("travel")){
      travelMode=true;
      const n=Number(value.split(":")[1]||0);
      editingStop().travelIndex=Number.isFinite(n)?n:0;
    }else{
      travelMode=false;
      editingStop().index=Number(value);
    }
    showEditor();
    if(matchMedia("(max-width:920px)").matches)$("point-panel").scrollIntoView({block:"nearest"});
  };
  $("tour-side").onclick=e=>{
    const value=e.target.closest("[data-script]")?.dataset.script;
    if(value===undefined || touring.busy)return;
    const {i,point}=focus(touring.live);
    touring.pick={i,point,part:value.startsWith("travel")?null:Number(value)};
    renderTour();
    if(matchMedia("(max-width:920px)").matches)$("play-screen").scrollIntoView({block:"nearest"});
  };
  function stops(edit) {
    const live=touring.live, all=(edit?touring.program:live.program).stops;
    const selected=edit?touring.index:focus(live).i, current=edit?-1:liveCursor(live).index;
    const rows=all.map(({point},n)=>{
      const detail=edit ? "" : n===current&&!atEnd(live)?tourPhase(live):
        live.history[n]==="done"?"已讲":live.history[n]==="skipped"?"已跳过":"待讲";
      return tourButton("visit:"+n,`<b>${n+1}</b><span>${safe(point.name)}</span><small>${detail}</small>`,
        "route-stop"+(selected===n?" chosen":"")+(current===n&&!atEnd(live)?" current-stop":""),touring.busy||!!touring.order);
    }).join("");
    const oldList=$("route-stops").querySelector(".route-list");
    tourText("route-stops",'<div class="studio-header"><h3>节目站点</h3><small>'+all.length+' 站</small></div><div class="route-list">'+
      (rows||'<p class="studio-note">点击地图上的 ＋ 选择第一站。</p>')+'</div>');
    const list=$("route-stops").querySelector(".route-list");
    if(list===oldList)return;
    list.scrollTop=oldList?.scrollTop||0;
    const item=list.querySelector(".chosen");
    if(!item || oldList?.querySelector(".chosen")?.dataset.tour===item.dataset.tour)return;
    const top=item.getBoundingClientRect().top-list.getBoundingClientRect().top;
    if(top<0 || top+item.offsetHeight>list.clientHeight)list.scrollTop+=top-12;
  }
  function playback(live) {
    const {station,i,point,part}=focus(live);
    const {guide,active}=live, cursor=liveCursor(live);
    const blocked=tourBlocked()||live.switching||isRunningOther()||!!navPollError;
    const header=`<h2>${safe(point.name)} · 讲稿</h2>`+
      (touring.pick?tourButton("unpick","跟随播放","link"):tourButton("locate","定位目标","link"));
    const parts=station?.plan.parts||[], item=parts[part];
    const valid=station&&hasGuide(station.plan);
    if(valid)renderLines("tour-side",header,station,item?part:null,live.id+"/"+i+"/"+point.id,live,i);
    else tourText("tour-side",`<div class="studio-header">${header}</div><p class="studio-empty">该点位暂无讲稿。可在「地图与操控」中保存默认讲解。</p>`);
    const skipped=live.skipped_parts?.[i]?.includes(part);
    const labels=item?[asset(station,"motion",item.motion),asset(station,"face",item.face)].filter(Boolean):[];
    const travelText=station?planTravel(station.plan).join("\n"):"";
    const text=item?.text||travelText||"";
    const title=item?"第 "+(part+1)+" 段":valid?"途中引导语":"段落控制";
    const ref=item?.display;
    const commands=!valid?"":item?
      tourButton("play_part","单独播放这段","button",blocked)+
      (i>=0&&item.display?tourButton("play_page","单独播放这页","button",blocked):"")+
      (i<0?"":tourButton("start_part","从这儿开始播放","button primary",blocked||skipped)+
       tourButton(skipped?"restore_part":"skip_part",skipped?"恢复这段":"跳过这段","button skip-toggle",blocked||atEnd(live))):
      tourButton("single","单独播放本站","button",blocked)+(i<0?"":tourButton("jump","从本站开始播放","button primary",blocked));
    // The approval token always belongs to the live device, even when browsing a different station.
    const current=cursor.part===null?null:liveStop(live).plan.parts[cursor.part];
    const waiting=guide?.display?.waiting;
    const real=active && current?.display && guide?.display ?hallUI.progress(current,guide,blocked):"";
    const actual=liveStop(live).point.name;
    const status=atEnd(live)?live.message:live.phase==="waiting"?"插播结束，主线待继续":
      live.phase==="ready"?"待出发 · "+actual:
      [tourPhase(live),actual,partLabel(cursor.part)].join(" · ");
    const feedback=guide&&!real?[guide.message,guide.voice,guide.motion,guide.face].filter(Boolean).join(" · "):"";
    const anchor=live.single?`<small>主线 · ${mainLabel(live)}</small>`:"";
    tourText("play-screen",`<div class="studio-header"><h2>${title}</h2>
      ${labels.length?"<span class='part-assets'>"+labels.map(safe).join(" · ")+"</span>":""}</div>
      <div class="display-body">
        ${valid?`<p class="selected-text">${safe(item?item.text||"仅动作或表情":text)}</p>
          <div class="part-actions">${commands}</div>
          ${ref?`<div class="selected-screen"><div class="script-title">${monitor}<strong>${safe(hallUI.label(ref))}</strong></div>${hallUI.card(ref)}</div>`:""}`:""}
      </div>
      <div class="live-output${waiting?" waiting":""}" role="status">
        <strong>${safe(status)}</strong>${anchor}
        ${real || (feedback?"<small>"+safe(feedback)+"</small>":"")}
      </div>`);
  }
  function update(edit,play) {
    if(!edit&&!play)return;
    stops(edit);
    if(edit)script();
    if(play)playback(touring.live);
  }
  return {script,update,focus};
})();
