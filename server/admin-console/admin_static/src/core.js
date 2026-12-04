/* ============================================================
   公寓管家管理后台 · 核心：会话 / 导航 / 工作台 / 全局交互
   ============================================================ */
const $ = id => document.getElementById(id);
const STATE = {
  meta:null, meterTenants:[], houses:[], push:null, houseUsers:[], backup:null,
  pushSettings:null, wecom:null, audit:[], config:{}, dashboard:null,
  housePage:1, housePageSize:20, houseTotal:0, housePages:1,
  houseQuery:'', houseTower:'', houseStatus:'', houseSelected:new Set(),
  usersQuery:'', auditQuery:'', currentTab:'dashboard', remindersBoard:'business',
  commands:[], commandIndex:0
};
let codeTimer=null;

function esc(v){
  return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtRemain(sec){
  sec=Math.max(0,Math.floor(sec));
  const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=sec%60;
  return `剩余 ${h} 小时 ${m} 分 ${s} 秒`;
}
function fmtMB(b){return Math.round(Number(b||0)/1024/1024)+' MB'}
function fmtGB(b){return (Number(b||0)/1024/1024/1024).toFixed(1)+' GB'}
function fmtSize(n){n=Number(n||0);if(n>=1024*1024*1024)return (n/1024/1024/1024).toFixed(2)+' GB';if(n>=1024*1024)return (n/1024/1024).toFixed(1)+' MB';if(n>=1024)return (n/1024).toFixed(0)+' KB';return n+' B'}
function fmtTime(v){
  if(!v)return '—';
  const s=String(v).replace('T',' ');
  return s.slice(0,16);
}
function relTime(v){
  if(!v)return '';
  const t=Date.parse(String(v).replace(' ','T'));
  if(Number.isNaN(t))return fmtTime(v);
  const diff=Math.max(0,Date.now()-t)/1000;
  if(diff<60)return '刚刚';
  if(diff<3600)return Math.floor(diff/60)+' 分钟前';
  if(diff<86400)return Math.floor(diff/3600)+' 小时前';
  if(diff<86400*7)return Math.floor(diff/86400)+' 天前';
  return fmtTime(v);
}
function renderEnrollCode(c){
  const code=$('meter-code');if(!code)return;
  const value=String(c?.enrollCode||'').trim();
  if(value){
    code.textContent=value;
    if(c?.remainingSec!==undefined)startCodeCountdown(c.remainingSec);
  }else{
    code.textContent='读取失败';
    const ttl=$('meter-code-ttl');if(ttl)ttl.textContent='';
  }
}
async function loadEnrollCode(){
  const code=$('meter-code');if(!code)return;
  try{renderEnrollCode(await api('/admin/api/meter/code'))}
  catch(e){code.textContent='读取失败';const ttl=$('meter-code-ttl');if(ttl)ttl.textContent=''}
}
function startCodeCountdown(sec){
  clearInterval(codeTimer);
  let left=Math.max(0,Math.floor(sec));
  const tick=()=>{
    const el=$('meter-code-ttl');
    if(el)el.textContent=fmtRemain(left);
    if(left<=0){clearInterval(codeTimer);codeTimer=null;loadEnrollCode();return}
    left--;
  };
  tick();
  codeTimer=setInterval(tick,1000);
}

async function api(path, opts={}){
  const r=await fetch(path,{headers:{'Content-Type':'application/json'},...opts});
  if(r.status===401){handleUnauthorized();throw new Error('unauthorized')}
  const ct=r.headers.get('content-type')||'';
  if(ct.includes('application/json'))return r.json();
  return {_raw:await r.text(),_status:r.status};
}
function handleUnauthorized(){STATE.meta=null;show('view-login')}

/* ---------- 登录 / 会话 ---------- */
async function boot(){
  try{
    const m=await api('/admin/api/meta');
    STATE.meta=m;
    if(!m.authenticated){show('view-login');return}
    if(m.mustChange){show('view-changepw');return}
    enterApp();
  }catch(e){show('view-login')}
}
function show(id){
  ['view-login','view-changepw','view-app'].forEach(v=>{
    const el=$(v);if(!el)return;
    if(v===id)el.style.display=(v==='view-login'||v==='view-changepw')?'flex':'block';
    else el.style.display='none';
  });
}
$('li-btn').onclick=async()=>{
  $('li-err').textContent='';
  const btn=$('li-btn');btn.disabled=true;btn.textContent='登录中…';
  try{
    const r=await api('/admin/api/login',{method:'POST',body:JSON.stringify({username:$('li-user').value,password:$('li-pass').value})});
    if(r.ok){STATE.meta=r;if(r.mustChange)show('view-changepw');else enterApp()}
    else $('li-err').textContent='账号或密码错误';
  }catch(e){$('li-err').textContent='登录失败：'+e.message}
  btn.disabled=false;btn.textContent='登录后台';
};
$('np-btn').onclick=async()=>{
  $('np-err').textContent='';
  const btn=$('np-btn');btn.disabled=true;btn.textContent='保存中…';
  try{
    const r=await api('/admin/api/password',{method:'POST',body:JSON.stringify({newPassword:$('np-pass').value})});
    if(r.ok){STATE.meta={...(STATE.meta||{}),mustChange:false,username:r.username};enterApp()}
    else $('np-err').textContent=r.error==='password_required'?'密码不能为空':'修改失败';
  }catch(e){$('np-err').textContent='修改失败：'+e.message}
  btn.disabled=false;btn.textContent='确认修改并进入';
};
$('li-pass').addEventListener('keydown',e=>{if(e.key==='Enter')$('li-btn').click()});
$('np-pass').addEventListener('keydown',e=>{if(e.key==='Enter')$('np-btn').click()});

function enterApp(){
  show('view-app');
  const name=STATE.meta?.username||'admin';
  $('me-name').textContent=name;
  $('me-initial').textContent=name.slice(-1)||'涛';
  cleanHouseQuery();
  bindNav();
  const parsed=parseHash();
  activateTab(parsed.tab||'dashboard',parsed.params||{},true);
  loadDashboard();
  loadPushSettings();
}
function cleanHouseQuery(){
  const el=$('h-q');
  if(el&&/^https?:\/\//i.test((el.value||'').trim()))el.value='';
}
document.addEventListener('focusin',e=>{if(e.target&&e.target.id==='h-q')cleanHouseQuery()});

/* ---------- 顶栏 / 用户菜单 ---------- */
$('top-user').onclick=e=>{e.stopPropagation();$('user-menu').classList.toggle('on')};
$('side-user').onclick=e=>{e.stopPropagation();$('user-menu').classList.toggle('on')};
document.addEventListener('click',e=>{
  if(!e.target.closest('#user-menu')&&!e.target.closest('#top-user')&&!e.target.closest('#side-user'))$('user-menu').classList.remove('on');
});
$('btn-out').onclick=async()=>{await api('/admin/api/logout',{method:'POST'});STATE.meta=null;show('view-login')};
$('btn-pw').onclick=()=>openModal(`<h3>修改密码</h3>
  <div class="field"><label>新密码</label><input id="mp-pass" type="password" placeholder="输入新密码"></div>
  <div class="row"><button class="btn primary" id="m-ok">保存</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,
  async()=>{
    const r=await api('/admin/api/password',{method:'POST',body:JSON.stringify({newPassword:$('mp-pass').value})});
    if(r.ok){closeModal();toast('密码已更新')}else toast(r.error||'修改失败',true);
  });
$('sidebar-toggle').onclick=()=>$('sidebar').classList.toggle('open');
document.addEventListener('click',e=>{
  if(window.innerWidth<=760&&$('sidebar').classList.contains('open')&&!e.target.closest('#sidebar')&&!e.target.closest('#sidebar-toggle'))$('sidebar').classList.remove('open');
});
window.addEventListener('resize',()=>{if(STATE.currentTab==='house'&&typeof fitHouseTable==='function')fitHouseTable()});
$('top-refresh').onclick=()=>refreshCurrent();
$('top-bell').onclick=openBell;
$('dash-quick-send').onclick=()=>openSendDrawer('single');
$('dash-quick-export').onclick=()=>exportHouseCSV();
$('dash-quick-backup').onclick=async()=>{await activateTab('backup');setTimeout(()=>backupCreate(),120)};
$('dash-quick-add').onclick=()=>openHouseCreate();
$('dash-add-house').onclick=()=>openHouseCreate();
$('dash-report').onclick=downloadDailyReport;

/* ---------- 导航 ---------- */
const PAGE_META={
  dashboard:['工作台','运营总览'],
  house:['房源管理','在库房源、实拍媒体与上下架'],
  insight:['获客 / 分享','分享访问、来源与有效期'],
  reminders:['经营提醒','经营提醒与待办事项'],
  meter:['电表值守','低电量预警与轮询状态'],
  push:['推送通道','Bark、微信公众号与企业微信'],
  notify:['通知模板','按业务板块维护通知文案'],
  sys:['服务器','服务进程、资源与操作日志'],
  users:['用户与权限','身份、设备、房源接入与推送'],
  backup:['数据备份','数据库快照与恢复'],
  config:['远程配置','App 公告、开关、参数与在线更新']
};
const TOPBAR_META={
  dashboard:['工作台','运营总览 · 2026年12月3日 星期四'],
  house:['业务 / 房源管理','公寓管家 · 管理后台'],
  insight:['业务 / 获客分享','公寓管家 · 管理后台'],
  meter:['设备与通知 / 电表值守','公寓管家 · 管理后台'],
  push:['设备与通知 / 推送通道','公寓管家 · 管理后台'],
  notify:['设备与通知 / 通知模板','公寓管家 · 管理后台'],
  sys:['系统 / 服务器','公寓管家 · 管理后台'],
  users:['系统 / 用户与权限','公寓管家 · 管理后台'],
  backup:['系统 / 数据备份','公寓管家 · 管理后台'],
  config:['系统 / 远程配置','公寓管家 · 管理后台']
};
function weekdayText(d){
  return `${d.getFullYear()}年${d.getMonth()+1}月${d.getDate()}日 星期${'日一二三四五六'[d.getDay()]}`;
}
function topbarMeta(tab){
  if(tab==='reminders'){
    return STATE.remindersBoard==='todo'?['业务 / 待办事项','公寓管家 · 管理后台']:['业务 / 经营提醒','公寓管家 · 管理后台'];
  }
  return TOPBAR_META[tab]||['工作台','公寓管家 · 管理后台'];
}
function bindNav(){
  document.querySelectorAll('[data-nav]').forEach(el=>{
    if(el.dataset.boundNav)return;el.dataset.boundNav='1';
    el.onclick=()=>activateTab(el.dataset.nav);
  });
  document.querySelectorAll('.nav-item[data-tab]').forEach(b=>{
    if(b.dataset.boundNav)return;b.dataset.boundNav='1';
    b.onclick=()=>activateTab(b.dataset.tab,b.dataset.board?{board:b.dataset.board}:{});
  });
}
function parseHash(){
  const raw=(location.hash||'').replace(/^#\/?/,'');
  if(!raw)return {tab:'',params:{}};
  const [tab,q]=raw.split('?');
  const params={};new URLSearchParams(q||'').forEach((v,k)=>params[k]=v);
  return {tab,params};
}
function setHash(tab,params={}){
  const q=new URLSearchParams();
  Object.entries(params).forEach(([k,v])=>{if(v!==''&&v!==null&&v!==undefined)q.set(k,v)});
  const s=q.toString();
  const next='#/'+tab+(s?'?'+s:'');
  if(location.hash!==next)history.replaceState(null,'',next);
}
window.addEventListener('hashchange',()=>{
  const {tab,params}=parseHash();
  if(tab&&tab!==STATE.currentTab)activateTab(tab,params,true);
});
function activateTab(tab,params={},fromHash=false){
  if(!PAGE_META[tab])tab='dashboard';
  STATE.currentTab=tab;
  if(tab==='reminders')STATE.remindersBoard=params.board||STATE.remindersBoard||'business';
  document.querySelectorAll('.nav-item[data-tab]').forEach(b=>{
    const on=b.dataset.tab===tab&&(tab!=='reminders'||b.dataset.board===STATE.remindersBoard);
    b.classList.toggle('active',on);
  });
  document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('active',p.id==='panel-'+tab));
  const top=topbarMeta(tab);
  $('page-title').textContent=top[0];
  $('page-sub').textContent=tab==='dashboard'?`运营总览 · ${weekdayText(new Date())}`:top[1];
  if(!fromHash)setHash(tab,tab==='reminders'?{...params,board:STATE.remindersBoard}:params);
  $('sidebar').classList.remove('open');
  switch(tab){
    case 'dashboard':loadDashboard();break;
    case 'house':applyHouseParams(params);loadHouses();break;
    case 'insight':loadInsight();break;
    case 'reminders':switchBoard(STATE.remindersBoard);break;
    case 'meter':loadMeter();break;
    case 'push':loadPush();loadWeCom();break;
    case 'notify':loadPushSettings();break;
    case 'sys':loadSys();break;
    case 'users':loadUsers();break;
    case 'backup':loadBackup();loadTarget();break;
    case 'config':loadConfig();break;
  }
}
function refreshCurrent(){
  switch(STATE.currentTab){
    case 'dashboard':loadDashboard();break;
    case 'house':loadHouses();break;
    case 'insight':loadInsight();break;
    case 'reminders':loadBoard(STATE.remindersBoard);break;
    case 'meter':loadMeter();break;
    case 'push':loadPush();loadWeCom();break;
    case 'notify':loadPushSettings();break;
    case 'sys':loadSys();break;
    case 'users':loadUsers();break;
    case 'backup':loadBackup();break;
    case 'config':loadConfig();break;
  }
}

/* ---------- 工作台 ---------- */
async function loadDashboard(){
  const results=await Promise.allSettled([
    api('/admin/api/house/houses?limit=1'),
    api('/admin/api/meter/tenants'),
    api('/admin/api/push/overview'),
    api('/admin/api/sys/overview'),
    api('/admin/api/sys/services'),
    api('/admin/api/sys/audit'),
    api('/admin/api/share-stats?days=7'),
    api('/admin/api/push/reminders?module=business'),
    api('/admin/api/push/reminders?module=todo'),
    api('/admin/api/meter/code')
  ]);
  const val=(i,fallback)=>{const r=results[i];return r.status==='fulfilled'?r.value:fallback};
  const house=val(0,{}),meter=val(1,{}),push=val(2,{}),sys=val(3,{}),svc=val(4,{}),audit=val(5,{}),share=val(6,{}),biz=val(7,{}),todo=val(8,{}),code=val(9,{});
  if(house.stats)STATE.dashboardHouse=house.stats;
  if(meter.tenants)STATE.meterTenants=meter.tenants;
  if(push.ok)STATE.push=push;
  if(meter.summary)STATE.meterSummary=meter.summary;
  if(audit.audit)STATE.audit=audit.audit;
  if(push.summary)STATE.pushSummary=push.summary;
  renderDashboard({house,meter,push,sys,svc,audit,share,biz,todo});
  renderEnrollCode(code);
}
function greetingText(){
  const h=new Date().getHours();
  if(h<11)return '早上好';if(h<14)return '中午好';if(h<18)return '下午好';return '晚上好';
}
function renderDashboard(d){
  STATE.dashboard=d;
  const hs=d.house.stats||{total:0,tower1:0,tower2:0,pendingOutbox:0,available:0,rented:0};
  const ms=d.meter.summary||{tenants:0,active:0,paused:0,meters:0,pushOk:0,pushBad:0};
  const ps=d.push.summary||{users:0,devices:0,barkUsers:0,wechatUsers:0,wecomUsers:0};
  const services=d.svc.services||[];
  const activeSvc=services.filter(s=>s.active==='active').length;
  const allSvc=services.length&&activeSvc===services.length;
  const badPush=Number(ms.pushBad||0);
  const totalTenants=Number(ms.tenants||0);
  const todo=d.todo.summary||{};
  const todoTotal=Number(todo.total||0),todoDue=Number(todo.due||0),todoUp=Number(todo.upcoming||0);
  const channels=d.push.channels||{};
  const channelCount=Object.keys(channels).length||3;
  const badChannels=Object.values(channels).filter(c=>Number(c.unhealthy||0)>0).length;
  const okChannels=Math.max(0,channelCount-badChannels);

  $('dash-greeting').textContent=`${greetingText()}，${STATE.meta?.username||'涛'}`;
  $('me-name').textContent=STATE.meta?.username||'admin';
  $('me-initial').textContent=(STATE.meta?.username||'涛').slice(-1);
  $('side-avatar').textContent=(STATE.meta?.username||'涛').slice(-1);
  $('side-name').textContent=STATE.meta?.username||'涛';
  $('side-role').textContent=STATE.meta?.role==='admin'||!STATE.meta?.role?'管理员':'用户';
  $('side-status').textContent=allSvc?'所有服务正常':(services.length?'有服务需要关注':'服务状态未知');
  $('side-services').textContent=services.length?services.map(s=>s.unit).join(' · '):'meter-watch · relay';

  setNavCount('nav-house-count',hs.total);
  setNavCount('nav-meter-count',ms.meters);
  setNavCount('nav-push-count',channelCount);
  setNavCount('nav-todo-count',todoTotal);
  $('bell-dot').classList.toggle('hidden',!todoDue&&!todoUp);
  $('nav-todo-count')?.classList.toggle('warn',todoDue>0);

  const health=$('dash-health');
  const disk=Number(d.sys.overview?.diskPercent||0);
  const healthy=allSvc&&badPush===0&&disk<90;
  const now=new Date().toLocaleTimeString('zh-CN',{hour12:false});
  health.className='health'+(healthy?'':' warn');
  health.innerHTML=`<span class="dot"></span><b>${healthy?'系统运行正常':(badPush?`${badPush} 个推送账户异常`:'有服务需要关注')}</b><span>· ${totalTenants} 个值守账户在线，${ms.meters||0} 块电表数据已同步</span>
    <div class="right"><span>上次同步 ${now}</span><a href="#/sys">查看服务器 →</a></div>`;

  $('dash-kpis').innerHTML=`
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">房源总数</span><span class="kpi-icon"><svg class="ico"><use href="#i-home"/></svg></span></div><div class="kpi-value"><b>${hs.total||0}</b><small>套</small></div><div class="kpi-sub"><span>1座 ${hs.tower1||0}</span><span class="sep"></span><span>2座 ${hs.tower2||0}</span></div><div class="kpi-foot"><i class="blue" style="width:${hs.total?Math.round((hs.tower1||0)/hs.total*100):0}%"></i><i class="teal" style="width:${hs.total?100-Math.round((hs.tower1||0)/hs.total*100):0}%"></i></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">电表总数</span><span class="kpi-icon green"><svg class="ico"><use href="#i-gauge"/></svg></span></div><div class="kpi-value"><b>${ms.meters||0}</b><small>块</small></div><div class="kpi-sub"><span>${ms.tenants||0} 个值守账户</span><span class="sep"></span><span>${ms.paused?'1 个暂停':'全部在线'}</span></div><div class="kpi-foot"><i class="green" style="width:${ms.tenants?Math.round((ms.active||0)/ms.tenants*100):0}%"></i></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">推送通道</span><span class="kpi-icon purple"><svg class="ico"><use href="#i-bell"/></svg></span></div><div class="kpi-value"><b>${okChannels}</b><small>/ ${channelCount} 正常</small></div><div class="kpi-sub"><span>Bark ${ps.barkUsers||0}</span><span class="sep"></span><span>微信 ${ps.wechatUsers||0}</span><span class="sep"></span><span>企微 ${ps.wecomUsers||0}</span></div><div class="kpi-foot"><i class="green" style="width:${channelCount?Math.round(okChannels/channelCount*100):0}%"></i></div></div>
    <div class="kpi"><div class="kpi-top"><span class="kpi-label">今日待办</span><span class="kpi-icon amber"><svg class="ico"><use href="#i-check-circle"/></svg></span></div><div class="kpi-value"><b>${todoTotal}</b><small>条</small></div><div class="kpi-sub"><span>${todoUp} 条即将到期</span><span class="sep"></span><span>${todoDue} 条待处理</span></div><div class="kpi-foot"><i class="amber" style="width:${todoTotal?Math.round(todoDue/todoTotal*100):0}%"></i></div></div>`;

  STATE.dashHouse=hs;
  paintDashHouse();
  document.querySelectorAll('#dash-tower-seg button').forEach(b=>b.onclick=()=>{STATE.dashTower=b.dataset.dashTower;document.querySelectorAll('#dash-tower-seg button').forEach(x=>x.classList.toggle('on',x.dataset.dashTower===STATE.dashTower));paintDashHouse()});

  const tenants=(d.meter.tenants||[]).slice(0,3);
  $('dash-meter-list').innerHTML=tenants.map((t,i)=>{
    const h=t.hub||{},st=t.settings||{};
    const poll=st.pollMode==='fixed'?`每天 ${st.fixedPollTime||'08:00'} 轮询`:`每 ${Math.max(1,Math.round(Number(st.pollIntervalSeconds||3600)/60))} 分钟轮询`;
    const threshold=st.lowThreshold??20;
    let dev=String(t.device||'iPhone');
    const uname=String(h.username||'').trim();
    if(uname&&dev.startsWith(uname+'的'))dev=dev.slice(uname.length+1);
    return `<div class="meter-row"><div class="meter-avatar ${t.enabled?'green':''}">${esc((h.username||t.device||'?').slice(-1))}</div>
      <div class="meter-main"><b>${esc(h.username||t.device||t.token)}</b><span>${esc(dev)} · ${poll} · 阈值 ${threshold}°</span></div>
      <div class="meter-side"><span class="tag ${h.pushOk?'g':'r'}">${h.pushOk?'企业微信':'推送异常'}</span><span class="subtitle">最近抄表 —</span><button class="row-btn" onclick="meterDetail(${i})">详情</button></div></div>`;
  }).join('')||'<div class="empty"><svg class="ico"><use href="#i-gauge"/></svg><div>还没有电表账户</div></div>';
  const pct=ms.tenants?Math.round((ms.active||0)/ms.tenants*100):0;
  $('dash-meter-foot').textContent='本轮抄表完成度';
  $('dash-meter-pct').textContent=pct+'%';
  const bar=$('dash-meter-progress');if(bar)bar.querySelector('i').style.width=pct+'%';

  const logs=(d.audit.audit||[]).slice(0,4);
  $('dash-activity').innerHTML=logs.map(x=>{
    const action={start:'启动',restart:'重启',stop:'停止',update:'更新',delete:'删除',backup:'备份',create:'新增',restore:'恢复',login:'登录',logout:'退出',password:'改密',send:'推送',rotate:'轮换',upload:'上传'}[x.action]||x.action||'操作';
    const icon=/delete|stop|failed|error/i.test(x.action||'')?'i-trash':(/backup/i.test(x.action||'')?'i-database':(/restart|start/i.test(x.action||'')?'i-refresh':(/push|send/i.test(x.action||'')?'i-send':'i-edit')));
    const cls=/delete|stop|failed|error/i.test(x.action||'')?'amber':(/restart|start|backup/i.test(x.action||'')?'green':'');
    return `<div class="activity"><span class="adot ${cls}"><svg class="ico"><use href="#${icon}"/></svg></span><div class="activity-txt"><b>${esc(x.actor||'admin')} · ${esc(action)}</b><span>${esc(x.target||'')}${x.detail?` · ${esc(x.detail)}`:''}</span></div><span class="activity-time">${esc((x.ts||'').slice(5,16))}</span></div>`;
  }).join('')||'<div class="empty"><svg class="ico"><use href="#i-activity"/></svg><div>暂无动态</div></div>';
}
function paintDashHouse(){
  const hs=STATE.dashHouse||{total:0,tower1:0,tower2:0};
  const t1=Number(hs.tower1||0),t2=Number(hs.tower2||0),tot=t1+t2;
  const sel=STATE.dashTower||'';
  let a=t1,b=t2,center=tot;
  if(sel==='1'){a=t1;b=0;center=t1}
  if(sel==='2'){a=0;b=t2;center=t2}
  const totalForPct=a+b;
  const pct=totalForPct?Math.round(a/totalForPct*100):0;
  $('dash-donut').style.background=`conic-gradient(var(--blue) 0 ${pct}%,var(--teal) ${pct}% 100%)`;
  $('dash-donut-total').textContent=center||0;
  $('dash-house-legend').innerHTML=`
    <div class="legend-row"><span class="legend-dot"></span><div class="legend-text"><b>1座</b><span>主力房源</span></div><div class="legend-num"><b>${t1}</b><span>${tot?Math.round(t1/tot*100):0}%</span></div></div>
    <div class="legend-row"><span class="legend-dot teal"></span><div class="legend-text"><b>2座</b><span>补充房源</span></div><div class="legend-num"><b>${t2}</b><span>${tot?Math.round(t2/tot*100):0}%</span></div></div>`;
  $('dash-stacked').innerHTML=`<i style="width:${tot?t1/tot*100:0}%;background:var(--blue)"></i><i style="width:${tot?t2/tot*100:0}%;background:var(--teal)"></i>`;
  $('dash-house-foot').textContent=`1座 ${t1} 套`;
  $('dash-stacked').parentElement.querySelector('.chart-foot span:last-child').textContent=`2座 ${t2} 套`;
}
function downloadDailyReport(){
  const d=STATE.dashboard||{},hs=d.house?.stats||{},ms=d.meter?.summary||{},ps=d.push?.summary||{},todo=d.todo?.summary||{};
  const lines=[
    `公寓管家 运营日报 ${weekdayText(new Date())}`,
    `房源总数：${hs.total||0} 套（1座 ${hs.tower1||0}，2座 ${hs.tower2||0}；待租 ${hs.available||0}，已租 ${hs.rented||0}）`,
    `电表：${ms.meters||0} 块，值守账户 ${ms.tenants||0}，推送正常 ${ms.pushOk||0}`,
    `推送用户：${ps.users||0} 人（Bark ${ps.barkUsers||0}，微信公众号 ${ps.wechatUsers||0}，企业微信 ${ps.wecomUsers||0}）`,
    `今日待办：${todo.total||0} 条（待处理 ${todo.due||0}，即将到期 ${todo.upcoming||0}）`,
    `导出时间：${new Date().toLocaleString('zh-CN',{hour12:false})}`
  ];
  const blob=new Blob(['\ufeff'+lines.join('\r\n')],{type:'text/plain;charset=utf-8'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`公寓管家-运营日报-${new Date().toISOString().slice(0,10)}.txt`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
function setNavCount(id,n){const el=$(id);if(el)el.textContent=n??'—'}

/* ---------- 提醒铃铛 ---------- */
async function openBell(){
  openModal(`<h3>待处理提醒</h3><div id="bell-body"><div class="loading">读取中…</div></div>
    <div class="row"><button class="btn primary" id="m-ok" onclick="closeModal();activateTab('reminders')">打开提醒中心</button><button class="btn ghost" onclick="closeModal()">关闭</button></div>`);
  const [b,t]=await Promise.all([api('/admin/api/push/reminders?module=business'),api('/admin/api/push/reminders?module=todo')]);
  const items=[...(b.items||[]).map(x=>({...x,module:'经营'})),...(t.items||[]).map(x=>({...x,module:'待办'}))].filter(x=>x.status==='due'||x.status==='failed');
  $('bell-body').innerHTML=items.length?`<div class="notify-bell-list">${items.map(x=>`<div class="bell-item"><span class="adot ${x.status==='failed'?'amber':'green'}"><svg class="ico"><use href="#i-bell"/></svg></span><div><b>${esc(x.title||x.module)}</b><span>${esc(x.username||'')} · ${esc(x.dueText||'')} · ${x.status==='failed'?'发送失败':'待发送'}</span></div></div>`).join('')}</div>`:'<div class="empty"><svg class="ico"><use href="#i-check-circle"/></svg><div>目前没有待处理提醒</div></div>';
}

/* ---------- 弹窗 / toast / 确认 ---------- */
function openModal(html,onOk,wide,drawer){
  const box=$('modal-box');
  box.classList.toggle('wide',!!wide);
  box.classList.toggle('drawer',!!drawer);
  box.innerHTML=html;
  $('modal').classList.add('on');
  if(onOk){const ok=box.querySelector('#m-ok');if(ok)ok.onclick=onOk}
}
function closeModal(){
  const box=$('modal-box');
  box.classList.remove('wide');box.classList.remove('drawer');$('modal').classList.remove('on');
}
$('modal').addEventListener('click',e=>{if(e.target&&e.target.id==='modal')closeModal()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeModal();closeCommand();closeSendDrawer();closeConfirm(false)}});
function toast(m,isErr=false){
  const root=$('toast-root');if(!root)return;
  const el=document.createElement('div');el.className='toast'+(isErr?' err':'');
  el.innerHTML=`<svg class="ico"><use href="#${isErr?'i-alert-triangle':'i-check-circle'}"/></svg><div>${esc(m)}</div>`;
  root.appendChild(el);
  setTimeout(()=>{el.style.opacity='0';el.style.transform='translateY(6px)';setTimeout(()=>el.remove(),180)},isErr?5200:3200);
}
window.alert=(m)=>toast(String(m),true);
let confirmResolve=null;
function uiConfirm(message,opts={}){
  return new Promise(resolve=>{
    confirmResolve=resolve;
    $('confirm-title').textContent=opts.title||'确认操作';
    $('confirm-msg').textContent=message;
    $('confirm-ok').textContent=opts.okText||'确认';
    $('confirm-ok').className='btn '+(opts.danger===false?'primary':'danger');
    $('confirm-modal').classList.add('on');
    setTimeout(()=>$('confirm-ok').focus(),30);
  });
}
function closeConfirm(v){
  if(!confirmResolve)return;
  $('confirm-modal').classList.remove('on');
  const r=confirmResolve;confirmResolve=null;r(!!v);
}
$('confirm-ok').onclick=()=>closeConfirm(true);
$('confirm-cancel').onclick=()=>closeConfirm(false);
$('confirm-modal').addEventListener('click',e=>{if(e.target.id==='confirm-modal')closeConfirm(false)});

/* ---------- 全局搜索 ---------- */
function openCommand(){
  $('command-modal').classList.add('on');
  const q=$('command-q');q.value='';setTimeout(()=>q.focus(),40);
  renderCommandDefault();
}
function closeCommand(){$('command-modal').classList.remove('on')}
$('global-search').onclick=openCommand;
document.addEventListener('keydown',e=>{
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openCommand()}
});
$('command-q').addEventListener('input',e=>runCommand(e.target.value.trim()));
$('command-q').addEventListener('keydown',e=>{
  if(e.key==='Enter'&&STATE.commands[STATE.commandIndex])STATE.commands[STATE.commandIndex].run();
  if(e.key==='ArrowDown'){e.preventDefault();STATE.commandIndex=Math.min(STATE.commands.length-1,STATE.commandIndex+1);paintCommand()}
  if(e.key==='ArrowUp'){e.preventDefault();STATE.commandIndex=Math.max(0,STATE.commandIndex-1);paintCommand()}
});
function renderCommandDefault(){
  STATE.commands=[
    {group:'导航',icon:'i-grid',title:'工作台',sub:'房源、电表、推送与待办',run:()=>{closeCommand();activateTab('dashboard')}},
    {group:'导航',icon:'i-home',title:'房源管理',sub:'筛选、编辑、导出房源',run:()=>{closeCommand();activateTab('house')}},
    {group:'导航',icon:'i-bell',title:'提醒中心',sub:'经营提醒与待办',run:()=>{closeCommand();activateTab('reminders')}},
    {group:'导航',icon:'i-gauge',title:'电表值守',sub:'账户、电表与推送状态',run:()=>{closeCommand();activateTab('meter')}},
    {group:'导航',icon:'i-send',title:'通知模板',sub:'按板块维护通知文案',run:()=>{closeCommand();activateTab('notify')}},
    {group:'导航',icon:'i-users',title:'用户与权限',sub:'身份、设备、房源接入',run:()=>{closeCommand();activateTab('users')}}
  ];
  STATE.commandIndex=0;paintCommand();
}
async function runCommand(q){
  if(!q){renderCommandDefault();return}
  const lower=q.toLowerCase();
  const results=[];
  try{
    const d=await api('/admin/api/house/houses?q='+encodeURIComponent(q)+'&limit=6');
    (d.houses||[]).forEach(h=>results.push({group:'房源',icon:'i-home',title:h.roomKey||h.roomNo,sub:`${h.landlord||'—'} · ${h.layout||'—'} · ${h.price} 元`,run:()=>{closeCommand();openHouseByKey(h.roomKey)}}));
  }catch(e){}
  const users=(STATE.push?.users||[]).filter(u=>`${u.username||''} ${u.tokenMasked||''}`.toLowerCase().includes(lower)).slice(0,5);
  users.forEach(u=>results.push({group:'用户',icon:'i-users',title:u.username||u.tokenMasked,sub:`${roleName(u.role)} · ${u.devicesCount||0} 台设备`,run:()=>{closeCommand();activateTab('users');setTimeout(()=>{if($('users-q')){$('users-q').value=q;STATE.usersQuery=q;renderUsers()}},120)}}));
  STATE.commands=results;STATE.commandIndex=0;paintCommand();
}
function paintCommand(){
  const host=$('command-results');
  if(!STATE.commands.length){host.innerHTML='<div class="command-empty">没有匹配结果</div>';return}
  let last='';
  host.innerHTML=STATE.commands.map((c,i)=>{
    const g=c.group!==last?`<div class="command-group">${esc(c.group)}</div>`:'';last=c.group;
    return `${g}<button class="command-item" data-ci="${i}"><span class="ci"><svg class="ico"><use href="#${c.icon||'i-search'}"/></svg></span><span class="cm"><b>${esc(c.title)}</b><span>${esc(c.sub||'')}</span></span></button>`;
  }).join('');
  host.querySelectorAll('.command-item').forEach(b=>b.onclick=()=>STATE.commands[+b.dataset.ci]?.run());
}
$('command-modal').addEventListener('click',e=>{if(e.target.id==='command-modal')closeCommand()});
