/* ============================================================
   房源管理 / 媒体 / 用户与权限
   ============================================================ */
function notifyPicker(defaultScope='all'){
  return `<div class="notify-opt">
    <label><input type="radio" name="nscope" value="all" ${defaultScope==='all'?'checked':''}> 推给所有用户</label>
    <label><input type="radio" name="nscope" value="self" ${defaultScope==='self'?'checked':''}> 只推对应用户</label>
    <label><input type="radio" name="nscope" value="none"> 不推送</label>
  </div>`;
}
function pickScope(){const s=document.querySelector('input[name=nscope]:checked');return s?s.value:'none'}

/* ---------- 筛选 / 分页 ---------- */
function applyHouseParams(params={}){
  if(params.q!==undefined)$('h-q').value=params.q;
  if(params.tower!==undefined)$('h-tower').value=params.tower;
  if(params.status!==undefined)$('h-status').value=params.status;
  if(params.page!==undefined)STATE.housePage=Math.max(1,parseInt(params.page||'1',10)||1);
  else STATE.housePage=1;
  if(!Object.keys(params).length){
    const saved=loadSavedFilter();
    if(saved&&!$('h-q').value&&!$('h-tower').value&&!$('h-status').value){
      $('h-q').value=saved.q||'';$('h-tower').value=saved.tower||'';$('h-status').value=saved.status||'';
      STATE.housePage=1;
    }
  }
  STATE.houseQuery=$('h-q').value.trim();
  STATE.houseTower=$('h-tower').value;
  STATE.houseStatus=$('h-status').value;
  paintHouseFilterButtons();
}
function loadSavedFilter(){
  try{return JSON.parse(localStorage.getItem('admin.house.filter')||'null')}catch(e){return null}
}
function paintHouseFilterButtons(){
  document.querySelectorAll('#tower-seg button').forEach(b=>b.classList.toggle('on',b.dataset.tower===$('h-tower').value));
  document.querySelectorAll('#status-seg button').forEach(b=>b.classList.toggle('on',b.dataset.status===$('h-status').value));
  $('house-filter-note').textContent=`已筛选 ${STATE.houseTotal||0} 套`;
}
function syncHouseHash(){
  setHash('house',{q:$('h-q').value.trim(),tower:$('h-tower').value,status:$('h-status').value,page:STATE.housePage});
}
function setHouseFilter(kind,value){
  if(kind==='tower')$('h-tower').value=value;
  if(kind==='status')$('h-status').value=value;
  STATE.housePage=1;paintHouseFilterButtons();syncHouseHash();loadHouses();
}
document.querySelectorAll('#tower-seg button').forEach(b=>b.onclick=()=>setHouseFilter('tower',b.dataset.tower));
document.querySelectorAll('#status-seg button').forEach(b=>b.onclick=()=>setHouseFilter('status',b.dataset.status));
$('h-refresh').onclick=()=>loadHouses();
let houseSearchTimer=null;
$('h-q').addEventListener('input',()=>{
  clearTimeout(houseSearchTimer);
  houseSearchTimer=setTimeout(()=>{STATE.housePage=1;syncHouseHash();loadHouses()},320);
});
$('h-q').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();clearTimeout(houseSearchTimer);STATE.housePage=1;syncHouseHash();loadHouses()}});
$('h-more-filter').onclick=openHouseFilterModal;
$('h-export-csv').onclick=()=>exportHouseCSV();
$('h-export-json')?.addEventListener('click',()=>exportHouseJSON());
$('h-add-house').onclick=()=>openHouseCreate();
$('house-bulk-menu').onclick=e=>{e.stopPropagation();$('house-bulk-pop').classList.toggle('on')};
document.addEventListener('click',e=>{if(!e.target.closest('#house-bulk-pop')&&!e.target.closest('#house-bulk-menu'))$('house-bulk-pop')?.classList.remove('on')});
$('house-check-all').onchange=e=>{
  document.querySelectorAll('.house-check').forEach(c=>{c.checked=e.target.checked;toggleHouseSelect(c.dataset.key,c.checked)});
};
$('house-bulk-on').onclick=()=>bulkHouseStatus('available');
$('house-bulk-off').onclick=()=>bulkHouseStatus('rented');
$('house-bulk-delete').onclick=bulkHouseDelete;
$('house-bulk-export').onclick=bulkHouseExport;

