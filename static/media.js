'use strict';
const mediaNames={registered:'等待指定',queued:'等待下载',downloading:'下载中',ready:'可读取',failed:'失败',draft:'待确认草稿',uploading:'上传中',submitting:'提交中',sending:'等待微信回执',sent:'微信已接受',uncertain:'回执不确定 · 未重发'};
const mediaReviewed=new Set();
function mediaIncoming(m){return table(['收到的媒体','状态','操作'],m.incoming.map(x=>`<tr><td>${x.kind==='image'?'图片':'语音'} #${x.message_id}<br><small>${esc(timeCN(x.timestamp))}</small></td><td class="wrap">${esc(mediaNames[x.state]||x.state)}<br><small>${esc(x.detail)}</small></td><td>${x.state==='ready'?`<button data-media-preview="/api/media/preview/${x.message_id}" data-kind="${x.kind}">预览</button>`:x.state==='registered'?`<button data-media-load="${x.message_id}">下载到本机</button>`:''}${x.state==='failed'||x.variant==='thumbnail'?`<button data-media-retry="${x.message_id}">重试清晰副本</button>`:''}</td></tr>`))}
function mediaOutgoing(m){return table(['媒体草稿','状态 / 回执','操作'],m.outgoing.map(x=>`<tr><td>${x.kind==='image'?'图片':'语音条'}<br><small>${esc(timeCN(x.created_at))}</small></td><td class="wrap">${esc(mediaNames[x.state]||x.state)}<br><small>${esc(x.detail)}</small>${x.external_id?`<br><small>微信回执：${esc(x.external_id)}</small>`:''}</td><td class="media-actions"><button data-media-preview="/api/media/draft/${esc(x.id)}" data-kind="${x.kind}" data-draft="${esc(x.id)}">预览${x.kind==='voice'?' / 试听':''}</button>${x.has_receipt&&x.state!=='sent'?`<button data-media-receipt="${esc(x.id)}">查询原任务回执</button>`:''}${x.retryable&&x.state==='failed'?`<button data-media-retry-send="${esc(x.id)}" ${mediaReviewed.has(x.id)?'':'disabled'}>恢复未发送图片</button>`:''}${x.retryable&&x.state==='failed'&&x.quality==='original'&&!x.previous_native_job?`<button data-media-standard="${esc(x.id)}" ${mediaReviewed.has(x.id)?'':'disabled'}>改用普通画质发送</button>`:''}${x.state==='draft'?`<button data-media-send="${esc(x.id)}" ${mediaReviewed.has(x.id)?'':'disabled'}>确认发送到当前群</button>`:''}</td></tr>`))}
function renderMedia(){
  const m=state.real_bridge.media;
  if(!m)return panel('图片 / 语音','后台更新后可用。');
  return panel('让 Cheng 看图、听语音',`<p>先在 <strong>${esc(state.wechat.expected_group)}</strong> 发图片或语音，再通过微信选人 @ 小号：</p><ul><li>看看我刚发的图片，解释一下</li><li>听我刚发的语音，帮我回答</li><li>引用某条图片或语音，再 @ Cheng 提问</li><li>@ Cheng 画一张…… / 用语音回答……</li></ul><p class="muted">只在明确要求时把对应附件交给已有 Cheng。普通群消息不自动触发；图片只取得缩略图时会说明。识图、听音或语音生成失败会明确反馈。</p><form id="media-config"><label class="check"><input type="checkbox" name="enabled"${checked(m.config.enabled)}>启用本群按需图片/语音读取与 @ 媒体回复</label><button class="primary">保存媒体开关</button></form><div id="media-error" class="error" role="alert"></div>`)
    +panel('收到的图片 / 语音',`<p class="tiny muted">“下载到本机”仅缓存预览；向 Cheng 提交由群内 @ 明确请求触发。旧版没有可用接入引用的附件请重发。</p><div id="media-incoming">${mediaIncoming(m)}</div><div id="media-preview" class="report" hidden></div>`)
    +panel('发送图片 / 语音',`<p>目标：<strong>${esc(state.wechat.expected_group)}</strong>。日常图片使用普通画质，原文件保留在本机；图片周报仍使用原图。手动上传只创建草稿，预览/试听后再确认发送。查询回执不会重发；“恢复未发送图片”仅用于已核实在群消息提交前失败的原任务。“改用普通画质”会停止原失败任务、压缩后尝试一次，原文件保留在本机。</p><form id="media-upload"><label>选择文件<input type="file" name="file" accept=".png,.jpg,.jpeg,.wav,.mp3" required></label><button>生成媒体草稿</button><p class="tiny muted">PNG/JPEG 图片、WAV/MP3 音频，每份最多10 MiB。语音条最多60秒；不会把普通文件冒充语音条。</p></form><div id="media-outgoing">${mediaOutgoing(m)}</div>`)
    +fold('合成素材验证 · 不发送微信',`<p>使用已有 Cheng 额度。素材由本平台生成，不含真实聊天；输出只保留草稿。</p><div class="actions"><button data-media-test="image">测试识图</button><button data-media-test="voice">测试听音</button><button data-media-test="outputs">测试图片和语音生成</button></div><div id="media-test-results">${capabilityResults({capability_tests:m.tests||[]})}</div>`);
}
function mediaPreview(button){
  const box=$('#media-preview');box.replaceChildren();box.hidden=false;
  const element=document.createElement(button.dataset.kind==='image'?'img':'audio');element.src=scopedPath(button.dataset.mediaPreview);
  if(button.dataset.kind==='image'){element.alt='待核对的媒体内容';element.style.maxWidth='100%'}else{element.controls=true;element.preload='metadata'}
  box.append(element);box.scrollIntoView({behavior:'smooth'});
  if(button.dataset.draft){mediaReviewed.add(button.dataset.draft);document.querySelectorAll(`[data-media-send="${button.dataset.draft}"],[data-media-retry-send="${button.dataset.draft}"],[data-media-standard="${button.dataset.draft}"]`).forEach(b=>b.disabled=false)}
}
function bindMediaRows(){
  for(const [attr,path] of [['data-media-receipt','receipt'],['data-media-retry-send','retry-send'],['data-media-standard','send-standard']])document.querySelectorAll('['+attr+']').forEach(b=>b.onclick=async()=>{b.disabled=true;try{const d={id:b.getAttribute(attr)};if(path!=='receipt')d.confirmed=true;await api('/api/media/'+path,d);await pollMedia()}catch(e){$('#media-error').textContent=e.message;b.disabled=false}});
  document.querySelectorAll('[data-media-preview]').forEach(b=>b.onclick=()=>mediaPreview(b));
  for(const [attribute,path] of [['data-media-load','load'],['data-media-retry','retry']])document.querySelectorAll('['+attribute+']').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('/api/media/'+path,{message_id:Number(b.getAttribute(attribute))});await pollMedia()}catch(e){$('#media-error').textContent=e.message;b.disabled=false}});
  document.querySelectorAll('[data-media-send]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('/api/media/send',{id:b.dataset.mediaSend,confirmed:true});await pollMedia()}catch(e){$('#media-error').textContent=e.message;b.disabled=false}});
}
async function pollMedia(){if(page!=='media')return;const m=await api('/api/media');state.real_bridge.media=m;$('#media-incoming').innerHTML=mediaIncoming(m);$('#media-outgoing').innerHTML=mediaOutgoing(m);if($('#media-test-results'))$('#media-test-results').innerHTML=capabilityResults({capability_tests:m.tests||[]});bindMediaRows()}
function bindMedia(){
  if($('#media-config'))$('#media-config').onsubmit=async e=>{e.preventDefault();try{await api('/api/media/config',{enabled:e.target.elements.enabled.checked,group_id:state.wechat.target,confirmed:true});await pollMedia();toast('媒体范围已保存')}catch(err){$('#media-error').textContent=err.message}};
  const upload=$('#media-upload');let uploadId='',chosenFile;
  upload.onsubmit=async e=>{e.preventDefault();const button=upload.querySelector('button');button.disabled=true;try{
    const file=upload.elements.file.files[0];if(!file||file.size>10485760)throw Error('请选择10 MiB以内文件');
    const ext=file.name.split('.').pop().toLowerCase(),mime=({png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',wav:'audio/wav',mp3:'audio/mpeg'})[ext];if(!mime)throw Error('支持 PNG/JPEG/WAV/MP3');
    if(chosenFile!==file){chosenFile=file;uploadId=crypto.randomUUID()}
    const r=await fetch(scopedPath('/api/media/draft'),{method:'POST',headers:{'Content-Type':mime,'X-CSRF-Token':csrf,'X-Media-Kind':mime.startsWith('image/')?'image':'voice','X-Request-ID':uploadId},body:file});
    const data=await r.json();if(!r.ok)throw Error(data.error||'上传失败');await pollMedia();toast('已生成草稿，尚未发送');
  }catch(err){$('#media-error').textContent=err.message}finally{button.disabled=false}};
  document.querySelectorAll('[data-media-test]').forEach(b=>{let id='';b.onclick=async()=>{b.disabled=true;try{id||=crypto.randomUUID();await api('/api/media/test',{sample:b.dataset.mediaTest,request_id:id,confirmed:true});id='';await pollMedia();toast('合成测试已提交，结果只留草稿')}catch(e){$('#media-error').textContent=e.message}finally{b.disabled=false}}});
  bindMediaRows();workspacePoll=setInterval(()=>pollMedia().catch(e=>{$('#media-error').textContent=e.message}),3000);
}
