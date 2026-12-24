'use strict';
const activeWorkspace=new URLSearchParams(location.search).get('group')||'primary';
function scopedPath(path){
  if(activeWorkspace==='primary'||!path.startsWith('/api/')||/^\/api\/(?:status|login|setup|logout|workspaces|connect|personal-reports|direct-messages)(?:\/|$)/.test(path)||/^\/api\/(?:connection\/(?:config|test|review|close|check)|callback\/)/.test(path))return path;
  return '/api/workspaces/'+encodeURIComponent(activeWorkspace)+path.slice(4);
}
function switchWorkspace(id,route){
  const url=new URL(location.href);if(id==='primary')url.searchParams.delete('group');else url.searchParams.set('group',id);
  if(route)url.hash=route;
  location.assign(url.pathname+url.search+url.hash);
}
function workspacePicker(){
  const groups=state.workspaces?.items||[];
  return `<label class="workspace-picker">当前会话<select id="workspace-select" aria-label="切换会话">${groups.filter(x=>x.status==='ready'&&x.group_id&&(!['daily','rules','welcome','relay','shares'].includes(page)||x.kind!=='direct')).map(x=>`<option value="${esc(x.id)}"${x.id===activeWorkspace?' selected':''}>${x.kind==='direct'?'私聊 · ':''}${esc(x.name)}</option>`).join('')}</select></label>`;
}
function bindWorkspacePicker(){
  const picker=$('#workspace-select');if(picker)picker.onchange=()=>switchWorkspace(picker.value);
  document.querySelectorAll('[data-workspace]').forEach(b=>b.onclick=()=>switchWorkspace(b.dataset.workspace,b.dataset.workspaceRoute));
}
function installGroupViews(){
  const old=views.groups;
  views.groups=()=>{
    const w=state.workspaces;if(!w)return old();
    const f=w.feedback_defaults,r=w.report_defaults;
    return panel('接入另一个群',`<ol><li>用常用微信把小号拉入目标群。</li><li>点击“同步微信群”，若提示同步中，稍后再点一次。</li><li>选择群，核对名称和 ID，勾选确认后启用。</li></ol><p class="muted">共用现有微信与 Cheng 连接，无需重新扫码或配置 Webhook。仅从启用时开始接收新消息；不会补导入旧聊天。各群在后台同时运行，切换页面不会停用其他群。</p><button id="workspace-sync">同步微信群</button><form id="workspace-add"><label>选择真实群<select name="group_id" required><option value="">${w.available.length?'请选择并核对群 ID':'尚无可添加群，请先把小号拉入新群并同步'}</option>${w.available.map(x=>`<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.id)}</option>`).join('')}</select></label><label>开启范围<select name="features"><option value="all">全部已实现功能</option><option value="chat">仅 @ 回复、上下文与按需文件 / 媒体</option></select></label><div class="notice">全部功能：@ 回复、上下文、Word/Excel/MD/PPTX/PDF/TXT 等按需读取、图片/语音、定时提醒、适时反馈、日报与周报。<br>图片日报：每天 ${esc(r.daily_time)}；图片周报：周${esc(['','一','二','三','四','五','六','日'][r.weekly_day])} ${esc(r.weekly_time)}，${r.timezone==='Asia/Shanghai'?'北京时间':'UTC'}。<br>反馈：${f.min_messages} 条新讨论、安静 ${f.idle_seconds/60} 分钟，${esc(f.active_start)}–${esc(f.active_end)}，每小时最多 ${f.max_per_hour} 次。日报最多提交 ${r.max_messages} 条文字；详细范围可在各功能页调整。</div><label class="check"><input name="confirmed" type="checkbox" required>我已核对群名和群 ID，同意接收本群新消息、按所选范围交给现有 Cheng 处理，并自动回复或发送报告；使用已有 Bot 额度。</label><button class="primary" ${w.connected&&w.available.length?'':'disabled'}>添加并启用所选功能</button></form><div id="workspace-error" class="error" role="alert"></div>`)
    +panel('已接入的群',table(['群 / ID','运行范围','管理'],w.items.map(x=>`<tr><td>${esc(x.name)}<br><small>${esc(x.group_id||'未确认')}</small></td><td class="wrap">${x.status!=='ready'?'工作区未恢复，请检查运行日志':`${x.receive_enabled?'接收就绪':'等待接收连接'} · @ ${x.core?(x.core.bot_ready?'默认自动回复':'默认启用 · 等待连接'):x.chat==='auto'?'自动回复':x.chat==='draft'?'草稿':'关闭'}<br>反馈 ${x.feedback==='auto'?'开启':'关闭'} · 报告 ${x.reports==='auto'?'开启':'关闭'} · 提醒 ${x.reminders?'开启':'关闭'}`}</td><td>${x.status==='ready'?`<button data-workspace="${esc(x.id)}">${x.id===activeWorkspace?'正在查看':'进入此群'}</button>`:''}</td></tr>`)))
    +panel('当前群的基础开关',`<p>当前查看：<strong>${esc(state.wechat.expected_group)}</strong>。各功能的具体参数在左侧对应页面设置；这里仅控制本群。</p>`+state.groups.filter(g=>!g.simulated).map(g=>`<form class="group-form" data-id="${esc(g.id)}"><input type="hidden" name="name" value="${esc(g.name)}"><div class="checks"><label><input type="checkbox" name="enabled"${checked(g.enabled)}>启用群接收</label><label><input type="checkbox" name="allow_reply"${checked(g.allow_reply)}>允许回复</label><label><input type="checkbox" name="daily"${checked(g.daily)}>允许日报周报</label></div><button>保存当前群开关</button></form>`).join(''));
  };
  const accounts=views.accounts;
  views.accounts=()=>activeWorkspace==='primary'?accounts():panel('共用已连接的小号',`<p>当前群：<strong>${esc(state.wechat.expected_group)}</strong></p><p>微信状态：${esc(state.wechat.connected?'已核验在线':'等待核验或连接异常')}。登录、原生服务与 Bot 回传配置由主工作区统一管理。</p><button data-workspace="primary">进入主工作区</button><p class="muted">在“群管理”切换当前查看的群。</p>`);
}
function bindGroups(){
  if(!$('#workspace-add'))return;
  $('#workspace-sync').onclick=async e=>{e.target.disabled=true;try{await api('/api/workspaces/sync',{});await refresh();toast('群列表已检查；若新群尚未出现，稍后再次同步')}catch(err){$('#workspace-error').textContent=err.message;e.target.disabled=false}};
  $('#workspace-add').onsubmit=async e=>{
    e.preventDefault();const form=e.target,button=form.querySelector('button'),d=formData(form),room=state.workspaces.available.find(x=>x.id===d.group_id);
    if(!room)return;button.disabled=true;
    try{const result=await api('/api/workspaces/add',{group_id:room.id,name:room.name,features:'chat',confirmed:form.elements.confirmed.checked});switchWorkspace(result.id)}
    catch(err){$('#workspace-error').textContent=err.message;button.disabled=false}
  };
  document.querySelectorAll('.group-form').forEach(form=>form.onsubmit=async e=>{e.preventDefault();const d=formData(form);for(const box of form.querySelectorAll('input[type=checkbox]'))d[box.name]=box.checked;d.id=form.dataset.id;try{await api('/api/groups',d);await refresh();toast('只更新了当前群')}catch(err){$('#workspace-error').textContent=err.message}});
  bindWorkspacePicker();
  bindDirectMessages();
}