async function loadHouses(){
  const q=new URLSearchParams({q:$('h-q').value.trim(),tower:$('h-tower').value,status:$('h-status').value,page:String(STATE.housePage),limit:String(STATE.housePageSize)});
  paintHouseFilterButtons();
  $('house-list-summary').textContent='读取中…';
  try{
    const d=await api('/admin/api/house/houses?'+q);
    if(!d.ok){toast(d.error||'房源读取失败',true);return}
    STATE.houses=d.houses||[];
    STATE.houseTotal=Number(d.total??d.count??STATE.houses.length);
    STATE.housePages=Number(d.totalPages||1);
    STATE.housePage=Number(d.page||STATE.housePage);
    STATE.houseSelected.clear();
    renderHouseStats(d.stats||{});
    renderHouseTable(STATE.houses);
    renderHousePager();
    fitHouseTable();
    $('house-list-summary').textContent=`按更新时间倒序 · 第 ${STATE.housePage}/${STATE.housePages} 页`;
    $('house-total').textContent=`数据已同步 · 共 ${STATE.houseTotal} 条`;
    $('house-filter-note').textContent=`已筛选 ${STATE.houseTotal} 套`;
    setNavCount('nav-house-count',d.stats?.total??STATE.houseTotal);
    updateBulkBar();
  }catch(e){$('house-list-summary').textContent='读取失败';toast('房源读取失败：'+e.message,true)}
}
function renderHouseStats(s){
  const total=Number(s.total||0),t1=Number(s.tower1||0),t2=Number(s.tower2||0);
  $('house-head-count').textContent=total;
  $('house-head-t1').textContent=t1;
  $('house-head-t2').textContent=t2;
  const now=new Date().toLocaleTimeString('zh-CN',{hour12:false});
  if($('house-sync'))$('house-sync').textContent=now;
}
function renderHouseTable(houses){
  const rows=houses.map((h,i)=>{
    const status=h.status==='rented'?'<span class="chip amber"><span class="dot"></span>已租</span>':'<span class="chip green"><span class="dot"></span>待租</span>';
    const media=(h.media||[]).length;
    return `<tr data-key="${esc(h.roomKey)}">
      <td><input type="checkbox" class="house-check" data-key="${esc(h.roomKey)}" aria-label="选择 ${esc(h.roomKey)}"></td>
      <td><div class="room-cell"><span class="room-icon"><svg class="ico"><use href="#i-file"/></svg></span><span class="room-txt"><b>${esc(h.roomKey||h.roomNo)}</b><span>${h.tower}座 · ${esc(/上$/.test(h.roomNo||'')?'上层':/下$/.test(h.roomNo||'')?'下层':/中$/.test(h.roomNo||'')?'中层':/平层$/.test(h.roomNo||'')?'平层':'在库')}</span></span></div></td>
      <td><span class="landlord"><span class="landlord-avatar">${esc((h.landlord||'?').slice(0,1))}</span>${esc(h.landlord||'—')}</span></td>
      <td>${esc(h.layout||'—')}</td>
      <td><span class="price">${esc(h.price??'—')}<small>元</small></span></td>
      <td>${status}</td>
      <td>${media?`<span class="media-pill"><svg class="ico"><use href="#i-image"/></svg>有实拍图</span>`:'<span class="media-pill none"><svg class="ico"><use href="#i-image"/></svg>无实拍图</span>'}</td>
      <td>${esc(h.updatedBy||'—')}</td>
      <td>${esc(fmtTime(h.updatedAt))}</td>
      <td><div class="row-actions"><button class="row-btn" onclick="houseDetail(${i})"><svg class="ico"><use href="#i-edit"/></svg>详情</button></div></td>
    </tr>`;
  }).join('');
  $('house-table').querySelector('tbody').innerHTML=rows||'<tr><td colspan="10"><div class="empty"><svg class="ico"><use href="#i-home"/></svg><div>没有符合筛选的房源</div></div></td></tr>';
  $('house-check-all').checked=false;
  document.querySelectorAll('.house-check').forEach(c=>c.onchange=()=>toggleHouseSelect(c.dataset.key,c.checked));
}
function renderHousePager(){
  const self=STATE.housePage,total=STATE.housePages;
  const pages=[];
  const push=n=>{if(n>=1&&n<=total&&!pages.includes(n))pages.push(n)};
  push(1);for(let n=self-1;n<=self+1;n++)push(n);push(total);
  pages.sort((a,b)=>a-b);
  let html=`<button data-page="${Math.max(1,self-1)}" ${self<=1?'disabled':''}><svg class="ico sm"><use href="#i-chevron-left"/></svg></button>`;
  let last=0;
  pages.forEach(n=>{
    if(last&&n-last>1)html+=`<span class="muted" style="padding:0 2px">…</span>`;
    html+=`<button data-page="${n}" class="${n===self?'on':''}">${n}</button>`;last=n;
  });
  html+=`<button data-page="${Math.min(total,self+1)}" ${self>=total?'disabled':''}><svg class="ico sm"><use href="#i-chevron-right"/></svg></button>`;
  $('house-pager').innerHTML=html;
  $('house-pager').querySelectorAll('button[data-page]').forEach(b=>b.onclick=()=>{
    if(b.disabled)return;STATE.housePage=parseInt(b.dataset.page,10)||1;syncHouseHash();loadHouses();
  });
}

