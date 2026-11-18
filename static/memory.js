'use strict';
function renderBotMemory(){
  const x=state.real_bridge.preferences;if(!x)return '';const c=x.config;
  return panel('Grok 能参考哪些聊天',`<p>当前群：<strong>${esc(x.group_name)}</strong>。平台提供本群上下文和长期备注，回复由 Grok 生成。性格请直接在 Grok Bot 设置。</p><form id="bot-memory-settings"><div class="form-grid"><label>近期对话范围<select name="recent_hours">${[...new Set([1,6,24,72,168,c.recent_hours])].sort((a,b)=>a-b).map(n=>`<option value="${n}" ${n===c.recent_hours?'selected':''}>最近 ${n%24===0?n/24+' 天':n+' 小时'}</option>`).join('')}</select></label><label>近期最多携带消息<input name="recent_messages" type="number" min="50" max="20000" value="${c.recent_messages}" required></label><label>历史日报纪要（天）<input name="summary_days" type="number" min="0" max="90" value="${c.summary_days}" required></label></div><p class="tiny muted">近期消息包含成员对话和 Grok 已发出的回复；同一成员使用稳定标识。更早的内容可参考已有日报纪要；Grok 也能按需搜索本群已保存的消息、引用和附件。范围和条数越大，处理时间与上下文用量可能增加；超出传输范围会标注。无法读取平台尚未接收到的微信历史。修改后对新请求生效。</p><button class="primary">保存记忆范围</button></form><div id="bot-memory-error" class="error" role="alert"></div>`)
    +panel('让 Grok 长期记住',`<p class="muted">写下本群的重要约定、称呼、偏好或背景。备注会保存在本机，并用于本群后续请求；你可以随时移除。每群最多20条。</p><form id="bot-memory-form"><label class="field">新增长期备注<textarea name="text" maxlength="1000" required placeholder="例如：这个群讨论项目 A；回答项目问题时先列结论和待办。"></textarea></label><div class="actions"><button>保存这条备注</button></div></form><div id="bot-memory-list">${memoryRows(x)}</div>`);
}
function memoryRows(x){return table(['长期备注','操作'],x.memories.map(m=>`<tr><td class="wrap">${esc(m.text)}</td><td><button data-remove-memory="${esc(m.id)}">移除</button></td></tr>`))}
function bindBotMemory(){
  const form=$('#bot-memory-settings');if(!form)return;
  form.onsubmit=async e=>{e.preventDefault();const d=formData(form);for(const k of ['recent_hours','recent_messages','summary_days'])d[k]=Number(d[k]);try{await api('/api/context/preferences',d);toast('本群的记忆范围已保存');await refresh()}catch(e){$('#bot-memory-error').textContent=e.message}};
  $('#bot-memory-form').onsubmit=async e=>{e.preventDefault();try{await api('/api/context/memory/save',formData(e.currentTarget));toast('已保存本群长期备注');await refresh()}catch(e){$('#bot-memory-error').textContent=e.message}};
  document.querySelectorAll('[data-remove-memory]').forEach(button=>button.onclick=async()=>{try{await api('/api/context/memory/remove',{id:button.dataset.removeMemory});toast('后续请求不再使用这条备注');await refresh()}catch(e){$('#bot-memory-error').textContent=e.message}});
}

function renderGrokToolActivity(){const names={"task.read":"读取完整任务分块","history.search":"查询聊天记录","messages.read":"读取消息与引用","documents.read":"读取文件","media.read":"读取图片或语音","tasks.list":"核对定时任务","context.info":"查看上下文范围"};return `<p class="tiny muted">这里只记录 Grok 调用本平台的资料工具。Webhook 使用短请求；完整上下文由 Grok 分块读取并校验。网页搜索等云端工具仍在 Grok Bot 查看。查询结果不会由平台直接发到群里。</p>`+table(["时间","Grok 操作","结果"],(state.real_bridge.tool_activity||[]).map(x=>`<tr><td>${esc(timeCN(x.created_at))}</td><td>${esc(names[x.tool]||x.tool)}</td><td>${x.state==="ok"?"已返回资料或下载状态":"资料不可用，已交给 Grok 判断"}</td></tr>`))}

