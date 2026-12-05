/* ============================================================
   推送通道 / 企业微信 / 发送通知 / 通知模板
   ============================================================ */
function modCatalog(){return (STATE.push&&STATE.push.modules)||[]}
function modName(k){const m=modCatalog().find(x=>x.key===k);return m?m.name:k}
function chkBoxes(prefix,values,disabledKeys=[]){
  return modCatalog().map(m=>{
    const off=disabledKeys.includes(m.key);
    return `<label class="chk" title="${esc(m.desc||'')}"><input type="checkbox" id="${prefix}-${m.key}" ${values&&values[m.key]?'checked':''} ${off?'disabled':''}>${esc(m.name)}${off?'（板块已关闭）':''}</label>`;
  }).join('');
}
function readChecks(prefix){
  const out={};modCatalog().forEach(m=>{const el=$(prefix+'-'+m.key);if(el&&!el.disabled)out[m.key]=el.checked});return out;
}
function readChannelChecks(prefix){
  return ['bark','wechat','wecom'].filter(k=>{const el=$(prefix+'-'+k);return el&&el.checked});
}
async function loadPush(){
  let d;
  try{d=await api('/admin/api/push/overview')}catch(e){toast('推送读取失败：'+e.message,true);return}
  if(!d.ok)return;
  STATE.push=d;
  const s=d.summary||{},ch=d.channels||{};
  $('push-summary').innerHTML=`
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送用户</span><span class="kpi-icon"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b>${s.users||0}</b><small>人</small></div><div class="kpi-sub"><span>${s.devices||0} 台设备</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">BARK 已接入</span><span class="kpi-icon green"><svg class="ico"><use href="#i-bell"/></svg></span></div><div class="kpi-value"><b>${s.barkUsers||0}</b><small>人</small></div><div class="kpi-sub"><span>主通道</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">微信公众号</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-message"/></svg></span></div><div class="kpi-value"><b>${s.wechatUsers||0}</b><small>人</small></div><div class="kpi-sub"><span>用户自行配置</span></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">企业微信</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-building"/></svg></span></div><div class="kpi-value"><b>${s.wecomUsers||0}</b><small>人</small></div><div class="kpi-sub"><span>中继统一投递</span></div></div>`;
  const cdef=[['bark','BARK','i-bell'],['wechat','微信公众号','i-message'],['wecom','企业微信','i-building']];
  $('push-channel-overview').innerHTML=cdef.map(([key,name,icon])=>{
    const x=ch[key]||{};const healthy=Number(x.healthy||0),bad=Number(x.unhealthy||0),none=Number(x.unconfigured||0);
    const state=bad?'red':(healthy?'green':'gray');
    return `<button class="channel-card" data-ch="${key}" onclick="switchPushChannel('${key}')">
      <div class="ch-top"><span class="q-ico"><svg class="ico"><use href="#${icon}"/></svg></span><b>${name}</b><span class="chip ${state}" style="margin-left:auto"><span class="dot"></span>${bad?'异常':(healthy?'通畅':'未配置')}</span></div>
      <div class="ch-num">${x.users||0}<small style="font-size:10px;color:var(--muted);font-weight:500"> 个接入用户</small></div>
      <div class="ch-sub">通畅 ${healthy} · 不通 ${bad} · 未配置/关闭 ${none}</div></button>`;
  }).join('');
  $('push-modules').innerHTML=(d.modules||[]).map(m=>`<div class="push-module"><b>${s.moduleDevices?.[m.key]||0}</b><span>${esc(m.name)}<br>BARK 实际接收设备</span></div>`).join('');
  $('nav-push-count').textContent=s.users||0;
  const bark=ch.bark||{},wx=ch.wechat||{},wc=ch.wecom||{};
  const mixed=x=>Number(x.healthy||0)>0&&Number(x.unhealthy||0)>0;
  $('bark-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${bark.unhealthy?'r':(bark.healthy?'g':'gray')}">● ${mixed(bark)?'部分不通':(bark.healthy?'通畅':(bark.unhealthy?'不通':'未配置/关闭'))}</span><span class="muted">接入 ${bark.users||0} 人；通畅 ${bark.healthy||0}，不通 ${bark.unhealthy||0}，未配置/关闭 ${bark.unconfigured||0}</span></div>`;
  $('wechat-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${wx.unhealthy?'r':(wx.healthy?'g':'gray')}">● ${mixed(wx)?'部分不通':(wx.healthy?'通畅':(wx.unhealthy?'不通':'未配置/关闭'))}</span><span class="muted">配置 ${wx.users||0} 人；通畅 ${wx.healthy||0}，不通 ${wx.unhealthy||0}，未配置/关闭 ${wx.unconfigured||0}</span></div>`;
  renderBarkUsers(d.users||[]);
  renderWechatUsers(d.users||[]);
  fillSendUsers();
}
function switchPushChannel(key){
  document.querySelectorAll('#push-tabs button').forEach(b=>b.classList.toggle('on',b.dataset.ch===key));
  document.querySelectorAll('.channel-pane').forEach(p=>p.classList.toggle('on',p.id===(key==='wechat'?'wechat-card':key==='wecom'?'wecom-card':'bark-card')));
  if(key==='wecom')loadWeCom();
}
document.querySelectorAll('#push-tabs button').forEach(b=>b.onclick=()=>switchPushChannel(b.dataset.ch));
function renderBarkUsers(users){
  // 只列真正有 Bark 设备的用户。纯 App 租户（如 PC 端）没有 notify 档案，
  // 以前会显示一行“未绑定 Bark 设备 + 移除用户”，点了必然报 unauthorized。
  const rows=users.filter(u=>(u.devices||[]).length>0).flatMap((u,ui)=>{
    const token=esc(u.userToken||'');const devs=u.devices||[];const pushOn=(u.pushEnabled??u.enabled)!==false;const barkOn=u.barkEnabled!==false;
    const userCell=`<td rowspan="${Math.max(1,devs.length)}"><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div><div style="margin-top:5px"><span class="tag ${pushOn?'g':'r'}">${pushOn?'推送权限开':'推送权限关'}</span> <span class="tag ${barkOn?'gray':'r'}">Bark ${barkOn?'开':'关'}</span> <span class="tag a">${roleName(u.role)}</span></div></td>`;
    if(!devs.length)return [`<tr>${userCell}<td colspan="3" class="muted">未绑定 Bark 设备</td><td><button class="row-btn danger" onclick="removeBarkUser('${token}')">移除用户</button></td></tr>`];
    return devs.map((dv,di)=>{
      const last=dv.lastOkAt?new Date(dv.lastOkAt*1000).toLocaleString():'—';
      const err=dv.lastError?`<div class="subtitle" style="color:var(--red)">${esc(dv.lastError)}</div>`:'';
      return `<tr>${di===0?userCell:''}<td><div class="device-name">${esc(dv.name||'未命名设备')}</div><div class="subtitle">${esc(dv.platform||'—')} · ${esc(dv.deviceId||'')}</div></td>
        <td><label class="chk" style="padding:3px 7px;margin:0;font-weight:600" title="${pushOn?'关闭后这台设备的全部推送停止':'用户推送权限已关闭，本设备暂不投递'}"><input type="checkbox" ${dv.enabled?'checked':''} onchange="toggleBarkDevice(${ui},${di},this.checked)">${pushOn?(dv.enabled?'设备开':'设备关'):'权限关'}</label>${dv.keyMasked?`<div class="subtitle">${esc(dv.keyMasked)}</div>`:''}</td>
        <td>${esc(last)}${err}</td>
        <td><div class="row-actions"><button class="row-btn" onclick="pushDeviceSettings(${ui},${di})">设备设置</button><button class="row-btn danger" onclick="removeBarkDevice('${token}','${esc(dv.deviceId||'')}')">移除</button>${di===0?`<button class="row-btn danger" onclick="removeBarkUser('${token}')">全部</button>`:''}</div></td></tr>`;
    });
  }).join('');
  $('bark-users').querySelector('tbody').innerHTML=rows||'<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-bell"/></svg><div>暂无 Bark 接入用户</div></div></td></tr>';
}
function renderWechatUsers(users){
  const rows=users.filter(u=>u.wechat&&(u.wechat.configured||u.wechat.enabled)).map(u=>{
    const w=u.wechat||{},token=esc(u.userToken||'');
    const providers=(w.providers||[]).filter(p=>p.enabled).map(p=>p.name).join('、')||'—';
    const st=w.lastError?`<span class="tag r">失败</span><div class="subtitle" style="color:var(--red)">${esc(w.lastError)}</div>`:(w.lastOkAt?`<span class="tag g">已测试</span><div class="subtitle">${esc(w.lastOkAt)}</div>`:(w.configured?'<span class="tag a">待测试</span>':'<span class="tag gray">未配置</span>'));
    return `<tr><td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td><td><span class="tag ${w.enabled?'g':'gray'}">${w.enabled?'开':'关'}</span></td><td>${esc(providers)}</td><td>${st}</td><td><button class="row-btn danger" onclick="removeWechatUser('${token}')">移除接入</button></td></tr>`;
  }).join('');
  $('wechat-users').querySelector('tbody').innerHTML=rows||'<tr><td colspan="5"><div class="empty"><svg class="ico"><use href="#i-message"/></svg><div>暂无微信公众号接入用户（用户在 App 配置后显示）</div></div></td></tr>';
}
async function testBarkAdmin(){
  const d=await api('/admin/api/push/bark/test',{method:'POST',body:JSON.stringify({})});
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  toast(d.ok?`BARK 测试已发管理员：${who||'—'}（${d.sent||0}/${d.total||0}）`:(d.message||d.error||d.reason||'发送失败'),!d.ok);loadPush();
}
async function testWechatAdmin(){
  const d=await api('/admin/api/push/wechat/test',{method:'POST',body:JSON.stringify({})});
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  toast(d.ok?`微信公众号测试已发管理员：${who||'—'}`:(d.message||d.error||'发送失败'),!d.ok);loadPush();
}
async function removeBarkDevice(token,deviceId){
  if(!await uiConfirm('移除这台 Bark 设备？',{okText:'移除'}))return;
  const d=await api('/admin/api/push/bark/devices/remove',{method:'POST',body:JSON.stringify({userToken:token,deviceId})});
  if(d.ok){toast('已移除设备');loadPush()}else toast(d.error||'移除失败',true);
}
async function removeBarkUser(token){
  if(!await uiConfirm('移除该用户的全部 Bark 设备？\n\n微信/企微不受影响。',{okText:'移除全部'}))return;
  const d=await api('/admin/api/push/bark/users/remove',{method:'POST',body:JSON.stringify({userToken:token})});
  if(d.ok){toast('已移除全部 Bark 设备');loadPush()}else toast(d.error||'移除失败',true);
}
async function removeWechatUser(token){
  if(!await uiConfirm('移除该用户的微信公众号接入？\n\nBark/企微不受影响。',{okText:'移除接入'}))return;
  const d=await api('/admin/api/push/wechat/users/'+encodeURIComponent(token)+'/remove',{method:'POST'});
  if(d.ok){toast('已移除微信公众号接入');loadPush()}else toast(d.error||'移除失败',true);
}

/* ---------- 企业微信 ---------- */
const WECOM_MODULES=[['meter','电表告警'],['house','房源动态'],['todo','待办提醒'],['business','经营提醒']];
function wecomModuleName(k){const x=WECOM_MODULES.find(y=>y[0]===k);return x?x[1]:k}
function wecomChkBoxes(prefix,values){return WECOM_MODULES.map(([k,name])=>`<label class="chk"><input type="checkbox" id="${prefix}-${k}" ${values&&values[k]!==false?'checked':''}>${name}</label>`).join('')}
function readWeComChecks(prefix){const out={};WECOM_MODULES.forEach(([k])=>{const el=$(prefix+'-'+k);if(el)out[k]=el.checked});return out}
async function loadWeCom(){
  let d;try{d=await api('/admin/api/push/wecom')}catch(e){$('wecom-status').innerHTML='<span class="muted">读取失败：'+esc(e.message||e)+'</span>';return}
  STATE.wecom=d;
  if(!d.ok){$('wecom-status').innerHTML='<span class="muted">读取失败：'+esc(d.error||'未知错误')+'</span>';return}
  const s=d.settings||{},r=d.relay||{};
  $('wecom-enabled').checked=!!s.enabled;$('wecom-relay-url').value=s.relayUrl||'';
  $('wecom-corpid').value='';$('wecom-corpid').placeholder=r.corpid_set?('已保存：'+(r.corpid||'****')):'企业ID';
  $('wecom-agentid').value=r.agentid||'';$('wecom-touser').value=r.touser||'';$('wecom-secret').value='';
  const relayTag=r.ok?`<span class="tag ${r.configured?'g':'a'}">${r.configured?'中继已配置':'中继未配置'}</span>`:`<span class="tag r">中继读取失败</span><span class="muted">${esc(r.message||r.error||'')}</span>`;
  $('wecom-status').innerHTML=`<div class="row" style="gap:8px"><span class="tag ${s.enabled?'g':'r'}">通道${s.enabled?'开启':'关闭'}</span>${relayTag}<span class="tag gray">AgentId ${esc(r.agentid||'—')}</span><span class="tag ${s.followQrAvailable?'g':'gray'}">关注码${s.followQrAvailable?'已上传':'未上传'}</span><span class="muted">默认接收人：${esc(r.touser||'未设置')}</span></div><div class="subtitle" style="margin-top:6px">中继地址：${esc(s.relayUrl||'—')}${r.public_url?' · 公网入口：'+esc(r.public_url):''}</div>`;
  renderWeComUsers(d.users||[]);loadWeComQR();
}
async function loadWeComQR(){
  const host=$('wecom-qr-preview');if(!host)return;
  const q=await api('/admin/api/push/wecom/qr');
  if(!q.ok){host.innerHTML='<span class="muted">还没有上传关注码；上传后 App 接入成功会自动弹出。</span>';$('wecom-qr-info').textContent='';return}
  const src=q.data||q.url||'';
  host.innerHTML=src?`<img src="${esc(src)}" alt="微信关注码"><span class="subtitle">${esc(q.updatedAt||'')}</span>`:'<span class="muted">关注码为空</span>';
  $('wecom-qr-info').textContent=q.updatedAt?('更新于 '+q.updatedAt):'';
}
function renderWeComUsers(users){
  $('wecom-users').querySelector('tbody').innerHTML=users.map((u,i)=>{
    const mods=WECOM_MODULES.map(([k,name])=>`<span class="tag ${u.modules&&u.modules[k]!==false?'g':'gray'}">${name}${u.modules&&u.modules[k]!==false?'✓':'✕'}</span>`).join(' ');
    const pushOn=u.pushEnabled!==false;
    const st=u.lastError?`<span class="tag r">失败</span><div class="subtitle">${esc(u.lastError)}</div>`:(u.lastOkAt?`<span class="tag g">已联通</span><div class="subtitle">${esc(u.lastOkAt)}</div>`:(u.userId?'<span class="tag a">待测试</span>':'<span class="tag gray">未接入</span>'));
    return `<tr><td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td><td>${u.userId?`<code>${esc(u.userId)}</code>`:'<span class="muted">未填写</span>'}</td><td><label class="chk" style="padding:3px 7px;margin:0;font-weight:600" title="${pushOn?'关闭后该用户的企业微信推送停止':'用户推送权限已关闭，本通道暂不投递'}"><input type="checkbox" ${u.enabled?'checked':''} onchange="toggleWeComUser('${esc(u.userToken)}',this.checked)">${pushOn?(u.enabled?'开':'关'):'权限关'}</label></td><td>${mods}</td><td>${st}</td><td><div class="row-actions"><button class="row-btn" onclick="wecomUserSettings(${i})">设置</button><button class="row-btn danger" onclick="removeWeComUser('${esc(u.userToken)}')">移除</button></div></td></tr>`;
  }).join('')||'<tr><td colspan="6"><div class="empty"><svg class="ico"><use href="#i-building"/></svg><div>暂无接入用户</div></div></td></tr>';
}
async function toggleWeComUser(token,checked){
  const list=(STATE.wecom&&STATE.wecom.users)||[];
  const u=list.find(x=>String(x.userToken)===String(token));
  if(!u){loadWeCom();return}
  const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(token),{method:'POST',body:JSON.stringify({userId:u.userId||'',enabled:!!checked,modules:u.modules||{}})});
  if(r.ok){toast(checked?'企业微信推送已开启':'企业微信推送已关闭');loadWeCom();loadPush()}
  else{toast('失败：'+(r.message||r.error||'未知错误'),true);loadWeCom()}
}
function wecomUserSettings(i){
  const u=(STATE.wecom&&STATE.wecom.users||[])[i];if(!u)return;
  openModal(`<h3>${esc(u.username||'未命名')} · 企业微信接入</h3>
    <div class="field"><label>企业微信 UserID</label><input id="wu-userid" value="${esc(u.userId||'')}" placeholder="企业微信通讯录里的成员账号"></div>
    <div class="field"><label>通道开关</label><label class="chk"><input type="checkbox" id="wu-enabled" ${u.enabled?'checked':''}> 开启企业微信推送</label></div>
    <div class="field"><label>接收板块</label>${wecomChkBoxes('wu-mod',u.modules)}</div>
    ${u.pushEnabled===false?'<p class="subtitle" style="color:var(--red)">该用户的推送权限已关闭：企业微信通道即使开启也不会投递，请先到「用户与权限」开启推送权限。</p>':''}
    <p class="subtitle">保存后请在通道顶部点「测试（仅管理员）」；后台测试不会发给普通用户。</p>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(u.userToken),{method:'POST',body:JSON.stringify({userId:$('wu-userid').value.trim(),enabled:$('wu-enabled').checked,modules:readWeComChecks('wu-mod')})});
      closeModal();if(r.ok){toast('企业微信接入已保存');loadWeCom();loadPush()}else toast('失败：'+(r.message||r.error||'未知错误'),true);
    });
}
async function saveWeCom(){
  const relay={corpid:$('wecom-corpid').value.trim(),agentid:$('wecom-agentid').value.trim(),secret:$('wecom-secret').value.trim(),touser:$('wecom-touser').value.trim()};
  const body={enabled:$('wecom-enabled').checked,relayUrl:$('wecom-relay-url').value.trim()};
  if(Object.values(relay).some(v=>v))body.relay=relay;
  const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify(body)});
  if(r.ok){toast('企业微信配置已保存');loadWeCom()}else toast('保存失败：'+(r.message||r.error||'未知错误'),true);
}
async function testWeCom(){
  $('wecom-test-result').textContent='发送中…';
  const r=await api('/admin/api/push/wecom/test',{method:'POST',body:JSON.stringify({})});
  const who=(r.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  $('wecom-test-result').textContent=r.ok?`已发管理员：${who||'—'}`:(r.message||r.error||'发送失败');
  loadWeCom();
}
async function removeWeComUser(token){
  if(!await uiConfirm('移除该用户的企业微信接入？\n\nBark/微信不受影响。',{okText:'移除接入'}))return;
  const r=await api('/admin/api/push/wecom/users/'+encodeURIComponent(token)+'/remove',{method:'POST'});
  if(r.ok){toast('已移除企业微信接入');loadWeCom();loadPush()}else toast(r.error||'移除失败',true);
}
function readImageAsDataURL(file,maxSide,cb){
  const img=new Image(),reader=new FileReader();
  reader.onload=()=>{img.onload=()=>{
    let w=img.width,h=img.height;const scale=Math.min(1,maxSide/Math.max(w,h));w=Math.round(w*scale);h=Math.round(h*scale);
    const c=document.createElement('canvas');c.width=w;c.height=h;c.getContext('2d').drawImage(img,0,0,w,h);cb(c.toDataURL('image/png'));
  };img.src=reader.result};reader.readAsDataURL(file);
}
async function uploadWeComQR(){
  const f=$('wecom-qr-file').files[0];
  if(!f){toast('先选择二维码图片');return}
  if(!f.type.startsWith('image/')){toast('请选择图片文件',true);return}
  readImageAsDataURL(f,800,async data=>{
    const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify({followQrData:data})});
    if(r.ok){toast('关注码已上传');loadWeCom()}else toast('上传失败：'+(r.message||r.error||'未知错误'),true);
  });
}
async function clearWeComQR(){
  if(!await uiConfirm('清除已上传的微信关注码？',{okText:'清除'}))return;
  const r=await api('/admin/api/push/wecom',{method:'POST',body:JSON.stringify({followQrData:''})});
  if(r.ok){toast('已清除');loadWeCom()}else toast('清除失败：'+(r.message||r.error||'未知错误'),true);
}
$('wecom-refresh').onclick=loadWeCom;
$('wecom-save').onclick=saveWeCom;
$('wecom-test').onclick=testWeCom;
$('wecom-qr-upload').onclick=uploadWeComQR;
$('wecom-qr-clear').onclick=clearWeComQR;
$('push-refresh').onclick=loadPush;
$('push-settings-save').onclick=savePushSettings;
$('push-send').onclick=sendAdminNotice;
$('push-send-user').onchange=fillSendDevices;

/* ---------- 用户推送设置 ---------- */
function pushUserSettings(ui){
  const u=STATE.push.users[ui];if(!u)return;
  const pushEnabled=u.pushEnabled??u.enabled;
  const wechatState=u.wechat?.configured?`已配置${u.wechat?.enabled?' · 开':' · 关'}`:'未配置';
  const wecomState=u.wecom?.userId?`已绑定${u.wecom?.enabled?' · 开':' · 关'}`:'未绑定';
  openModal(`<h3>${esc(u.username||'未命名用户')} · 推送权限</h3>
    <div class="field"><label>该用户是否有推送权限</label><select id="pu-enabled"><option value="1" ${pushEnabled?'selected':''}>开启</option><option value="0" ${!pushEnabled?'selected':''}>关闭</option></select></div>
    <p class="subtitle">关闭后，该用户在 Bark、微信公众号、企业微信三个通道全部断开，推送中心不再向其投递任何消息；重新开启后按各通道自己的开关恢复。默认开启。</p>
    <div class="field"><label>Bark 板块开关（仅影响 Bark）</label>${chkBoxes('pu-mod',u.modules,u.houseAccess?[]:['house'])}</div>
    <p class="subtitle">Bark 的板块开关只影响 Bark；微信、企微的板块开关在「推送通道」里分别设置。</p>
    <div class="hint-box">当前通道：Bark ${u.bark?.enabled===false?'已关闭':(u.bark?.configured?'已配置':'未配置')} · 微信 ${esc(wechatState)} · 企微 ${esc(wecomState)}。<br>用户推送权限关闭时，三个通道都会停止；Bark 总开关在 App「远程推送」里控制。</div>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/prefs`,{method:'POST',body:JSON.stringify({enabled:$('pu-enabled').value==='1',modules:readChecks('pu-mod')})});
      closeModal();if(r.ok){toast('推送权限已保存');loadPush()}else toast('失败：'+(r.detail||r.error),true);
    });
}
function pushUserSettingsById(i){pushUserSettings(i)}
async function toggleBarkDevice(ui,di,checked){
  const u=STATE.push.users[ui],dv=u.devices[di];
  if(!checked&&!await uiConfirm(`关闭设备「${dv.name||dv.deviceId}」的全部推送？`,{okText:'关闭设备'})){loadPush();return}
  const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}`,{method:'POST',body:JSON.stringify({enabled:checked})});
  if(r.ok){toast(checked?'设备推送已开启':'设备推送已关闭');loadPush()}else{toast('失败：'+(r.detail||r.error||'未知错误'),true);loadPush()}
}
function pushDeviceSettings(ui,di){
  const u=STATE.push.users[ui],dv=u.devices[di];if(!dv)return;
  openModal(`<h3>${esc(dv.name||'接收设备')} · 订阅板块</h3>
    <div class="field"><label>设备名称</label><input id="pd-name" value="${esc(dv.name||'')}"></div>
    <div class="field"><label>设备总开关</label><select id="pd-enabled"><option value="1" ${dv.enabled?'selected':''}>开启</option><option value="0" ${!dv.enabled?'selected':''}>关闭</option></select></div>
    <div class="field"><label>这台设备接收哪些板块</label>${chkBoxes('pd-mod',dv.modules,u.houseAccess?[]:['house'])}</div>
    <p class="subtitle">只影响当前设备；房源板块接入关闭时，房源选项不可用。</p>
    <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn danger ghost" onclick="pushRemoveDevice(${ui},${di})">移除设备</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}`,{method:'POST',body:JSON.stringify({enabled:$('pd-enabled').value==='1',name:$('pd-name').value,modules:readChecks('pd-mod')})});
      closeModal();if(r.ok){toast('设备设置已保存');loadPush()}else toast('失败：'+(r.detail||r.error),true);
    });
}
async function pushRemoveDevice(ui,di){
  const u=STATE.push.users[ui],dv=u.devices[di];
  if(!await uiConfirm(`确认移除设备 ${dv.name||dv.deviceId}？`,{okText:'移除设备'}))return;
  const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/devices/${encodeURIComponent(dv.deviceId)}/remove`,{method:'POST'});
  closeModal();if(r.ok){toast('设备已移除');loadPush()}else toast('失败：'+(r.detail||r.error),true);
}

/* ---------- 发送通知 ---------- */
function openSendDrawer(mode='single'){
  $('send-modal').classList.add('on');
  switchSendMode(mode);
  if(!STATE.push)loadPush();else fillSendUsers();
  loadTarget();
}
function closeSendDrawer(){$('send-modal').classList.remove('on')}
function switchSendMode(mode){
  document.querySelectorAll('#push-send-mode button').forEach(b=>b.classList.toggle('on',b.dataset.mode===mode));
  $('send-single').classList.toggle('hidden',mode!=='single');
  $('send-batch').classList.toggle('hidden',mode!=='batch');
}
document.querySelectorAll('#push-send-mode button').forEach(b=>b.onclick=()=>switchSendMode(b.dataset.mode));
$('push-send-open').onclick=()=>openSendDrawer('single');
$('send-modal').addEventListener('click',e=>{if(e.target.id==='send-modal')closeSendDrawer()});
function fillSendUsers(){
  const users=(STATE.push&&STATE.push.users)||[];
  const el=$('push-send-user');if(!el)return;
  el.innerHTML=users.map(u=>`<option value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked||u.userToken.slice(0,12))}</option>`).join('');
  fillSendDevices();
}
function fillSendDevices(){
  const users=(STATE.push&&STATE.push.users)||[];
  const u=users.find(x=>x.userToken===$('push-send-user').value);
  $('push-send-device').innerHTML='<option value="">全部设备</option>'+(u?(u.devices||[]).map(d=>`<option value="${esc(d.deviceId)}">${esc(d.name||d.deviceId)}</option>`).join(''):'');
}
async function savePushSettings(){
  const d=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({icon:$('push-icon').value.trim()})});
  if(d.ok){toast('Bark 自定义图标已保存');loadPushSettings()}else toast(d.error||'保存失败',true);
}
async function sendAdminNotice(){
  const token=$('push-send-user').value,dev=$('push-send-device').value;
  const channels=readChannelChecks('push-send-ch');
  if(!channels.length){toast('至少勾选一个推送通道',true);return}
  const d=await api('/admin/api/push/send',{method:'POST',body:JSON.stringify({userToken:token,deviceIds:dev?[dev]:[],channels,title:$('push-send-title').value,body:$('push-send-body').value})});
  if(d.ok){toast(`已发送：Bark ${d.sent||0}/${d.total||0} 台设备${d.wechatOk?'，微信已发':''}${d.wecom&&d.wecom.ok?'，企微已发':''}`)}else toast(d.error||d.reason||'发送失败',true);
}
async function sendTargetCustom(){
  const tokens=[];(STATE.push?.users||[]).forEach((u,i)=>{const el=$('custom-user-'+i);if(el&&el.checked)tokens.push(u.userToken)});
  if(!tokens.length){toast('先勾选接收用户',true);return}
  const channels=readChannelChecks('target-custom-ch');
  if(!channels.length){toast('至少勾选一个推送通道',true);return}
  const title=$('target-custom-title').value.trim(),body=$('target-custom-body').value.trim();
  if(!title&&!body){toast('标题和正文至少填一项',true);return}
  let ok=0,devices=0,fail=0;
  for(const token of tokens){
    const d=await api('/admin/api/push/send',{method:'POST',body:JSON.stringify({userToken:token,deviceIds:[],channels,title,body})});
    if(d.ok){ok++;devices+=Number(d.sent||0)}else fail++;
  }
  const txt=`成功 ${ok}/${tokens.length} 人，送达 ${devices} 台设备${fail?`，失败 ${fail} 人`:''}`;
  $('target-custom-status').textContent=txt;toast(txt,!!fail);
}
$('target-custom-send').onclick=sendTargetCustom;
async function loadTarget(){
  let d;
  try{d=await api('/admin/api/push/overview')}catch(e){return}
  if(!d.ok)return;
  STATE.push=d;
  const users=d.users||[];
  $('backup-recipients').innerHTML=users.map((u,i)=>`<label class="chk"><input type="checkbox" id="backup-user-${i}" value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked)} · ${roleName(u.role)}</label>`).join('')||'<span class="muted">暂无用户</span>';
  $('target-custom-users').innerHTML=users.map((u,i)=>`<label class="chk"><input type="checkbox" id="custom-user-${i}" value="${esc(u.userToken)}">${esc(u.username||u.tokenMasked)} · ${roleName(u.role)}</label>`).join('')||'<span class="muted">暂无用户</span>';
  await loadBackupNotify();
}

/* ---------- 通知模板 ---------- */
const TPL_MODULES={system:'tpl-system',meter:'tpl-meter',house:'tpl-house',business:'tpl-business',todo:'tpl-todo'};
const TPL_TITLES={system:'系统通知',meter:'电表通知',house:'房源通知',business:'经营通知',todo:'待办通知'};
async function loadPushSettings(){
  try{
    const d=await api('/admin/api/push/settings');STATE.pushSettings=d;
    const icon=$('push-icon');if(icon)icon.value=(d.settings&&d.settings.icon)||'';
    renderAllTemplates();fillSendUsers();
  }catch(e){}
}
function renderAllTemplates(){Object.keys(TPL_MODULES).forEach(renderModuleTemplates)}
function renderModuleTemplates(module){
  const host=$(TPL_MODULES[module]);if(!host)return;
  const mod=(STATE.pushSettings&&STATE.pushSettings.modules||[]).find(m=>m.module===module);
  if(!mod||!mod.events.length){host.innerHTML='<p class="muted">这个板块还没有可编辑的事件</p>';return}
  const ch=host.dataset.ch||'bark';
  const rows=mod.events.map(e=>{
    const t=(e.channels||{})[ch]||{};const docMap={};
    (e.placeholderDocs||[]).forEach(d=>{if(d&&d.key)docMap[d.key]=d.desc||''});
    const ph=(e.placeholders||[]).map(x=>`<div class="ph-item"><code>${esc(x)}</code>${docMap[x]?`<span>${esc(docMap[x])}</span>`:''}</div>`).join('');
    return `<div class="tpl-row no-group" data-key="${esc(e.key)}">
      <div><div class="ev-name">${esc(e.name)}</div><div class="ph"><div class="ph-h">可用占位符</div>${ph}</div></div>
      <div><div class="lbl">标题</div><input class="tpl-title" placeholder="{title}" value="${esc(t.title||'')}"></div>
      <div><div class="lbl">正文</div><textarea class="tpl-body" placeholder="{body}">${esc(t.body||'')}</textarea></div>
      <div class="tpl-act"><button class="btn ghost sm tpl-test" data-key="${esc(e.key)}">测试这条</button></div></div>`;
  }).join('');
  host.innerHTML=`<div class="tpl-box"><div class="tpl-head"><span class="tpl-tip">按事件单独配置</span><div class="ch-switch"><button data-ch="bark" class="${ch==='bark'?'on':''}">BARK</button><button data-ch="wechat" class="${ch==='wechat'?'on':''}">微信公众号</button><button data-ch="wecom" class="${ch==='wecom'?'on':''}">企业微信</button></div></div>${rows}<div class="tpl-actions"><button class="btn primary save-tpl">保存本板块文案</button><span class="tpl-tip">保存后立即生效</span></div></div>`;
  host.querySelectorAll('.ch-switch button').forEach(b=>b.onclick=()=>{host.dataset.ch=b.dataset.ch;renderModuleTemplates(module)});
  host.querySelector('.save-tpl').onclick=()=>saveModuleTemplates(module);
  host.querySelectorAll('.tpl-test').forEach(btn=>btn.onclick=()=>testTemplateRow(module,btn.dataset.key,ch,btn));
}
async function testTemplateRow(module,key,channel,btn){
  const row=btn.closest('.tpl-row');const title=row.querySelector('.tpl-title').value.trim();const body=row.querySelector('.tpl-body').value.trim();
  const saved=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({channels:{[channel]:{[key]:{title,body}}}})});
  if(!saved.ok){toast('保存失败：'+(saved.error||'未知错误'),true);return}
  btn.disabled=true;const old=btn.textContent;btn.textContent='发送中…';
  const d=await api('/admin/api/push/template/test',{method:'POST',body:JSON.stringify({key,channel})});
  btn.disabled=false;btn.textContent=old;
  const who=(d.recipients||[]).map(x=>x.username||x.tokenMasked).join('、');
  const tpl=d.templateApplied?`｜已套用 ${d.templateKey}`:`｜默认文案 ${d.templateKey||''}`;
  toast(d.ok?`模板测试已发管理员：${who||'—'}${tpl}`:(d.message||d.error||d.reason||'发送失败'),!d.ok);
}
async function saveModuleTemplates(module){
  const host=$(TPL_MODULES[module]);if(!host)return;
  const ch=host.dataset.ch||'bark';const templates={};
  host.querySelectorAll('.tpl-row[data-key]').forEach(row=>{templates[row.dataset.key]={title:row.querySelector('.tpl-title').value.trim(),body:row.querySelector('.tpl-body').value.trim()}});
  const d=await api('/admin/api/push/settings',{method:'POST',body:JSON.stringify({channels:{[ch]:templates}})});
  if(d.ok){toast('文案已保存');loadPushSettings()}else toast(d.error||'保存失败',true);
}
function switchNotifyTab(module){
  document.querySelectorAll('#notify-tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tpl===module));
  Object.entries(TPL_MODULES).forEach(([k,id])=>$(id)?.classList.toggle('hidden',k!==module));
}
document.querySelectorAll('#notify-tabs button').forEach(b=>b.onclick=()=>switchNotifyTab(b.dataset.tpl));
$('notify-refresh').onclick=loadPushSettings;
