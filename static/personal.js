'use strict';
const personalStates={waiting_source:'等待现有日报',queued:'等待 Grok',submitting:'提交中',waiting:'Grok 生成中',received:'日报已生成',image_ready:'等待私发',uploading:'上传图片中',image_sending:'等待微信回执',sent:'私发已送达',empty:'无群聊记录',expired:'已超时',failed:'失败',uncertain:'回执待核对 · 未重发',cancelled:'已取消'};
function personalReportHistory(x){return table(['日期 / 来源群','收件人','状态','图片'],(x?.history||[]).map(r=>`<tr><td>${esc(r.period)}<br><small>${esc(r.group_name)}</small></td><td>${esc(r.recipient_name)}</td><td class="wrap">${esc(personalStates[r.state]||r.state)}<br><small>${esc(r.detail)}${r.finished_at?'<br>'+esc(timeCN(r.finished_at)):''}</small></td><td>${r.image_ready?`<a href="/api/personal-reports/image/${encodeURIComponent(r.id)}" target="_blank" rel="noopener">查看日报</a>`:'—'}</td></tr>`))}
function personalReportStatus(x){const c=x.config;return c.enabled?`每天 ${esc(c.daily_time)} · 北京时间 · ${c.groups.length} 个群各一份日报 → ${esc(c.recipient?.name||'未选择联系人')}`:'尚未开启 · 选择来源群、收件微信号和每天的时间后保存。'}
function renderPersonalReports(){
  const x=state.personal_reports;if(!x)return '';const c=x.config;
  return panel('私发日报到另一个微信',`<p id="personal-report-status">${personalReportStatus(x)}</p><p class="muted">所选群的前一天聊天会整理成日报图片。收件微信接入小号私聊后，也可以直接发“群聊待办”查今天、发“昨天的群聊待办”回看，或发“我错过了什么”看新增讨论。</p>`
    +fold('选择群、联系人和时间',`<form id="personal-report-form"><label class="check"><input type="checkbox" name="enabled" ${checked(c.enabled)}>每天自动私发日报</label><div class="two-col"><div><h3>1. 选择来源群</h3><div class="stack">${x.groups.map(g=>`<label class="check"><input type="checkbox" name="workspace_ids" value="${esc(g.workspace_id)}" ${checked(c.groups.some(s=>s.workspace_id===g.workspace_id))}>${esc(g.name)}${g.receiving?'':'（尚未接收）'}</label>`).join('')||'<p>请先在群管理中添加群。</p>'}</div></div><div><h3>2. 选择收件微信</h3><label>搜索昵称、备注或微信 ID<input id="personal-contact-search" type="search" maxlength="80" placeholder="输入你的另一个微信昵称"></label><button id="personal-contact-find" type="button">搜索联系人</button><p id="personal-contact-hint" class="tiny muted">从机器人小号已保存的联系人中选择；请先确保两个微信已添加好友。</p><label>收件人<select name="recipient_id" id="personal-contact-select"><option value="">请选择并核对收件人</option>${c.recipient?`<option selected value="${esc(c.recipient.id)}">${esc(c.recipient.name)} · ${esc(c.recipient.id)}</option>`:''}</select></label></div></div><label>3. 每天开始发送的时间（北京时间）<input type="time" name="daily_time" value="${esc(c.daily_time)}" required></label><p class="muted">已有当天日报时直接复用；否则到点让 Grok 生成，完成后发送，可能消耗 Bot 额度。群内原有日报时间与发送设置保持独立。电脑、平台和微信需要运行；仅汇总平台已保存的前一天文字，范围不完整时会标注。</p><button class="primary">核对并保存私发设置</button><div id="personal-report-error" class="error" role="alert"></div></form>`,!c.enabled)
    +fold('私发记录',`<div id="personal-report-history">${personalReportHistory(x)}</div>`,c.enabled));
}
function bindPersonalReports(){
  const form=$('#personal-report-form');if(!form)return;
  $('#personal-contact-find').onclick=async()=>{
    const button=$('#personal-contact-find'),query=$('#personal-contact-search').value.trim();if(!query){$('#personal-report-error').textContent='请输入联系人昵称或备注。';return}
    button.disabled=true;$('#personal-report-error').textContent='';
    try{const result=await api('/api/personal-reports/contacts?search='+encodeURIComponent(query));const select=form.elements.recipient_id,previous=select.value;
      select.innerHTML='<option value="">请选择并核对收件人</option>'+result.items.map(x=>`<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.id)}${x.nickname&&x.nickname!==x.name?' · 昵称 '+esc(x.nickname):''}</option>`).join('');
      if(result.items.some(x=>x.id===previous))select.value=previous;
      $('#personal-contact-hint').textContent=result.items.length?`找到 ${result.items.length} 个联系人，请选择正确账号。${result.more?'结果较多，请输入更完整的名称。':''}`:'未找到已保存联系人。请先添加好友、在微信上聊过一次，然后再搜索。';
    }catch(e){$('#personal-report-error').textContent=e.message}finally{button.disabled=false}
  };
  form.onsubmit=e=>{
    e.preventDefault();const ids=Array.from(form.querySelectorAll('[name=workspace_ids]:checked')).map(x=>x.value);
    const d={enabled:form.elements.enabled.checked,recipient_id:form.elements.recipient_id.value,workspace_ids:ids,daily_time:form.elements.daily_time.value,confirmed:true};
    if(d.enabled&&(!ids.length||!d.recipient_id)){$('#personal-report-error').textContent='请选择至少一个来源群和一个收件微信。';return}
    const names=state.personal_reports.groups.filter(g=>ids.includes(g.workspace_id)).map(g=>g.name).join('、');
    const recipient=form.elements.recipient_id.selectedOptions[0]?.textContent||'未选择';
    showReportConfirmation('保存私发日报设置',d.enabled?`收件微信：${recipient}\n来源群：${names}\n每天 ${d.daily_time}（北京时间）开始处理前一天的日报，每个群单独一份图片。\n将这些群的日报私发给上述联系人。保存后从下一个计划时间开始；现有群内日报设置不变。`:'暂停私发日报；已提交微信的发送无法撤回。',async()=>{
      await api('/api/personal-reports/config',d);toast(d.enabled?'私发日报已保存，将按所选时间自动执行':'私发日报已暂停');await refresh();
    });
  };
}