function renderDirectMessages(){
  if(!state.workspaces.direct_supported)return '';
  const items=state.workspaces.items.filter(x=>x.kind==='direct');
  return panel('私聊',`<p class="muted">选择你的另一个微信号，之后私聊机器人即可回复，不需要 @。</p>${items.length?`<div class="group-list">${items.map(x=>`<div class="group-row"><div><strong>${esc(x.name)}</strong><small>${x.status==='ready'?'已接入 · 直接发消息即可':x.status==='paused'?'已停止回复，记录保留':'需要恢复'}</small></div><div class="actions">${x.status==='ready'?`<button data-workspace="${esc(x.id)}" data-workspace-route="messages">查看消息</button><button data-direct-stop="${esc(x.id)}">停止回复</button>`:x.status==='paused'?`<button data-direct-resume="${esc(x.group_id)}">重新接入</button>`:'<button data-nav="logs">查看原因</button>'}</div></div>`).join('')}</div>`:''}`
    +fold('添加私聊联系人',`<form id="direct-search-form"><label>昵称或备注<input id="direct-search" type="search" maxlength="80" required placeholder="输入你的另一个微信昵称"></label><button>搜索联系人</button></form><p id="direct-search-hint" class="tiny muted">请先和机器人微信互加好友。</p><form id="direct-add-form" hidden><label>选择联系人<select id="direct-contact" name="contact_id" required><option value="">请选择并核对联系人</option></select></label><label class="check"><input name="confirmed" type="checkbox" required>允许 Grok 读取并回复所选联系人的新私聊消息。</label><button class="primary">接入私聊</button></form><div id="direct-error" class="error" role="alert"></div>`,!items.length));
}
function bindDirectMessages(){
  const search=$('#direct-search-form');if(!search)return;
  search.onsubmit=async e=>{e.preventDefault();const button=search.querySelector('button');button.disabled=true;$('#direct-error').textContent='';try{const r=await api('/api/direct-messages/contacts?search='+encodeURIComponent($('#direct-search').value.trim()));if(!search.isConnected)return;$('#direct-contact').innerHTML='<option value="">请选择并核对联系人</option>'+r.items.map(x=>`<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.id)}</option>`).join('');$('#direct-add-form').hidden=!r.items.length;$('#direct-search-hint').textContent=r.items.length?`找到 ${r.items.length} 位，请核对后接入。`:'未找到联系人，请先互加好友并聊过一次，再搜索。'}catch(err){if(search.isConnected)$('#direct-error').textContent=err.message}finally{button.disabled=false}};
  const add=async(peer,button)=>{button.disabled=true;try{const r=await api('/api/direct-messages/add',{contact_id:peer,confirmed:true});switchWorkspace(r.id,'messages')}catch(err){$('#direct-error').textContent=err.message;$('#direct-error').closest('details').open=true;button.disabled=false}};
  $('#direct-add-form').onsubmit=e=>{e.preventDefault();if(e.target.elements.confirmed.checked)add(e.target.elements.contact_id.value,e.target.querySelector('button'))};
  document.querySelectorAll('[data-direct-resume]').forEach(b=>b.onclick=()=>add(b.dataset.directResume,b));
  document.querySelectorAll('[data-direct-stop]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('/api/direct-messages/stop',{id:b.dataset.directStop,confirmed:true});if(activeWorkspace===b.dataset.directStop)switchWorkspace('primary','groups');else await refresh();toast('已停止此联系人的私聊回复，记录保留')}catch(err){$('#direct-error').textContent=err.message;$('#direct-error').closest('details').open=true;b.disabled=false}});
}
