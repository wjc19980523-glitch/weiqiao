'use strict';
let setupPoll, setupMount=0, setupSnapshot, setupBusy=false;
const setupActive=c=>c.history.find(x=>['queued','sending','accepted','uncertain'].includes(x.state));
function installConnectionWizard(){
  views.accounts=()=>{
    setupSnapshot=state.connection_setup;
    const enrolled=state.workspaces.items.some(x=>x.status==='ready'&&x.group_id);
    return `<div id="setup-status" class="setup-status" role="status" aria-live="polite"></div><div class="setup-layout"><div>`
      +panel('微信账号',`<div class="actions"><button id="setup-wechat" class="primary">连接微信</button><button id="setup-cancel" hidden>取消扫码</button></div><div id="setup-qr" class="wx-qr"></div><p class="muted">需要登录时，使用原来的微信账号扫码并在手机确认。</p><p class="tiny muted">首次准备组件可能需要一两分钟。</p>`)
      +`<div id="setup-after-wechat">`+fold(enrolled?'添加微信群':'选择微信群',`<button id="setup-sync">刷新群列表</button><p id="setup-group-progress" class="muted" role="status"></p><form id="setup-group-form"><label>微信群<select name="group_id" required><option value="">登录后读取群列表</option></select></label><label class="check"><input type="checkbox" name="confirmed" required>确认将所选群接入 Grok，处理群内请求及所需资料。</label><button id="setup-group" class="primary">接入这个群</button></form><p id="setup-target" class="muted"></p>`,!enrolled)+`</div>`
      +`</div></div><div id="setup-error" class="error" role="alert"></div>`;
  };
  views.settings=()=>{
    setupSnapshot=state.connection_setup;const s=setupSnapshot,c=s.connection;
    const steps=`<div${cloudPortal?' hidden':''}>`+panel('1. 准备回传连接',`<button id="setup-receiver" class="primary">准备或恢复连接</button><p id="setup-receiver-state" class="muted"></p><details class="connect-advanced"><summary>已有网站域名？使用固定回传地址</summary><label>HTTPS 结果接收地址<input id="setup-fixed-url" type="url" placeholder="https://你的域名/api/connection/result" value="${esc(c.callback_url&&!s.temporary?c.callback_url:'')}"></label><p class="tiny muted">这是平台接收 Grok 结果的地址，不是 Grok 的 POST to 地址。网站部署需将回传接口转发到运行平台的主机 18769 端口；仅能打开网站不代表回传已接通。留空沿用当前连接。</p></details>`)
      +`</div><div id="setup-after-receiver">`+panel((cloudPortal?'1':'2')+'. 把说明发给 Grok',`<p>复制后粘贴到 Grok Bot 对话，让它完成微信桥接设置。</p><div class="actions"><button id="setup-copy">复制配置说明</button><span id="setup-copy-result" class="muted" role="status"></span></div><details class="connect-advanced"><summary>查看配置说明</summary><textarea id="setup-instructions" readonly aria-label="Grok 配置说明"></textarea></details><p id="setup-address-note" class="tiny muted"></p>`)
      +panel((cloudPortal?'2':'3')+'. 填写 Grok 地址和 key',`<p>在 Grok 的 Routine → Webhook 中复制 POST to 地址和 key，填到这里。</p><form id="setup-bot-form"><label>Bot 名称<input name="name" required maxlength="80" value="${esc(c.name||'Grok Bot')}"></label><label>POST to 地址<input name="url" type="url" required autocomplete="off" value="${esc(c.url)}" placeholder="粘贴 Grok 的 HTTPS 地址"></label><label>key<input name="key" type="password" maxlength="8192" autocomplete="new-password" placeholder="${c.key_configured?'已保存，留空继续使用':'粘贴 key'}"></label><p id="setup-bot-hint" class="muted" role="status"></p><button id="setup-bot" class="primary" aria-describedby="setup-bot-hint">保存并验证</button><p class="tiny muted">会向 Grok 提交一次连接验证，可能使用 Bot 额度。</p></form>`)+`</div>`;
    return `<div id="setup-status" class="setup-status" role="status" aria-live="polite"></div><div class="setup-layout"><div>`
      +(s.bot_ready?fold('修改或恢复连接',steps,!s.receiver_ready):steps)
      +`<div id="setup-bot-result" class="report" role="status" aria-live="polite"></div><button id="setup-close" hidden>结束本次等待</button>`
      +fold('更新 Grok 的接入说明',`<p class="muted">已有连接升级时使用，保留 Grok 的性格与形象。</p><div class="actions"><button id="setup-upgrade-copy">复制功能升级说明</button><span id="setup-upgrade-result" class="muted" role="status"></span></div><details class="connect-advanced"><summary>查看升级说明</summary><textarea id="setup-upgrade-instructions" readonly aria-label="Grok 功能升级说明">${esc(routineUpgradeInstructions(c))}</textarea></details>`)
      +fold('请求记录与故障详情',`<div id="setup-flow"></div><details class="connect-advanced"><summary>回传入口记录</summary><div id="setup-receipts"></div></details>`,!!s.flow?.failed)
      +`</div></div><div id="setup-error" class="error" role="alert"></div>`;
  };
}
function updateSetup(s){
  setupSnapshot=s;const w=s.wechat,c=s.connection,j=s.jobs;
  const error=$('#setup-error');if(!error)return;
  $('#setup-status').classList.toggle('warn',page==='settings'&&(!s.bot_ready||!!s.flow?.pending||!!s.flow?.failed));
  if(page==='accounts'){
    $('#setup-after-wechat').hidden=!w.connected;
    const pending=j.wechat?.state==='running',syncing=j.groups?.state==='running';
    $('#setup-status').textContent=w.connected?'微信已连接 · '+(w.nickname||w.wxid):pending?j.wechat.detail:w.login_pending?(w.qr_image?'请用手机微信扫码，并确认登录':w.detail):w.login_error||j.wechat?.state==='failed'&&j.wechat.detail||w.detail;
    $('#setup-wechat').disabled=setupBusy||pending||w.login_pending;
    $('#setup-wechat').textContent=pending?'正在准备…':w.connected?'重新检查连接':w.wxid?'恢复微信连接':'连接微信';
    $('#setup-cancel').hidden=!w.login_pending;$('#setup-cancel').disabled=setupBusy||pending;
    $('#setup-sync').disabled=setupBusy||!w.connected||syncing;
    $('#setup-group').disabled=setupBusy||!w.connected||syncing;
    $('#setup-group-progress').textContent=j.groups?.detail||'';
    const qr=$('#setup-qr');if(qr.dataset.image!==(w.qr_image||'')){qr.dataset.image=w.qr_image||'';qr.innerHTML=w.qr_image?`<img src="${esc(w.qr_image)}" alt="微信登录二维码"><p class="tiny muted">二维码到期后可重新点击连接。</p>`:''}
    const rooms=$('#setup-group-form select'),signature=JSON.stringify(w.rooms);
    if(rooms.dataset.rooms!==signature){const selected=rooms.value;rooms.innerHTML='<option value="">'+(w.rooms.length?'请选择，并核对群名与 ID':'暂时没有群；加入目标群后点击刷新')+'</option>'+w.rooms.map(r=>`<option value="${esc(r.id)}">${esc(r.name)} · ${esc(r.id)}</option>`).join('');rooms.dataset.rooms=signature;if(w.rooms.some(r=>r.id===selected))rooms.value=selected}
    const enrolled=state.workspaces.items.filter(x=>x.status==='ready'&&x.group_id);
    $('#setup-target').textContent=enrolled.length?'已接入 '+enrolled.length+' 个群：'+enrolled.map(x=>x.name).join('、')+'。在连接页管理。':'选群后开始接收新消息，不导入历史聊天。';

  }else if(page==='settings'){
    const pending=j.bot?.state==='running',active=setupActive(c);
    $('#setup-after-receiver').hidden=false;
    $('#setup-status').textContent=s.bot_ready?(s.flow?.pending?`Grok Bot 连接已验证 · 已有 ${s.flow.pending} 条请求尚未完成，正在等待结果或发送回执`:s.flow?.failed?`Grok Bot 连接已验证 · 最近有 ${s.flow.failed} 条历史请求失败或超时，请查看下方记录`:'Grok Bot 连接已验证，当前无待处理请求'):pending?j.bot.detail:j.bot?.state==='failed'?j.bot.detail:!s.receiver_ready?'请先准备回传连接；下方可填写 Grok 的 POST to 地址和 key':!c.configured?'回传已就绪，请完成 Grok 设置':active?'正在验证 Grok Bot 连接，请等待结果':'等待验证 Grok Bot 连接';
    $('#setup-receiver').disabled=setupBusy||pending||!!active;
    $('#setup-receiver-state').textContent=j.bot?.state==='failed'?j.bot.detail:s.receiver_ready?'回传入口正在运行':pending?j.bot.detail:s.receiver_detail||'回传尚未就绪';
    $('#setup-copy').disabled=!s.receiver_ready||pending;
    $('#setup-bot').disabled=setupBusy||pending||!s.receiver_ready||!!active;
    $('#setup-bot-hint').textContent=!s.receiver_ready?'可以先填写；尚未保存。完成第 1 步后，才能保存并验证双向连接。':active?'正在等待本次验证结果，请勿重复提交。':pending?'连接准备中，请稍候。':'填写完成后，点击保存并验证。';
    $('#setup-close').hidden=!active;$('#setup-close').disabled=setupBusy;
    const instructions=$('#setup-instructions');if(instructions.dataset.url!==c.callback_url){instructions.value=c.callback_url?routineInstructions(c):'请先完成第 1 步。';instructions.dataset.url=c.callback_url}
    $('#setup-address-note').textContent=s.temporary?'当前使用临时回传地址；通道重建后地址可能改变，需要重新复制说明到 Grok。':'固定地址保持不变时，通常无需重复修改 Grok 配置。';
    updateSetupFlow(s);
    const latest=c.latest;$('#setup-bot-result').hidden=!latest||latest.state==='received';$('#setup-bot-result').textContent=latest?'最近一次验证：'+({received:'连接验证通过',queued:'等待提交',sending:'正在提交',accepted:'Grok 已接收，等待结果回传',uncertain:'未确认结果，请先在 Grok 查看本次执行',failed:'验证未通过',expired:'等待已超时',closed:'等待已结束',changed:'配置已更新，需要重新验证',reviewed:'已人工核对，尚未验证自动回传'}[latest.state]||latest.state)+'\n'+latest.detail:'尚未提交连接验证';
  }
}
function updateSetupFlow(s){
  const f=s.flow||{},names={queued:'等待提交',submitting:'正在提交',waiting:'Grok 已接收，等待回传',uncertain:'尚未确认结果',received:'已回传，等待发送',delivering:'正在发送微信',sent:'已获微信发送回执',draft:'已生成草稿',failed:'提交失败',expired:'已超时，未收到有效结果',cancelled:'已取消'};
  $('#setup-flow').innerHTML=`<p>${f.pending?`当前 ${f.pending} 条请求尚未完成，最早一条已等待 ${Math.ceil(f.oldest_seconds/60)} 分钟。`:f.failed?`最近有 ${f.failed} 条请求失败或超时。`:'当前没有待处理请求。'}</p><p class="muted">最近收到 Bot 有效回传：${esc(timeCN(f.last_result))}。历史验证通过不代表每条新请求都成功。</p>`+table(['群','请求时间','进度'],(f.groups||[]).flatMap(g=>g.recent.map(r=>`<tr><td>${esc(g.name)}</td><td>${esc(timeCN(r.created_at))}</td><td>${esc(names[r.state]||r.state)}</td></tr>`)));
  const reasons={accepted:'已接收',authorization_missing:'未携带回传凭据',authorization_multiple:'重复的鉴权头',authorization_placeholder:'将 callback_token 字样当成了凭据',authorization_malformed:'回传凭据格式不正确',authorization_missing_or_malformed:'回传凭据缺失或格式错误',credential_rejected:'凭据或任务身份校验未通过',invalid_result:'回传内容或任务状态不符合要求',result_conflict:'重复结果冲突',receiver_unavailable:'本机接收服务暂不可用'};
  $('#setup-receipts').innerHTML=table(['时间','结果'],(s.callback_history||[]).slice(0,10).map(x=>`<tr><td>${esc(timeCN(x.time*1000))}</td><td>${esc(reasons[x.reason]||'请求未被接受')} · HTTP ${esc(x.status)}</td></tr>`));
}
async function setupAction(path,data){
  if(setupBusy)return;const mount=setupMount;setupBusy=true;$('#setup-error').textContent='';updateSetup(setupSnapshot);
  try{return await api(path,data)}catch(e){if(mount===setupMount)$('#setup-error').textContent=e.message;throw e}
  finally{if(mount===setupMount){setupBusy=false;try{const s=await api('/api/connect');if(mount===setupMount)updateSetup(s)}catch(e){if(mount===setupMount)$('#setup-error').textContent='无法读取连接状态：'+e.message}}}
}
function bindSetup(){
  setupBusy=false;const mount=setupMount;updateSetup(setupSnapshot);
  const click=(id,path,data)=>{$(id).onclick=()=>setupAction(path,data()).catch(()=>{})};
  if(page==='accounts'){
    click('#setup-wechat','/api/connect/wechat/start',()=>({confirmed:true}));
    click('#setup-sync','/api/connect/wechat/groups',()=>({confirmed:true}));
    click('#setup-cancel','/api/connect/wechat/cancel',()=>({}));
    $('#setup-group-form').onsubmit=async e=>{e.preventDefault();try{const r=await setupAction('/api/connect/wechat/group',{group_id:e.target.elements.group_id.value,confirmed:e.target.elements.confirmed.checked});if(r&&mount===setupMount){toast(r.duplicate?'这个群已接入':'群已接入');await switchWorkspace(r.id)}}catch(_){}};

  }else{
    click('#setup-receiver','/api/connect/bot/prepare',()=>({confirmed:true,callback_url:$('#setup-fixed-url').value.trim()}));
    $('#setup-copy').onclick=async()=>{try{await navigator.clipboard.writeText($('#setup-instructions').value);$('#setup-copy-result').textContent=' 已复制，请粘贴到 Grok Bot'}catch(_){$('#setup-instructions').closest('details').open=true;$('#setup-instructions').select();$('#setup-copy-result').textContent=' 请手动复制下方已选中的说明'}};
    $('#setup-upgrade-copy').onclick=async()=>{const text=$('#setup-upgrade-instructions');text.value=routineUpgradeInstructions(setupSnapshot.connection);try{await navigator.clipboard.writeText(text.value);$('#setup-upgrade-result').textContent=' 已复制，粘贴给现有 Grok Bot 即可'}catch(_){text.closest('details').open=true;text.select();$('#setup-upgrade-result').textContent=' 请手动复制已选中的说明'}};
    let requestId='';
    $('#setup-bot-form').addEventListener('input',()=>{requestId=''});
    $('#setup-bot-form').onsubmit=async e=>{e.preventDefault();requestId=requestId||crypto.randomUUID();try{const r=await setupAction('/api/connect/bot/connect',{...formData(e.target),confirmed:true,request_id:requestId});if(r&&mount===setupMount){e.target.elements.key.value='';requestId='';toast('已保存，正在验证连接')}}catch(_){}};
    click('#setup-close','/api/connection/close',()=>({id:setupActive(setupSnapshot.connection).id}));
  }
  setupPoll=setInterval(async()=>{if(setupBusy)return;try{const s=await api('/api/connect');if(mount===setupMount)updateSetup(s)}catch(e){if(mount===setupMount)$('#setup-error').textContent='状态更新失败：'+e.message}},2000);
}