function fitHouseTable(){
  const wrap=document.querySelector('#panel-house .table-wrap');
  if(!wrap)return;
  const card=wrap.closest('.table-card');
  const foot=card.querySelector('.table-foot');
  const footH=foot?foot.getBoundingClientRect().height:47;
  const top=wrap.getBoundingClientRect().top;
  const avail=window.innerHeight-top-footH-24;
  const headH=42,rowH=60;
  const rows=Math.max(3,Math.floor((avail-headH)/rowH));
  wrap.style.maxHeight=(headH+rows*rowH)+'px';
}

/* ---------- 批量 ---------- */
function toggleHouseSelect(key,on){if(on)STATE.houseSelected.add(key);else STATE.houseSelected.delete(key);updateBulkBar()}
function updateBulkBar(){
  const n=STATE.houseSelected.size;
  $('house-bulk-count').textContent=`已选择 ${n} 套`;
  $('house-bulk-menu').disabled=!n;
  $('house-bulk-on').disabled=!n;$('house-bulk-off').disabled=!n;$('house-bulk-delete').disabled=!n;$('house-bulk-export').disabled=!n;
  if(!n)$('house-bulk-pop')?.classList.remove('on');
}
async function bulkHouseStatus(status){
  const keys=[...STATE.houseSelected];
  if(!keys.length){toast('先勾选房源');return}
  const label=status==='available'?'待租':'已租';
  if(!await uiConfirm(`把选中的 ${keys.length} 套房源批量设为「${label}」？\n\n只改房态，不删除房源；不会给用户发通知。`,{okText:'确认修改'}))return;
  let ok=0,fail=0;
  for(const key of keys){
    try{
      const r=await api(`/admin/api/house/houses/${encodeURIComponent(key)}`,{method:'PUT',body:JSON.stringify({fields:{status},notifyScope:'none'})});
      if(r.ok)ok++;else fail++;
    }catch(e){fail++}
  }
  toast(`批量修改完成：成功 ${ok} 套${fail?`，失败 ${fail} 套`:''}`,!!fail);
  STATE.houseSelected.clear();loadHouses();
}
async function bulkHouseDelete(){
  const keys=[...STATE.houseSelected];
  if(!keys.length){toast('先勾选房源');return}
  if(!await uiConfirm(`永久删除选中的 ${keys.length} 套房源？\n\n房源和实拍图片/视频会一起移除，不能恢复。`,{okText:'确认永久删除'}))return;
  let ok=0,fail=0;
  for(const key of keys){
    try{
      const r=await api(`/admin/api/house/houses/${encodeURIComponent(key)}/delete`,{method:'POST',body:JSON.stringify({notifyScope:'none'})});
      if(r.ok)ok++;else fail++;
    }catch(e){fail++}
  }
  toast(`批量删除完成：成功 ${ok} 套${fail?`，失败 ${fail} 套`:''}`,!!fail);
  STATE.houseSelected.clear();loadHouses();
}
function bulkHouseExport(){
  const keys=new Set(STATE.houseSelected);
  const rows=STATE.houses.filter(h=>keys.has(h.roomKey));
  if(!rows.length){toast('先勾选房源');return}
  downloadHouseCSV(rows,'房源选中导出');
}
function downloadHouseCSV(rows,name='房源导出'){
  const head=['房号','座','房号（不含座）','房东','户型','租金','状态','实拍图','维护人','更新时间','备注'];
  const lines=[head.join(',')];
  rows.forEach(h=>{
    const vals=[h.roomKey||'',h.tower||'',h.roomNo||'',h.landlord||'',h.layout||'',h.price??'',h.status==='rented'?'已租':'待租',(h.media||[]).length?'有实拍图':'无实拍图',h.updatedBy||'',h.updatedAt||'',(h.remark||'').replace(/\n/g,' ')];
    lines.push(vals.map(v=>`"${String(v).replace(/"/g,'""')}"`).join(','));
  });
  const blob=new Blob(['\ufeff'+lines.join('\n')],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`${name}-${new Date().toISOString().slice(0,10)}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}

/* ---------- 详情 ---------- */
function houseMediaUrl(roomKey,file){return `/admin/api/house/media/${encodeURIComponent(roomKey)}/${encodeURIComponent(file)}`}
function mediaItemHtml(roomKey,m){
  const file=m.fileName||String(m.objectKey||'').split('/').pop()||'';
  const url=houseMediaUrl(roomKey,file);
  const safeFile=esc(file);
  if(m.kind==='video'){
    return `<div class="media-item" title="${safeFile}" onclick="openMediaFromEl(this)" data-kind="video" data-url="${url}">
      <video class="mthumb" src="${url}" preload="metadata" muted playsinline></video><span class="play">▶</span><span class="media-name">${safeFile}</span></div>`;
  }
  return `<div class="media-item" title="${safeFile}" onclick="openMediaFromEl(this)" data-kind="image" data-url="${url}">
    <img class="mthumb" src="${url}" loading="lazy" alt="${safeFile}"><span class="media-name">${safeFile}</span></div>`;
}
function openMediaFromEl(el){openMediaPreview(el.dataset.kind,el.dataset.url,el.title)}
function openMediaPreview(kind,url,name){
  document.getElementById('media-viewer')?.remove();
  const el=document.createElement('div');el.id='media-viewer';
  const cap=document.createElement('div');cap.className='cap';cap.textContent=name||'';
  const close=document.createElement('div');close.className='close';close.textContent='✕';
  close.onclick=e=>{e.stopPropagation();el.remove()};
  el.onclick=()=>el.remove();
  if(kind==='video'){
    const v=document.createElement('video');v.src=url;v.controls=true;v.autoplay=true;v.playsInline=true;v.onclick=e=>e.stopPropagation();el.appendChild(v);
  }else{
    const img=document.createElement('img');img.src=url;img.alt=name||'';img.onclick=e=>e.stopPropagation();el.appendChild(img);
  }
  el.appendChild(close);el.appendChild(cap);document.body.appendChild(el);
}
function captureVideoThumbs(){
  document.querySelectorAll('#modal video.mthumb').forEach(v=>{
    if(v.dataset.thumbDone)return;v.dataset.thumbDone='1';
    const grab=()=>{
      try{
        if(!v.videoWidth)return;
        const c=document.createElement('canvas');c.width=v.videoWidth;c.height=v.videoHeight;
        c.getContext('2d').drawImage(v,0,0,c.width,c.height);
        const img=document.createElement('img');img.className='mthumb';img.src=c.toDataURL('image/jpeg',0.8);img.alt='视频首帧';
        v.replaceWith(img);
      }catch(e){}
    };
    if(v.readyState>=2){v.currentTime=0.05;v.addEventListener('seeked',grab,{once:true})}
    else{v.addEventListener('loadeddata',()=>{v.currentTime=0.05;v.addEventListener('seeked',grab,{once:true})},{once:true})}
  });
}
async function houseDetail(i){
  const base=STATE.houses[i];if(!base)return;
  try{
    const d=await api(`/admin/api/house/houses/${encodeURIComponent(base.roomKey)}`);
    renderHouseDetail(d.house||base);
  }catch(e){renderHouseDetail(base)}
}
async function openHouseByKey(key){
  try{
    const d=await api(`/admin/api/house/houses/${encodeURIComponent(key)}`);
    if(!d.ok){toast('房源不存在或已删除',true);return}
    renderHouseDetail(d.house);
  }catch(e){toast('房源读取失败：'+e.message,true)}
}
function renderHouseDetail(h){
  const LABEL={roomNo:'房号（不含座号）',tower:'座',landlord:'房东',layout:'户型',price:'租金',password:'密码',remark:'备注'};
  const f=(k,v)=>`<div class="field"><label>${LABEL[k]||k}</label><input id="f-${k}" value="${esc(v)}"></div>`;
  const ledger=(h.ledger||[]).map(e=>`<li><strong>${esc(e.at||e.ts||'')}</strong> · ${esc(e.operator||'')} · ${esc(e.action||'')}${e.detail?'：'+esc(e.detail):''}</li>`).join('');
  const media=(h.media||[]).map(m=>mediaItemHtml(h.roomKey,m)).join('');
  openModal(`<div class="modal-close"><button class="btn ghost sm" onclick="closeModal()">关闭</button></div>
    <h3>${esc(h.roomKey||h.roomNo)} · 房源详情</h3>
    <div class="detail-grid">
      <div class="field"><label>完整房号</label><div class="muted">${esc(h.roomKey||h.roomNo)}</div></div>
      ${f('roomNo',h.roomNo)}${f('tower',h.tower)}${f('landlord',h.landlord)}${f('layout',h.layout)}
      ${f('price',h.price)}${f('password',h.password)}${f('remark',h.remark)}
      <div class="field"><label>状态</label><select id="f-status"><option value="available" ${h.status==='available'?'selected':''}>待租</option><option value="rented" ${h.status==='rented'?'selected':''}>已租</option></select></div>
      <div class="field"><label>同步修订号（全局）</label><div class="muted">${esc(h.revision??'—')}</div></div>
      <div class="field"><label>最后维护人</label><div class="muted">${esc(h.updatedBy||'—')}</div></div>
      <div class="field"><label>最后更新时间</label><div class="muted">${esc(fmtTime(h.updatedAt))}</div></div>
    </div>
    <div class="field"><label>媒体（${(h.media||[]).length}）</label><div class="media">${media||'<span class="media-empty">无实拍图片或视频</span>'}</div></div>
    <div class="field"><label>账本</label><ul class="ledger">${ledger||'<li class="muted">无记录</li>'}</ul></div>
    ${notifyPicker('all')}
    <div class="row">
      <button class="btn primary" id="m-ok">保存修改</button>
      <button class="btn danger ghost" onclick="houseDelete('${esc(h.roomKey)}',pickScope())">删除房源</button>
      <button class="btn ghost" onclick="closeModal()">取消</button>
    </div>`,
    async()=>{
      const fields={roomNo:$('f-roomNo').value,tower:+$('f-tower').value,landlord:$('f-landlord').value,
        layout:$('f-layout').value,price:+$('f-price').value,password:$('f-password').value,
        remark:$('f-remark').value,status:$('f-status').value};
      const r=await api(`/admin/api/house/houses/${encodeURIComponent(h.roomKey)}`,
        {method:'PUT',body:JSON.stringify({fields,notifyScope:pickScope()})});
      closeModal();if(r.ok){toast('房源已保存');loadHouses()}else toast('保存失败：'+(r.detail||r.error),true);
    },true,true);
  setTimeout(captureVideoThumbs,120);
}
async function houseDelete(key,scope='none'){
  if(!await uiConfirm(`永久删除房源 ${key}？\n\n房源和实拍图片/视频会一起移除，不能恢复。`,{okText:'确认永久删除'}))return;
  const r=await api(`/admin/api/house/houses/${encodeURIComponent(key)}/delete`,{method:'POST',body:JSON.stringify({notifyScope:scope||'none'})});
  if(r.ok){closeModal();toast('房源已删除');loadHouses()}else toast('删除失败：'+(r.detail||r.error),true);
}

/* ---------- 用户与权限（合并表） ---------- */
function roleName(k){return ({admin:'管理员',normal:'普通用户',single:'单一用户'})[k]||'普通用户'}
function cleanDevice(name,uname){
  let v=String(name||'—');
  const u=String(uname||'').trim();
  if(u&&v.startsWith(u+'的'))v=v.slice(u.length+1);
  return v;
}
function meterCountOf(masked,token){
  const t=(STATE.meterTenants||[]).find(x=>x.tokenMasked===masked||(token&&x.token===token));
  return (t?.meters||[]).length||0;
}
function roleOptions(selected){
  return ['admin','normal','single'].map(k=>`<option value="${k}" ${selected===k?'selected':''}>${roleName(k)}</option>`).join('');
}
function findHouseUser(u){
  return (STATE.houseUsers||[]).find(x=>{
    // 已绑定推送：用 notify 令牌对齐；未绑定推送的纯 App 租户：用租户令牌对齐。
    if(x.notifyTokenMasked && x.notifyTokenMasked===u.tokenMasked) return true;
    if(u.tenantTokenMasked && x.tenantToken===u.tenantTokenMasked) return true;
    return u.notifyBound===false && x.tenantToken && x.tenantToken===u.tokenMasked;
  })||null;
}
async function loadUsers(){
  const q=($('users-q')?.value||STATE.usersQuery||'').trim();STATE.usersQuery=q;
  try{
    const [p,h,m]=await Promise.all([api('/admin/api/push/overview'),api('/admin/api/house/users'),api('/admin/api/meter/tenants')]);
    if(!p.ok)return;
    STATE.push=p;STATE.houseUsers=h.users||[];STATE.meterTenants=m.tenants||[];
    renderUsers();
  }catch(e){toast('用户读取失败：'+e.message,true)}
}
function renderUsers(){
  const roles=STATE.push?.roles||[{key:'admin',name:'管理员'},{key:'normal',name:'普通用户'},{key:'single',name:'单一用户'}];
  const q=(STATE.usersQuery||'').toLowerCase();
  const all=(STATE.push?.users||[]).map((u,i)=>({u,i,hu:findHouseUser(u)})).filter(x=>{
    if(!q)return true;
    return `${x.u.username||''} ${x.u.tokenMasked||''} ${(x.u.devices||[]).map(d=>d.name||'').join(' ')} ${x.hu?.device||''}`.toLowerCase().includes(q);
  });
  const houseOnly=(STATE.houseUsers||[]).filter(x=>{
    const pushers=STATE.push?.users||[];
    if(x.notifyTokenMasked && pushers.some(u=>u.tokenMasked===x.notifyTokenMasked)) return false;
    // 纯 App 用户已在 push.overview 里以“未绑定推送”出现一次；这里不能再列第二行。
    // 老租户没有 notify 档案时，用 overview 带回的 tenantTokenMasked 兜底对齐。
    return !pushers.some(u=>(u.tenantTokenMasked&&u.tenantTokenMasked===x.tenantToken)
      || (u.notifyBound===false&&u.tokenMasked===x.tenantToken));
  }).filter(x=>!q||`${x.username||''} ${x.device||''}`.toLowerCase().includes(q));
  const rows=all.map(({u,i,hu})=>{
    // 纯 App 租户没有 notify 设备数组，设备信息在 houseUsers 里；合并后仍要显示这台设备。
    const devices=(u.devices||[]).length||hu?.devicesCount||0;
    const deviceNames=(u.devices||[]).map(d=>cleanDevice(d.name,u.username)).filter(Boolean)
      .join('、')||(hu?.device?cleanDevice(hu.device,u.username):'')||'—';
    const ch=[];
    const pushEnabled=u.pushEnabled??u.enabled;
    const pushBound=u.notifyBound!==false;
    ch.push({key:'push',label:pushBound?`推送权限 ${pushEnabled?'开':'关'}`:'未绑定推送',on:pushBound&&!!pushEnabled});
    if(u.bark?.configured)ch.push({key:'bark',label:`Bark ${u.bark?.enabled?'开':'关'}`,on:!!pushEnabled&&!!u.bark?.enabled});
    if(u.wechat?.configured||u.wechat?.enabled)ch.push({key:'wechat',label:`微信 ${u.wechat?.enabled?'开':'关'}`,on:!!pushEnabled&&!!u.wechat?.enabled});
    if(u.wecom?.userId)ch.push({key:'wecom',label:`企微 ${u.wecom?.enabled?'开':'关'}`,on:!!pushEnabled&&!!u.wecom?.enabled});
    const access=hu?hu.houseAccess:u.houseAccess;
    const roleSel=`<select id="user-role-${i}" style="width:104px;height:30px;font-size:10.5px">${roleOptions(u.role)}</select>`;
    return `<tr>
      <td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((u.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(u.username||'未命名')}</b><span>${esc(u.tokenMasked||'')}</span></span></div></td>
      <td>${roleSel}</td>
      <td>${devices} 台<div class="subtitle">${esc(deviceNames)}</div></td>
      <td>${access?`<button class="chip green" onclick="toggleHouseAccessByMask('${esc(hu?.tenantToken||'')}',false,'${esc(u.username||u.tokenMasked)}')" title="点击关闭房源接入"><span class="dot"></span>已开启</button>`:`<button class="chip gray" onclick="toggleHouseAccessByMask('${esc(hu?.tenantToken||'')}',true,'${esc(u.username||u.tokenMasked)}')" title="点击开启房源接入"><span class="dot"></span>已关闭</button>`}</td>
      <td>${meterCountOf(u.tokenMasked,hu?.tenantToken)} 块</td>
      <td>${ch.length?ch.map(x=>`<span class="tag ${x.on?(x.key==='wechat'?'b':'g'):'gray'}">${esc(x.label)}</span>`).join(' '):'<span class="tag gray">未配置</span>'}<div class="subtitle">${esc(u.channelStatus?.summary||'')}</div></td>
      <td>${esc(fmtTime(u.updatedAt))}</td>
      <td><div class="row-actions"><button class="row-btn" onclick="saveUserRole(${i})">保存身份</button>${u.notifyBound===false?'<span class="muted" style="font-size:10.5px">无推送档案</span>':`<button class="row-btn" onclick="pushUserSettingsById(${i})">推送设置</button>`}<button class="row-btn danger" onclick="deleteUser(${i})">删除</button></div></td>
    </tr>`;
  }).join('');
  const orphanRows=houseOnly.map((hu,idx)=>`<tr>
      <td><div class="room-cell"><span class="landlord-avatar" style="width:28px;height:28px">${esc((hu.username||'?').slice(-1))}</span><span class="room-txt"><b>${esc(hu.username||'未绑定推送用户')}</b><span>${esc(hu.notifyTokenMasked||hu.tenantToken||'')}</span></span></div></td>
      <td><span class="muted">—</span></td>
      <td>${hu.devicesCount||0} 台<div class="subtitle">${esc(cleanDevice(hu.device,hu.username))}</div></td>
      <td><button class="chip ${hu.houseAccess?'green':'gray'}" onclick="toggleHouseAccessByMask('${esc(hu.tenantToken)}',${hu.houseAccess?'false':'true'},'${esc(hu.username||hu.device||'该用户')}')"><span class="dot"></span>${hu.houseAccess?'已开启':'已关闭'}</button></td>
      <td>${meterCountOf(hu.notifyTokenMasked,hu.tenantToken)} 块</td>
      <td>${hu.notifyBound?'<span class="tag g">已绑定</span>':'<span class="tag gray">未绑定</span>'}</td>
      <td>${esc(fmtTime(hu.updatedAt))}</td>
      <td><span class="muted">—</span></td>
    </tr>`).join('');
  $('user-table').querySelector('tbody').innerHTML=rows+orphanRows||'<tr><td colspan="8"><div class="empty"><svg class="ico"><use href="#i-users"/></svg><div>没有匹配的用户</div></div></td></tr>';
  const summary=STATE.push?.summary||{};
  const hu=STATE.houseUsers||[];
  $('users-summary').innerHTML=`
    <div class="mini-stat"><b>${summary.users||0}</b><span>推送用户</span></div>
    <div class="mini-stat"><b>${hu.filter(x=>x.houseAccess).length}</b><span>房源已开启</span></div>
    <div class="mini-stat"><b>${hu.filter(x=>!x.houseAccess).length}</b><span>房源已关闭</span></div>
    <div class="mini-stat"><b>${(STATE.push?.users||[]).reduce((n,u)=>n+(u.devicesCount||0),0)}</b><span>接收设备</span></div>`;
}
$('users-refresh').onclick=()=>loadUsers();
$('users-q').addEventListener('input',e=>{STATE.usersQuery=e.target.value.trim();renderUsers()});
async function saveUserRole(i){
  const u=STATE.push.users[i];const sel=$('user-role-'+i);
  if(!u||!sel){toast('用户列表已变化，请刷新',true);return}
  const r=await api(`/admin/api/push/users/${encodeURIComponent(u.userToken)}/role`,{method:'POST',body:JSON.stringify({role:sel.value})});
  if(r.ok){toast('身份已保存');loadUsers();loadTarget()}else toast(r.error||'保存失败',true);
}
async function deleteUser(i){
  const u=STATE.push.users[i];if(!u)return;
  const name=u.username||u.tokenMasked||'该用户';
  if(!await uiConfirm(`确定删除「${name}」？\n\n删除后会立即断开此用户所有服务器通道；App 下次联网会弹窗提示。\n房源数据不会被删除。`,{okText:'确认删除'}))return;
  const r=await api('/admin/api/users/'+encodeURIComponent(u.userToken),{method:'DELETE'});
  if(r.ok){toast(`已删除 ${name}，断开 ${r.removedTenants||0} 条租户通道`);loadUsers();loadTarget();loadHouseUsersLite();loadPush()}
  else toast(r.error||'删除失败',true);
}
async function toggleHouseAccessByMask(tenantMask,next,label){
  if(!tenantMask){toast('该用户没有房源租户记录，无法切换',true);return}
  if(!await uiConfirm(`确认${next?'开启':'关闭'} ${label||'该用户'} 的房源板块接入？\n\n关闭后即使推送中心仍订阅房源，也不会收到房源通知。`,{okText:next?'确认开启':'确认关闭'}))return;
  const r=await api(`/admin/api/house/users/${encodeURIComponent(tenantMask)}/access`,{method:'POST',body:JSON.stringify({enabled:next})});
  if(r.ok){toast(next?'房源接入已开启':'房源接入已关闭');loadUsers();loadPush()}else toast('失败：'+(r.detail||r.error),true);
}
async function loadHouseUsersLite(){
  try{const d=await api('/admin/api/house/users');if(d.ok)STATE.houseUsers=d.users||[]}catch(e){}
}
function houseAccessToggle(i){const u=STATE.houseUsers[i];if(u)toggleHouseAccessByMask(u.tenantToken,!u.houseAccess,u.username||u.device)}

/* ---------- 房源筛选弹窗 / 导出 / 新增 ---------- */
function openHouseFilterModal(){
  openModal(`<h3>筛选与导出</h3>
    <div class="hint-box">当前筛选：<b id="fm-note">${esc($('house-filter-note').textContent)}</b><br>筛选条件会写进地址栏，刷新或分享链接都能还原。</div>
    <div class="row" style="margin-top:14px;flex-wrap:wrap">
      <button class="btn primary" id="fm-save">保存当前筛选</button>
      <button class="btn ghost" id="fm-clear">清除筛选</button>
      <button class="btn ghost" id="fm-json">导出 JSON</button>
      <button class="btn ghost" onclick="closeModal()">关闭</button>
    </div>
    <p class="subtitle" style="margin-top:12px">保存后，下次进入房源页会自动带出这套筛选；不清除就一直保留。</p>`);
  $('fm-save').onclick=()=>{saveHouseFilter();closeModal()};
  $('fm-clear').onclick=()=>{clearHouseFilter();closeModal()};
  $('fm-json').onclick=()=>{closeModal();exportHouseJSON()};
}
function saveHouseFilter(){
  localStorage.setItem('admin.house.filter',JSON.stringify({q:$('h-q').value.trim(),tower:$('h-tower').value,status:$('h-status').value}));
  toast('当前筛选已保存，下次进入房源页自动恢复');
}
function clearHouseFilter(){
  $('h-q').value='';$('h-tower').value='';$('h-status').value='';STATE.housePage=1;
  localStorage.removeItem('admin.house.filter');paintHouseFilterButtons();syncHouseHash();loadHouses();
}
async function fetchAllFilteredHouses(){
  const q=new URLSearchParams({q:$('h-q').value.trim(),tower:$('h-tower').value,status:$('h-status').value,page:'1',limit:'5000'});
  const d=await api('/admin/api/house/houses?'+q);
  if(!d.ok)throw new Error(d.error||'读取失败');
  return d.houses||[];
}
async function exportHouseCSV(){
  try{const rows=await fetchAllFilteredHouses();downloadHouseCSV(rows,'房源导出');toast(`已导出 ${rows.length} 套房源`)}catch(e){toast('导出失败：'+e.message,true)}
}
async function exportHouseJSON(){
  try{
    const rows=await fetchAllFilteredHouses();
    const blob=new Blob([JSON.stringify({exportedAt:new Date().toISOString(),count:rows.length,houses:rows},null,2)],{type:'application/json;charset=utf-8'});
    const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`房源导出-${new Date().toISOString().slice(0,10)}.json`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
    toast(`已导出 ${rows.length} 套房源 JSON`);
  }catch(e){toast('导出失败：'+e.message,true)}
}
function openHouseCreate(){
  openModal(`<h3>新增房源</h3>
    <div class="field"><label>完整房号 <span class="muted">（2- 开头表示 2 座，否则 1 座）</span></label><input id="m-roomKey" placeholder="例如 1-1421上 / 2-1418下"></div>
    <div class="form-grid">
      <div class="field"><label>房东</label><input id="m-landlord" placeholder="例如 康 / 业主"></div>
      <div class="field"><label>户型</label><input id="m-layout" placeholder="例如 单间上层 / 复式"></div>
      <div class="field"><label>租金（元）</label><input id="m-price" type="number" min="0" step="1" placeholder="900"></div>
      <div class="field"><label>房态</label><select id="m-status"><option value="available">待租</option><option value="rented">已租</option></select></div>
      <div class="field"><label>密码（可选）</label><input id="m-password" placeholder="留空表示无"></div>
      <div class="field"><label>备注（可选）</label><input id="m-remark" placeholder="只有明确需要才填，例如 全屋定制"></div>
    </div>
    ${notifyPicker('all')}
    <p class="subtitle">保存后会写入服务器房源库；实拍图片/视频请在 App 或详情里补。</p>
    <div class="row"><button class="btn primary" id="m-ok">保存房源</button><button class="btn ghost" onclick="closeModal()">取消</button></div>`,async()=>{
    const roomKey=$('m-roomKey').value.trim();
    const landlord=$('m-landlord').value.trim();
    const layout=$('m-layout').value.trim();
    const price=Number($('m-price').value);
    if(!roomKey){toast('请填写完整房号',true);return}
    if(!landlord){toast('请填写房东',true);return}
    if(!Number.isFinite(price)||price<0){toast('租金必须是 0 或正数',true);return}
    const tower=roomKey.startsWith('2-')?2:1;
    const roomNo=roomKey.replace(/^[12]-/,'');
    const fields={roomKey,roomNo,tower,landlord,layout,price,password:$('m-password').value,remark:$('m-remark').value,status:$('m-status').value};
    const r=await api('/admin/api/house/houses',{method:'POST',body:JSON.stringify({roomKey,fields,notifyScope:pickScope()})});
    if(r.ok){closeModal();toast('房源已新增');loadHouses();loadDashboard()}else toast('新增失败：'+(r.detail||r.error||'未知错误'),true);
  },true);
}
