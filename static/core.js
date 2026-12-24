"use strict";
function coreEnabled(){return Boolean(state.real_bridge?.core)}
function transformCore(html,change){const t=document.createElement('template');t.innerHTML=html;change(t.content);return t.innerHTML}
let homePoll,homeMarkup='';
function stopViewPolling(){clearInterval(homePoll);clearInterval(setupPoll);clearInterval(connectionPoll);clearInterval(wechatPoll);clearInterval(realReportsPoll);clearInterval(workspacePoll);setupMount++;refreshVersion++}
function connectionHome(s){
  const w=s.wechat,groups=state.workspaces.items.filter(x=>x.status==='ready'&&x.group_id);
  const directCount=groups.filter(x=>x.kind==='direct').length,groupCount=groups.length-directCount;
  const bot=s.bot_ready&&s.receiver_ready,ready=w.connected&&bot&&groups.length>0;
  const failed=s.flow?.failed||0,pending=s.flow?.pending||0;
  const row=(name,detail,route,action,ok)=>`<div class="connection-row"><span class="connection-mark ${ok?'is-ready':''}" aria-hidden="true">${ok?'✓':'·'}</span><div><h2>${name}</h2><p>${esc(detail)}</p></div><button data-nav="${route}" ${!ok?'class="primary"':''}>${action}</button></div>`;
  return `<section class="connection-summary" aria-live="polite"><span class="summary-dot ${ready?'is-ready':''}"></span><div><h2>${ready?'已就绪，可以去微信聊天了':!w.connected?'先连接你的微信':!bot?'继续连接 Grok Bot':'最后，选择要接入的聊天'}</h2><p>${ready?'群聊 @ 机器人，私聊直接发消息；回复都由 Grok 处理。':'完成连接，选择群或私聊联系人，就可以使用 Grok。'}</p></div></section><section class="connection-list" aria-label="连接步骤">`
    +row('微信',w.connected?(w.nickname||'已登录'):w.login_pending?'等待扫码确认':'尚未连接','accounts',w.connected?'管理':'连接微信',w.connected)
    +row('Grok Bot',bot?(pending?`${pending} 条请求处理中`:'连接已验证'):s.receiver_ready?'等待完成 Bot 设置':'尚未连接','settings',bot?'管理':'连接 Grok',bot)
    +row(state.workspaces.direct_supported?'聊天':'微信群',groups.length?`${groupCount} 个群 · ${directCount} 位私聊 · ${groups.slice(0,2).map(x=>x.name).join('、')}${groups.length>2?' 等':''}`:'选择群或私聊联系人','groups',groups.length?'管理会话':'选择会话',groups.length>0)
    +`</section>${failed?`<div class="connection-alert" role="status"><span>最近 ${failed} 条请求失败或超时</span><button data-nav="settings">查看原因 →</button></div>`:''}<p class="home-note">${cloudPortal?'云端持续运行，关闭网页或电脑不影响后台任务。':'使用时保持电脑开机联网，关闭网页不影响后台运行。'}</p>`;
}
function bindConnectionHome(){
  clearInterval(homePoll);const mount=setupMount;
  homePoll=setInterval(async()=>{if(page!=='overview'||mount!==setupMount)return;try{const s=await api('/api/connect');if(page!=='overview'||mount!==setupMount)return;state.connection_setup=s;const markup=connectionHome(s);if(markup!==homeMarkup){const focused=$('#connection-home').contains(document.activeElement)?document.activeElement.dataset.nav:null;homeMarkup=markup;$('#connection-home').innerHTML=markup;bindNavigation();if(focused)$('#connection-home').querySelector(`[data-nav="${focused}"]`)?.focus()}$('#home-error').textContent=''}catch(e){if(page==='overview'&&mount===setupMount)$('#home-error').textContent='状态暂时无法更新，请刷新：'+e.message}},5000);
}
function settingsLink(title,detail,route){return `<button class="settings-link" data-nav="${route}"><span><strong>${title}</strong><small>${detail}</small></span><span aria-hidden="true">›</span></button>`}
function installSimpleViews(){
  navs.push(['preferences','','设置']);
  for(const [id,title] of [['overview','连接'],['memory','记忆'],['daily','日报与周报'],['shares','文章与视频点评'],['welcome','新人入群欢迎'],['relay','外部 Bot 投递'],['settings','Grok Bot'],['accounts','微信'],['groups','聊天接入'],['logs','运行记录']])navs.find(x=>x[0]===id)[2]=title;
  Object.assign(descriptions,{overview:'',preferences:'',accounts:'扫码登录后，平台会保持连接。',settings:'首次配置一次，之后沿用已保存的连接。',groups:'群聊和私聊共用现有连接，各自保存聊天记录。',memory:'设置本群的聊天范围和长期备注。',reminders:'在微信群里 @ 机器人设置任务，在这里查看或取消。',daily:'选择群、收件人和发送时间。',shares:'群友转发公众号文章、视频号或短视频后，自动抓取内容并结合当前 AI 趋势给出摘要与点评。',welcome:'新成员加入微信群时，自动 @ 对方并从以下文案中随机发送一条，邀请对方做自我介绍。',relay:'让其他已连好飞书云文档的 Bot（如 AI 技术调研专家）做好内容后，直接把文字摘要和链接发给 Cheng 原样转到本群。',messages:'查看收到的消息和回复结果。'});
  views.overview=()=>{homeMarkup=connectionHome(state.connection_setup);return `<div id="connection-home">${homeMarkup}</div><p id="home-error" class="error" role="alert"></p>`};
  views.preferences=()=>`<div class="settings-list">${settingsLink('文章与视频点评','自动分析转发的公众号文章、视频号和短视频，输出 AI 视角点评','shares')}${settingsLink('外部 Bot 投递','接收其他 Bot 的文字与飞书链接，由 Cheng 原样发群','relay')}${settingsLink('新人入群欢迎','自动 @ 新成员，随机发送友好欢迎语','welcome')}${settingsLink('日报与周报','选择群、收件微信和发送时间','daily')}${settingsLink('定时任务','查看执行进度，取消任务','reminders')}${settingsLink('记忆','调整聊天范围、添加长期备注','memory')}</div>`
    +fold('更多设置',`<div class="settings-list">${settingsLink('讨论后的反馈','设置 Grok 主动参与讨论的时机','rules')}${settingsLink('运行记录','遇到问题时查看','logs')}</div>`);
  views.memory=()=>{const x=state.real_bridge.context;return renderBotMemory().replaceAll('本群',state.wechat.target_kind==='direct'?'本次私聊':'本群').replaceAll('当前群',state.wechat.target_kind==='direct'?'当前私聊':'当前群')+fold('文件与使用记录',`<div id="context-files">${contextFiles(x)}</div><pre id="context-file-preview" class="report" hidden></pre>`+fold('Grok 的资料查询',renderGrokToolActivity())+fold('最近使用的资料',`<div id="context-runs">${contextRuns(x)}</div>`))+`<div id="context-error" class="error" role="alert"></div>`};
  views.messages=()=>panel('聊天记录',`<details class="message-filter"><summary>按时间筛选</summary><form id="filters" class="filters"><label>起始<input type="datetime-local" name="from" aria-label="起始时间（北京时间）"></label><label>结束<input type="datetime-local" name="to" aria-label="结束时间（北京时间）"></label><button>查询</button></form></details><div id="message-list"></div><div class="actions"><button id="prev" hidden>上一页</button><span id="message-count"></span><button id="next" hidden>下一页</button></div>`);
  views.groups=()=>{
    const w=state.workspaces,items=w.items.filter(x=>x.group_id&&x.kind!=='direct');
    if(!w.connected)return panel('先连接微信',`<p class="muted">连接后可以选择需要接入的群。</p><div class="actions"><button data-nav="accounts" class="primary">连接微信</button></div>`);
    return panel('已接入的群',items.length?`<div class="group-list">${items.map(x=>`<div class="group-row"><div><strong>${esc(x.name)}</strong><small>${x.status!=='ready'?'需要恢复连接':x.online?'已连接':'等待微信连接'}</small></div>${x.status==='ready'?`<button data-workspace="${esc(x.id)}" data-workspace-route="messages">查看消息</button>`:'<button data-nav="accounts">恢复连接</button>'}</div>`).join('')}</div>`:'<p class="muted">还没有接入群，请在下方选择。</p>')
      +fold(items.length?'添加群':'选择群',`${!w.connected?'<p class="inline-tip">请先连接微信，再选择群。</p><button data-nav="accounts">连接微信 →</button>':''}<div class="actions"><button id="workspace-sync" ${w.connected?'':'disabled'}>刷新群列表</button></div><form id="workspace-add"><label>微信群<select name="group_id" required><option value="">${w.available.length?'请选择群':'暂无可添加的群'}</option>${w.available.map(x=>`<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.id)}</option>`).join('')}</select></label><label class="check"><input name="confirmed" type="checkbox" required>确认将所选群接入 Grok，处理群内请求及所需资料。</label><button class="primary" ${w.connected&&w.available.length?'':'disabled'}>接入这个群</button></form><div id="workspace-error" class="error" role="alert"></div>`,!items.length&&!w.items.some(x=>x.kind==='direct'&&x.status==='ready'))+renderDirectMessages();
  };
}
function organizeSimpleViews(){
  if(page==='reminders'){
    $('.reminder-intro')?.remove();
    if(!state.real_bridge.reminders.config.enabled)$('#reminder-summary').textContent='本群任务已暂停，可在下方“任务设置”中开启。';
    foldPanel('#reminder-runs','执行记录');
    const config=$('#reminder-config');if(config){const details=config.closest('details');const body=details.querySelector('.fold-body');body.replaceChildren(config);details.querySelector('summary').textContent='任务设置';}
  }
  if(page==='daily'){
    $('.schedule-strip')?.remove();
    foldPanel('#real-report-form','发到当前群的日报与周报');
    foldPanel('#real-report-history','群内报告记录');
  }
  if(page==='memory'){
    foldPanel('#bot-memory-settings','调整聊天记忆范围');
  }
}
function installCoreViews(){
  const lab=navs.findIndex(x=>x[0]==='lab');if(lab>=0)navs.splice(lab,1);
  delete views.lab;
  navs.find(x=>x[0]==='rules')[2]='适时反馈';
  navs.find(x=>x[0]==='memory')[2]='上下文 / 记忆';
  Object.assign(descriptions,{groups:'添加和查看已接入的微信群。',rules:'设置讨论结束后的反馈方式。',memory:'设置本群的记忆范围和长期备注，也可查看收到的文件。',messages:'查看当前群的消息与发送结果。',overview:'连接状态与可选功能。'});
  views.overview=()=>{
    const b=state.real_bridge,r=b.reminders,c=b.reports.config,w=state.wechat;
    return `<div class="status-strip"><div><span class="status-dot ${w.connected?'online':''}"></span><strong>微信</strong> ${w.connected?esc(w.nickname||'已连接'):'未连接'}<button data-nav="accounts">查看</button></div><div><span class="status-dot ${state.connection_setup.bot_ready&&!state.connection_setup.flow?.pending&&!state.connection_setup.flow?.failed?'online':''}"></span><strong>Bot</strong> ${state.connection_setup.bot_ready?(state.connection_setup.flow?.pending?'有 '+state.connection_setup.flow.pending+' 条待完成':state.connection_setup.flow?.failed?'最近请求失败或超时':'已验证'):'等待连接'}<button data-nav="settings">查看</button></div></div><div class="feature-grid">${feature('适时反馈',b.feedback.mode==='auto'?'已开启':b.feedback.mode==='draft'?'仅草稿':'已关闭','讨论告一段落后，判断是否需要补充。','rules')}${feature('定时任务',r.config.enabled?'已开启':'已关闭',`${r.pending||0} 个任务等待执行。`,'reminders')}${feature('日报 / 周报',c.mode==='auto'?'自动发送':c.mode==='draft'?'仅草稿':'已关闭',`日报 ${esc(c.daily_time)} · 周报 ${esc(c.weekly_time)}`,'daily')}</div><div class="overview-foot"><span>当前群已保存 ${state.counts.messages} 条消息</span><button data-nav="messages">查看消息记录 →</button></div>`;
  };
  views.rules=()=>renderFeedback();
  views.daily=()=>renderRealReports();
  views.memory=()=>{
    const x=state.real_bridge.context;
    return renderBotMemory()+panel('收到的文件',`<p class="muted">在群里发送文件后，@ 机器人 提出读取或分析要求。支持 Word、Excel、CSV、Markdown、PPTX、PDF、TXT，每份最多 10 MiB。</p><div id="context-files">${contextFiles(x)}</div><pre id="context-file-preview" class="report" hidden></pre>`)
      +fold('Grok 的资料查询',renderGrokToolActivity())+fold('最近使用的资料',`<div id="context-runs">${contextRuns(x)}</div>`)+`<div id="context-error" class="error" role="alert"></div>`;
  };
  const mediaView=renderMedia;
  views.media=()=>transformCore(mediaView(),root=>{
    root.querySelector('#media-config')?.closest('section').remove();
    root.querySelector('#media-test-results')?.closest('details').remove();
    const error=document.createElement('div');error.id='media-error';error.className='error';error.setAttribute('role','alert');root.append(error);
  });
  views.groups=()=>{
    const w=state.workspaces;
    return panel('添加群',`<p>将当前微信账号加入目标群，然后同步并选择群。已接入的群会同时运行。</p><button id="workspace-sync">同步微信群</button><form id="workspace-add"><label>选择群<select name="group_id" required><option value="">${w.available.length?'请选择并核对群 ID':'暂无可添加的群'}</option>${w.available.map(x=>`<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.id)}</option>`).join('')}</select></label><label class="check"><input name="confirmed" type="checkbox" required>我已核对群名和 ID，同意接收本群消息，并使用当前 Bot 处理群内请求及所需资料。</label><button class="primary" ${w.connected&&w.available.length?'':'disabled'}>添加群</button></form><div id="workspace-error" class="error" role="alert"></div>`)
      +panel('已接入的群',table(['群','连接','可选功能','操作'],w.items.map(x=>`<tr><td>${esc(x.name)}<br><small>${esc(x.group_id||'尚未选择')}</small></td><td>${x.status!=='ready'?'需要恢复':x.online?'在线':'等待连接'}</td><td>${x.status==='ready'?`反馈 ${x.feedback==='auto'?'开启':'关闭'} · 报告 ${x.reports==='auto'?'开启':'关闭'} · 提醒 ${x.reminders?'开启':'关闭'}`:'—'}</td><td>${x.status==='ready'?`<button data-workspace="${esc(x.id)}">${x.id===activeWorkspace?'正在查看':'进入此群'}</button>`:''}</td></tr>`)));
  };
  const accountView=views.accounts;
  views.accounts=()=>transformCore(accountView(),root=>{
    root.querySelector('.wx-checklist')?.closest('section').remove();
    root.querySelector('.notice')?.remove();
    const pause=root.querySelector('#wx-pause');if(pause){pause.textContent='取消扫码等待';pause.hidden=!state.wechat.login_pending}
  });
  const connectionView=views.settings;
  views.settings=()=>transformCore(connectionView(),root=>{
    root.querySelector('#connection-switches')?.closest('section').remove();
    root.querySelector('option[value="mock"]')?.remove();
    const method=root.querySelector('[name="mode"]');if(method&&!method.value)method.value='grok_routine';
  });
}
