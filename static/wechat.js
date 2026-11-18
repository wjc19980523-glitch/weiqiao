'use strict';
let wechatPoll, wechatBusy=false, wechatAction='', wechatError='';
const wxStates={blocked:'接入暂不可用',disconnected:'未连接',checking:'等待在线核验',waiting_scan:'等待扫码确认',online:'已核验在线',verification_required:'需要额外认证'};
function renderWechat(){
  const w=state.wechat;
  return `<div class="notice">仅管理已确认的小号和目标群。真实 Bot 回复方式在「自动回复」独立控制；真实日报与图片周报在「日报 / 周报」独立配置。</div>
  <div class="two-col"><div>
  ${panel('1 · 本地微信服务',`<p class="tiny muted">${w.adapter_kind==='agent-wechat'?'接入方式：Agent WeChat 2.5.0 · 开源独立服务':'接入方式：参考项目协议服务'}</p><div class="connection"><div><h3 id="wx-state">${esc(wxStates[w.state]||w.state)}</h3><p id="wx-detail">${esc(w.detail)}</p></div><span id="wx-runtime">${badge(w.runtime_ready?'协议服务可达':'服务待检查',w.runtime_ready?'':'warn')}</span></div><button id="wx-check">检查本地服务</button><p class="tiny muted">此按钮不申请二维码，不登录微信。管理接口只监听本机。服务就绪不等于微信已连接。</p>`)}
  ${panel('2 · 小号登录',`<form id="wx-target-form"><label>目标群名称<input name="expected_group" maxlength="80" value="${esc(w.expected_group)}" required placeholder="填写你准备好的目标群名称"></label><button>保存目标群名称</button></form><div class="actions"><button id="wx-login" class="primary">申请真实登录二维码…</button></div><p class="tiny muted">点击后先确认，二维码由本地协议服务返回。请用专用小号扫码，不勾选同步历史消息。服务要求额外认证时将停止。</p><p id="wx-login-status" class="report" role="status" aria-live="polite"></p><div id="wx-action-error" class="error" role="alert"></div><div id="wx-qr" class="wx-qr"></div>`)}
  ${panel('3 · 核对并接收目标群',`<button id="wx-sync">同步真实群列表</button><p class="tiny muted">只同步群名称和 ID，不导入历史聊天。列表可能需要几秒钟。</p><label>真实群<select id="wx-room"><option value="">请先登录并同步群列表</option></select></label><div class="actions"><button id="wx-select" class="primary">确认这个群，接收新消息…</button><button id="wx-pause">暂停接收 / 取消等待</button></div><div id="wx-target" class="report"></div><p class="tiny muted">同名群需要核对 ID；其他群和确认时间以前的消息不会入库。</p>`)}
  </div><div>
  ${panel('发送文字',`<form id="wx-draft-form"><label>待发送内容<textarea name="text" required maxlength="2000"></textarea></label><button id="wx-draft" class="primary">生成草稿（不发送）</button></form><p class="tiny muted">生成后核对群 ID 和全文，点击逐条确认才会实际发送。结果不确定时不会自动重发。图片周报在「日报 / 周报」预览及发送；图片和语音可在「图片 / 语音」发送。</p><div id="wx-drafts"></div>`)}
  ${panel('连接后如何验收',`<ol class="wx-checklist"><li>在手机确认小号已经登录。</li><li>同步列表并确认目标群 ID。</li><li>从另一个账号往目标群发一句话。</li><li>在「消息记录」看到标记为真实的入站消息。</li><li>确认一条草稿，在手机核对回复。</li></ol><p class="muted">完成这五步后，才能确认真实微信收发已打通。Grok Bot 回传与 @ 回复在「自动回复」单独验证；日报周报需在「日报 / 周报」另行配置，单次提醒在「定时提醒」独立管理。</p>`)}
  ${panel('账号','<div id="wx-account-list"></div>')}
  </div></div>
  <dialog id="wx-confirm"><div class="eyebrow">明确确认后才执行</div><h2 id="wx-confirm-title"></h2><div id="wx-confirm-body" class="report"></div><form method="dialog"><div class="actions"><button value="cancel">取消</button><button value="confirm" class="primary">我已核对，确认执行</button></div></form></dialog>`;
}
function wxConfirm(title,body){
  const dialog=$('#wx-confirm');dialog.returnValue='';
  $('#wx-confirm-title').textContent=title;$('#wx-confirm-body').textContent=body;
  return new Promise(resolve=>{dialog.addEventListener('close',()=>resolve(dialog.returnValue==='confirm'),{once:true});dialog.showModal()});
}
function updateWechat(w){
  state.wechat=w;
  $('#wx-state').textContent=wxStates[w.state]||w.state;
  $('#wx-detail').textContent=w.detail;
  $('#wx-runtime').innerHTML=badge(w.runtime_ready?'协议服务可达':w.state==='blocked'?'配置待补齐':'服务待检查',w.runtime_ready?'':'warn');
  $('#wx-account-list').innerHTML=table(['账号','方式','状态'],state.accounts.map(a=>a.id==='wechat-pending'?`<tr><td>${esc(w.nickname||'待接入微信小号')}</td><td>${w.wxid?'本地协议服务':'待接入'}</td><td>${w.connected?'已核验在线':'未连接'}</td></tr>`:`<tr><td>${esc(a.name)}</td><td>模拟</td><td>${esc(a.status)}</td></tr>`));
  $('#wx-login').disabled=wechatBusy||!w.runtime_ready||!w.expected_group||!!w.wxid||!!w.login_pending;
  $('#wx-login').textContent=wechatAction==='/api/wechat/login'?'正在提交申请…':w.login_pending?'登录申请进行中…':'申请真实登录二维码…';
  $('#wx-login-status').textContent=wechatAction==='/api/wechat/login'?'正在创建登录任务，请稍候…':w.connected?'真实账号在线已核验。':w.login_pending?(w.qr_image?'二维码已返回。请用专用小号扫码，在手机核对并确认。':w.detail):w.login_error||'尚未申请二维码。点击上方按钮并确认后开始。';
  $('#wx-action-error').textContent=wechatError;
  $('#wx-sync').disabled=wechatBusy||!w.connected;
  $('#wx-select').disabled=wechatBusy||!w.connected;
  if(coreEnabled()&&$('#wx-pause'))$('#wx-pause').hidden=!w.login_pending;
  $('#wx-draft').disabled=wechatBusy||!w.connected||!w.target||!w.receive_enabled;
  const qr=$('#wx-qr');
  if(qr.dataset.image!==(w.qr_image||'')){
    qr.dataset.image=w.qr_image||'';
    qr.innerHTML=w.qr_image?`<img src="${esc(w.qr_image)}" alt="本地微信协议服务返回的登录二维码"><p class="tiny muted">尚未确认登录；请在手机核对账号后决定是否继续。</p>`:'';
  }
  const select=$('#wx-room'), roomSignature=JSON.stringify(w.rooms);
  if(select.dataset.rooms!==roomSignature){
    const previous=select.value;
    select.innerHTML='<option value="">请选择并核对真实群</option>'+w.rooms.map(r=>`<option value="${esc(r.id)}" ${r.name!==w.expected_group?'disabled':''}>${esc(r.name)} · ${esc(r.id)}${r.name!==w.expected_group?'（非目标群）':''}</option>`).join('');
    select.dataset.rooms=roomSignature;
    if(w.rooms.some(r=>r.id===previous))select.value=previous;
    else if(w.target)select.value=w.target;
  }
  $('#wx-target').textContent=w.target?`目标群：${w.expected_group}\n群 ID：${w.target}\n${w.receive_enabled?'正在接收确认后的新消息':'接收已暂停'}\n最近入站：${timeCN(w.last_received)}`:'尚未确认真实群 ID。填写名称后，请从同步列表选择对应群。';
  const drafts=$('#wx-drafts'), signature=JSON.stringify(w.drafts);
  if(drafts.dataset.signature!==signature){
    drafts.dataset.signature=signature;
    drafts.innerHTML=w.drafts.map(d=>`<div class="rule-card"><div class="panel-head"><h3>${esc({draft:'待确认草稿',sending:'正在发送',sent:'已取得成功回执',uncertain:'发送结果待核对'}[d.state]||d.state)}</h3><small>${esc(timeCN(d.created_at))}</small></div><p class="tiny mono">目标群 ID：${esc(d.group_id)}</p><div class="report">${esc(d.text)}</div><p class="muted">${esc(d.detail)}</p>${d.state==='draft'?`<button class="primary" data-wx-send="${esc(d.id)}">核对并发送这一条…</button>`:''}</div>`).join('')||'<p class="muted tiny">尚无真实发送草稿。</p>';
    drafts.querySelectorAll('[data-wx-send]').forEach(b=>b.onclick=async()=>{
      const draft=state.wechat.drafts.find(x=>x.id===b.dataset.wxSend);
      if(!draft)return;
      if(await wxConfirm('确认向目标群真实发送一条消息？',`账号：${state.wechat.nickname}\n群名称：${state.wechat.expected_group}\n群 ID：${draft.group_id}\n\n完整内容：\n${draft.text}\n\n仅发送这一条；不启用自动聊天或定时群发。`))await wxAction('/api/wechat/send',{id:draft.id,confirmed:true});
    });
  }
}
async function wxAction(path,data={}){
  if(wechatBusy)return;
  wechatBusy=true;wechatAction=path;wechatError='';updateWechat(state.wechat);
  try{
    const result=await api(path,data);
    const w=result.rooms?result:await api('/api/wechat');
    updateWechat(w);
    toast(path==='/api/wechat/send'?(result.state==='sent'?'收到发送成功回执，请在微信核对':'请查看草稿状态；未自动重发'):'操作已完成，请查看当前状态');
  }catch(e){
    wechatError=e.message;toast(e.message);
    try{state.wechat=await api('/api/wechat')}catch(_error){}
  }finally{wechatBusy=false;wechatAction='';if(page==='accounts')updateWechat(state.wechat)}
}
function bindWechat(){
  wechatBusy=false;wechatAction='';wechatError='';updateWechat(state.wechat);
  if(state.wechat.adapter_kind==='agent-wechat'){
    const start=document.createElement('button');start.id='wx-start-service';start.textContent='启动本机开源服务';
    start.onclick=()=>wxAction('/api/wechat/start-service');$('#wx-check').before(start);
  }
  $('#wx-target-form').onsubmit=e=>{e.preventDefault();wxAction('/api/wechat/config',formData(e.target))};
  $('#wx-check').onclick=()=>wxAction('/api/wechat/check');
  $('#wx-sync').onclick=()=>wxAction('/api/wechat/groups');
  $('#wx-pause').onclick=()=>wxAction('/api/wechat/pause');
  $('#wx-draft-form').onsubmit=e=>{e.preventDefault();wxAction('/api/wechat/draft',formData(e.target))};
  $('#wx-login').onclick=async()=>{
    const detail=state.wechat.adapter_kind==='agent-wechat'?'使用独立的新资料目录，不读取现有桌面微信聊天库。登录后，协议服务会在独立目录保存小号可见的新消息；管理平台只纳入你另外确认的目标群。建议小号只加入目标群。\n\n部分手机登录校验可能需要同一局域网，并临时使用 8050–8100 端口；不会自动修改防火墙。':'不要勾选同步历史消息。';
    if(await wxConfirm('确认开始专用小号的真实登录？','将向本机微信协议服务申请登录二维码。请仅使用你准备的小号扫码，并在手机自行确认。\n\n'+detail+'\n\n登录后还需单独确认目标群，才会纳入该群的新消息。Bot 连接就绪后即可处理群内请求。'))await wxAction('/api/wechat/login',{confirmed:true});
  };
  $('#wx-select').onclick=async()=>{
    const room=state.wechat.rooms.find(x=>x.id===$('#wx-room').value);
    if(!room)return toast('请先选择同步得到的目标群');
    if(await wxConfirm('确认接收这个目标群的新消息？',`群名称：${room.name}\n群 ID：${room.id}\n\n仅保存确认之后的新消息。不读取历史消息。将使用当前 Bot 处理群内请求及所需资料。`))await wxAction('/api/wechat/group',{group_id:room.id,confirmed:true});
  };
  wechatPoll=setInterval(async()=>{
    if(page!=='accounts'||wechatBusy)return;
    try{const w=await api('/api/wechat');if(page==='accounts'&&!wechatBusy)updateWechat(w)}catch(e){if(page==='accounts')$('#wx-detail').textContent='状态更新失败：'+e.message}
  },2500);
}
