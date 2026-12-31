'use strict';
let workspacePoll;
const reminderStates={pending:'等待到点',queued:'已到点 · 排队中',running:'Grok 处理中',sending:'微信发送中',sent:'微信已送达',cancelled:'已取消',expired:'已过期 · 未补发',failed:'执行失败',draft:'仅草稿',uncertain:'回执不确定 · 未重发'};
function fold(title,body,open=false){return `<details class="fold" ${open?'open':''}><summary>${title}</summary><div class="fold-body">${body}</div></details>`}
function feature(name,status,detail,route){return `<article class="feature"><div class="feature-title"><h2>${name}</h2>${badge(status)}</div><p>${detail}</p><button data-nav="${route}">管理 →</button></article>`}
function reminderRows(r){return table(['任务','下一次 / 本次计划','状态','操作'],r.history.map(x=>`<tr><td class="wrap"><strong>${esc(x.content)}</strong><br><small>${esc(x.code)} · ${x.task_type==='bot'?'Grok 搜索 / 生成':'Grok 提醒'}</small></td><td>${esc(timeCN(x.due*1000))}<br><small>${esc(x.schedule_label||'单次')}</small></td><td class="wrap">${esc(reminderStates[x.state]||x.state)}<br><small>${esc(x.detail)}${x.runs||x.missed?`<br>已启动 ${x.runs||0} 次 · 已跳过 ${x.missed||0} 次`:''}</small></td><td>${['pending','queued','running'].includes(x.state)?`<button data-cancel-reminder="${esc(x.id)}">取消任务</button>`:'—'}</td></tr>`))}
function reminderRuns(r){return table(['任务 / 计划时间','开始执行','结果回传 / 完成','状态'],(r.runs||[]).map(x=>{
  const delay=x.started==null?'—':Math.max(0,x.started-x.planned).toFixed(1)+' 秒';
  const elapsed=x.started!=null&&x.returned_at?Math.max(0,Date.parse(x.returned_at)/1000-x.started).toFixed(1)+' 秒':null;
  return `<tr><td><strong>${esc(x.code)}</strong><br>${esc(timeCN(x.planned*1000))}</td><td>${x.started==null?'尚未开始':esc(timeCN(x.started*1000))}<br><small>启动延迟 ${delay}</small></td><td>${x.task_type==='bot'?`回传：${x.returned_at?esc(timeCN(x.returned_at)):'尚未收到'}${elapsed?`<br><small>Grok 往返 ${elapsed}</small>`:''}<br>`:''}${x.state==='sent'?'送达': '结束'}：${x.finished?esc(timeCN(x.finished)):'尚未完成'}</td><td class="wrap">${esc(reminderStates[x.state]||x.state)}<br><small>${esc(x.detail)}</small></td></tr>`;
}))}
function reminderCommands(r){return (r.commands||[]).map(x=>`<article class="context-command"><small>${esc(timeCN(x.created_at))} · ${esc(x.reply_state||x.state)}</small><pre class="report">${esc(x.reply||x.detail||'Grok 正在理解指令；尚无确认回复')}</pre></article>`).join('')||'<p class="muted">尚未收到本群的定时指令。</p>'}

