"use strict";

(() => {
  const field = $("utterance"), agent = $("speech-agent"), toggle = $("speech-toggle");
  const labels = {pause:"暂停", cancel:"取消行程", stop:"结束", resume:"继续", main:"回主线",
    next_part:"下一段", prev_part:"上一段", repeat:"重讲本段", page:"临时重讲", start:"调整主线",
    show:"仅切画面", question:"插话", ask:"讲稿问答", clarify:"待澄清"};
  let session, note="", serial=0;
  for (const text of ["等一下","继续","上一段","下一段","重讲这段","看看上一页","这页讲了什么","这页再讲一遍","继续原节目"]) {
    const b=document.createElement("button");
    b.type="button";
    b.className="link";
    b.textContent=text;
    b.onclick=()=>simulate(text);
    $("speech-presets").append(b);
  }

  function summary(turn) {
    return "「"+turn.heard+"」 · "+(labels[turn.action]||"指令")+" · "+turn.reply;
  }

  window.renderDialogue = live => {
    const ctx=live?.dialogue, lab=window.offlineLab;
    $("dialogue").hidden=!ctx;
    if (!ctx) return;
    if (session!==live.id) {
      session=live.id;
      serial++;
      note=field.value="";
      $("speech-records").open=false;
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
    const context=[["主线",main],["目标画面",ctx.screen||"尚未切页"],["话题",ctx.topic||"暂无"]];
    tourText("speech-context",context.map(([k,v])=>"<span><b>"+k+"</b>"+safe(v)+"</span>").join(""));
    const last=ctx.turns.at(-1);
    const hint=live.phase==="ready"?"先点击底部「开始播放」，再尝试插话。":
      lab?"仅模拟识别结果，不连接真实设备或问答服务。":enabled?"语音控制已开启，切换场次后需要重新开启。":"开启前请核对现场智能体。";
    $("speech-reply").textContent=note||(!lab && voiceError)||(last?summary(last):hint);
    const history=ctx.history.map(h=>(h.single?"插播 · ":"")+"第 "+(h.station+1)+" 站 · "+(h.label||"无画面")+" · 第 "+(h.part+1)+" 段");
    const list=rows=>rows.length?rows.map(t=>"<li>"+safe(t)+"</li>").join(""):"<li>暂无记录</li>";
    tourText("speech-log","<strong>各屏发送状态</strong><ul>"+list(ctx.screens.map(s=>s.label+" · "+s.state))+
      "</ul><strong>已开讲的段落</strong><ol>"+list(history)+
      "</ol><strong>最近对话</strong><ul>"+list(ctx.turns.map(summary))+"</ul>");
  };

  async function simulate(text) {
    if (!text || !window.offlineLab || !touring.live || touring.busy) return;
    const id=++serial;
    note="正在处理「"+text+"」…";
    $("speech-reply").textContent=note;
    try {
      await request("/api/tour/simulate",{session_id:session,text});
      if (id===serial) note="";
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
