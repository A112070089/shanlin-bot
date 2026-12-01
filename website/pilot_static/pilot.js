// DOUBTS-SHANLIN-HOME-V4
// DOUBTS-SHANLIN-ADMIN-ENTRY-V3
// DOUBTS-SHANLIN-PASSWORD-V1
/* 頤典公版管理 v5：山林舊資料唯讀；頤典獨立設定；原網站不寫回。 */
(() => {
  'use strict';
  const CLINIC = { shanlin:'山林診所', yidian:'頤典診所' };
  const CATEGORY = [
    ['cardiovascular','心臟與血管'],
    ['pulmonary','肺部與呼吸'],
    ['hepatobiliary_gastrointestinal','肝膽與腸胃'],
    ['renal_urology','腎臟與泌尿'],
    ['other_value_added','抽血與全身健康']
  ];
  const $ = id => document.getElementById(id);
  const api='/api/pilot';
  let clinic=null, publicData=null, csrf='', draft=null, savedDraft=false, draftRevision=null;
  let adminState=null, screen='chooser', workingDepartments=[], workingPhysicians=[], currentPane='overview';
  let sourceCatalog=null, sourceLoading=false, configDirty=false, staffDirty=false, staffSaving=false;
  let lastStableRoute=location.pathname+location.search+location.hash;
  const money=n=>Number.isInteger(n)?'NT$'+n.toLocaleString('zh-TW'):'價格待確認';
  const escapeHTML=value=>String(value ?? '').replace(/[&<>"']/g,ch=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':'&quot;',"'":'&#39;'}[ch]));
  const text=(id,value)=>{ if($(id)) $(id).textContent=String(value??''); };
  const isKnown=id=>Object.hasOwn(CLINIC,id);
  let toastTimer;
  function toast(message,error=false){
    const el=$('notification');clearTimeout(toastTimer);
    el.textContent=message;el.classList.toggle('error',error);el.hidden=false;
    toastTimer=setTimeout(()=>{el.hidden=true;},5200);
  }
  async function request(path,options={}){
    const h=new Headers(options.headers||{});
    if(options.body instanceof FormData){ /* browser manages multipart */ }
    else if(options.body && typeof options.body==='object'){
      h.set('Content-Type','application/json');options.body=JSON.stringify(options.body);
    }
    if(options.method && options.method.toUpperCase()!=='GET' && csrf){h.set('X-Pilot-CSRF',csrf);}
    const r=await fetch(api+path,{credentials:'same-origin',cache:'no-store',...options,headers:h});
    const obj=await r.json().catch(()=>({}));
    if(!r.ok){
      const detail=typeof obj.detail==='string'?obj.detail:`操作失敗（HTTP ${r.status}）`;
      const error=new Error(detail);
      error.status=r.status;
      throw error;
    }
    return obj;
  }
  const show=(name)=>{
    screen=name;
    if(name!=='adminView')resetQuestionAdmin();
    if($('qAdminTab'))$('qAdminTab').hidden=!(name==='adminView'&&clinic==='shanlin');
    if($('shanlinHomeLink'))$('shanlinHomeLink').hidden=!(name==='adminView' && clinic==='shanlin');
    if($('myAccountBtn')){
      $('myAccountBtn').hidden=!(name==='adminView' && ['yidian','shanlin'].includes(clinic));
    }

    // Clinic pages never display cross-clinic or system-admin navigation.
    const clinicScreen = [
      'clinicView',
      'adminLogin',
      'adminView',
      'changePasswordView'
    ].includes(name);

    // Only authenticated system management shows cross-clinic navigation.
    for (const id of ['navClinics', 'navPlatform']) {
      const item = $(id);
      if (item) item.style.display = name === 'platformView' ? '' : 'none';
    }
    for (const id of ['navHome', 'navAdmin']) {
      const item = $(id);
      if (item) item.style.display =
        ['chooser', 'platformLogin'].includes(name) ? 'none' : '';
    }
    for(const view of ['chooser','clinicView','adminLogin','adminView','platformLogin','platformView','changePasswordView']) $(view).hidden=(view!==name);
    document.title=(clinic?CLINIC[clinic]+'｜':'')+'頤典公版示範';
    window.scrollTo({top:0,behavior:'instant'});
    lastStableRoute=location.pathname+location.search+location.hash;
  };
  function goChooser(){
    clinic=null;publicData=null;csrf='';draft=null;savedDraft=false;adminState=null;sourceCatalog=null;configDirty=false;staffDirty=false;legacyPublicPreview=null;
    history.pushState({},'', '/pilot');show('chooser');
  }
  async function pickClinic(id,mode='public'){
    if(!isKnown(id)){goChooser();return;}
    clinic=id;csrf='';draft=null;adminState=null;sourceCatalog=null;configDirty=false;staffDirty=false;legacyPublicPreview=null;
    const url=new URL(location.href);url.pathname='/pilot';url.searchParams.set('clinic',id);
    if(mode==='admin')url.searchParams.set('view','admin');else url.searchParams.delete('view');
    history.pushState({},'',url.pathname+url.search);
    if(mode==='admin')await openAdmin();else await openPublic();
  }
  function updateViewQuery(view){
    if(!clinic)return;
    const url=new URL(location.href);url.searchParams.set('clinic',clinic);
    if(view==='admin')url.searchParams.set('view','admin');else url.searchParams.delete('view');
    history.replaceState({},'',url.pathname+url.search);
  }
  async function openPublic(){
    if(!clinic){goChooser();return;}
    updateViewQuery('public');show('clinicView');
    try{
      publicData=await request('/clinics/'+clinic+'/public');
      text('publicClinicName',publicData.clinic.name);
      text('publicIntro',publicData.clinic.intro||'歡迎使用頤典公版展示網站');
      for(const [id,key] of [['publicPhone','phone'],['publicAddress','address'],['publicHours','hours'],['publicDirections','directions']]){
        text(id,publicData.clinic[key]||'尚未設定');
        $(id).parentElement.classList.toggle('is-empty',!publicData.clinic[key]);
      }
      renderPublicCatalog();
      renderPublicStaff();
    }catch(err){toast(err.message,true);}
  }
  function renderPublicCatalog(){
    const data=publicData;const items=data?.items||[];
    const source=data?.catalogSource;
    text('catalogBadge',source==='legacy_file_unverified_preview'
      ? items.length+' 項待核對的原站檔案資料（唯讀）'
      : items.length+' 個已發布於公版的項目');
    const container=$('publicCatalog');container.replaceChildren();
    if(!items.length){container.innerHTML='<div class="empty-state">'+(clinic==='shanlin'
       ? '目前找不到原山林檢查目錄來源檔。請檢查 website/自費項目對話資料庫.json，勿以空白資料取代原網站內容。'
       : '頤典診所尚未匯入並發布自費健檢項目。')+'</div>';return;}
    if(source==='legacy_file_unverified_preview'){
      const n=document.createElement('p');n.className='source-note';
      n.textContent='這是目前本機預約網站資料檔的唯讀預覽；尚未驗證該檔案的診所歸屬，不能視為山林正式目錄，也不保證與 Railway 版本相同。';
      container.append(n);
    }
    for(const [cat,name] of CATEGORY){
      const list=items.filter(x=>x.categoryId===cat);
      if(!list.length)continue;
      const section=document.createElement('section');section.className='catalog-category';
      const title=document.createElement('h3');title.textContent=name;section.appendChild(title);
      const cards=document.createElement('div');cards.className='catalog-cards';
      for(const item of list){
        const card=document.createElement('article');card.className='catalog-card';
        card.innerHTML=`<strong>${escapeHTML(item.name)}</strong><p>${escapeHTML(item.description||'請洽詢診所了解檢查內容')}</p><span class="price">${money(item.price)}</span>`;
        cards.appendChild(card);
      }
      section.appendChild(cards);container.appendChild(section);
    }
    // Published items are read-only catalog entries; no fake appointment form in v3.
  }
  function renderPublicStaff(){
    const holder=$('publicMedicalStaff');holder.replaceChildren();
    const deps=(publicData?.clinic?.departments||[]).filter(d=>d.enabled);
    const docs=(publicData?.clinic?.physicians||[]).filter(p=>p.enabled);
    if(!deps.length){holder.textContent='診所尚未設定科別與醫師。';return;}
    for(const dep of deps){
      const card=document.createElement('article');card.className='staff-public-card';
      const title=document.createElement('strong');title.textContent=dep.name;card.append(title);
      const names=docs.filter(p=>p.departmentId===dep.id).map(p=>p.name+(p.title?'（'+p.title+'）':''));
      const detail=document.createElement('p');detail.textContent=names.join('、')||'尚未提供醫師名單';card.append(detail);holder.append(card);
    }
  }
  async function openAdmin(){
    if(!clinic){goChooser();return;}
    updateViewQuery('admin');text('adminLoginTitle',CLINIC[clinic]+'｜管理員登入');
    const entering=clinic;
    $('shanlinLoginBlock').hidden=entering!=='shanlin';
    $('yidianLoginBlock').hidden=entering!=='yidian';
    // Separate elements and autocomplete scopes prevent cross-clinic autofill.
    // Never expose the internal Shanlin session identifier as Yidian's account.
    $('shanlinLoginPassword').value='';
    $('shanlinLoginError').hidden=true;
    $('yidianLoginError').hidden=true;
    $('yidianLoginPassword').value='';
    $('legacyPreviewPassword').value='';
    if($('yidianLoginUsername').value==='shanlin_legacy')$('yidianLoginUsername').value='';
    text('clinicLoginNote','請輸入所屬診所的管理帳號與密碼。');
    try{
      const sess=await request('/admin/session');
      if(sess.clinicId===entering && sess.role==='clinic_admin'){
        csrf=sess.csrf;if(sess.mustChangePassword){openClinicPasswordPage(true);return;}
        await loadAdminState();return;
      }
    }catch(_){/* no session */}
    csrf='';show('adminLogin');
    if(entering==='yidian'){
      // A stale saved 'shanlin_legacy' value is always rejected/cleared.
      setTimeout(()=>{if(clinic==='yidian'&&$('yidianLoginUsername').value==='shanlin_legacy')$('yidianLoginUsername').value='';},100);
      await updateYidianAccountNotice(entering);
    }
  }
  async function updateYidianAccountNotice(expectedClinic){
    try{
      const status=await request('/clinics/yidian/account-status');
      if(clinic!==expectedClinic)return;
      $('yidianLoginButton').disabled=!status.accountProvisioned;
      $('goYidianProvision').hidden=!!status.accountProvisioned;
      // No Firebase implementation details belong on the login screen.
      $('yidianAccountNotice').hidden=!!status.accountProvisioned;
      text('yidianAccountNotice',status.accountProvisioned?'':
        '本診所尚未建立管理帳號，請聯絡平台管理員。');
    }catch(err){
      if(clinic===expectedClinic){
        text('yidianAccountNotice','暫時無法確認管理帳號狀態，請稍後再試。');
        $('yidianAccountNotice').hidden=false;
      }
    }
  }
  let loginInFlight=false;
  function loginFailureMessage(err, which){
    if(err.status===401)return '帳號或密碼不正確，請再試一次。';
    if(err.status===429)return '登入嘗試次數較多，請稍後再試。';
    if(err.status===409)return which==='shanlin'
      ? '本次登入未完成：無法確認山林原後台的診所歸屬。請管理者核對來源設定。'
      : '帳號與所選診所不符，請確認登入入口。';
    if(err.status===503 || (err.status>=500))return '驗證服務暫時無法連線，請稍後再試。';
    return '登入未完成，請確認資料及網路連線後再試。';
  }
  async function login(event){
    event.preventDefault();if(!clinic || loginInFlight)return;
    const loggingClinic=clinic;
    const submit=$((loggingClinic==='shanlin')?'shanlinLoginButton':'yidianLoginButton');
    const wasDisabled=submit.disabled;
    loginInFlight=true;submit.disabled=true;
    $('shanlinLoginError').hidden=true;
    $('yidianLoginError').hidden=true;
    try{
      const username=$(loggingClinic==='shanlin'?'shanlinLoginUsername':'yidianLoginUsername').value.trim();
      const passwordField=$(loggingClinic==='shanlin'?'shanlinLoginPassword':'yidianLoginPassword');
      const password=passwordField.value;
      passwordField.value='';
      // Both clinics use the same JSON login contract.
      // Server checks the clinic-specific identity before issuing a session.
      const sess=await request('/admin/login',{method:'POST',body:{
        clinicId:loggingClinic,username,password
      }});
      csrf=sess.csrf;
      if(sess.mustChangePassword){openClinicPasswordPage(true);toast('請先修改頤典診所的初始密碼');return;}
      await loadAdminState();toast('已登入 '+CLINIC[loggingClinic]+' 的專屬後台');
    }catch(err){
      const message=loginFailureMessage(err,loggingClinic);
      const errorBox=$(loggingClinic==='shanlin'?'shanlinLoginError':'yidianLoginError');
      if(clinic===loggingClinic){errorBox.textContent=message;errorBox.hidden=false;}
      // Inline feedback is enough: avoid a second alarming red toast.
    }finally{
      loginInFlight=false;
      // Restore the original state; do not re-enable an unprovisioned account.
      submit.disabled=wasDisabled;
    }
  }
  async function openPlatform(){
    clinic=null;publicData=null;draft=null;adminState=null;sourceCatalog=null;
    history.pushState({},'', '/pilot?view=platform');
    try{
      const sess=await request('/admin/session');
      if(sess.role==='platform_admin'){
        csrf=sess.csrf;await loadPlatformState();return;
      }
    }catch(_){/* no platform session */}
    csrf='';show('platformLogin');
  }
  async function platformLogin(event){
    event.preventDefault();
    try{
      const sess=await request('/platform/login',{method:'POST',body:{
        username:$('platformUsername').value.trim(),password:$('platformPassword').value}});
      $('platformPassword').value='';csrf=sess.csrf;
      await loadPlatformState();toast('已登入頤典平台總管理後台');
    }catch(err){toast(err.message,true);}
  }
  let yidianProvisioned=false;
  async function loadPlatformState(){
    try{
      const state=await request('/platform/state');
      yidianProvisioned=!!state.clinics.find(x=>x.clinicId==='yidian')?.provisioned;
      $('provisionBtn').textContent=yidianProvisioned?'重設頤典診所帳號':'建立頤典診所帳號';
      const rows=$('platformClinicRows');rows.replaceChildren();
      for(const item of state.clinics){
        const card=document.createElement('div');card.className='platform-clinic-card';
        const title=document.createElement('strong');title.textContent=item.name;
        const desc=document.createElement('p');desc.textContent=item.clinicId==='shanlin'
          ? '沿用山林 Railway 原後台密碼；不會另外建立公版密碼。'
          : item.provisioned?('已建立本機公版帳號：'+item.username+'。Firebase 狀態須另外驗證。')
                           :'本機公版管理帳號尚未建立，請由平台管理員開通。';
        const chip=document.createElement('span');chip.className='chip';chip.textContent=item.clinicId==='shanlin'
          ? (item.bridgeEnabled?'橋接設定已啟用（須啟動原後端）':'舊驗證橋接未啟用')
          : (item.provisioned?'已建立試行帳號':'尚未開通帳號');
        card.append(title,desc,chip);rows.append(card);
      }
      const yidianDb=state.firebaseProvisioning?.yidian;
      text('platformFirebaseNotice', '頤典：'+(yidianDb?.notice || '尚未確認本機公版資料庫設定')+
            ' 山林與頤典使用獨立資料來源，不得共用服務帳戶或資料庫路徑。');
      show('platformView');
    }catch(err){toast(err.message,true);}
  }
  async function provision(event){
    event.preventDefault();
    const username=$('newClinicUsername').value.trim();
    const password=$('newClinicPassword').value;
    if(password!==$('confirmClinicPassword').value){toast('兩次輸入的初始密碼不一致',true);return;}
    if(password.length<12){toast('初始密碼至少需要 12 字元',true);return;}
    if(yidianProvisioned&&!confirm('頤典診所已經有帳號。確定重設？原本的公版管理員登入將立即失效。'))return;
    try{
      await request('/platform/clinics/yidian/account',{method:'POST',body:{username,password,reset:yidianProvisioned}});
      $('newClinicPassword').value='';$('confirmClinicPassword').value='';
      await loadPlatformState();toast('頤典診所管理帳號已建立；請以安全管道交付初始密碼。');
    }catch(err){toast(err.message,true);}
  }
  function openClinicPasswordPage(forced=false){
    if(!['yidian','shanlin'].includes(clinic)){
      toast('此功能僅供診所管理員使用',true);
      return;
    }
    for(const id of ['oldClinicPassword','newClinicOwnPassword','newClinicOwnPassword2']){
      $(id).value='';
    }
    text('changePasswordTitle',
      forced ? '變更頤典診所初始密碼' : '修改'+CLINIC[clinic]+'管理員密碼');
    text('changePasswordHint',
      forced ? '首次登入須先修改初始密碼。'
             : '請輸入目前密碼及新密碼；完成後需要重新登入。');
    $('cancelChangePassword').hidden=forced;
    show('changePasswordView');
  }

  function cancelClinicPasswordPage(){
    for(const id of ['oldClinicPassword','newClinicOwnPassword','newClinicOwnPassword2']){
      $(id).value='';
    }
    $('cancelChangePassword').hidden=true;
    if(['yidian','shanlin'].includes(clinic) && adminState){
      show('adminView');
    }else{
      openAdmin();
    }
  }

  async function changeClinicPassword(event){
    event.preventDefault();
    const oldPassword=$('oldClinicPassword').value;
    const newPassword=$('newClinicOwnPassword').value;
    if(newPassword!==$('newClinicOwnPassword2').value){toast('兩次輸入的新密碼不一致',true);return;}
    try{
      await request('/admin/change-password',{method:'POST',body:{oldPassword,newPassword}});
      for(const id of ['oldClinicPassword','newClinicOwnPassword','newClinicOwnPassword2'])$(id).value='';
      csrf='';adminState=null;draft=null;await openAdmin();toast('密碼已更新，請使用新的密碼重新登入。');
    }catch(err){toast(err.message,true);}
  }
  async function platformLogout(){
    try{if(csrf)await request('/admin/logout',{method:'POST'});}catch(_){}
    csrf='';goChooser();toast('已登出平台管理');
  }
  async function logout(){
    try{if(csrf) await request('/admin/logout',{method:'POST'});}catch(_){}
    csrf='';adminState=null;draft=null;
    if(clinic){await openAdmin();}else show('chooser');
  }
  async function loadAdminState(){
    try{
      const state=await request('/admin/state');
      if(state.clinicId!==clinic){csrf='';show('adminLogin');toast('這是其他診所的登入狀態，請登出後改用本診所帳號。',true);return;}
      resetBulkCatalogSelection();adminState=state;draft=JSON.parse(JSON.stringify(state.catalogDraft||{items:[]}));savedDraft=!!state.catalogDraft?.items?.length;draftReplacementPending=false;draftRevision=state.catalogDraftRevision||null;
      show('adminView');text('adminTitle',CLINIC[clinic]+'｜診所管理');
      text('adminStorage',state.storage==='firebase'?'公版 Firebase 模式（仍須驗證）':'獨立本機公版資料');
      const shanlin=clinic==='shanlin';
      text('adminIntro',shanlin
        ? '山林診所的基本資料與預約由既有管理系統維護；此處可管理科別、醫師及自費健檢目錄。'
        : '管理本診所的基本資料、科別與醫師，以及自費健檢目錄。');
      $('shanlinConfigNotice').hidden=!shanlin;
      $('yidianOriginalPreview').hidden=true;
      $('shanlinConfigNotice').classList.toggle('source-error',shanlin && state.configSource!=='shanlin_legacy_verified_snapshot');
      $('metricOriginalWrap').hidden=!shanlin;
      $('cfgEditable').disabled=shanlin;
      $('saveConfigBtn').hidden=shanlin;
      text('configSourceNote',shanlin
        ? '此處的診所基本資料僅供查看；如需修改，請使用山林正式管理後台。科別與醫師可在本系統另行管理。'
        : '此處可更新本診所的基本資料；正式線上預約服務尚未啟用。');
      text('shanlinConfigDetail',shanlin
        ? state.configSource==='shanlin_legacy_verified_snapshot'
          ? '已從山林診所正式後台取得基本資料；如需修改，請使用下方「開啟山林正式管理後台」。'
          : (state.legacyConfigError||'本次登入未能驗證基本資料來源；請先確認山林 Railway 後台正常。')
        : '');
      if(shanlin && !sourceCatalog) loadShanlinSourceCatalog();
      text('metricDraft',draft.items?.length||0);
      text('metricPublished',(state.catalogPublished.items||[]).filter(i=>i.enabled).length);
      showConfig(state.config);renderDraft();renderAdminChecklist();
      await loadIntegrationState();switchAdminPane(currentPane);
    }catch(err){toast(err.message,true);}
  }
  function showConfig(c){
    for(const [id,key] of [['cfgName','name'],['cfgPhone','phone'],['cfgAddress','address'],['cfgDirections','directions'],['cfgHours','hours'],['cfgIntro','intro']]) $(id).value=c[key]||'';
    $('cfgDates').value=(c.elderlyDates||[]).join('\n');$('cfgTimes').value=(c.timeSlots||[]).join('\n');
    workingDepartments=structuredClone(c.departments||[]);
    workingPhysicians=structuredClone(c.physicians||[]);
    configDirty=false;staffDirty=false;
    renderStaffEditor();renderAdminChecklist();
  }
  function splitLines(str){return str.split(/[\n,，、]+/).map(s=>s.trim()).filter(Boolean);}
  let legacyPublicPreview=null;
  async function previewOriginalPublicFields(event){
    event.preventDefault();
    if(clinic!=='yidian')return;
    const password=$('legacyPreviewPassword').value;
    $('legacyPreviewPassword').value='';
    $('previewLegacyBtn').disabled=true;
    legacyPublicPreview=null;
    $('legacyPreviewResults').hidden=true;
    try{
      const result=await request('/admin/yidian/legacy-public-preview',{method:'POST',body:{password}});
      if(result.clinicId!=='yidian'||!result.data)throw new Error('來源驗證失敗');
      legacyPublicPreview=result.data;
      text('legacyPreviewSource','來源：'+result.sourceClinicName+'（8001）。僅公開資料預覽，資料庫歸屬未驗證；未儲存、不持續同步。');
      const host=$('legacyPreviewFields');host.replaceChildren();
      for(const [key,title] of [['name','診所名稱'],['phone','電話'],['address','地址'],['directions','交通資訊'],['hours','服務時間']]){
        const box=document.createElement('div');const label=document.createElement('small');label.textContent=title;
        const value=document.createElement('strong');value.textContent=result.data[key]||'（來源未提供）';
        box.append(label,value);host.append(box);
      }
      $('legacyPreviewResults').hidden=false;
      toast('已取得原後台可公開欄位；請先逐一核對是否真的屬於頤典診所。');
    }catch(err){toast('無法預覽：'+err.message,true);}
    finally{$('previewLegacyBtn').disabled=false;}
  }
  function applyLegacyPublicPreview(){
    if(clinic!=='yidian'||!legacyPublicPreview)return;
    if(!confirm('確認這些公開基本資料確實屬於「頤典診所」嗎？\n僅帶入下方欄位供人工核對，不包含病患資料、預約日曆，也不會即時同步或直接儲存。'))return;
    if(configDirty&&!confirm('目前已修改基本資料但尚未儲存。確定以原後台預覽內容取代這幾個欄位？'))return;
    for(const [id,key] of [['cfgName','name'],['cfgPhone','phone'],['cfgAddress','address'],['cfgDirections','directions'],['cfgHours','hours']]){
      $(id).value=legacyPublicPreview[key]||'';
    }
    configDirty=true;
    $('legacyPreviewResults').hidden=true;legacyPublicPreview=null;
    toast('已帶入可公開基本資料。請核對欄位，再按「儲存診所基本資料」；不會修改原網站。');
    $('cfgName').focus();
  }
  function configPayload(){
    return {name:$('cfgName').value.trim(),phone:$('cfgPhone').value.trim(),address:$('cfgAddress').value.trim(),
      directions:$('cfgDirections').value.trim(),hours:$('cfgHours').value.trim(),intro:$('cfgIntro').value.trim(),
      elderlyDates:splitLines($('cfgDates').value),timeSlots:splitLines($('cfgTimes').value),
      departments:structuredClone(adminState?.config?.departments||[]),
      physicians:structuredClone(adminState?.config?.physicians||[])};
  }
  async function saveConfig(event){
    if(event)event.preventDefault();
    if(clinic==='shanlin'){toast('山林基本資料請到山林正式 Railway 後台修改，避免重複維護。',true);return;}
    try{
      const result=await request('/admin/config',{method:'PUT',body:configPayload()});
      adminState.config=result.clinic;configDirty=false;
      text('configStatus','頤典本機資料已儲存 '+new Date().toLocaleTimeString('zh-TW'));
      renderAdminChecklist();toast('診所基本資料已儲存。');
    }catch(err){toast(err.message,true);}
  }
  async function saveStaff(){
    if(staffSaving || (!staffDirty && (clinic!=='shanlin'||adminState?.staffInitialized)))return;
    if(!validateStaffDetails())return;
    if(!adminState?.staffRevision || (clinic==='shanlin'&&!adminState.staffReady)){
      toast('尚未取得正式科別與醫師授權，請登出再登入。',true);return;
    }
    const owner=clinic,state=adminState;
    const body={departments:structuredClone(workingDepartments),physicians:structuredClone(workingPhysicians),expectedRevision:adminState.staffRevision};
    if(clinic==='shanlin'&&!window.confirm((adminState.staffInitialized?'更新正式科別、醫師與介紹？':'首次啟用科別與醫師連動：請先確認已移除測試科別及測試醫師。')+'\n儲存後，LINE 的科別、醫師與介紹查詢會使用這份資料。此處沒有個別醫師排班資料。'))return;
    staffSaving=true;renderStaffEditor();
    try{
      const result=await request('/admin/staff',{method:'PUT',body});
      if(clinic!==owner||adminState!==state)return;
      if(result.clinicId && result.clinicId!==owner)throw new Error('資料來源不正確，請重新登入確認。');
      adminState.config.departments=result.departments;
      adminState.config.physicians=result.physicians;
      adminState.staffRevision=result.staffRevision;
      if(owner==='shanlin')adminState.staffInitialized=true;
      staffDirty=JSON.stringify([workingDepartments,workingPhysicians])!==JSON.stringify([body.departments,body.physicians]);
      text('staffStatus',(owner==='shanlin'?'正式名單已儲存，LINE 下次查詢會使用新資料。':'本診所科別與醫師已儲存。')+(staffDirty?'仍有未儲存修改。':''));
      renderAdminChecklist();toast(owner==='shanlin'?'科別與醫師已儲存，並與 LINE 查詢共用。':'科別與醫師已儲存於本診所公版。');
    }catch(err){
      if(clinic===owner&&adminState===state){
        if(owner==='shanlin'&&err.status!==422){adminState.staffReady=false;adminState.staffError='儲存結果尚未核對，請登出再登入確認最新名單；尚未儲存的內容請先另行保留。';}
        toast(err.message,true);
      }
    }finally{staffSaving=false;if(clinic===owner&&adminState===state)renderStaffEditor();}
  }
  function makeId(prefix){const bytes=crypto.getRandomValues(new Uint8Array(8));return prefix+'_'+Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');}
  let staffSelectedDepartment=null,staffSelectedPhysician=null,staffPreviewMode='departments';
  function buildStaffEditor(){
    const pane=$('staffPane');
    pane.innerHTML=`<div class="panel-head"><div><h2>科別與醫師資料</h2><p></p></div></div>
    <div class="staff-details-grid"><div class="staff-managers">
    <section class="soft-panel"><h3>管理科別</h3><div class="inline-fields"><input id="newDepartmentName" maxlength="50" placeholder="輸入新科別名稱" aria-label="新增科別名稱"><button type="button" id="addDepartmentBtn" class="primary-button">新增科別</button></div><div id="departmentList" class="managed-list"></div>
    <div id="staffDepartmentEdit"><h4>編輯科別</h4><label>科別名稱<input id="staffDepartmentName" maxlength="50"></label><label>科別介紹（選填）<textarea id="staffDepartmentDescription" maxlength="1500" rows="6" placeholder="填寫服務內容；LINE 被詢問介紹時才會提供。"></textarea></label><label class="staff-check"><input id="staffDepartmentEnabled" type="checkbox">啟用此科別</label></div></section>
    <section class="soft-panel"><h3>管理醫師</h3><label>新增醫師姓名<input id="newPhysicianName" maxlength="60" placeholder="例如：陳醫師"></label><label>所屬科別<select id="newPhysicianDepartment"></select></label><label>職稱／備註（選填）<input id="newPhysicianTitle" maxlength="70" placeholder="例如：主治醫師"></label><button type="button" id="addPhysicianBtn" class="primary-button">新增醫師</button><div id="physicianList" class="managed-list"></div>
    <div id="staffPhysicianEdit"><h4>編輯醫師</h4><label>醫師姓名<input id="staffPhysicianName" maxlength="60"></label><label>所屬科別<select id="staffPhysicianDepartment"></select></label><label>職稱／備註（選填）<input id="staffPhysicianTitle" maxlength="70"></label><label>醫師介紹／專長（選填）<textarea id="staffPhysicianDescription" maxlength="1500" rows="6" placeholder="填寫經歷與專長；LINE 被詢問介紹時才會提供。"></textarea></label><label class="staff-check"><input id="staffPhysicianEnabled" type="checkbox">啟用此醫師</label></div></section></div>
    <aside class="staff-preview"><h3>套用後的樣子</h3><p class="staff-preview-note">即時模擬預覽，尚未儲存的修改不會更新 LINE。</p><div class="staff-chat-head"><strong id="staffPreviewClinic"></strong><small>LINE 資訊查詢預覽</small></div><div class="staff-preview-controls"><button type="button" data-staff-preview="departments">問科別名單</button><button type="button" data-staff-preview="physicians">問醫師名單</button><button type="button" data-staff-preview="departmentInfo">問科別介紹</button><button type="button" data-staff-preview="physicianInfo">問醫師介紹</button></div><label id="staffPreviewTargetLabel">選擇查詢對象<select id="staffPreviewTarget"></select></label><div class="staff-chat" aria-live="polite"><div id="staffPreviewQuestion" class="staff-bubble user"></div><div id="staffPreviewAnswer" class="staff-bubble bot"></div></div><p class="staff-preview-note">只依本頁資料模擬回覆。未填寫的介紹會顯示「尚未提供」。個別醫師排班請另行向診所確認。</p></aside></div>
    <div class="form-footer"><button id="saveStaffBtn" type="button" class="primary-button">儲存科別與醫師</button><span id="staffStatus" role="status"></span></div>`;
    const style=document.createElement('style');style.textContent=`
    #staffPane .staff-details-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(290px,350px);gap:24px;align-items:start}
    #staffPane .staff-managers{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;min-width:0}
    #staffPane .soft-panel,#staffPane .staff-preview{min-width:0}
    #staffPane input,#staffPane select,#staffPane textarea{max-width:100%;min-width:0;font:inherit;box-sizing:border-box}
    #staffPane textarea{width:100%;resize:vertical;background:white;border:1px solid #b2cbd9;border-radius:12px;padding:14px;line-height:1.6;color:#1c3b4c}
    #staffPane button{min-height:48px;white-space:normal;overflow-wrap:anywhere}
    #staffPane .inline-fields{flex-wrap:wrap}#staffPane .inline-fields input{width:100%}
    #staffPane .staff-row{display:flex;gap:8px;align-items:center;border:1px solid #c9dfe8;background:white;border-radius:12px;padding:8px}
    #staffPane .staff-row.selected{border:2px solid #355e73}#staffPane .staff-row .staff-select{flex:1;text-align:left;border:0;background:transparent;color:inherit;min-width:0;font:inherit;font-weight:700}
    #staffPane .staff-row small{display:block;font-weight:400;font-size:.85em}#staffPane .staff-check{display:flex;align-items:center;gap:12px}#staffPane .staff-check input{width:24px;height:24px}
    #staffPane h4{border-top:1px solid #c9dfe8;padding-top:24px;margin-top:24px}
    #staffPane .staff-preview{border:1px solid #c9dfe8;border-radius:20px;overflow:hidden;background:#e8f2f5;position:sticky;top:16px}
    #staffPane .staff-preview h3{padding:20px;margin:0;background:white}#staffPane .staff-preview-note{padding:12px 20px;margin:0;font-size:.9em}
    #staffPane .staff-chat-head{padding:20px;background:#dbe9ef}#staffPane .staff-chat-head small{display:block}
    #staffPane .staff-preview-controls{display:grid;grid-template-columns:1fr 1fr;gap:8px;padding:16px}
    #staffPane .staff-preview-controls button{font:inherit;font-size:.9em;border:1px solid #b2cbd9;background:white;color:#1c3b4c;border-radius:12px}
    #staffPane .staff-preview-controls button[aria-pressed=true]{background:#355e73;color:white}
    #staffPane #staffPreviewTargetLabel{margin:0 16px}#staffPane .staff-chat{padding:20px;display:flex;flex-direction:column;gap:20px}
    #staffPane .staff-bubble{padding:16px;border-radius:20px;white-space:pre-wrap;overflow-wrap:anywhere;max-width:100%;line-height:1.7}
    #staffPane .staff-bubble.user{background:#8BA8BA;align-self:flex-end}#staffPane .staff-bubble.bot{background:white;border:1px solid #c9dfe8}
    @media(max-width:1250px){#staffPane .staff-managers{grid-template-columns:1fr}}
    @media(max-width:850px){#staffPane .staff-details-grid{grid-template-columns:1fr}#staffPane .staff-preview{position:static}}
    `;pane.append(style);
    const bindField=(id,collection,key,selection)=>$(id).addEventListener('input',()=>{
      const item=collection().find(x=>x.id===selection());if(!item)return;
      item[key]=$(id).type==='checkbox'?$(id).checked:$(id).value;
      staffDirty=true;updateStaffSaveButton();renderStaffLists();renderStaffPreview();
    });
    for(const [id,key] of [['staffDepartmentName','name'],['staffDepartmentDescription','description'],['staffDepartmentEnabled','enabled']])bindField(id,()=>workingDepartments,key,()=>staffSelectedDepartment);
    for(const [id,key] of [['staffPhysicianName','name'],['staffPhysicianDescription','description'],['staffPhysicianTitle','title'],['staffPhysicianDepartment','departmentId'],['staffPhysicianEnabled','enabled']])bindField(id,()=>workingPhysicians,key,()=>staffSelectedPhysician);
    pane.querySelectorAll('[data-staff-preview]').forEach(b=>b.onclick=()=>{staffPreviewMode=b.dataset.staffPreview;renderStaffPreview();});
    $('staffPreviewTarget').onchange=()=>renderStaffPreview(true);
  }
  function updateStaffSaveButton(){
    $('saveStaffBtn').disabled=staffSaving||!staffDirty||(clinic==='shanlin'&&!adminState?.staffReady);
    // Allow intentional first publication of a reviewed pre-existing roster.
    if(clinic==='shanlin'&&adminState?.staffReady&&!adminState.staffInitialized&&!staffSaving)$('saveStaffBtn').disabled=false;
    if(staffDirty)text('staffStatus','有未儲存的修改；右側為預覽，儲存後才更新正式資料。');
  }
  function renderStaffLists(){
    const depSelect=$('newPhysicianDepartment'),editSelect=$('staffPhysicianDepartment');
    for(const select of [depSelect,editSelect]){
      const old=select.value;select.replaceChildren();for(const d of workingDepartments)select.append(new Option(d.name||'未命名科別',d.id));
      if(workingDepartments.some(d=>d.id===old))select.value=old;
    }
    for(const [container,items,selected,isDoc] of [['departmentList',workingDepartments,staffSelectedDepartment,false],['physicianList',workingPhysicians,staffSelectedPhysician,true]]){
      const holder=$(container);holder.replaceChildren();
      if(!items.length){const p=document.createElement('p');p.textContent=isDoc?'尚未新增醫師。':'尚未新增科別。';holder.append(p);}
      for(const item of items){
        const row=document.createElement('div');row.className='staff-row'+(item.id===selected?' selected':'');
        const choose=document.createElement('button');choose.type='button';choose.className='staff-select';choose.textContent=item.name||(isDoc?'未命名醫師':'未命名科別');choose.setAttribute('aria-pressed',String(item.id===selected));
        const sub=document.createElement('small');sub.textContent=(isDoc?(workingDepartments.find(d=>d.id===item.departmentId)?.name||'未指定科別')+(item.title?' · '+item.title:''):'點選編輯介紹')+(item.enabled?'':' · 未啟用');choose.append(sub);
        choose.onclick=()=>{if(isDoc)staffSelectedPhysician=item.id;else staffSelectedDepartment=item.id;renderStaffEditor();};
        const remove=document.createElement('button');remove.type='button';remove.className='outline-button compact-button';remove.textContent='移除';remove.setAttribute('aria-label','移除'+item.name);
        remove.onclick=()=>{
          if(!isDoc&&workingPhysicians.some(p=>p.departmentId===item.id)){toast('此科別已有醫師，請先移除或調整醫師。',true);return;}
          if(!window.confirm('移除「'+item.name+'」？儲存後才會更新正式資料。'))return;
          if(isDoc)workingPhysicians=workingPhysicians.filter(p=>p.id!==item.id);else workingDepartments=workingDepartments.filter(d=>d.id!==item.id);
          staffDirty=true;renderStaffEditor();
        };row.append(choose,remove);holder.append(row);
      }
    }
    text('metricDepartments',workingDepartments.length);
  }
  function renderStaffEditor(){
    const shanlin=clinic==='shanlin';
    $('staffPane').querySelector('.panel-head p').textContent=shanlin?'儲存後，LINE 會依問題提供科別、醫師名單或對應介紹；此處不設定個別醫師排班。':'編輯本診所的科別與醫師資料。右側為資訊查詢模擬預覽，頤典展示不串接 LINE。';
    if(!workingDepartments.some(d=>d.id===staffSelectedDepartment))staffSelectedDepartment=workingDepartments[0]?.id||null;
    if(!workingPhysicians.some(p=>p.id===staffSelectedPhysician))staffSelectedPhysician=workingPhysicians[0]?.id||null;
    renderStaffLists();
    const d=workingDepartments.find(x=>x.id===staffSelectedDepartment),p=workingPhysicians.find(x=>x.id===staffSelectedPhysician);
    $('staffDepartmentEdit').hidden=!d;$('staffPhysicianEdit').hidden=!p;
    for(const [prefix,item] of [['staffDepartment',d],['staffPhysician',p]])if(item){
      $(prefix+'Name').value=item.name;$(prefix+'Description').value=item.description||'';$(prefix+'Enabled').checked=item.enabled;
    }
    if(p){$('staffPhysicianTitle').value=p.title||'';$('staffPhysicianDepartment').value=p.departmentId;}
    updateStaffSaveButton();
    if(shanlin&&!staffSaving){
      if(!adminState?.staffReady)text('staffStatus',adminState?.staffError||'正式資料連線尚未就緒，請登出再登入。');
      else if(!adminState.staffInitialized)text('staffStatus','尚未發布正式資料；核對並移除測試資料後，按儲存才啟用 LINE 連動。');
    }
    renderStaffPreview();
  }
  function renderStaffPreview(keepTarget=false){
    const ds=workingDepartments.filter(d=>d.enabled),ids=new Set(ds.map(d=>d.id)),ps=workingPhysicians.filter(p=>p.enabled&&ids.has(p.departmentId));
    text('staffPreviewClinic',adminState?.config?.name||'診所');
    const doctor=staffPreviewMode==='physicianInfo',info=doctor||staffPreviewMode==='departmentInfo';
    const select=$('staffPreviewTarget'),old=select.value,items=doctor?ps:ds;
    select.replaceChildren();items.forEach(i=>select.append(new Option(i.name,i.id)));
    const preferred=keepTarget?old:(doctor?staffSelectedPhysician:staffSelectedDepartment);
    if(items.some(i=>i.id===preferred))select.value=preferred;else if(items.some(i=>i.id===old))select.value=old;
    $('staffPreviewTargetLabel').hidden=!info;
    $('staffPane').querySelectorAll('[data-staff-preview]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.staffPreview===staffPreviewMode)));
    let q='',answer='';
    if(info){const item=items.find(i=>i.id===select.value);q=item?'請介紹'+item.name:'想了解'+(doctor?'醫師':'科別')+'介紹';answer=item?item.name+'｜'+(doctor?'人員介紹／專長':'科別介紹')+'\n\n'+(item.description?.trim()||'目前尚未提供這項介紹，請聯絡診所確認。'):'目前沒有已公告的'+(doctor?'醫師':'科別')+'資料。';}
    else if(staffPreviewMode==='physicians'){q='你們有哪些醫師？';answer=ps.length?'🏥 醫師與人員名單（依診所最新公告）\n\n'+ps.map((p,i)=>(i+1)+'. '+p.name+(p.title?'（'+p.title+'）':'')+'｜'+ds.find(d=>d.id===p.departmentId).name).join('\n'):'目前尚未公告醫師／營養師名單，請聯絡診所確認。';}
    else{q='你們有哪些科別？';answer=ds.length?'🏥 診所科別（依診所最新公告）\n\n'+ds.map((d,i)=>(i+1)+'. '+d.name).join('\n'):'目前沒有已公告的科別與醫師資料，請聯絡診所確認。';}
    text('staffPreviewQuestion',q);text('staffPreviewAnswer',answer);
  }
  function validateStaffDetails(){
    const seen=new Set();
    for(const d of workingDepartments){d.name=d.name.trim();if(d.name.length<2||d.name.length>50||seen.has(d.name)){toast('科別名稱需為 2～50 個字，且不可重複。',true);return false;}seen.add(d.name);}
    const people=new Set();
    for(const p of workingPhysicians){p.name=p.name.trim();const key=p.departmentId+'|'+p.name;if(p.name.length<2||p.name.length>60||people.has(key)||!workingDepartments.some(d=>d.id===p.departmentId)){toast('請檢查醫師姓名、所屬科別與同科別重複姓名。',true);return false;}people.add(key);}
    for(const item of [...workingDepartments,...workingPhysicians])if(typeof item.description==='string')item.description=item.description.replace(/\r\n?/g,'\n').trim();
    return true;
  }
  function addDepartment(){
    const name=$('newDepartmentName').value.trim();
    if(name.length<2||name.length>50||workingDepartments.some(x=>x.name===name)||workingDepartments.length>=40){toast('科別名稱需為 2～50 個字且不可重複；最多 40 個科別。',true);return;}
    const id=makeId('dep');workingDepartments.push({id,name,enabled:true});staffSelectedDepartment=id;staffDirty=true;$('newDepartmentName').value='';renderStaffEditor();
  }
  function addPhysician(){
    const name=$('newPhysicianName').value.trim(),departmentId=$('newPhysicianDepartment').value,title=$('newPhysicianTitle').value.trim();
    if(name.length<2||name.length>60||!workingDepartments.some(x=>x.id===departmentId)||workingPhysicians.length>=100||workingPhysicians.some(x=>x.name===name&&x.departmentId===departmentId)){toast('請檢查姓名與科別，同科別不可重複醫師；最多 100 位。',true);return;}
    const id=makeId('doc');workingPhysicians.push({id,name,departmentId,title,enabled:true});staffSelectedPhysician=id;staffDirty=true;$('newPhysicianName').value='';$('newPhysicianTitle').value='';renderStaffEditor();
  }
  function renderAdminChecklist(){
    const c=adminState?.config||{};
    const checks=[['診所聯絡電話',!!(c.phone||'').trim()],['診所地址',!!(c.address||'').trim()],
      ['門診時間',!!(c.hours||'').trim()],['至少一個科別',workingDepartments.length>0],
      ['醫師名單',workingPhysicians.length>0],['公版自費項目已核對發布',(adminState?.catalogPublished?.items||[]).some(x=>x.enabled)]];
    const area=$('setupChecklist');area.replaceChildren();
    for(const [name,done] of checks){const line=document.createElement('div');line.className='checklist-row';
      const mark=document.createElement('span');mark.textContent=done?'✓':'!';mark.className=done?'check-done':'check-todo';
      const label=document.createElement('span');label.textContent=name;line.append(mark,label);area.append(line);}
  }
  function switchAdminPane(pane){
    if(pane==='questions'&&clinic!=='shanlin')pane='overview';
    if(pane==='questions'&&!qLoaded&&!qBusy)void loadQuestionSnapshot();
    if(!['overview','clinic','staff','catalog','appointments','questions'].includes(pane))pane='overview';
    currentPane=pane;
    if(pane==='catalog' && clinic==='shanlin' && sourceCatalog===null && !sourceLoading){loadShanlinSourceCatalog();}
    for(const n of ['overview','clinic','staff','catalog','appointments','questions']){
      const section=$(n+'Pane');if(section)section.hidden=n!==pane;
    }
    document.querySelectorAll('[data-admin-pane]').forEach(btn=>{
      btn.classList.toggle('active',btn.dataset.adminPane===pane);
      btn.setAttribute('aria-current',btn.dataset.adminPane===pane?'page':'false');
    });
  }
  async function loadIntegrationState(){
    try{
      const state=await request('/admin/integration');
      const note=$('integrationSummary'),panel=$('appointmentIntegration');note.replaceChildren();panel.replaceChildren();
      const heading=document.createElement('strong');heading.textContent=state.label;
      const detail=document.createElement('p');detail.textContent=state.details;
      note.append(heading,detail);
      const status=document.createElement('p');
      status.className='status-chip status-wait';
      status.textContent=clinic==='shanlin'
        ? '預約由既有系統管理'
        : '預約服務尚未啟用';

      const guidance=document.createElement('p');
      guidance.textContent=clinic==='shanlin'
        ? '請至山林診所原有的預約管理後台查詢及處理預約。'
        : '目前尚未開放線上預約管理。服務啟用後即可在此查看及處理預約。';

      panel.append(status,guidance);

      const official='https://shanlin-bot-production.up.railway.app/admin.html';
      const showShanlinLink=clinic==='shanlin' && state.mode==='legacy_admin_link'
        && state.legacyConfigRead===true && state.url===official;
      $('openLegacyAdmin').hidden=!showShanlinLink;
      if(showShanlinLink){$('openLegacyAdmin').href=official;}
      else{$('openLegacyAdmin').removeAttribute('href');}
    }catch(err){text('integrationSummary','無法讀取後台串接狀態：'+err.message);text('appointmentIntegration',err.message);}
  }
  async function loadShanlinSourceCatalog(force=false){
    if(clinic!=='shanlin'||sourceLoading)return;
    if(sourceCatalog && !force)return;
    sourceLoading=true;$('shanlinSourcePanel').hidden=false;
    text('sourceCatalogSummary','正在檢查原山林預約網站使用的資料檔…');
    $('copySourceToDraftBtn').disabled=true;
    try{
      const result=await request('/admin/shanlin/source-catalog');
      sourceCatalog=result;
      text('metricOriginal',result.available?result.count:'不可讀取');
      text('sourceCatalogBadge',result.available?result.count+' 個原站可計價項目':'來源不可讀取');
      text('sourceCatalogSummary',result.available
        ? '已讀取 '+result.count+' 個既有健檢項目（其中 '+result.packages+' 個套組）。請先核對資料來源、項目與價格；此清單尚未發布。'
        : result.reason);
      $('copySourceToDraftBtn').disabled=!result.available;
      const holder=$('sourceCatalogItems');holder.replaceChildren();
      for(const item of (result.items||[])){
        const row=document.createElement('div');row.className='source-item';
        const name=document.createElement('strong');name.textContent=item.name;
        const price=document.createElement('span');price.textContent=money(item.price);
        const category=document.createElement('small');category.textContent=(CATEGORY.find(c=>c[0]===item.categoryId)?.[1]||'其他')+(item.type==='package'?' · 套組':' · 單項');
        row.append(name,price,category);holder.append(row);
      }
    }catch(err){text('sourceCatalogSummary','讀取原站健檢目錄失敗：'+err.message);
      text('sourceCatalogBadge','讀取失敗');}
    finally{sourceLoading=false;}
  }
  let draftReplacementPending=false;
  function copySourceToDraft(){
    if(clinic!=='shanlin'||!sourceCatalog?.available)return;
    if(!confirm('將以「原山林資料庫」的 '+sourceCatalog.count+' 項建立公版待核對草稿（全數預設未核對、未啟用）。\n\n此動作不會修改原網站；若目前有草稿編輯內容，畫面內容將被取代。確定嗎？'))return;
    draft={schemaVersion:'clinic-catalog/v1',sourceFilename:sourceCatalog.sourceFilename,
      categories:CATEGORY.map(([id,name])=>({id,name})),items:structuredClone(sourceCatalog.items)};
    resetBulkCatalogSelection();savedDraft=false;draftReplacementPending=true;$('searchItems').value='';$('filterItems').value='all';renderDraft();
    toast('已建立 '+draft.items.length+' 項待核對草稿；請確認套組及價格，再按「儲存草稿」。');
    $('sourceCatalogDetails').open=false;
  }
  // DOUBTS_CATALOG_UNSAVED_GUARD_V1: do not lose unsaved clinic catalog edits.
  const catalogHasUnsavedChanges=()=>!!(draft?.items?.length && !savedDraft);
  const anyUnsavedClinicChanges=()=>catalogHasUnsavedChanges()||configDirty||staffDirty||qDirty()||qBusy;
  function updateCatalogUnsavedNotice(){
    const summary=$('importSummary');if(!summary||!summary.parentNode)return;
    let notice=$('dcu-unsaved-notice');
    if(!notice){
      notice=document.createElement('p');notice.id='dcu-unsaved-notice';
      notice.setAttribute('role','status');notice.setAttribute('aria-live','polite');
      notice.style.cssText='box-sizing:border-box;margin:10px 0 12px;padding:11px 15px;border:1px solid #d9b36d;border-radius:12px;background:#fff5e6;color:#633e19;font-size:16px;font-weight:700;line-height:1.5;';
      summary.insertAdjacentElement('afterend',notice);
    }
    const dirty=catalogHasUnsavedChanges();
    notice.hidden=!dirty;
    if(dirty)notice.textContent='尚有未儲存修改：價格、分類、內容或核對狀態可能尚未保存。請按「儲存草稿」，成功後再離開。';
  }
  function confirmDiscardUnsavedClinicChanges(){
    if(qBusy){toast('題目操作尚未完成，請稍候。',true);return false;}
    if(!anyUnsavedClinicChanges())return true;
    const parts=[];
    if(catalogHasUnsavedChanges())parts.push('自費健檢目錄草稿');
    if(configDirty)parts.push('診所基本資料');
    if(staffDirty)parts.push('科別與醫師');
    if(qDirty())parts.push('問診題目');
    const prompt='尚有未儲存修改（'+parts.join('、')+'）。\n\n'+
      '離開後，未儲存的修改可能遺失。\n'+
      '按「取消」留在原頁儲存草稿；按「確定」放棄未儲存的修改並離開。';
    if(!window.confirm(prompt))return false;
    // User explicitly agreed to discard the in-memory draft; no server operation.
    draft=null;savedDraft=false;draftReplacementPending=false;
    configDirty=false;staffDirty=false;
    resetQuestionAdmin();
    updateCatalogUnsavedNotice();
    return true;
  }
  const withUnsavedGuard=callback=>(...args)=>{
    if(confirmDiscardUnsavedClinicChanges())return callback(...args);
    const event=args[0];
    if(event && typeof event.preventDefault==='function')event.preventDefault();
  };
  function countEnabled(){return (draft?.items||[]).filter(x=>x.enabled).length;}
  function countIssues(){return (draft?.items||[]).filter(x=>x.price===null || x.issue && !x.reviewed).length;}
  function renderSummary(){
    const all=draft?.items||[];text('metricDraft',all.length);
    text('importSummary',all.length
      ? '草稿 '+all.length+' 項｜已啟用 '+countEnabled()+' 項｜價格待確認 '+countIssues()+' 項。先逐項核對，再儲存草稿並發布。'
      : '尚無健檢項目；可以上傳 Excel（.xlsx）。');
    $('saveDraftBtn').disabled=!all.length;
    if(clinic==='shanlin')$('shanlinSourcePanel').hidden=false;
    $('publishBtn').disabled=!all.length||!savedDraft;
    $('downloadDraftBtn').disabled=!all.length;
    updateCatalogUnsavedNotice();
  }
  // DOUBTS_CATALOG_BATCH_REVIEW_V1: clinic-scoped, draft-only bulk editing.
  const bulkCatalogSelection=new Set();
  let bulkCatalogAcknowledged=false;
  const validCatalogPrice=e=>Number.isInteger(e?.price)&&e.price>=0&&e.price<=10000000;
  const bulkEligibleForReview=e=>!!String(e?.name||'').trim()&&validCatalogPrice(e)&&!String(e?.issue||'').trim();
  const bulkEligibleForEnable=e=>bulkEligibleForReview(e)&&e.reviewed===true;
  function resetBulkCatalogSelection(){bulkCatalogSelection.clear();bulkCatalogAcknowledged=false;}
  function visibleCatalogEntries(){
    const all=draft?.items||[];
    const query=$('searchItems').value.trim().toLowerCase(),filter=$('filterItems').value;
    return all.map((entry,index)=>({entry,index})).filter(({entry})=>
      (!query||[entry.name,entry.originalGroup,entry.sourceSheet,entry.description].join(' ').toLowerCase().includes(query))&&
      (filter==='all'||filter==='enabled'&&entry.enabled||filter==='issues'&&entry.price===null));
  }
  function selectedBulkCatalogEntries(){
    // Selection applies only to the currently visible filter results; never modify hidden rows.
    const visible=new Set(visibleCatalogEntries().map(({index})=>index));
    return [...bulkCatalogSelection].filter(i=>visible.has(i)&&draft?.items?.[i]).map(i=>({index:i,entry:draft.items[i]}));
  }
  function ensureBulkCatalogToolbar(){
    const host=$('editCatalog');
    if(!host||!host.parentNode||$('dcb-toolbar'))return;
    if(!$('dcb-style')){
      const css=document.createElement('style');css.id='dcb-style';
      css.textContent=`
        #dcb-toolbar{box-sizing:border-box;background:#eaf2f6;border:1px solid #bbd4e1;border-radius:15px;padding:16px;margin:15px 0 17px;color:#203f51;display:grid;gap:12px}
        #dcb-toolbar .dcb-line{display:flex;align-items:center;flex-wrap:wrap;gap:10px 14px}
        #dcb-toolbar .dcb-line>*{max-width:100%}
        #dcb-toolbar .dcb-checkbox{display:inline-flex;align-items:center;gap:9px;font-size:17px;font-weight:700;cursor:pointer;min-height:44px}
        #dcb-toolbar input[type=checkbox],#editCatalog .dcb-pick input{width:22px;height:22px;accent-color:#365c73;flex:none}
        #dcb-toolbar .dcb-counter{font-size:16px;font-weight:600}
        #dcb-toolbar .dcb-btn{box-sizing:border-box;min-height:48px;min-width:110px;padding:10px 16px;border:1px solid #9fbfd0;border-radius:11px;background:#fff;color:#23495f;font:inherit;font-size:16px;font-weight:700;cursor:pointer}
        #dcb-toolbar .dcb-btn-primary{background:#365c73;border-color:#365c73;color:#fff}
        #dcb-toolbar .dcb-btn:disabled{opacity:.48;cursor:not-allowed}
        #dcb-toolbar .dcb-btn:focus-visible,#dcb-toolbar input:focus-visible,#editCatalog .dcb-pick input:focus-visible{outline:3px solid #db9734;outline-offset:3px}
        #dcb-toolbar .dcb-hint{font-size:15px;line-height:1.55;margin:0}
        #dcb-toolbar .dcb-hint-warn{color:#943c2f}
        #editCatalog .dcb-entry-top{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px}
        #editCatalog .dcb-pick{display:inline-flex;align-items:center;gap:8px;min-height:42px;cursor:pointer;font-size:16px;font-weight:700;white-space:nowrap}
        #editCatalog .dcb-selected{outline:2px solid #365c73;outline-offset:-2px;background:#f7fbfe}
        @media(max-width:650px){#dcb-toolbar{padding:14px}#dcb-toolbar .dcb-line{gap:9px}#dcb-toolbar .dcb-btn{flex:1 1 140px}#dcb-toolbar .dcb-counter{width:100%}}
      `;
      document.head.appendChild(css);
    }
    const bar=document.createElement('section');bar.id='dcb-toolbar';bar.setAttribute('aria-label','健檢目錄批次審核');
    bar.innerHTML=`
      <div class="dcb-line">
        <label class="dcb-checkbox"><input id="dcb-select-all" type="checkbox"> 全選目前篩選結果</label>
        <button id="dcb-clear" class="dcb-btn" type="button">取消選取</button>
        <span id="dcb-count" class="dcb-counter" aria-live="polite">尚未選取</span>
      </div>
      <div class="dcb-line">
        <label class="dcb-checkbox"><input id="dcb-ack" type="checkbox"> 我已逐項確認選取項目的名稱、內容與本診所價格</label>
      </div>
      <div class="dcb-line">
        <button id="dcb-review" class="dcb-btn dcb-btn-primary" type="button">批次標記已核對</button>
        <button id="dcb-unreview" class="dcb-btn" type="button">批次撤銷核對</button>
        <button id="dcb-enable" class="dcb-btn dcb-btn-primary" type="button">批次啟用</button>
        <button id="dcb-disable" class="dcb-btn" type="button">批次停用</button>
      </div>
      <p id="dcb-status" class="dcb-hint" aria-live="polite">僅修改未儲存的草稿；儲存草稿及正式發布仍需分別操作。</p>`;
    host.parentNode.insertBefore(bar,host);
    $('dcb-select-all').addEventListener('change',event=>{
      const rows=visibleCatalogEntries();
      if(event.target.checked)for(const {index} of rows)bulkCatalogSelection.add(index);
      else for(const {index} of rows)bulkCatalogSelection.delete(index);
      bulkCatalogAcknowledged=false;renderDraft();
    });
    $('dcb-clear').addEventListener('click',()=>{resetBulkCatalogSelection();renderDraft();});
    $('dcb-ack').addEventListener('change',event=>{bulkCatalogAcknowledged=event.target.checked;updateBulkCatalogToolbar();});
    $('dcb-review').addEventListener('click',()=>bulkCatalogChange('review'));
    $('dcb-unreview').addEventListener('click',()=>bulkCatalogChange('unreview'));
    $('dcb-enable').addEventListener('click',()=>bulkCatalogChange('enable'));
    $('dcb-disable').addEventListener('click',()=>bulkCatalogChange('disable'));
  }
  function updateBulkCatalogToolbar(){
    const bar=$('dcb-toolbar');if(!bar)return;
    const rows=visibleCatalogEntries(),picks=selectedBulkCatalogEntries();
    const picked=new Set(picks.map(r=>r.index));
    const all=$('dcb-select-all');
    all.disabled=!rows.length;
    all.checked=rows.length>0&&rows.every(r=>picked.has(r.index));
    all.indeterminate=!all.checked&&picks.length>0;
    $('dcb-ack').checked=bulkCatalogAcknowledged;
    $('dcb-ack').disabled=!picks.length;
    const issues=picks.filter(({entry})=>!bulkEligibleForReview(entry)).length;
    text('dcb-count','已選 '+picks.length+' / 此篩選 '+rows.length+' 項');
    text('dcb-status',issues
      ? '所選項目有 '+issues+' 項缺價、名稱不完整或仍有估價／公式警示；必須先逐項修正，才能批次核對或啟用。操作不會自動儲存或發布。'
      : '只處理目前可見且已選取的項目；核對需勾選上方確認聲明，啟用僅限已核對項目。');
    $('dcb-status').classList.toggle('dcb-hint-warn',issues>0);
    $('dcb-clear').disabled=!picks.length;
    $('dcb-review').disabled=!bulkCatalogAcknowledged||!picks.some(({entry})=>bulkEligibleForReview(entry)&&!entry.reviewed);
    $('dcb-unreview').disabled=!picks.some(({entry})=>entry.reviewed);
    $('dcb-enable').disabled=!picks.some(({entry})=>bulkEligibleForEnable(entry)&&!entry.enabled);
    $('dcb-disable').disabled=!picks.some(({entry})=>entry.enabled);
  }
  function bulkCatalogChange(action){
    const chosen=selectedBulkCatalogEntries();if(!chosen.length)return;
    let candidates=[],prompt='';
    if(action==='review'){
      if(!bulkCatalogAcknowledged){toast('請先勾選已逐項人工核對的確認聲明。',true);return;}
      candidates=chosen.filter(({entry})=>bulkEligibleForReview(entry)&&!entry.reviewed);
      prompt='確定您已逐項確認以下 '+candidates.length+' 項的名稱、內容及本診所實際價格，並標記為「人工已核對」？\n\n有估價、公式或缺價警示的項目不會被批次核對。此動作只修改草稿，不會自動儲存或發布。';
    }else if(action==='unreview'){
      candidates=chosen.filter(({entry})=>entry.reviewed);
      prompt='確定撤銷 '+candidates.length+' 項的人工核對狀態？這些項目也會一併停用（尚未儲存、尚未發布）。';
    }else if(action==='enable'){
      candidates=chosen.filter(({entry})=>bulkEligibleForEnable(entry)&&!entry.enabled);
      prompt='確定將 '+candidates.length+' 項已人工核對且無價格警示的項目標記為「啟用於網站」？\n\n這只修改草稿，仍需另行「儲存草稿」及「發布已核對的項目」。';
    }else if(action==='disable'){
      candidates=chosen.filter(({entry})=>entry.enabled);
      prompt='確定將 '+candidates.length+' 項標記為停用？這只修改草稿，不影響已發布目錄。';
    }else return;
    if(!candidates.length){toast('選取項目中沒有符合操作條件的項目。',true);return;}
    if(!confirm(prompt))return;
    for(const {entry} of candidates){
      if(action==='review')entry.reviewed=true;
      if(action==='unreview'){entry.reviewed=false;entry.enabled=false;}
      if(action==='enable')entry.enabled=true;
      if(action==='disable')entry.enabled=false;
    }
    savedDraft=false;
    const skipped=chosen.length-candidates.length;
    resetBulkCatalogSelection();renderDraft();
    const verb={review:'已核對',unreview:'已撤銷核對',enable:'已啟用',disable:'已停用'}[action];
    toast('草稿中 '+candidates.length+' 項'+verb+(skipped?'；另 '+skipped+' 項未符合條件或無需變更':'')+'。請按「儲存草稿」；尚未發布。');
  }
  function renderDraft(){
    renderSummary();
    ensureBulkCatalogToolbar();
    const holder=$('editCatalog');
    holder.innerHTML='';
    const filtered=visibleCatalogEntries();
    if(!filtered.length){holder.innerHTML='<div class="empty-state">沒有符合條件的項目</div>';updateBulkCatalogToolbar();return;}
    for(const {entry:e,index:i} of filtered){
      const options=CATEGORY.map(([id,name])=>`<option value="${id}" ${id===e.categoryId?'selected':''}>${escapeHTML(name)}</option>`).join('');
      const price=e.price===null||e.price===undefined?'':escapeHTML(e.price);
      const comps=e.components?.length?`<details><summary>查看套組細項（${e.components.length}）</summary><ul>${e.components.map(x=>`<li>${escapeHTML(x.name)}</li>`).join('')}</ul></details>`:'';
      const elt=document.createElement('article');elt.className='entry'+(bulkCatalogSelection.has(i)?' dcb-selected':'');elt.dataset.index=i;
      elt.innerHTML=`
        <div class="entry-top dcb-entry-top"><label class="dcb-pick"><input type="checkbox" data-field="batchSelected" aria-label="選取 ${escapeHTML(e.name)}" ${bulkCatalogSelection.has(i)?'checked':''}> 選取</label><strong>${escapeHTML(e.name)}</strong><span class="entry-kind">${e.type==='package'?'套組':'單項'}</span></div>
        <div class="entry-source">來源：${escapeHTML(e.sourceSheet||'手動資料')}　${escapeHTML(e.sourceRows||'')}</div>
        <div class="entry-grid"><label>檢查分類<select data-field="categoryId">${options}</select></label><label>定價（NT$）<input data-field="price" type="number" min="0" step="1" value="${price}" placeholder="待確認"></label></div>
        ${e.issue?`<div class="issue">${escapeHTML(e.issue)}</div>`:''}${comps}
        <details><summary>檢查內容與說明</summary><textarea data-field="description" rows="3">${escapeHTML(e.description||'')}</textarea></details>
        <div class="checks"><label><input type="checkbox" data-field="reviewed" ${e.reviewed?'checked':''}> 人工已核對</label><label><input type="checkbox" data-field="enabled" ${e.enabled?'checked':''}> 啟用於網站</label></div>`;
      holder.appendChild(elt);
    }
    updateBulkCatalogToolbar();
  }
  function catalogChanged(event){
    const target=event.target;if(!target?.dataset.field)return;
    const row=target.closest('[data-index]');if(!row)return;
    const i=Number(row.dataset.index),e=draft?.items[i];if(!e)return;
    const f=target.dataset.field;
    if(f==='batchSelected'){
      if(target.checked)bulkCatalogSelection.add(i);else bulkCatalogSelection.delete(i);
      bulkCatalogAcknowledged=false;
      row.classList.toggle('dcb-selected',target.checked);
      updateBulkCatalogToolbar();return;
    }
    if(f==='categoryId' && e.categoryId!==target.value){e.categoryId=target.value;e.reviewed=false;
      const ck=row.querySelector('[data-field="reviewed"]');if(ck)ck.checked=false;}
    if(f==='price'){
      const v=target.value.trim(),num=Number(v);
      e.price=v!==''&&Number.isInteger(num)&&num>=0&&num<=10000000?num:null;
      e.reviewed=false;const ck=row.querySelector('[data-field="reviewed"]');if(ck)ck.checked=false;
      if(e.price!==null)e.issue='';
    }
    if(f==='description'){e.description=target.value;e.reviewed=false;const ck=row.querySelector('[data-field="reviewed"]');if(ck)ck.checked=false;}
    if(f==='reviewed'){e.reviewed=target.checked&&Number.isInteger(e.price);target.checked=e.reviewed;if(!e.reviewed&&e.enabled){e.enabled=false;const ck=row.querySelector('[data-field="enabled"]');if(ck)ck.checked=false;}}
    if(f==='enabled'){
      if(target.checked && (!e.reviewed||e.price===null)){target.checked=false;toast('請先確認名稱、內容及價格，再勾選「人工已核對」。',true);return;}
      e.enabled=target.checked;
    }
    savedDraft=false;bulkCatalogAcknowledged=false;renderSummary();updateBulkCatalogToolbar();
  }
  async function importExcel(event){
    const file=event.target.files?.[0];if(!file)return;
    if(draft?.items?.length && !confirm('這會取代目前編輯畫面上的草稿（不會刪除已儲存或已發布的目錄）。確定解析新檔案？')){
      event.target.value='';return;
    }
    const form=new FormData();form.append('file',file);
    try{
      toast('正在解析 '+file.name+'…');
      const parsed=await request('/admin/import-excel',{method:'POST',body:form});
      draft=parsed;resetBulkCatalogSelection();savedDraft=false;draftReplacementPending=true;
      $('searchItems').value='';$('filterItems').value='all';renderDraft();
      toast('Excel 已解析 '+parsed.statistics.count+' 項（含 '+parsed.statistics.packages+' 套組），請核對後再儲存。');
      if(parsed.warnings?.length)text('importSummary',parsed.warnings.join('；'));
    }catch(err){toast(err.message,true);}
    finally{event.target.value='';}
  }
  async function saveDraft(){
    if(!draft?.items?.length)return;

    if(draftReplacementPending && adminState?.catalogDraft?.items?.length){
      if(!confirm('本診所已有儲存的健檢草稿。繼續儲存將覆蓋原有草稿，先前人工修改可能遺失。如需保留，請取消並先備份原草稿。確定覆蓋嗎？'))return;
    }

    try{
      const result=await request('/admin/catalog/draft',{method:'PUT',body:{...draft,expectedRevision:draftRevision}});
      savedDraft=true;
      draftReplacementPending=false;
      if(adminState)adminState.catalogDraft=structuredClone(draft);
      if(typeof result.revision==='string')draftRevision=result.revision;
      renderSummary();
      toast(result.message);
    }catch(err){toast(err.message,true);}
  }
  async function publish(){
    if(!savedDraft){toast('有未儲存的修改，請先儲存草稿',true);return;}
    if(!confirm('確定要發布已人工核對且啟用的健檢項目嗎？發布僅更新本系統的健檢目錄，不會修改診所既有的正式預約或自費加購系統。'))return;
    try{
      const v=await request('/admin/catalog/publish',{method:'POST'});
      toast('已發布至 8005 公版預覽：'+v.publishedCount+' 項。原山林預約網站未修改。');
      await loadAdminState();
    }catch(err){toast(err.message,true);}
  }
  function downloadDraft(){
    if(!draft)return;
    const blob=new Blob([JSON.stringify(draft,null,2)],{type:'application/json'});
    const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=clinic+'_catalog_draft.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),500);
  }
  // SHANLIN-QUESTION-ADMIN-V1. Question data stays in memory until explicit publish.
  const Q_TYPES={text:'簡短文字',number:'數字',choice:'單選題',yesno:'有／沒有',bmi:'身高體重／BMI'};
  const Q_SCOPES={all:'全部流程',elderly:'只問老人健檢',self_pay:'只問自費健檢'};
  const Q_TEMPLATES=[
    {label:'身高體重 / BMI',type:'bmi',prompt:'請告訴我您的身高和體重，例如：身高160公分、體重55公斤。'},
    {label:'過敏史',type:'yesno',prompt:'請問您有沒有對藥物或食物過敏？',followUp:'請問是對什麼過敏呢？'},
    {label:'慢性病',type:'yesno',prompt:'請問您有沒有高血壓、糖尿病或其他慢性病？',followUp:'請問是哪一種慢性病呢？'},
    {label:'目前用藥',type:'text',required:false,prompt:'請問您目前有在吃什麼藥嗎？沒有的話請說「沒有」。'},
    {label:'抽菸習慣',type:'choice',options:['從不抽菸','已經戒菸','目前有抽菸'],prompt:'請問您有抽菸的習慣嗎？'},
    {label:'腰圍',type:'number',unit:'公分',min:40,max:200,required:false,prompt:'請問您的腰圍大約幾公分？'},
    {label:'近一年跌倒',type:'yesno',prompt:'請問您最近一年內有沒有跌倒過？',followUp:'大概跌倒幾次、有沒有受傷呢？'},
    {label:'緊急聯絡人',type:'text',prompt:'請告訴我一位緊急聯絡人的姓名和電話。'}
  ];
  let qItems=[],qSaved=[],qRevision='',qLoaded=false,qBusy=false,qUncertain=false,qEditIndex=null,qAuthAction='',qGeneration=0;
  const qClone=value=>JSON.parse(JSON.stringify(value));
  const qDirty=()=>qLoaded && JSON.stringify(qItems)!==JSON.stringify(qSaved);
  const qNormalize=q=>({...q,options:Array.isArray(q.options)?q.options:[],unit:q.unit||'',min:q.min??null,max:q.max??null,
    followUp:q.followUp||'',required:q.required!==false,enabled:q.enabled!==false,appliesTo:q.appliesTo||'all'});
  function resetQuestionAdmin(){
    qGeneration++;qItems=[];qSaved=[];qRevision='';qLoaded=false;qBusy=false;qUncertain=false;
    for(const id of ['qAuthDialog','qEditorDialog'])if($(id)?.open)$(id).close();
    if($('qPassword'))$('qPassword').value='';
    if($('qList'))renderQuestionAdmin();
  }
  function qStatus(message,error=false){
    const status=$('qStatus');status.textContent=message;status.classList.toggle('q-error',error);
    status.classList.toggle('q-dirty',!error&&qDirty());
  }
  function questionPreview(){
    const root=$('qPreview');root.replaceChildren();root.classList.add('q-chat');
    const mode=$('qPreviewMode').value;
    const active=qItems.filter(q=>q.enabled&&(q.appliesTo==='all'||q.appliesTo===mode));
    function bubble(role,content,options=[]){
      const box=document.createElement('div');box.className='q-chat-bubble q-chat-'+role;
      const copy=document.createElement('div');copy.textContent=content;box.append(copy);
      if(options.length){const chips=document.createElement('div');chips.className='q-preview-options';
        for(const value of options){const chip=document.createElement('span');chip.textContent=value;chips.append(chip);}box.append(chips);}
      root.append(box);
    }
    bubble('system','⋯ 方案、姓名、身分證、手機 ⋯');
    bubble('ai','請問出生年月日（例如 450101）？');
    bubble('user','民國45年2月2日');
    if(!qLoaded){bubble('system','題目載入後，會顯示完整示範對話。');return;}
    if(!active.length)bubble('ai','出生年月日已記錄。');
    active.forEach((q,i)=>{
      const head=i===0?'出生年月日已記錄。\n接下來想再請教您 '+active.length+' 個問題。\n\n':'';
      const options=q.type==='choice'?[...q.options]:q.type==='yesno'?['有','沒有']:[];
      if(!q.required)options.push('跳過');
      bubble('ai',head+q.prompt,options);
      let answer='這裡會顯示民眾的回答';
      if(q.type==='choice')answer=q.options[0]||'（尚未設定選項）';
      else if(q.type==='bmi')answer='身高160公分，體重55公斤';
      else if(q.type==='yesno')answer='有';
      else if(q.type==='number'){
        let sample=80;
        if(q.min!==null&&Number.isFinite(Number(q.min)))sample=Math.max(sample,Number(q.min));
        if(q.max!==null&&Number.isFinite(Number(q.max)))sample=Math.min(sample,Number(q.max));
        answer=String(sample)+(q.unit||'');
      }
      bubble('user',answer);
      if(q.type==='yesno'&&q.followUp){bubble('ai',q.followUp);bubble('user','這裡會顯示民眾的補充回答');}
      if(q.type==='bmi')bubble('ai','已記錄：身高160公分、體重55公斤，BMI 約21.5。');
    });
    if(!active.length)bubble('system','目前此流程沒有啟用的自訂題目。');
    bubble('ai',mode==='self_pay'?'以上資料正確嗎？':'請問您想預約哪一天？');
    root.scrollTop=0;
  }
  function renderQuestionAdmin(){
    const root=$('qList');if(!root)return;root.replaceChildren();
    const locked=qBusy||!qLoaded;
    $('qAdd').disabled=locked;$('qLoad').disabled=qBusy;
    $('qLoad').hidden=!qUncertain;
    $('qLoad').setAttribute('aria-hidden',String(!qUncertain));
    $('qLoad').tabIndex=qUncertain?0:-1;
    $('qLoad').textContent='重新讀取上線題目';
    $('qUndo').disabled=locked||!qDirty();$('qPublish').disabled=locked||!qDirty()||qUncertain;
    if(!qLoaded)root.textContent='正在準備題目；如需更新，請重新登入。';
    else if(!qItems.length)root.textContent='目前沒有自訂題目，可以新增或使用下方範本。';
    qItems.forEach((q,i)=>{
      const card=document.createElement('article');card.className='q-card'+(q.enabled?'':' q-disabled');
      card.innerHTML=`<div class="q-card-head"><div class="q-card-copy"><h4>${i+1}. ${escapeHTML(q.label)}</h4><p>${escapeHTML(q.prompt)}</p><p class="q-meta">${escapeHTML(Q_TYPES[q.type]||'不支援的題型')}・${escapeHTML(Q_SCOPES[q.appliesTo]||q.appliesTo)}・${q.required?'必答':'可略過'}・${q.enabled?'已啟用':'已停用'}</p></div></div>`;
      if(q.type==='choice'){const p=document.createElement('p');p.className='q-meta';p.textContent='選項：'+q.options.join('／');card.append(p);}
      if(q.type==='yesno'&&q.followUp){const p=document.createElement('p');p.className='q-meta';p.textContent='回答有時追問：'+q.followUp;card.append(p);}
      const actions=document.createElement('div');actions.className='q-card-actions';
      for(const [label,action,disabled] of [['往上移','up',i===0],['往下移','down',i===qItems.length-1],['編輯','edit',false],[q.enabled?'停用':'啟用','toggle',false],['刪除','delete',false]]){
        const b=document.createElement('button');b.type='button';b.textContent=label;b.className='outline-button'+(action==='delete'?' q-danger':'');b.disabled=qBusy||disabled;b.setAttribute('aria-label',label+'：'+q.label);
        b.onclick=()=>questionAction(action,i);actions.append(b);
      }
      card.append(actions);root.append(card);
    });
    const templates=$('qTemplates');templates.replaceChildren();
    for(const t of Q_TEMPLATES){const b=document.createElement('button');b.type='button';b.className='outline-button';const used=qItems.some(q=>q.label===t.label);b.textContent=t.label+(used?'（已加入）':'');b.disabled=locked||used;b.onclick=()=>openQuestionEditor(null,t);templates.append(b);}
    questionPreview();
  }
  function questionChanged(){
    renderQuestionAdmin();
    if(qUncertain){qStatus('前次發布未完成核對。請先保留編輯內容，再按「重新讀取上線題目」核對；刪除或重加題目不會解除鎖定。',true);return;}
    qStatus(qDirty()?'尚有未發布修改。請按「儲存並上線」更新預約網站。':'目前內容與最後載入的設定相同。');
  }
  function questionAction(action,index){
    if(qBusy||!qLoaded)return;
    if(action==='edit'){openQuestionEditor(index);return;}
    if(action==='delete'&&!window.confirm('從編輯清單移除「'+qItems[index].label+'」？發布後才會影響新的預約。'))return;
    if(action==='delete')qItems.splice(index,1);
    if(action==='toggle')qItems[index].enabled=!qItems[index].enabled;
    const next=index+(action==='up'?-1:1);
    if(['up','down'].includes(action)&&next>=0&&next<qItems.length)[qItems[index],qItems[next]]=[qItems[next],qItems[index]];
    questionChanged();
  }
  function showQuestionFields(){
    const type=$('qType').value;
    $('qOptionsWrap').hidden=type!=='choice';$('qNumberWrap').hidden=type!=='number';$('qFollowWrap').hidden=type!=='yesno';
  }
  function openQuestionEditor(index,template={}){
    if(qBusy||!qLoaded)return;
    qEditIndex=index;
    const q=qNormalize(index===null?{id:'q_'+Date.now().toString(36)+'_'+crypto.getRandomValues(new Uint32Array(1))[0].toString(36),type:'text',label:'',prompt:'',...template}:qItems[index]);
    $('qEditorForm').dataset.newId=q.id;
    text('qEditorTitle',index===null?'新增題目':'編輯題目');
    for(const [id,key] of [['qLabel','label'],['qPrompt','prompt'],['qType','type'],['qScope','appliesTo'],['qUnit','unit'],['qMin','min'],['qMax','max'],['qFollow','followUp']])$(id).value=q[key]??'';
    $('qOptions').value=q.options.join('\n');$('qRequired').checked=q.required;$('qEnabled').checked=q.enabled;
    text('qEditorError','');showQuestionFields();$('qEditorDialog').showModal();$('qLabel').focus();
  }
  function applyQuestionEditor(event){
    event.preventDefault();
    const type=$('qType').value;
    const q=qNormalize({...(qEditIndex===null?{}:qItems[qEditIndex]),id:$('qEditorForm').dataset.newId,
      label:$('qLabel').value.trim(),prompt:$('qPrompt').value.trim(),type,appliesTo:$('qScope').value,
      required:$('qRequired').checked,enabled:$('qEnabled').checked,
      options:type==='choice'?$('qOptions').value.split('\n').map(x=>x.trim()).filter(Boolean):[],
      unit:type==='number'?$('qUnit').value.trim():'',followUp:type==='yesno'?$('qFollow').value.trim():'',
      min:type==='number'&&$('qMin').value!==''?Number($('qMin').value):null,
      max:type==='number'&&$('qMax').value!==''?Number($('qMax').value):null});
    let error='';
    if(!q.label||!q.prompt)error='請填寫題目名稱及問句。';
    else if(!Q_TYPES[type])error='請選擇有效題型。';
    else if(qItems.some((other,i)=>i!==qEditIndex&&other.label===q.label))error='已有同名題目，請使用其他名稱。';
    else if(type==='choice'&&(q.options.length<2||q.options.length>50||new Set(q.options).size!==q.options.length||q.options.some(o=>o.length>150)))error='請填寫 2 至 50 個不重複的選項，每項最多 150 字。';
    else if(q.min!==null&&q.max!==null&&q.min>q.max)error='最小值不可大於最大值。';
    else if(qEditIndex===null&&qItems.length>=100)error='題目最多 100 題。';
    if(error){text('qEditorError',error);return;}
    if(qEditIndex===null)qItems.push(q);else qItems[qEditIndex]=q;
    $('qEditorDialog').close();questionChanged();
  }
  function openQuestionAuth(action){
    if(qBusy||clinic!=='shanlin'||(action==='save'&&(!qDirty()||qUncertain)))return;
    if(action==='load'&&qDirty()&&!window.confirm('重新讀取會以目前上線題目取代編輯清單。請先另行保留新增或修改的內容，確定重新讀取？'))return;
    qAuthAction=action;$('qPassword').value='';
    text('qAuthHint',action==='save'?'驗證後會發布目前編輯的題目，影響新的老人健檢與自費預約流程。':'驗證後讀取目前上線的題目，不會修改設定。');
    $('qAuthDialog').showModal();$('qPassword').focus();
  }
  async function submitQuestionAuth(event){
    event.preventDefault();if(qBusy)return;
    let password=$('qPassword').value;$('qPassword').value='';$('qAuthDialog').close();
    if(!password)return;
    const action=qAuthAction,turn=qGeneration;
    qBusy=true;renderQuestionAdmin();qStatus(action==='save'?'正在發布並讀回核對…':'正在載入題目…');
    try{
      const data=await request('/admin/shanlin/questions/'+action,{method:'POST',body:action==='save'?{password,questions:qClone(qItems),revision:qRevision}:{password}});
      if(turn!==qGeneration||clinic!=='shanlin'||screen!=='adminView')return;
      if(data.clinicId!=='shanlin'||!Array.isArray(data.questions)||!data.revision)throw new Error('題目來源或格式不正確，請重新載入確認。');
      qItems=data.questions.map(qNormalize);qSaved=qClone(qItems);qRevision=data.revision;qLoaded=true;qUncertain=false;
      qStatus(action==='save'?'已發布並讀回核對。新的預約流程會使用這份設定。':`已載入 ${qItems.length} 題；修改後請按「儲存並上線」。`);
    }catch(err){
      if(turn!==qGeneration)return;
      if(action==='save'&&err.status!==403&&err.status!==422)qUncertain=true;
      qStatus(err.message,true);
    }finally{password='';if(turn===qGeneration){qBusy=false;renderQuestionAdmin();}}
  }
  // QUESTION-LOGIN-SNAPSHOT-V2: no password prompt for viewing questions.
  async function loadQuestionSnapshot(){
    if(qBusy||clinic!=='shanlin')return;
    const turn=qGeneration;qBusy=true;renderQuestionAdmin();qStatus('正在顯示本次登入載入的題目…');
    try{
      const data=await request('/admin/shanlin/questions/load',{method:'POST',body:{}});
      if(turn!==qGeneration||clinic!=='shanlin'||screen!=='adminView')return;
      if(data.clinicId!=='shanlin'||!Array.isArray(data.questions)||!data.revision)throw new Error('題目來源或格式不正確，請重新登入更新。');
      qItems=data.questions.map(qNormalize);qSaved=qClone(qItems);qRevision=data.revision;qLoaded=true;qUncertain=false;
      const time=data.loadedAt?new Date(data.loadedAt).toLocaleString('zh-TW',{timeZone:'Asia/Taipei'}):'本次登入';
      qStatus(`已載入 ${qItems.length} 題（${time}）。若其他後台已修改題目，請重新登入更新。`);
    }catch(err){if(turn===qGeneration)qStatus(err.message,true);}
    finally{if(turn===qGeneration){qBusy=false;renderQuestionAdmin();}}
  }
  function bindQuestionAdmin(){
    $('qLoad').onclick=()=>openQuestionAuth('load');$('qPublish').onclick=()=>openQuestionAuth('save');
    $('qAdd').onclick=()=>openQuestionEditor(null);
    $('qUndo').onclick=()=>{if(qDirty()&&window.confirm('放棄尚未發布的題目修改？')){qItems=qClone(qSaved);questionChanged();}};
    $('qPreviewMode').onchange=questionPreview;
    $('qAuthForm').onsubmit=submitQuestionAuth;$('qAuthCancel').onclick=()=>$('qAuthDialog').close();
    $('qAuthDialog').addEventListener('close',()=>{$('qPassword').value='';});
    $('qEditorForm').onsubmit=applyQuestionEditor;$('qType').onchange=showQuestionFields;$('qEditorCancel').onclick=()=>$('qEditorDialog').close();
    renderQuestionAdmin();
  }

  function bind(){
    buildStaffEditor();
    bindQuestionAdmin();
    $('shanlinHomeLink').addEventListener('click',event=>{if(!confirmDiscardUnsavedClinicChanges())event.preventDefault();});
    document.querySelectorAll('[data-select-clinic]').forEach(btn=>btn.addEventListener('click',withUnsavedGuard(()=>pickClinic(btn.dataset.selectClinic))));
    $('clinicEntryForm').addEventListener('submit', event => {
      event.preventDefault();
      const id = $('clinicEntryCode').value.trim().toLowerCase();
      if (!isKnown(id)) {
        toast('診所識別碼無效，請向所屬診所確認。', true);
        return;
      }
      if(!confirmDiscardUnsavedClinicChanges())return;
      pickClinic(id, 'admin');
    });
    $('navClinics').addEventListener('click',withUnsavedGuard(goChooser));
    $('navHome').addEventListener('click',withUnsavedGuard(()=>{if(clinic==='shanlin'){window.location.assign('/?clinic=shanlin');return;}clinic?openPublic():goChooser();}));
    $('navAdmin').addEventListener('click',withUnsavedGuard(()=>clinic?openAdmin():toast('請先選擇診所',true)));
    $('navPlatform').addEventListener('click',withUnsavedGuard(openPlatform));
    $('chooserPlatform').addEventListener('click',withUnsavedGuard(openPlatform));
    $('platformLoginForm').addEventListener('submit',platformLogin);
    $('provisionForm').addEventListener('submit',provision);
    $('platformLogout').addEventListener('click',platformLogout);
    $('changePasswordForm').addEventListener('submit',changeClinicPassword);
    $('publicAdminEntry').addEventListener('click',withUnsavedGuard(()=>clinic?openAdmin():goChooser()));
    $('shanlinLoginForm').addEventListener('submit',login);
    $('yidianLoginForm').addEventListener('submit',login);
    for(const id of ['shanlinLoginUsername','shanlinLoginPassword','yidianLoginUsername','yidianLoginPassword']){
      $(id).addEventListener('input',()=>{
        $('shanlinLoginError').hidden=true;$('yidianLoginError').hidden=true;
      });
    }
    $('goYidianProvision').addEventListener('click',withUnsavedGuard(openPlatform));
    $('legacyPreviewForm').addEventListener('submit',previewOriginalPublicFields);
    $('applyLegacyPreview').addEventListener('click',applyLegacyPublicPreview);
    $('myAccountBtn').addEventListener('click',withUnsavedGuard(()=>openClinicPasswordPage(false)));
    $('cancelChangePassword').addEventListener('click',cancelClinicPasswordPage);
    $('logoutBtn').addEventListener('click',withUnsavedGuard(logout));
    $('configForm').addEventListener('submit',saveConfig);
    $('saveStaffBtn').addEventListener('click',saveStaff);
    $('addDepartmentBtn').addEventListener('click',addDepartment);
    $('addPhysicianBtn').addEventListener('click',addPhysician);
    $('refreshIntegrationBtn').addEventListener('click',loadIntegrationState);
    document.querySelectorAll('[data-admin-pane]').forEach(btn=>btn.addEventListener('click',()=>switchAdminPane(btn.dataset.adminPane)));
    $('excelFile').addEventListener('change',importExcel);
    $('reloadSourceCatalogBtn').addEventListener('click',()=>loadShanlinSourceCatalog(true));
    $('copySourceToDraftBtn').addEventListener('click',copySourceToDraft);
    $('configForm').addEventListener('input',()=>{if(clinic==='yidian')configDirty=true;});
    window.addEventListener('beforeunload',e=>{if(anyUnsavedClinicChanges()){e.preventDefault();e.returnValue='';}});
    $('saveDraftBtn').addEventListener('click',saveDraft);
    $('publishBtn').addEventListener('click',publish);
    $('downloadDraftBtn').addEventListener('click',downloadDraft);
    $('searchItems').addEventListener('input',()=>{resetBulkCatalogSelection();renderDraft();});
    $('filterItems').addEventListener('change',()=>{resetBulkCatalogSelection();renderDraft();});
    $('editCatalog').addEventListener('input',catalogChanged);
    $('editCatalog').addEventListener('change',catalogChanged);
    window.addEventListener('popstate',()=>{
      if(!confirmDiscardUnsavedClinicChanges()){history.pushState({},'',lastStableRoute);return;}
      const params=new URLSearchParams(location.search),id=params.get('clinic');
      if(isKnown(id)){clinic=id;params.get('view')==='admin'?openAdmin():openPublic();}
      else if(params.get('view')==='platform')openPlatform();else goChooser();
    });
  }
  bind();
  const args=new URLSearchParams(location.search),initial=args.get('clinic');
  if(isKnown(initial)){clinic=initial;args.get('view')==='admin'?openAdmin():openPublic();}
  else if(args.get('view')==='platform')openPlatform();
  else show('chooser');
})();
