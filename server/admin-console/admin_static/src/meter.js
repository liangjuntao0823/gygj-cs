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
        <td><div class="row-actions"><button class="row-btn" onclick="meterDetail(${i})">详情</button><button class="row-btn" onclick="meterToggle(${i})">${t.enabled?'暂停':'开启'}</button><button class="row-btn danger" onclick="removeMeterTenant(${i})">移除</button></div></td>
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
      <td><div class="row-actions"><button class="row-btn" onclick="saveMeterRoom('${esc(t.token)}','${esc(m.uid)}',this)">保存房号</button><button class="row-btn" onclick="meterRecords(${i},'${esc(m.uid)}')">刷新记录</button></div></td></tr>`;
  }).join('');
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>账户 ${esc(t.hub?.username||t.device||t.token)} 电表明细</h3>
    <p class="subtitle" style="margin-bottom:10px">轮询：${esc(poll)} · 阈值：${t.settings.lowThreshold} 度 · 电表 ${(t.meters||[]).length} 块</p>
    <div class="table-wrap"><table><thead><tr><th>房号（可修改）</th><th>UID</th><th>剩余</th><th>累计</th><th>状态</th><th>最后抄表时间</th><th>判定</th><th>操作</th></tr></thead><tbody>${rows||'<tr><td colspan="8"><div class="empty">无电表</div></td></tr>'}</tbody></table></div>
    <div class="row" style="margin-top:12px;justify-content:space-between"><button class="btn ghost" onclick="closeModal()">关闭</button><button class="btn danger" onclick="removeMeterTenant(${i})">移除该账户</button></div>`,null,true);
}
async function meterRecords(i,uid){
  const t=STATE.meterTenants[i];if(!t)return;
  const m=(t.meters||[]).find(x=>String(x.uid)===String(uid));if(!m)return;
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="meterDetail(${i})">返回账户详情</button></div>
    <h3>${esc(m.room||m.roomAuto||`电表${m.uid.slice(-4)}`)} · 刷新记录</h3>
    <p class="subtitle" style="margin-bottom:10px">UID ${esc(m.uid)} · 读取服务器刷新记录中…</p>
    <div class="loading">读取中…</div>`,null,true);
  try{
    const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}/meters/${encodeURIComponent(uid)}/history`);
    if(!r.ok)throw new Error(r.error||'读取失败');
    const hist=(r.history||[]).filter(p=>Number(p.t)>0);
    const recent=[...hist].reverse();
    const chart=hist.length?meterTrendSvg(hist):'<div class="empty"><svg class="ico"><use href="#i-activity"/></svg><div>服务器暂时没有刷新记录，等下一轮值守抄表后自动出现</div></div>';
    const rows=recent.map(p=>`<tr><td>${esc(meterTime(p.t))}</td><td>${Number(p.s).toFixed(2)} 度</td><td>${Number(p.l).toFixed(2)}</td></tr>`).join('');
    openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="meterDetail(${i})">返回账户详情</button></div>
      <h3>${esc(r.room||m.room||m.roomAuto||`电表${m.uid.slice(-4)}`)} · 刷新记录</h3>
      <p class="subtitle" style="margin-bottom:10px">UID ${esc(m.uid)} · 共 ${hist.length} 条（最多保留 200 条，与 App 同一份服务器记录）</p>
      <div class="meter-trend">${chart}</div>
      <div class="table-wrap" style="max-height:320px"><table><thead><tr><th>刷新时间</th><th>剩余电量</th><th>累计用量</th></tr></thead><tbody>${rows||'<tr><td colspan="3"><div class="empty">暂无刷新记录</div></td></tr>'}</tbody></table></div>
      <div class="row" style="margin-top:12px"><button class="btn ghost" onclick="meterDetail(${i})">返回账户详情</button><button class="btn ghost" onclick="closeModal()">关闭</button></div>`,null,true);
  }catch(e){toast('刷新记录读取失败：'+e.message,true);meterDetail(i)}
}
function meterTime(ts){
  const d=new Date(Number(ts)*1000);
  if(Number.isNaN(d.getTime()))return '—';
  const p=n=>String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function meterTrendSvg(hist){
  const pts=hist.slice(-100).map(p=>({t:Number(p.t),s:Number(p.s),l:Number(p.l)}));
  if(pts.length<2)return `<div class="empty">至少 2 条刷新记录才能画趋势图（当前 ${pts.length} 条）</div>`;
  const W=760,H=190,L=44,R=16,T=18,B=32;
  const t0=pts[0].t,t1=pts[pts.length-1].t||t0+1;
  let min=Math.min(...pts.map(p=>p.s)),max=Math.max(...pts.map(p=>p.s));
  if(max-min<1){const mid=(max+min)/2;min=Math.max(0,mid-0.5);max=mid+0.5}
  const x=p=>L+(t1===t0?0:(p.t-t0)/(t1-t0))*(W-L-R);
  const y=s=>T+(1-(s-min)/(max-min))*(H-T-B);
  const line=pts.map(p=>`${x(p).toFixed(1)},${y(p.s).toFixed(1)}`).join(' ');
  const last=pts[pts.length-1];
  const grid=[0,.25,.5,.75,1].map(r=>{const yy=T+r*(H-T-B);return `<line x1="${L}" y1="${yy}" x2="${W-R}" y2="${yy}" class="trend-grid"/>`}).join('');
  return `<svg viewBox="0 0 ${W} ${H}" class="trend-svg" preserveAspectRatio="xMidYMid meet" role="img" aria-label="用电趋势">
    ${grid}<polyline points="${line}" class="trend-line"/>
    <circle cx="${x(last).toFixed(1)}" cy="${y(last.s).toFixed(1)}" r="4" class="trend-dot"/>
    <text x="4" y="${y(max)+4}" class="trend-label">${max.toFixed(1)}</text>
    <text x="4" y="${y(min)+4}" class="trend-label">${min.toFixed(1)}</text>
    <text x="${L}" y="${H-8}" class="trend-axis">${esc(meterTime(pts[0].t).slice(5,16))}</text>
    <text x="${W-R}" y="${H-8}" text-anchor="end" class="trend-axis">${esc(meterTime(last.t).slice(5,16))}</text>
  </svg>`;
}
async function removeMeterTenant(i){
  const t=STATE.meterTenants[i];if(!t)return;
  const name=t.hub?.username||t.device||t.token;
  if(!await uiConfirm(`确定把「${name}」从电表值守移除？\n只移出电表账户，不删登录账户、不删房源；移除后该设备需重新接入才能恢复云端值守。`,{title:'移除电表账户',okText:'移除'}))return;
  const r=await api(`/admin/api/meter/tenants/${encodeURIComponent(t.token)}`,{method:'DELETE'});
  if(r.ok){closeModal();toast('已移除电表账户');loadMeter()}else toast('移除失败：'+(r.error||'未知错误'),true);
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
    const tr=ov.traffic||{};
    const quota=trafficParts(tr.quotaBytes),used=trafficParts(tr.usedOutBytes),left=trafficParts(tr.remainingBytes);
    const hasTraffic=Number(tr.quotaBytes||0)>0;
    const usedPct=Math.max(0,Number(tr.usedPercent||0));
    const leftPct=Math.max(0,Math.min(100,100-usedPct));
    const leftCls=usedPct>=90?'amber':'green';
    $('sys-stats').innerHTML=`
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">CPU</span><span class="kpi-icon"><svg class="ico"><use href="#i-activity"/></svg></span></div><div class="kpi-value"><b>${ov.cpuPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${ov.cpuCores||'—'} 核</span></div><div class="kpi-foot"><i class="blue" style="width:${Math.min(100,ov.cpuPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">内存</span><span class="kpi-icon green"><svg class="ico"><use href="#i-database"/></svg></span></div><div class="kpi-value"><b>${ov.memPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtMB(ov.memUsed)} / ${fmtMB(ov.memTotal)}</span></div><div class="kpi-foot"><i class="green" style="width:${Math.min(100,ov.memPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">磁盘</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-server"/></svg></span></div><div class="kpi-value"><b>${ov.diskPercent??0}</b><small>%</small></div><div class="kpi-sub"><span>${fmtGB(ov.diskUsed)} / ${fmtGB(ov.diskTotal)}</span></div><div class="kpi-foot"><i class="amber" style="width:${Math.min(100,ov.diskPercent||0)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">每月总流量</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-wifi"/></svg></span></div><div class="kpi-value"><b>${hasTraffic?quota.v:'—'}</b><small>${hasTraffic?quota.u:''}</small></div><div class="kpi-sub"><span>本月已用 ${hasTraffic?used.v+' '+used.u:'—'} · 按出网流量计</span></div><div class="kpi-foot"><i class="blue" style="width:${Math.min(100,usedPct)}%"></i></div></div>
      <div class="kpi"><div class="kpi-top"><span class="kpi-label">剩余流量</span><span class="kpi-icon ${leftCls}"><svg class="ico"><use href="#i-gauge"/></svg></span></div><div class="kpi-value"><b>${hasTraffic?left.v:'—'}</b><small>${hasTraffic?left.u:''}</small></div><div class="kpi-sub"><span>${hasTraffic?`剩余 ${leftPct.toFixed(1)}% · 套餐 ${quota.v}${quota.u}`:'流量额度未配置'}</span></div><div class="kpi-foot"><i class="${leftCls}" style="width:${leftPct}%"></i></div></div>`;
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
