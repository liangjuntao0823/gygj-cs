/* ============================================================
   电表值守 / 服务器 / 审计日志
   ============================================================ */
async function loadMeter(){
  try{
    const [d,c]=await Promise.all([api('/admin/api/meter/tenants'),api('/admin/api/meter/code')]);
    STATE.meterTenants=d.tenants||[];
    const s=d.summary||{};
    STATE.meterSummary=s;
    $('meter-summary').innerHTML=`
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">接入账户</span><span class="kpi-icon"><svg class="ico"><use href="#i-users"/></svg></span></div><div class="kpi-value"><b>${s.tenants||0}</b><small>个</small></div><div class="kpi-sub"><span>${s.active||0} 正常</span><span class="sep"></span><span>${s.paused||0} 暂停</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">电表总数</span><span class="kpi-icon green"><svg class="ico"><use href="#i-gauge"/></svg></span></div><div class="kpi-value"><b>${s.meters||0}</b><small>块</small></div><div class="kpi-sub"><span>低电量自动预警</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送正常</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-wifi"/></svg></span></div><div class="kpi-value"><b>${s.pushOk||0}</b><small>/ ${s.tenants||0}</small></div><div class="kpi-sub"><span>任一通道可用即正常</span></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送异常</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-alert-triangle"/></svg></span></div><div class="kpi-value"><b>${s.pushBad||0}</b><small>个</small></div><div class="kpi-sub"><span>${s.pushBad?'需要检查通道配置':'暂无异常'}</span></div></div>`;
    $('meter-push-summary').textContent=`${s.pushOk||0}/${s.tenants||0} 推送正常`;
    $('meter-push-summary').className='chip '+(s.pushBad?'red':'green');
    setNavCount('nav-meter-count',s.meters);
    renderEnrollCode(c);
    const rows=STATE.meterTenants.map((t,i)=>{
      const h=t.hub||{};
      const pushTag=!h.bound?'<span class="tag gray">未绑定</span>':h.pushOk?'<span class="tag g">正常</span>':'<span class="tag r">异常</span>';
      const poll=t.settings.pollMode==='fixed'?`每天 ${t.settings.fixedPollTime||'08:00'}`:`${Math.round((t.settings.pollIntervalSeconds||3600)/60)} 分钟`;
      const low=(t.meters||[]).filter(m=>m.low).length;
      return `<tr>
        <td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((h.username||t.device||'?').slice(-1))}</span><span class="room-txt"><b>${esc(h.username||'—')}</b><span>${esc(h.notifyToken||'')}</span></span></div></td>
        <td>${esc(cleanDevice(t.device,t.hub?.username))}<div class="subtitle">${t.enabled?'正常':'暂停'}</div></td>
        <td>${t.enabled?'<span class="chip green"><span class="dot"></span>正常</span>':'<span class="chip gray"><span class="dot"></span>暂停</span>'}</td>
        <td>${t.settings.lowThreshold} 度<div class="subtitle">${esc(poll)}</div></td>
        <td>${(t.meters||[]).length} 块${low?`<div class="subtitle" style="color:var(--red)">${low} 块低电量</div>`:''}</td>
        <td>${pushTag}</td>
        <td class="muted">${esc(t.state?.lastError||(h.devices&&h.devices[0]?h.devices[0].lastError:'')||'—')}</td>
        <td><div class="row-actions"><button class="row-btn" onclick="meterDetail(${i})">详情</button><button class="row-btn" onclick="meterToggle(${i})">${t.enabled?'暂停':'开启'}</button></div></td>
      </tr>`;
    }).join('');
    $('meter-table').querySelector('tbody').innerHTML=rows||'<tr><td colspan="8"><div class="empty"><svg class="ico"><use href="#i-gauge"/></svg><div>还没有接入账户</div></div></td></tr>';
  }catch(e){toast('电表读取失败：'+e.message,true)}
}
function meterDetail(i){
  const t=STATE.meterTenants[i];if(!t)return;
  const poll=t.settings.pollMode==='fixed'?`每天 ${t.settings.fixedPollTime||'08:00'}`:`${Math.round((t.settings.pollIntervalSeconds||3600)/60)} 分钟`;
  const rows=(t.meters||[]).map(m=>{
    const source=m.roomSource==='auto'?'自动识别':(m.roomSource==='manual'?'手动备注':'未识别');
    return `<tr>
      <td><input class="meter-room-input" data-uid="${esc(m.uid)}" value="${esc(m.roomManual||'')}" placeholder="${esc(m.roomAuto||'自动识别')}" style="width:118px;height:30px;font-size:11px"><div class="subtitle">${esc(source)}${m.roomAuto?`：${esc(m.roomAuto)}`:''}</div></td>
      <td>${esc(m.uid)}</td><td>${m.shengyu} 度</td><td>${m.leiji}</td><td>${esc(m.zhuangtai||'—')}</td>
      <td>${esc(m.lastReadAt||'—')}</td><td>${m.low?'<span class="tag r">低电量</span>':'<span class="tag g">正常</span>'}</td>
      <td><button class="row-btn" onclick="saveMeterRoom('${esc(t.token)}','${esc(m.uid)}',this)">保存房号</button></td></tr>`;
  }).join('');
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>账户 ${esc(t.hub?.username||t.device||t.token)} 电表明细</h3>
    <p class="subtitle" style="margin-bottom:10px">轮询：${esc(poll)} · 阈值：${t.settings.lowThreshold} 度 · 电表 ${(t.meters||[]).length} 块</p>
    <div class="table-wrap"><table><thead><tr><th>房号（可修改）</th><th>UID</th><th>剩余</th><th>累计</th><th>状态</th><th>最后抄表时间</th><th>判定</th><th>操作</th></tr></thead><tbody>${rows||'<tr><td colspan="8"><div class="empty">无电表</div></td></tr>'}</tbody></table></div>
    <div class="row" style="margin-top:12px"><button class="btn ghost" onclick="closeModal()">关闭</button></div>`,null,true);
}
async function saveMeterRoom(token,uid,btn){
  const tr=btn.closest('tr');const inp=tr?tr.querySelector('.meter-room-input'):null;
  const room=inp?inp.value:'';
  const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(token)}/meters/${encodeURIComponent(uid)}/room`,{method:'POST',body:JSON.stringify({room})});
  if(!r.ok){toast('保存失败：'+(r.error||'未知错误'),true);return}
  if(inp){inp.value=r.roomManual||'';inp.placeholder=r.roomAuto||'自动识别'}
  toast(`已保存：${r.room||'自动识别'}`);
}
function meterToggle(i){
  const t=STATE.meterTenants[i];if(!t)return;
  openModal(`<h3>${t.enabled?'暂停':'开启'}值守</h3><p>账户：${esc(t.hub?.username||t.device||t.token)}</p>${notifyPicker('self')}
    <div class="row"><button class="btn primary" id="m-ok">确认</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
    async()=>{
      const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}/enabled`,{method:'POST',body:JSON.stringify({enabled:!t.enabled,notifyScope:pickScope(),notifyUser:t.hub?.notifyToken})});
      closeModal();if(r.ok){toast(t.enabled?'已暂停值守':'已开启值守');loadMeter()}else toast('失败：'+r.error,true);
    });
}
$('meter-refresh').onclick=loadMeter;
$('meter-export').onclick=()=>{location.href='/admin/api/meter/export'};
$('meter-rotate').onclick=async()=>{
  if(!await uiConfirm('立即轮换接入码？旧码即刻失效。',{okText:'立即轮换'}))return;
  await api('/admin/api/meter/code/rotate',{method:'POST'});toast('接入码已轮换');loadEnrollCode();
};

