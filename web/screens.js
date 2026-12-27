"use strict";

// The browser submits catalogue references. Only the local tour worker sends UDP.
(() => {
  let catalog, draft, selected=0, changedDraft=false, referencePage=null;
  const labels={off:"直连已关闭",manual:"直连 · 人工核对",delay:"直连 · 延时开讲"};
  const dialog=document.createElement("dialog");
  dialog.id="hall-settings";
  document.body.append(dialog);
  const photoView=document.createElement("dialog");
  photoView.id="hall-image";
  photoView.innerHTML='<div class="tour-row spread">导入的参考图 · 非实时<button type="button" class="button">关闭</button></div><img alt="屏幕参考图">';
  photoView.querySelector("button").onclick=()=>photoView.close();
  document.body.append(photoView);
  const freshId=()=>crypto.randomUUID();
  const target=(s,p)=>({screen:s.id,page:p.id,target:s.ip+":"+s.port+"/"+p.number});
  function resolve(ref) {
    if(!ref) return {};
    const s=catalog?.screens.find(s=>s.id===ref.screen);
    const p=s?.pages.find(p=>p.id===ref.page && target(s,p).target===ref.target);
    return {s,p};
  }
  function label(ref) {
    if(!ref)return "";
    const {s,p}=resolve(ref);
    return p?s.name+" / "+p.name+" · 第 "+p.number+" 页":"页面已变化，请重选";
  }
  function card(ref) {
    const {s,p}=resolve(ref);
    if(!p)return '<div class="display-placeholder quiet">请选择有效页面</div>';
    if(p.photo)return '<img class="hall-zoom" alt="参考图 · 非实时" src="'+safe(p.photo)+'"><small>参考图 · 非实时</small>';
    return `<div class="display-placeholder"><strong>${safe(p.name)}</strong></div>`;
  }
  function editor(part) {
    $("screen-fields").hidden=!catalog || touring.page!=="compose";
    if($("screen-fields").hidden)return;
    const {s,p}=resolve(part.display);
    const a=$("display-screen"), b=$("display-page");
    a.replaceChildren(new Option("不联动",""),...catalog.screens.map(t=>new Option(t.alias?t.name+" · "+t.alias:t.name,t.id)));
    a.value=s?.id||"";
    b.replaceChildren(new Option(s?"请选择页面":"无需选择",""),
      ...(s?.pages||[]).map(t=>new Option(t.name+" · 第 "+t.number+" 页",t.id)));
    b.value=p?.id||"";
    b.disabled=!s;
    if(part.display && !s) a.add(new Option("原屏已移除，重新选择","missing",true,true));
    if(s&&!p&&part.display?.page)b.options[0].text="页面已变化，请重选";
    $("display-photo").hidden=!p?.photo;
    $("display-caption").hidden=!p||!!p.photo;
    $("display-caption").innerHTML=p&&!p.photo?card(part.display):"";
    if(p?.photo)$("display-photo").src=p.photo;
  }
  function bind(reset) {
    const d=editingStop(), part=d.plan.parts[d.index];
    const s=catalog.screens.find(t=>t.id===$("display-screen").value);
    const p=!reset && s?.pages.find(t=>t.id===$("display-page").value);
    part.display=p?target(s,p):s?{screen:s.id,page:"",target:""}:null;
    editor(part);
    changed();
  }
  $("display-screen").onchange=()=>bind(true);
  $("display-page").onchange=()=>bind(false);

  function progress(part,guide,blocked) {
    if(!part?.display)return "";
    const info=guide?.display;
    const {p,s}=resolve(part.display);
    const state=info?.state||"等待本段播放";
    return `<div class="hall-progress"><strong>${safe(info?.label||label(part.display))}</strong>
      <div>${safe(window.offlineLab?state.replace("已发送","模拟切页"):state)}</div>
      ${s&&p?`<small>${window.offlineLab?"离线模拟":"本机直连"} · ${safe(s.ip)}:${s.port} · ${labels[catalog.mode]}</small>`:""}
      ${s?.point?`<small class="hall-point">参考站位 · ${safe(s.point)}</small>`:""}
      ${info?.waiting?`<button class="button primary" data-approve="${safe(info.token)}" ${blocked?"disabled":""}>${window.offlineLab?"模拟确认":"已核对实屏"}，开始本段</button>`:""}</div>`;
  }
  document.addEventListener("click",async e=>{
    if(e.target.matches("#display-photo, .hall-zoom")){
      photoView.querySelector("img").src=e.target.src;
      photoView.showModal();
      return;
    }
    const button=e.target.closest("[data-approve]");
    if(!button)return;
    button.disabled=true;
    try {await request("/api/screens/confirm",{token:button.dataset.approve});schedulePoll(0)}
    catch(err){notifyTour(err.message,true);button.disabled=false}
  });

  const action=(key,name,cls="button")=>`<button type="button" data-hall="${key}" class="${cls}">${name}</button>`;
  const input=(key,name,value,type="text")=>`<label>${name}<input type="${type}" maxlength="80" data-field="${key}" value="${safe(value)}"></label>`;
  const info=(msg,bad=false)=>{const box=$("hall-result");box.textContent=msg;box.classList.toggle("warn",bad)};
  function related(s,p) {
    const rows=[];
    const editing=touring.page==="compose"?touring.program:null;
    const add=(program,index)=>{
      program.stops.forEach((stop,n)=>stop.plan.parts.forEach((part,j)=>{
        if(part.display?.screen===s.id&&part.display.page===p.id)
          rows.push({index,n,j,name:(program.name||"当前草稿")+" · 第 "+(n+1)+" 站 "+stop.point.name+" · 第 "+(j+1)+" 段",text:part.text});
      }));
    };
    if(editing)add(editing,-1);
    programList().forEach((p,i)=>{if(p.id!==editing?.id)add(p,i)});
    return rows;
  }
  function draw() {
    const s=draft.screens[selected];
    dialog.innerHTML=`<div class="tour-row spread"><h2>屏幕管理</h2>${action("close","关闭","link")}</div>
      <div class="hall-settings-row"><label>本机直连 · UDP<select data-field="mode">
      ${Object.entries(labels).map(([k,v])=>`<option value="${k}" ${draft.mode===k?"selected":""}>${v}</option>`).join("")}
      </select></label>${draft.mode==="delay"?input("delay_ms","开讲前等待（毫秒）",draft.delay_ms,"number"):""}</div>
      <p class="hint">${window.offlineLab?"离线模式下只模拟切页，设置单独保存，不连接播控电脑。":"本机直接发送指定页码，无需中控。UDP 不返回实际画面。"}人工模式需在播放台逐页核对，延时模式到时开讲。</p>
      <div class="hall-layout"><div class="hall-list">${draft.screens.map((v,j)=>action("pick:"+j,safe(v.name||"新屏幕")+(v.alias?"<small>"+safe(v.alias)+"</small>":"")+"<small>"+v.pages.length+" 页 · "+safe(v.ip||"待配置")+"</small>","button"+(j===selected?" tint":""))).join("")}
      ${action("add","＋ 添加屏幕","link")}</div><div class="hall-directory">
      ${s?`<div class="hall-settings-row">${input("name","屏幕名称",s.name)}${input("ip","播控电脑 IPv4",s.ip)}${input("port","UDP 端口",s.port,"number")}</div>
      <div class="hall-settings-row secondary">${input("alias","屏幕别名（可选）",s.alias||"")}
      <label>参考站位（仅用于核对）<select data-field="point"><option value="">未设置</option>
       ${[...new Set([s.point,...(snapshot?.points||[]).map(v=>v.name)].filter(Boolean))].map(v=>`<option ${v===s.point?"selected":""}>${safe(v)}</option>`).join("")}</select></label></div>
      <div class="tour-row spread"><b>页面目录</b>${action("remove","删除屏幕","link danger")}</div>
      <p class="hint">播控页码从 1 开始。调整列表顺序不改页码。关联数量按当前地图的节目统计。</p>
      ${s.pages.map((p,i)=>`<div class="hall-page"><div class="hall-order">${i?action("up:"+i,"↑","link"):""}${i<s.pages.length-1?action("down:"+i,"↓","link"):""}</div><div>${input(i+":name","页面名称",p.name)}${input(i+":alias","语音别名（顿号分隔）",p.alias||"")}</div>
      ${input(i+":number","播控页码",p.number,"number")}
      <div><label class="hall-photo">${p.photo?'<img alt="更换参考图" src="'+safe(p.photo)+'">':"导入参考图"}<input hidden type="file" accept="image/png,image/jpeg,image/webp" data-photo="${i}"></label>
        ${p.photo?action("clear:"+i,"移除图片","link danger"):""}</div>
      ${action("links:"+i,related(s,p).length+" 段","link")}
      ${action("test:"+i,window.offlineLab?"模拟试切":"现场试切")}${action("delete:"+i,"删除","link danger")}</div>
      ${referencePage===p.id?`<div class="hall-links">${related(s,p).map(r=>action("locate:"+r.index+":"+r.n+":"+r.j,safe(r.name)+"<small>"+safe(r.text||"动作或表情")+"</small>","link")).join("")||"当前地图没有关联讲稿。"}</div>`:""}`).join("")}
      ${action("page","＋ 添加页面","link")}`:'<p class="studio-empty">添加第一块屏幕后，填写播控地址与页面目录。</p>'}
      </div></div>
      <div class="hall-bottom"><span id="hall-result" role="status" class="hint"></span>${action("save","保存连接与目录","button primary")}</div>`;
    if(changedDraft)info("尚未保存 · 更改 IP 或页码后，旧绑定需要重新选择");
  }
  function use(data) {
    catalog=data;
    $("screen-mode-label").textContent=labels[data.mode];
    $("screen-settings").hidden=$("screen-open").hidden=false;
    if(touring.page==="compose"&&editingStop())showEditor();
  }
  async function open() {
    try {use(await request("/api/screens"))}catch(err){notifyTour(err.message,true);return}
    draft=structuredClone(catalog);selected=0;changedDraft=false;referencePage=null;
    if(touring.page==="compose"&&editingStop()){
      const d=editingStop();
      selected=Math.max(0,draft.screens.findIndex(s=>s.id===d.plan.parts[d.index].display?.screen));
    }
    showSettings(false);
    draw();dialog.showModal();
  }
  $("screen-open").onclick=$("screen-config").onclick=open;
  dialog.oncancel=e=>{if(changedDraft&&!confirm("放弃未保存的屏幕设置？"))e.preventDefault()};
  dialog.oninput=e=>{
    const field=e.target.dataset.field;
    if(!field)return;
    const [k,key]=field.split(":"),s=draft.screens[selected];
    const obj=key?s.pages[+k]:["mode","delay_ms"].includes(k)?draft:s;
    obj[key||k]=e.target.type==="number"?Number(e.target.value):e.target.value.trim();
    changedDraft=true;
    if(field==="mode")draw();else info("尚未保存");
  };
  dialog.onchange=async e=>{
    if(e.target.dataset.photo===undefined)return;
    const file=e.target.files[0];
    if(!file)return;
    if(!["image/png","image/jpeg","image/webp"].includes(file.type)||file.size>1500000)
      return info("请选择小于 1.5 MB 的 PNG、JPEG 或 WebP 参考图。",true);
    const p=draft.screens[selected].pages[+e.target.dataset.photo];
    const reader=new FileReader();
    dialog.inert=true;
    reader.onload=()=>{p.photo=reader.result;changedDraft=true;draw()};
    reader.onloadend=()=>{dialog.inert=false};
    reader.readAsDataURL(file);
  };
  dialog.onclick=async e=>{
    const key=e.target.closest("[data-hall]")?.dataset.hall;
    if(!key)return;
    const [a,n,station,part]=key.split(":"),s=draft.screens[selected],j=Number(n);
    if(a==="links"){referencePage=referencePage===s.pages[j].id?null:s.pages[j].id;draw();return}
    if(a==="locate"){
      if(changedDraft)return info("请先保存屏幕设置，再打开讲稿。",true);
      if(touring.order)return info("请先完成或取消站点重排。",true);
      if(touring.busy||guideBusy||!isCurrentMap())return info("请先读取当前地图。",true);
      const program=j===-1?touring.program:programList()[j];
      if(!program)return;
      if(j!==-1)openTourPage("compose",program);
      if(touring.program?.id!==program.id)return;
      dialog.close();selectStop(Number(station));editingStop().index=Number(part);
      travelMode=false;showEditor();renderTour();return;
    }
    if(a==="clear")s.pages[j].photo="";
    if(a==="up"||a==="down"){
      const idx=j+(a==="up"?-1:1);
      s.pages.splice(idx,0,s.pages.splice(j,1)[0]);
    }
    if(a==="close"){if(!changedDraft||confirm("放弃未保存的屏幕设置？"))dialog.close();return}
    if(a==="pick"){selected=j;draw();return}
    if(a==="save"||a==="test"){
      dialog.inert=true;
      try{
        if(a==="save"){
          if(draft.screens.some(t=>!t.name||!t.ip||t.pages.some(p=>!p.name)))return info("请填写名称和 IP。",true);
          use(await request("/api/screens/save",draft));
          draft=structuredClone(catalog);changedDraft=false;draw();info("已保存 · "+labels[catalog.mode]);
        }else{
          if(changedDraft)return info("请先保存设置，然后再试切。",true);
          if(catalog.mode==="off")return info("本机直连已关闭。",true);
          const p=s.pages[j];
          if(!window.offlineLab && !confirm("将切换现场「"+s.name+"」到第 "+p.number+" 页「"+p.name+"」，确认发送？"))return;
          const r=await request("/api/screens/trial",target(s,p));
          info(r.label+(window.offlineLab?" · 模拟完成，未发送指令。":" · 指令已发送，请核对现场画面。"));
        }
      }catch(err){info(err.status===422?"请核对局域网地址、端口、页码及名称是否重复。":err.message,true)}
      finally{dialog.inert=false}
      return;
    }
    if(a==="add")selected=draft.screens.push({id:freshId(),name:"",ip:"",port:19059,pages:[]})-1;
    if(a==="page")s.pages.push({id:freshId(),name:"",number:1+Math.max(0,...s.pages.map(p=>p.number))});
    if(a==="remove"||a==="delete"){
      const inProgress=touring.live&&!atEnd(touring.live)?touring.live.program:null;
      const used=[...programList(),touring.program,inProgress].some(prog=>prog?.stops.some(st=>st.plan.parts.some(p=>
        p.display?.screen===s.id&&(a==="remove"||p.display.page===s.pages[j].id))));
      if(used)return info("当前节目或节目库仍在引用，请先解除关联。",true);
      if(!confirm("确定从目录移除？"))return;
      if(a==="remove"){draft.screens.splice(selected,1);selected=0}else s.pages.splice(j,1);
    }
    changedDraft=true;
    draw();
  };
  window.hallUI={editor,progress,label,card};
  request("/api/screens").then(use).catch(()=>{}); // Older servers have no screen support.
})();
