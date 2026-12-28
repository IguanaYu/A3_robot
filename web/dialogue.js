"use strict";

(() => {
  const field = $("utterance"), agent = $("speech-agent"), toggle = $("speech-toggle");
  const labels = {pause:"暂停", cancel:"取消行程", stop:"结束", resume:"继续", main:"回主线",
    next_part:"下一段", prev_part:"上一段", repeat:"重讲本段", page:"临时重讲", start:"调整主线",
    show:"仅切画面", page_number:"查询页码", screen_info:"屏幕信息", page_count:"查询总页数",
    question:"普通提问", ask:"讲稿问答", page_question:"本页追问", clarify:"待澄清"};
  const popup=$("turn-window");
  let windowTurn=null;
  let session, note="", serial=0, picked=null, context=null;
  for (const text of ["等一下","继续","上一段","下一段","重讲这段","看看上一页","这页讲了什么","这页再讲一遍","继续原节目"]) {
    const b=document.createElement("button");
    b.type="button";
    b.className="link";
    b.textContent=text;
    b.onclick=()=>simulate(text);
    $("speech-presets").append(b);
  }

  // Dialogue selection never changes the station or paragraph selected for manual control.
  function showPane(detail) {
    $("dialogue-pane").hidden=!detail;
    $("map-pane").inert=detail;
    for (const tab of [$("map-tab"),$("dialogue-tab")]) {
      const current=(tab.id==="dialogue-tab")===detail;
      tab.setAttribute("aria-selected", String(current));
      tab.tabIndex=current?0:-1;
    }
  }
  $("map-tab").onclick=()=>showPane(false);
  $("dialogue-tab").onclick=()=>showPane(true);
  $("desk-tabs").onkeydown=e=>{
    if (!["ArrowLeft","ArrowRight","Home","End"].includes(e.key)) return;
    e.preventDefault();
    const detail=e.key==="End" || (e.key!=="Home" && e.target.id==="map-tab");
    showPane(detail);
    $(detail?"dialogue-tab":"map-tab").focus();
  };
  document.addEventListener("click", e=>{
    if (e.target.closest('[data-tour="locate"]')) showPane(false);
  }, true);

  const delivery={simulated:"离线模拟 · 未实际播音",sent:"已发送给语音服务 · 播音未核实",
    failed:"回复发送异常",cancelled:"回复已取消",none:"仅操作反馈 · 未另行回复"};
  const position=(station,part)=>"第 "+(station+1)+" 站 · "+partLabel(part);
  function answer(t) {
    if (t.narration) return ["A3 续讲",t.narration.text];
    if (t.delivery==="none" || t.delivery==="playback") return ["操作结果",t.reply];
    if (!t.delivery) return ["处理结果",t.reply];
    return ["A3 回复",t.reply];
  }
  function exchange(t) {
    const [label,text]=answer(t);
    return '<div class="visitor"><b>访客</b><span>'+safe(t.heard)+'</span></div>'+
      '<div class="response"><b>'+label+'</b><span>'+safe(text)+'</span></div>';
  }
  function row(label,value) {
    return value?'<dt>'+label+'</dt><dd>'+safe(value)+'</dd>':"";
  }
  function modelContext(data) {
    if (!data) return "";
    const frame=data["当前画面"], lines=data["本页讲稿摘录"]||[];
    const screen=typeof frame==="string"?frame:
      [frame["屏幕位置"],frame["屏幕"],"第 "+frame["页码"]+" 页",frame["页面"],frame["状态"]].filter(Boolean).join(" · ");
    return '<details class="model-context"><summary>发给 DeepSeek 的现场信息</summary><dl>'+
      row("提问时",[data["站点"],data["模式"],data["讲解进度"],data["提问时状态"]].join(" · "))+
      row("画面",screen)+row("讲稿摘录",lines.join("\n")||"没有可用的本页讲稿")+
      row("知识库资料",data["知识库资料"]?.join("\n\n"))+row("知识库状态",data["知识库状态"])+'</dl></details>';
  }
  function detailHTML(t) {
    if (!t) return '<p class="talk-empty">还没有对话。开始播放后，这里会显示访客原话、回复和匹配详情。</p>';
    if (!t.delivery) return exchange(t)+'<p class="talk-empty">当前服务只记录了处理结果。重启更新后的服务可查看新对话的匹配详情。</p>';
    const audio=t.delivery==="playback" ? (t.narration?
      (t.source==="offline"?"模拟开讲 · 未实际播音":"讲稿已开讲 · 未确认播完"):"未记录到段落开讲") : delivery[t.delivery];
    const place=position(t.station,t.part);
    const excerpt=t.passage, spoken=t.narration;
    const range=excerpt && ("第 "+(excerpt.station+1)+" 站 · 第 "+(excerpt.first+1)+
      (excerpt.first+1===excerpt.end?"":"–"+excerpt.end)+" 段");
    const isFallback=t.action==="clarify" || t.action==="question" && t.origin!=="DeepSeek";
    const model=t.deepseek==="未调用"?"本轮本地处理 · 未调用 DeepSeek":"DeepSeek "+t.deepseek;
    const kb=t.knowledge?'<span class="kb-result" data-failed="'+t.knowledge.startsWith("检索失败")+'">知识库 '+
      safe(t.knowledge.replace(/^已检索 · /,""))+'</span>':"";
    return exchange(t)+'<div class="talk-audio"><span>'+safe(audio)+'</span><span>'+safe(model)+'</span>'+kb+'</div>'+
      '<div class="talk-section">匹配详情 <span class="intent'+(isFallback?' fallback':'')+'">'+
      safe(labels[t.action]||t.action)+'</span></div><dl>'+
      row("当时位置",(t.single?"插播 · ":"")+place+" · "+t.point)+
      row("主线断点",t.single && position(t.main_station,t.main_part))+
      row("当时画面",t.screen||"尚未切页")+
      row("当时话题",t.previous_topic && t.previous_topic!==t.screen && t.previous_topic)+
      row("处理后文本",t.phrase && t.phrase!==t.heard && t.phrase)+
      row("判断依据",t.rules.join("，") || t.reply)+
      row("目标页面",t.target && t.target!==t.screen && t.target)+
      row("切页记录",t.screen_result)+
      row("页码依据",["page_number","screen_info"].includes(t.action) && t.page_number &&
        (t.source==="offline"?"模拟画面":"最近发送的目标，未核实实屏")+" · 第 "+t.page_number+" 页")+
      row("匹配讲稿",range)+row("内容来源",t.origin)+
      row("首段开讲",spoken && position(spoken.station,spoken.part))+row("执行结果",t.effect)+'</dl>'+
      modelContext(t.model_context);
  }
  // An older local service can still be running while it serves the updated files.
  const turnKey=(turn,index)=>turn.id??("legacy-"+index);
  const currentIndex=()=>picked===null?context.turns.length-1:
    context.turns.findIndex((t,n)=>turnKey(t,n)===picked);
  function renderDetails() {
    const turns=context.turns;
    if (popup.open && windowTurn!==null) {
      const index=turns.findIndex((turn,n)=>turnKey(turn,n)===windowTurn);
      if (index>=0) tourText("window-content",detailHTML(turns[index]));
    }
    let i=currentIndex();
    if (i<0 && picked!==null) {
      // The server retains eight turns. Do not replace an open older record with a new one.
      $("turn-title").textContent="已超出最近 8 轮";
    } else {
      $("turn-title").textContent=i<0?"对话记录":(picked===null?"最新对话":"历史对话")+" · "+(i+1)+" / "+turns.length;
      tourText("turn-detail",detailHTML(turns[i]));
    }
    $("turn-count").textContent=turns.length||"";
    $("turn-latest").hidden=picked===null;
    $("turn-prev").disabled=i<=0;
    $("turn-next").disabled=i<0 || i>=turns.length-1;
    $("turn-history").hidden=!turns.length;
    tourText("turn-list",turns.map((t,n)=>'<button type="button" data-round="'+n+
      '" aria-pressed="'+(i===n)+'"><span>'+safe(t.heard)+'</span><small>'+
      safe(labels[t.action]||"对话")+'</small></button>').reverse().join(""));
  }
  function selectTurn(index) {
    if (!context) return;
    picked=!context.turns[index] || index===context.turns.length-1?null:turnKey(context.turns[index],index);
    renderDetails();
    showPane(true);
    $("dialogue-pane").scrollTop=0;
  }
  $("turn-prev").onclick=()=>selectTurn(currentIndex()-1);
  $("turn-next").onclick=()=>selectTurn(currentIndex()+1);
  $("turn-latest").onclick=()=>selectTurn();
  $("turn-list").onclick=e=>{
    const button=e.target.closest("[data-round]");
    if(button) selectTurn(Number(button.dataset.round));
  };
  $("speech-view").onclick=()=>{
    const turns=context.turns, last=turns.at(-1);
    windowTurn=last?turnKey(last,turns.length-1):null;
    tourText("window-content",detailHTML(last));
    popup.showModal();
    $("window-content").scrollTop=0;
  };
  $("window-close").onclick=$("window-done").onclick=()=>popup.close();
  popup.onclick=e=>{
    if (e.target===popup) popup.close();
  };
  $("window-side").onclick=()=>{
    const index=context.turns.findIndex((turn,n)=>turnKey(turn,n)===windowTurn);
    popup.close();
    selectTurn(index);
    $("dialogue-tab").focus({preventScroll:true});
    if (matchMedia("(max-width:920px)").matches) $("desk-tabs").scrollIntoView({block:"start"});
  };

  window.renderDialogue = live => {
    const ctx=live?.dialogue, lab=window.offlineLab;
    $("dialogue").hidden=$("desk-tabs").hidden=!ctx;
    if (!ctx) {
      if (popup.open) popup.close();
      if (!$("dialogue-pane").hidden) showPane(false);
      return;
    }
    context=ctx;
    if (session!==live.id) {
      if (popup.open) popup.close();
      session=live.id;
      serial++;
      note=field.value="";
      picked=null;
      showPane(false);
      $("turn-history").open=$("playback-history").open=false;
    }
    if (!ctx.turns.length) {
      picked=null;
      if (popup.open && windowTurn!==null) popup.close();
    }
    $("dialogue-title").textContent=lab?"模拟语音":"节目语音";
    $("simulate-speech").hidden=$("speech-presets").hidden=!lab;
    $("speech-binding").hidden=lab;
    const enabled=voiceSession?.program===live.id;
    const agents=voiceSession?.agents||[];
    if (agent.dataset.list!==JSON.stringify(agents)) {
      const selected=agent.value;
      agent.replaceChildren(new Option(agents.length?"选择现场智能体":"等待灵心智能体上线",""),
        ...agents.map(id=>new Option(id,id)));
      agent.value=agents.includes(selected)?selected:agents.length===1?agents[0]:"";
      agent.dataset.list=JSON.stringify(agents);
    }
    if (enabled) agent.value=voiceSession.program_agent;
    agent.disabled=enabled||!agents.length||switchingVoice;
    toggle.disabled=switchingVoice||(!enabled&&(!agent.value||!isCurrentMap()||atEnd(live)));
    toggle.setAttribute("aria-pressed",String(enabled));
    toggle.textContent=enabled?"关闭语音控制":"开启语音控制";
    const main="第 "+(live.main.index+1)+" 站 · "+partLabel(live.main.part);
    const current=[["主线",main],["目标画面",ctx.screen||"尚未切页"],["话题",ctx.topic||"暂无"]];
    tourText("speech-context",current.map(([k,v])=>"<span><b>"+k+"</b>"+safe(v)+"</span>").join(""));
    const last=ctx.turns.at(-1);
    const knowledgeOn=lab?simulationChat?.knowledge?.enabled:enabled && voiceSession?.knowledge?.enabled;
    const hint=live.phase==="ready"?"先点击底部「开始播放」，再尝试插话。":
      knowledgeOn?"可追问企业资料，例如「公司有哪些知识产权」。在「查看详情」中核对知识库来源。":
      lab?(simulationChat?.enabled?"可向 DeepSeek 追问本页内容。屏幕信息和播放指令由本机处理。":"可查询当前屏幕、页码，或说「重新讲一下这个屏幕」。"):
      enabled?"语音控制已开启，切换场次后需要重新开启。":"开启前请核对现场智能体。";
    $("speech-notice").textContent=note||voiceError||"";
    $("speech-notice").hidden=!$("speech-notice").textContent;
    tourText("speech-reply",last?exchange(last):'<span class="talk-hint">'+safe(hint)+'</span>');
    $("speech-view").textContent="查看详情 ›";
    renderDetails();
    const history=ctx.history.map(h=>(h.single?"插播 · ":"")+"第 "+(h.station+1)+" 站 · "+(h.label||"无画面")+" · 第 "+(h.part+1)+" 段");
    const list=rows=>rows.length?rows.map(t=>"<li>"+safe(t)+"</li>").join(""):"<li>暂无记录</li>";
    tourText("speech-log","<strong>各屏发送状态</strong><ul>"+list(ctx.screens.map(s=>s.label+" · "+s.state))+
      "</ul><strong>已开讲的段落</strong><ol>"+list(history)+"</ol>");
  };

  async function simulate(text) {
    if (!text || !window.offlineLab || !touring.live || touring.busy) return;
    const id=++serial;
    note="正在处理「"+text+"」…";
    $("speech-notice").textContent=note;
    $("speech-notice").hidden=false;
    try {
      const result=await request("/api/tour/simulate",{session_id:session,text});
      if (id===serial) {
        note=result && !result.delivery?result.reply:"";
        if (picked===null) $("dialogue-pane").scrollTop=0;
      }
    } catch (error) {
      if (id===serial) note=error.message;
    } finally {
      if (id===serial) {
        navRevision++;
        schedulePoll(0);
      }
    }
  }
  $("simulate-speech").onsubmit=e=>{
    e.preventDefault();
    simulate(field.value.trim());
    field.value="";
    field.focus();
  };
  agent.onchange=()=>window.renderDialogue(touring.live);
  toggle.onclick=()=>switchVoice("program",{...tourDevice(),session_id:session,agent_id:agent.value,
                                           enabled:voiceSession?.program!==session});
})();