/* ---------- 服务器 ---------- */
async function loadSys(){
  try{
    const [o,s,a]=await Promise.all([api('/admin/api/sys/overview'),api('/admin/api/sys/services'),api('/admin/api/sys/audit')]);
    const ov=o.overview||{};
    $('sys-stats').innerHTML=`
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">CPU</span><span class="kpi-icon"><svg class="ico"><use href="#i-activity"/></svg></span></div><div class="kpi-value"><b>${ov.cpuPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${ov.cpuCores||'—'} 核</span></div><div class="kpi-foot"><i class="blue" style="width:${Math.min(100,ov.cpuPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">内存</span><span class="kpi-icon green"><svg class="ico"><use href="#i-database"/></svg></span></div><div class="kpi-value"><b>${ov.memPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtMB(ov.memUsed)} / ${fmtMB(ov.memTotal)}</span></div><div class="kpi-foot"><i class="green" style="width:${Math.min(100,ov.memPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">磁盘</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-server"/></svg></span></div><div class="kpi-value"><b>${ov.diskPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtGB(ov.diskUsed)} / ${fmtGB(ov.diskTotal)}</span></div><div class="kpi-foot"><i class="amber" style="width:${Math.min(100,ov.diskPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">网络</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-wifi"/></svg></span></div><div class="kpi-value"><b>${(Number(ov.netRxBps||0)/1024).toFixed(1)}</b><small>KB/s ↓</small></div><div class="kpi-sub"><span>${(Number(ov.netTxBps||0)/1024).toFixed(1)} KB/s ↑</span></div></div>`;
    $('sys-svc').querySelector('tbody').innerHTML=(s.services||[]).map(x=>`
      <tr><td>${esc(x.display)}<div class="subtitle">${esc(x.desc||'')}</div></td>
      <td><span class="tag ${x.active==='active'?'g':'r'}">${{active:'运行中',inactive:'已停止',dead:'已停止',failed:'异常',unknown:'未知'}[x.active]||x.active}</span></td>
      <td>${{running:'运行中',dead:'已停止',waiting:'等待中',exited:'已退出',failed:'异常',stopped:'已停止'}[x.subState]||x.subState||'—'}</td><td>${x.pid||'—'}</td><td>${x.memoryKb?Math.round(x.memoryKb/1024)+' MB':'—'}</td>
      <td>${x.canControl?`<div class="row-actions"><button class="row-btn" onclick="sysCtrl('${x.unit}','start')">启动</button><button class="row-btn" onclick="sysCtrl('${x.unit}','restart')">重启</button><button class="row-btn danger" onclick="sysCtrl('${x.unit}','stop')">停止</button></div>`:'<span class="muted">只读</span>'}</td></tr>`).join('')||'<tr><td colspan="6"><div class="empty">暂无服务</div></td></tr>';
    STATE.audit=a.audit||[];
    renderAudit();
  }catch(e){toast('服务器信息读取失败：'+e.message,true)}
}
function renderAudit(){
  const q=(STATE.auditQuery||'').toLowerCase();
  const rows=(STATE.audit||[]).filter(x=>!q||`${x.ts||''} ${x.actor||''} ${x.action||''} ${x.target||''} ${x.detail||''}`.toLowerCase().includes(q));
  $('sys-audit').querySelector('tbody').innerHTML=rows.map(x=>`<tr><td>${esc(x.ts)}</td><td>${esc(x.actor)}</td><td>${{start:'启动',restart:'重启',stop:'停止',update:'修改',delete:'删除',backup:'备份',create:'新增',restore:'还原',login:'登录',logout:'退出',password:'改密',send:'推送',rotate:'轮换',upload:'上传'}[x.action]||esc(x.action)}</td><td>${esc(x.target)}</td><td class="muted">${esc(x.detail||'')}</td></tr>`).join('')||'<tr><td colspan="5"><div class="empty">没有匹配的日志</div></td></tr>';
}
async function sysCtrl(unit,action){
  const label={start:'启动',restart:'重启',stop:'停止'}[action]||action;
  if(!await uiConfirm(`确认 ${label} ${unit}？`,{okText:'确认'+label}))return;
  const r=await api('/admin/api/sys/control',{method:'POST',body:JSON.stringify({unit,action})});
  toast(r.ok?'操作已执行':('失败：'+(r.detail||r.error)),!r.ok);loadSys();
}
$('sys-refresh').onclick=loadSys;
$('audit-q').addEventListener('input',e=>{STATE.auditQuery=e.target.value.trim();renderAudit()});
$('audit-export').onclick=()=>{
  const rows=[['时间','操作人','动作','目标','详情'],...(STATE.audit||[]).map(x=>[x.ts||'',x.actor||'',x.action||'',x.target||'',x.detail||''])];
  const csv=rows.map(r=>r.map(v=>`"${String(v).replace(/"/g,'""')}"`).join(',')).join('\n');
  const blob=new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`后台操作日志-${new Date().toISOString().slice(0,10)}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
};