function installWorkspaceViews(){
  Object.assign(labels,{file:'文件',file_received:'文件已登记 · 等待读取请求',reminder_scheduled:'定时任务已保存',reminder_help:'已生成任务用法提示',reminder_list:'已查询任务',reminder_cancelled:'已处理取消请求',reminder_rate_limit:'任务指令过于频繁'});
  Object.assign(descriptions,{memory:'管理 Cheng 能看到的群聊上下文与文件读取范围。',overview:'连接状态与常用功能，一眼看清。',reminders:'在群里设置固定提醒或 Grok 任务，查看执行进度。',rules:'管理被 @ 时的回复，以及讨论后的适时反馈。',daily:'日报与周报均用图片呈现，各群独立控制发送。',accounts:'登录小号，选择接收消息的群。',settings:'管理已有 Grok Bot 的连接与结果回传。',lab:'保留的本地模拟工具，不会向真实微信发送。'});
  views.overview=()=>{
    const b=state.real_bridge||{},r=b.reminders||{},c=b.reports?.config||{};
    return `<section class="welcome"><div><div class="eyebrow">你的日常，由 Cheng 搭把手</div><h2>聊得自然，记得准时。</h2><p>当前群：${esc(state.wechat.expected_group||'尚未选择')}<br>所有时间均按北京时间显示。</p></div><span class="sticker">HELLO,<br>CHENG!</span></section><div class="status-strip"><div><span class="status-dot ${state.wechat.connected?'online':''}"></span><strong>微信</strong> ${state.wechat.connected?'小号已连接':'未连接'}<button data-nav="accounts">查看</button></div><div><span class="status-dot ${state.connections.return_verified?'online':''}"></span><strong>Grok Bot</strong> ${state.connections.return_verified?'回传已验证':state.connections.trigger_verified?'等待回传':'待连接'}<button data-nav="settings">查看</button></div></div><div class="feature-grid">${feature('@ 自动回复',b.mode==='auto'?'已开启':b.mode==='draft'?'只生成草稿':'已关闭','群里 @ 小号，支持近期追问和按时间总结。','rules')}${feature('适时反馈',b.feedback?.mode==='auto'?'已开启':b.feedback?.mode==='draft'?'只生成草稿':'已关闭','讨论告一段落后，判断是否值得补充。','rules')}${feature('定时任务',r.config?.enabled?'已开启':'已关闭',`“30分钟后提醒我睡觉”<br>当前 ${r.pending||0} 个任务等待执行。`,'reminders')}${feature('日报 / 周报',c.mode==='auto'?'自动发送':c.mode==='draft'?'只生成草稿':'已关闭',`日报 ${esc(c.daily_time||'09:00')} · 图片周报 ${['周一','周二','周三','周四','周五','周六','周日'][(c.weekly_day||1)-1]} ${esc(c.weekly_time||'09:15')}`,'daily')}</div><div class="overview-foot"><span>已保存 ${state.counts.messages} 条消息 · 本机持久保存</span><button data-nav="messages">查看消息记录 →</button></div>`;
  };
  views.memory=renderContext;
  views.welcome=renderWelcome;
  views.relay=renderRelay;
  views.shares=renderShares;
  views.media=typeof renderMedia==='function'?renderMedia:()=>panel('图片 / 语音','后台正在更新，请稍后刷新。');
  descriptions.media="明确指定图片或语音交给 Cheng，预览并核对媒体发送结果。";
  views.rules=()=>renderFeedback();
  views.daily=()=>renderRealReports();
  views.reminders=()=>{
    const r=state.real_bridge.reminders;
    return `<div class="reminder-intro"><div><span class="eyebrow">先由 Grok 理解，再由 Grok 确认</span><h2>所有定时任务都交给 Grok</h2><p>在群里 @ Cheng 说明时间和内容。Grok 先理解指令，平台保存成功后再由 Grok 回复 R 编号；所有时间均为北京时间。</p></div>${badge(r.config.enabled?'已开启':'已暂停',r.config.enabled?'':'off')}</div>`
      +panel('任务列表',`<p id="reminder-summary" class="muted">${r.pending} 个待执行 / 执行中任务 · ${esc(state.wechat.expected_group)} · 北京时间</p><div id="reminder-history">${reminderRows(r)}</div><div id="reminder-error" class="error" role="alert"></div>`)
      +panel('最近执行记录',`<p class="muted">提醒和搜索、生成任务到点都调用 Grok，拿到结果后发送。启动延迟与 Grok 往返耗时分开显示，后者包括云端排队、执行和回传。</p><div id="reminder-runs">${reminderRuns(r)}</div>`)
      +fold('最近指令回执',`<p class="muted">这里记录 Grok 对创建、查询、取消和澄清请求的回复。以真实 R 编号和平台任务记录为准。</p><div id="reminder-commands">${reminderCommands(r)}</div>`)
      +fold('用法与开关',`<div class="two-col"><div><h3>通过微信选人功能 @ Cheng</h3><ul><li><code>明天早上8点提醒大家带外套</code></li><li><code>接下来5分钟每分钟发一句“你好”</code></li><li><code>每天8点查湖州天气发到群里</code></li><li><code>每周一9点总结昨天的聊天记录</code></li><li><code>我的任务</code> / <code>取消任务 R编号</code></li><li><code>取消我的全部任务</code></li></ul></div><div><form id="reminder-config"><label class="check"><input type="checkbox" name="enabled" ${checked(r.config.enabled)}> 启用本群定时任务</label><p class="muted">包含Grok 理解、确认、到点提醒，以及搜索、总结、生成。所有回复都会使用已有 Bot 额度。关闭会暂停后续执行，并停止投递未完成的 Grok 结果。</p><button class="primary">保存</button></form></div></div><p class="tiny muted">电脑、平台和微信需要持续运行。单次任务至少延后10秒，首次执行在30天内；支持每天、每周和固定间隔，提醒最短每分钟，搜索生成任务最短每5分钟。每人最多10个待执行任务；可以在末尾加“共3次”。短时离线恢复后最多补发迟到10分钟以内的一次，跳过其余已过时点；回执不确定时不重发。提醒发送到原群，成员姓名只是文字。</p>`);
  };
}
function foldPanel(selector,title,open=false){const node=$(selector)?.closest('section.panel');if(!node)return;const wrapper=document.createElement('details');wrapper.className='fold';wrapper.open=open;const summary=document.createElement('summary');summary.textContent=title;node.replaceWith(wrapper);wrapper.append(summary,node)}
function foldForm(selector,title){const form=$(selector);if(!form)return;const details=document.createElement('details');details.className='form-fold';const summary=document.createElement('summary');summary.textContent=title;form.replaceWith(details);details.append(summary,form)}
function organizeWorkspace(){
  if(page==='accounts'||page==='settings')return;
  if(page==='settings'){
    const content=$('#content'),intro=$('.connect-intro'),steps=$('.connect-steps');
    const main=document.createElement('div');main.className='connection-layout';
    for(const id of ['connection-result','connection-form','callback-runtime-status','connection-check','routine-instructions','connection-history','connection-wechat-detail','connection-switches']){const node=$('#'+id)?.closest('section.panel');if(node)main.append(node)}
    main.insertAdjacentHTML('afterbegin',fold('回复耗时 · 最近 10 个任务',`<p class="muted">Cheng 往返包含云端启动、排队、工具执行及回传网络；平台无法单独测量每一项。旧记录精度约 1 秒，— 表示该阶段尚无记录。</p><div id="bridge-timings">${bridgeTimings(state.real_bridge)}</div>`));
    content.insertBefore(main,steps.nextSibling);$('.connect-columns')?.remove();
    foldPanel('#connection-form','修改 Bot 连接');foldPanel('#callback-runtime-status','回传入口与运行状态',!state.connections.return_verified);foldPanel('#connection-check','验证 Bot 连接');foldPanel('#routine-instructions','Routine 配置说明');foldPanel('#connection-history','连接验证记录');foldPanel('#connection-wechat-detail','微信连接（与微信连接页同一状态）');foldPanel('#connection-switches','模拟工具开关');
  }
  if(page==='accounts'){
    foldPanel('#wx-target-form','小号登录与目标群名称',!state.wechat.connected);
    foldPanel('#wx-room','接收范围与群选择',!state.wechat.target);
    const checklist=$('.wx-checklist');if(checklist)foldPanel('.wx-checklist','首次连接验收说明');
    foldPanel('#wx-draft-form','发送草稿与回执',state.wechat.drafts.some(d=>d.state==='draft'));
  }
  if(page==='rules'){foldForm('#bridge-form','调整 @ 回复方式');foldForm('#feedback-form','调整适时反馈范围');}
  if(page==='daily'){
    const c=state.real_bridge.reports.config;
    $('#real-report-status').insertAdjacentHTML('afterend',`<div class="schedule-strip"><div><small>图片日报</small><strong>${c.daily_enabled?'每天 '+esc(c.daily_time):'未开启'}</strong><span>${c.daily_send?'汇总前一天 · 允许发到本群':'仅本地留存 · 不发到本群'}</span></div><div><small>图片周报</small><strong>${c.weekly_enabled?['周一','周二','周三','周四','周五','周六','周日'][c.weekly_day-1]+' '+esc(c.weekly_time):'未开启'}</strong><span>汇总上周日报</span></div></div>`);
    foldForm('#real-report-form','调整时间、内容与发送方式');foldPanel('#real-report-preview-form','来源预览与手动生成');
  }
}
function capabilityResults(b){return (b?.capability_tests||[]).map((x,i)=>`<details class="fold" ${i===0?'open':''}><summary>${esc(x.question)} · ${esc(({queued:'等待提交',submitting:'正在提交',waiting:'Cheng 正在处理',received:'已回传',draft:'结果已收到 · 未发送微信',failed:'提交失败',uncertain:'等待核对',expired:'已超时'})[x.state]||x.state)}</summary><div class="fold-body"><p class="tiny muted">${esc(x.detail)}</p>${x.response?`<pre class="report">${esc(x.response)}</pre>`:''}</div></details>`).join('')}
function bridgeTimings(b){
  const duration=x=>x==null?'—':`${Number(x).toFixed(1)} 秒`;
  return table(['任务时间 / 状态','平台排队','Cheng 往返','回传后处理'],(b?.timings||[]).map(x=>`<tr><td>${esc(timeCN(x.created_at))}<br><small>${esc(({chat:'聊天',feedback:'适时反馈',report_daily:'日报',report_weekly:'周报',share_review:'文章视频解读'})[x.kind]||x.kind)} · ${esc(({queued:'排队',submitting:'提交中',waiting:'等待回传',received:'已回传',image_draft:'图片草稿',uploading:'上传图片',image_sending:'等待图片回执',sent:'已发送',draft:'仅草稿',failed:'失败',expired:'超时',uncertain:'待核对',cancelled:'已取消',skipped:'保持沉默'})[x.state]||x.state)}</small></td><td>${duration(x.queue_seconds)}</td><td>${x.waiting_seconds!=null?'已等待 '+duration(x.waiting_seconds):duration(x.bot_roundtrip_seconds)}</td><td>${duration(x.delivery_seconds)}</td></tr>`));
}
function bindCapabilityTest(){
  const form=$('#cheng-capability-form');if(!form)return;
  form.onsubmit=async e=>{e.preventDefault();const text=form.elements.text.value.trim(),button=form.querySelector('button');
    if(form.dataset.question!==text){form.dataset.question=text;form.dataset.request=crypto.randomUUID()}
    button.disabled=true;try{const r=await api('/api/bridge/capability-test',{text,request_id:form.dataset.request,confirmed:true});toast(r.duplicate?'该测试已提交，请等待现有结果':'已交给 Cheng，结果只保留在平台');await pollConnection()}catch(e){$('#cheng-capability-error').textContent=e.message}finally{button.disabled=false}};
}
function bindReminderActions(){document.querySelectorAll('[data-cancel-reminder]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('/api/reminders/cancel',{id:b.dataset.cancelReminder});await refresh();toast('任务已取消')}catch(e){$('#reminder-error').textContent=e.message;b.disabled=false}})}
function bindReminders(){
  const form=$('#reminder-config');form.onsubmit=async e=>{e.preventDefault();try{await api('/api/reminders/config',{enabled:form.elements.enabled.checked,group_id:state.wechat.target,confirmed:true});await refresh();toast('任务设置已保存')}catch(e){$('#reminder-error').textContent=e.message}};
  bindReminderActions();workspacePoll=setInterval(async()=>{if(page!=='reminders')return;try{const r=await api('/api/reminders');if(page!=='reminders')return;state.real_bridge.reminders=r;$('#reminder-summary').textContent=(r.config.enabled?'':'本群任务已暂停 · ')+`${r.pending} 个待执行 / 执行中任务 · ${state.wechat.expected_group} · 北京时间`;$('#reminder-history').innerHTML=reminderRows(r);$('#reminder-runs').innerHTML=reminderRuns(r);$('#reminder-commands').innerHTML=reminderCommands(r);bindReminderActions()}catch(e){clearInterval(workspacePoll);if($('#reminder-error'))$('#reminder-error').textContent=e.message}},4000);
}

function renderContext(){
  const x=state.real_bridge.context;
  if(!x)return panel('上下文与文件','后台更新后可在这里管理。');
  return renderBotMemory()+panel('让 Cheng 知道你在说什么',`<div class="schedule-strip"><div><small>近期对话</small><strong>${x.config.enabled?'已开启':'已关闭'}</strong><span>本群近期对话 · 范围在上方设置</span></div><div><small>文件读取</small><strong>${x.config.documents?'按需开启':'已关闭'}</strong><span>Word / Excel / PPT / PDF / 文本</span></div></div><p>可以直接 @ Cheng 说：</p><ul class="context-examples"><li>总结今天0点到现在的聊天记录</li><li>汇总昨天09:00到18:00的讨论</li><li>总结我刚发的文件</li><li>分析这份销售.xlsx，列出主要数据</li></ul><p class="muted">普通追问会带上近期对话与 Cheng 的历史回复。文件先发到本群，再 @ 小号要求读取；也可引用文件消息并 @ 小号。文件不会一收到就上传给 Bot。</p>`)
    +fold('调整上下文与文件权限',`<form id="context-config"><div class="stack"><label class="check"><input name="enabled" type="checkbox"${checked(x.config.enabled)}>回复时带近期上下文，并允许按时间总结本群记录</label><label class="check"><input name="documents" type="checkbox"${checked(x.config.documents)}>明确要求时读取本群文件，将提取内容交给已有 Cheng</label></div><p class="tiny muted">目标：${esc(state.wechat.expected_group)}。会使用已有 Bot 额度；不扩大到其他群。不按额度限制普通聊天次数或强制短答，Cheng 可自行搜索和使用工具。近期范围在上方设置；按时间汇总最多365天，单次传输安全边界为20000条/240000字符，达到时明确标注。只查询已保存的微信记录，不补造缺失聊天。</p><button class="primary">保存范围</button></form>`)
    +panel('群内文件',`<p class="tiny muted">支持 .docx / .xlsx / .csv / .md / .pptx / .pdf / .txt，每份至多10 MiB、提取至多16000字。Excel最多10张可见表、2000行，公式只读缓存值。PPT/PDF最多50页；PDF仅文字层，图片扫描件不做OCR。旧版 .doc/.xls 请另存为新格式；不读取扫描图片、嵌入对象或宏。默认选择你最近24小时发的文件；引用或明确文件名可选择本群具体文件。</p><div id="context-files">${contextFiles(x)}</div><pre id="context-file-preview" class="report" hidden></pre>`)
    +panel('最近使用的上下文',`<div id="context-runs">${contextRuns(x)}</div><div id="context-error" class="error" role="alert"></div>`);
}
function contextFiles(x){return table(['时间 / 文件','读取状态','操作'],x.files.map(f=>`<tr><td class="wrap">${esc(f.filename)}<br><small>${esc(timeCN(f.timestamp))}${f.size?' · '+(f.size/1024).toFixed(1)+' KiB':''}</small></td><td class="wrap">${esc(({registered:'待明确读取请求',downloading:'正在下载',ready:'已提取',failed:'读取失败'})[f.state]||f.state)}<br><small>${esc(f.detail)}</small></td><td>${f.state==='ready'?`<button data-file-preview="${f.message_id}">查看提取内容</button>`:f.state==='failed'?`<button data-file-retry="${f.message_id}">允许下次重试</button>`:'—'}</td></tr>`))}
function contextRuns(x){return table(['时间','范围 / 状态'],x.history.map(r=>{let c={};try{c=JSON.parse(r.coverage)}catch{}return `<tr><td>${esc(timeCN(r.created_at))}</td><td class="wrap">${esc(r.detail)}<br><small>${c.kind==='range'?'按时间汇总':'近期对话'} · ${c.included||0}/${c.available||0}条${c.truncated?' · 有截取':''}</small></td></tr>`}))}
function bindContextActions(){
  document.querySelectorAll('[data-file-preview]').forEach(b=>b.onclick=async()=>{try{const r=await api('/api/context/document/'+b.dataset.filePreview);const box=$('#context-file-preview');box.hidden=false;box.textContent=r.filename+(r.partial?' · 部分内容':'')+'\n'+r.notes.join('\n')+'\n\n'+r.text;box.scrollIntoView({behavior:'smooth'})}catch(e){$('#context-error').textContent=e.message}});
  document.querySelectorAll('[data-file-retry]').forEach(b=>b.onclick=async()=>{try{await api('/api/context/retry-file',{message_id:Number(b.dataset.fileRetry)});toast('已允许重试；请在群里重新 @ Cheng 要求读取');await refresh()}catch(e){$('#context-error').textContent=e.message}});
}
function bindContext(){
  bindBotMemory();
  const form=$('#context-config');
  if(form)form.onsubmit=async e=>{e.preventDefault();try{await api('/api/context/config',{enabled:form.elements.enabled.checked,documents:form.elements.documents.checked,group_id:state.wechat.target,confirmed:true});await refresh();toast('上下文与文件范围已保存')}catch(e){$('#context-error').textContent=e.message}};
  bindContextActions();workspacePoll=setInterval(async()=>{if(page!=='memory')return;try{const x=await api('/api/context');if(page!=='memory')return;state.real_bridge.context=x;$('#context-files').innerHTML=contextFiles(x);$('#context-runs').innerHTML=contextRuns(x);bindContextActions()}catch(e){clearInterval(workspacePoll);if($('#context-error'))$('#context-error').textContent=e.message}},5000);
}

const welcomeStates={pending:'准备发送',sending:'发送中',sent:'已 @ 欢迎',uncertain:'回执未确认 · 未重发'};
function welcomeRows(w){
  return table(['时间（北京）','新成员','状态','发出的欢迎语'],(w.history||[]).map(x=>`<tr><td>${esc(timeCN(x.welcomed_at||x.first_seen*1000))}</td><td>${esc(x.mention_name||x.member_id)}</td><td class="wrap">${esc(welcomeStates[x.status]||x.status)}<br><small>${esc(x.detail)}</small></td><td class="wrap">${esc(x.message||'—')}</td></tr>`));
}
function renderWelcome(){
  const w=state.real_bridge?.welcome;
  if(!w)return panel('新人入群欢迎','后台更新后可在这里管理。');
  const c=w.config;
  return panel('欢迎开关与随机文案',`<p>当前群：<strong>${esc(state.wechat.expected_group||'尚未选择')}</strong> · ${w.baseline_ready?`已登记 ${w.member_count} 位群成员基线（不会误欢迎老成员）`:'等待微信同步群成员基线'}</p>`
    +`<form id="welcome-config"><div class="stack"><label class="check"><input type="checkbox" name="enabled"${checked(c.enabled)}>启用新人入群自动 @ 欢迎</label>`
    +`<label>欢迎文案（每行一条，共 1–20 条，有新人入群时随机挑选一条）<textarea name="templates" rows="8" required>${esc((c.templates||[]).join('\n'))}</textarea></label>`
    +`<label class="check"><input type="checkbox" name="apply_all" checked>同时应用到所有已接入的微信群</label></div>`
    +`<p class="tiny muted">系统会在消息开头自动加上真实的微信 @新人 强提醒，文案里无需自己输入 @。不消耗 Grok 额度，且连续两次会自动避开同一条文案。</p>`
    +`<button class="primary">保存新人欢迎设置</button></form><div id="welcome-error" class="error" role="alert"></div>`)
    +panel('最近欢迎记录',`<div id="welcome-history">${welcomeRows(w)}</div>`);
}
function bindWelcome(){
  const form=$('#welcome-config');if(!form)return;
  form.onsubmit=async e=>{
    e.preventDefault();
    const lines=form.elements.templates.value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
    const btn=form.querySelector('button');btn.disabled=true;$('#welcome-error').textContent='';
    try{
      await api('/api/welcome/config',{enabled:form.elements.enabled.checked,templates:lines,group_id:state.wechat.target,apply_all:form.elements.apply_all.checked,confirmed:true});
      toast(form.elements.apply_all.checked?'已保存并同步到所有已接入微信群':'本群新人欢迎设置已保存');
      await refresh();
    }catch(err){$('#welcome-error').textContent=err.message;btn.disabled=false}
  };
  workspacePoll=setInterval(async()=>{if(page!=='welcome')return;try{const w=await api('/api/welcome');if(page!=='welcome')return;state.real_bridge.welcome=w;$('#welcome-history').innerHTML=welcomeRows(w)}catch(e){clearInterval(workspacePoll);if($('#welcome-error'))$('#welcome-error').textContent=e.message}},5000);
}

const relayStates={sending:'发送中',sent:'已原样发群',uncertain:'回执未确认 · 未重发'};
function relayRows(r){
  return table(['时间（北京）','来源 Bot','状态','发出内容预览'],(r.history||[]).map(x=>`<tr><td>${esc(timeCN(x.created_at))}</td><td>${esc(x.source||'外部 Bot')}</td><td class="wrap">${esc(relayStates[x.state]||x.state)}<br><small>${esc(x.detail)}</small></td><td class="wrap">${esc((x.text||'').slice(0,180))}${(x.text||'').length>180?'…':''}</td></tr>`));
}
function buildRelayPrompt(url,token,groupName){
  return `完成本次调研并生成飞书云文档（设为获得链接可读）后，请将精简文字摘要与飞书文档链接通过 HTTP POST 发送到微桥，由 Cheng 原样转发到微信群「${groupName}」：

- 请求方法：POST
- 请求地址：${url}
- 请求头：
  - Content-Type: application/json
  - Authorization: Bearer ${token}
- 请求正文 JSON 示例：
{
  "source": "AI技术调研专家",
  "title": "AI 每日速览｜YYYY-MM-DD",
  "text": "3到5条精简要点（总字数控制在500字以内，适合手机阅读）",
  "feishu_url": "https://你的飞书云文档链接"
}

要求：不要把 Authorization 密钥打印在聊天回复或文档中；发送成功收到 {"ok": true} 即可结束。`;
}
function renderRelay(){
  const r=state.real_bridge?.relay;
  if(!r)return panel('外部 Bot 投递','后台更新后可在这里管理。');
  const c=r.config||{};
  const fullUrl=location.origin+(r.endpoint||'/api/relay/publish');
  const promptText=c.enabled&&c.token?buildRelayPrompt(fullUrl,c.token,c.group_name||state.wechat.expected_group||'本群'):'';
  return panel('本群投递开关',`<p>当前群：<strong>${esc(state.wechat.expected_group||'尚未选择')}</strong> · ${badge(c.enabled?'已开启':'已关闭',c.enabled?'':'off')}</p>`
    +`<form id="relay-config"><div class="stack"><label class="check"><input type="checkbox" name="enabled"${checked(c.enabled)}>允许其他 Bot 通过专属密钥向本群原样投递文字与飞书链接</label></div>`
    +`<p class="tiny muted">开启后不消耗 Cheng 的 Grok 额度，收到投递后 1 秒内直接由 Cheng 微信发到本群；自动防重发，每小时最多 ${r.max_per_hour||30} 条。</p>`
    +`<div class="actions"><button class="primary" type="submit">保存设置</button>${c.enabled?'<button type="button" id="relay-rotate">重置投递密钥</button>':''}</div></form><div id="relay-error" class="error" role="alert"></div>`)
    +(c.enabled&&c.token?panel('对接给其他 Bot（如 AI 技术调研专家）',`<div class="stack">`
      +`<label>投递接口地址（POST）<input id="relay-url" readonly value="${esc(fullUrl)}"></label>`
      +`<label>本群专属认证头（Authorization）<input id="relay-auth" readonly value="Bearer ${esc(c.token)}"></label>`
      +`<div class="actions"><button type="button" id="relay-copy-url">复制接口地址</button><button type="button" id="relay-copy-auth">复制认证头</button><button type="button" class="primary" id="relay-copy-prompt">一键复制完整配置指令</button></div>`
      +`<label>直接粘贴到「AI技术调研专家」提示词 / Routine 末尾即可：<textarea id="relay-prompt" rows="12" readonly>${esc(promptText)}</textarea></label>`
      +`</div>`):'')
    +panel('最近投递记录',`<div id="relay-history">${relayRows(r)}</div>`);
}
function bindRelay(){
  const form=$('#relay-config');if(!form)return;
  const save=async(enabled,rotate=false)=>{
    const btn=form.querySelector('button[type=submit]');if(btn)btn.disabled=true;$('#relay-error').textContent='';
    try{
      await api('/api/relay/config',{enabled,group_id:state.wechat.target,rotate,confirmed:true});
      toast(rotate?'投递密钥已重置，旧密钥立即失效':'外部 Bot 投递设置已保存');
      await refresh();
    }catch(err){$('#relay-error').textContent=err.message;if(btn)btn.disabled=false}
  };
  form.onsubmit=e=>{e.preventDefault();save(form.elements.enabled.checked,false)};
  const rot=$('#relay-rotate');if(rot)rot.onclick=()=>{if(confirm('重置后旧密钥会立即失效，需要把新密钥更新到你的其他 Bot。确定重置吗？'))save(true,true)};
  const copyText=async(text,label)=>{try{await navigator.clipboard.writeText(text);toast(label+'已复制')}catch{toast('复制失败，请手动选中复制')}};
  if($('#relay-copy-url'))$('#relay-copy-url').onclick=()=>copyText($('#relay-url').value,'接口地址');
  if($('#relay-copy-auth'))$('#relay-copy-auth').onclick=()=>copyText($('#relay-auth').value,'认证头');
  if($('#relay-copy-prompt'))$('#relay-copy-prompt').onclick=()=>copyText($('#relay-prompt').value,'完整配置指令');
  workspacePoll=setInterval(async()=>{if(page!=='relay')return;try{const r=await api('/api/relay');if(page!=='relay')return;state.real_bridge.relay=r;$('#relay-history').innerHTML=relayRows(r)}catch(e){clearInterval(workspacePoll);if($('#relay-error'))$('#relay-error').textContent=e.message}},5000);
}

const shareStates={pending:'等待抓取',downloading:'下载视频中',preparing:'提取内容中',queued:'排队交给 Cheng',waiting:'Cheng 分析中',received:'生成长图中',image_draft:'图片草稿待确认',uploading:'上传图片中',submitting:'提交图片中',image_sending:'等待图片回执',sent:'已发解读长图',draft:'草稿待确认',skipped:'智能跳过',failed:'处理失败',cancelled:'已取消',uncertain:'发送未确认',ignored:'未开启'};
const shareKinds={article:'公众号 / 链接',channel:'视频号卡片',video:'MP4 短视频'};
function shareRows(s){
  return table(['时间（北京）','类型 / 内容','状态','内容提要与长图'],(s.history||[]).map(x=>`<tr><td>${esc(timeCN(x.created_at))}</td><td class="wrap"><strong>${esc(shareKinds[x.kind]||x.kind)}</strong><br>${esc(x.title||x.url||'—')}${x.source_name?`<br><small>${esc(x.source_name)}</small>`:''}</td><td class="wrap">${esc(shareStates[x.state]||x.state)}<br><small>${esc(x.detail)}</small></td><td class="wrap">${esc(x.reply_preview||'—')}${x.image?`<div class="actions"><button type="button" data-share-image="${esc(x.job_id)}">${x.image.state==='image_draft'?'预览并发送长图':'查看解读长图'}</button></div>`:''}</td></tr>`));
}
function renderShares(){
  const s=state.real_bridge?.shares;
  if(!s)return panel('文章与视频点评','后台更新后可在这里管理。');
  const c=s.config||{};
  return panel('自动总结与新粗野主义长图设置',`<p>当前群：<strong>${esc(state.wechat.expected_group||'尚未选择')}</strong> · ${badge(c.mode==='auto'?'自动发解读长图':c.mode==='draft'?'仅生成图片草稿':'已关闭',c.mode==='off'?'off':'')}</p>`
    +`<form id="shares-config"><div class="stack">`
    +`<label>处理方式<select name="mode"><option value="auto"${c.mode==='auto'?' selected':''}>转发后自动生成解读长图并发送到群</option><option value="draft"${c.mode==='draft'?' selected':''}>仅生成图片草稿（预览确认后再发）</option><option value="off"${c.mode==='off'?' selected':''}>关闭</option></select></label>`
    +`<div class="checks"><label><input type="checkbox" name="articles"${checked(c.articles)}>公众号文章 / 网页链接</label><label><input type="checkbox" name="channels"${checked(c.channels)}>微信视频号卡片（文案+封面）</label><label><input type="checkbox" name="videos"${checked(c.videos)}>群内 MP4 短视频（抽帧+音轨）</label></div>`
    +`<label class="check"><input type="checkbox" name="ai_only"${checked(c.ai_only)}>智能筛选：仅对 AI / 科技 / 商业 / 效率相关内容总结发图，纯生活娱乐保持沉默</label>`
    +`<div class="form-grid"><label>群内冷却时间（秒）<input name="cooldown_seconds" type="number" min="10" max="3600" value="${esc(c.cooldown_seconds||30)}"></label><label>每小时最多总结条数<input name="max_per_hour" type="number" min="1" max="30" value="${esc(c.max_per_hour||8)}"></label></div>`
    +`<label>提炼侧重与点评要求<textarea name="requirements" rows="4" required>${esc(c.requirements||'')}</textarea></label>`
    +`<label class="check"><input type="checkbox" name="apply_all">同时应用到所有已接入的微信群</label>`
    +`</div><p class="tiny muted">Cheng 会根据原文或视频体裁动态挑选核心积木（非固定模板），由平台本地渲染为新粗野主义信息长图发布。纯图片/超长图公众号会自动切片识图；MP4 短视频会自动嵌入关键帧画面。</p>`
    +`<button class="primary">保存点评设置</button></form><div id="shares-error" class="error" role="alert"></div>`)
    +panel('最近识别与解读长图记录',`<div id="shares-history">${shareRows(s)}</div><div id="shares-preview" class="report" hidden></div>`);
}
function bindShareHistory(){
  document.querySelectorAll('[data-share-image]').forEach(b=>b.onclick=()=>{
    const item=(state.real_bridge?.shares?.history||[]).find(x=>x.job_id===b.dataset.shareImage);
    const box=$('#shares-preview');if(!item||!item.image||!box)return;
    box.hidden=false;box.textContent=`${shareKinds[item.kind]||item.kind} · ${item.title||'内容解读'}\n`;
    const url=scopedPath(item.image.url);
    const link=document.createElement('a');link.href=url;link.target='_blank';link.rel='noopener';link.textContent='查看原图 / 另存图片';box.append(link);
    const img=document.createElement('img');img.src=url;img.alt='文章与视频新粗野主义解读长图';img.style.cssText='display:block;max-width:100%;width:520px;margin-top:16px';box.append(img);
    if(item.image.state==='image_draft'){
      const send=document.createElement('button');send.className='primary';send.textContent='核对并发送这张解读长图…';box.prepend(send);
      send.onclick=async()=>{
        if(!confirm(`确认将「${item.title||'该条内容'}」的解读长图发送到群「${state.wechat.expected_group}」？（最多一次）`))return;
        send.disabled=true;$('#shares-error').textContent='';
        try{await api('/api/shares/send-image',{id:item.job_id,confirmed:true});toast('解读长图发送已提交，请查看回执状态');await refresh()}
        catch(err){$('#shares-error').textContent=err.message;send.disabled=false}
      };
    }
    box.scrollIntoView({behavior:'smooth'});
  });
}
function bindShares(){
  const form=$('#shares-config');if(!form)return;
  form.onsubmit=async e=>{
    e.preventDefault();
    const btn=form.querySelector('button');btn.disabled=true;$('#shares-error').textContent='';
    try{
      await api('/api/shares/config',{
        mode:form.elements.mode.value,
        articles:form.elements.articles.checked,
        channels:form.elements.channels.checked,
        videos:form.elements.videos.checked,
        ai_only:form.elements.ai_only.checked,
        cooldown_seconds:Number(form.elements.cooldown_seconds.value),
        max_per_hour:Number(form.elements.max_per_hour.value),
        requirements:form.elements.requirements.value.trim(),
        apply_all:form.elements.apply_all.checked,
        group_id:state.wechat.target,
        confirmed:true,
      });
      toast(form.elements.apply_all.checked?'已保存并同步到所有已接入微信群':'本群文章与视频点评设置已保存');
      await refresh();
    }catch(err){$('#shares-error').textContent=err.message;btn.disabled=false}
  };
  bindShareHistory();
  workspacePoll=setInterval(async()=>{if(page!=='shares')return;try{const s=await api('/api/shares');if(page!=='shares')return;state.real_bridge.shares=s;$('#shares-history').innerHTML=shareRows(s);bindShareHistory()}catch(e){clearInterval(workspacePoll);if($('#shares-error'))$('#shares-error').textContent=e.message}},5000);
}
