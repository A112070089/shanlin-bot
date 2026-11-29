"""Shanlin appointment UI and authenticated bridge to the existing admin API."""
from __future__ import annotations
import hashlib,json,re,threading,urllib.error,urllib.request
from datetime import date,datetime
from pydantic import BaseModel,Field,SecretStr
from typing import Literal
from fastapi import Depends,HTTPException,Request
from fastapi.responses import JSONResponse

PATH='/api/pilot/admin/shanlin/appointment-admin'
HEADERS={'Cache-Control':'no-store, private','Pragma':'no-cache'}
_write_lock=threading.Lock()

class AppointmentAction(BaseModel):
    action: Literal['create','update','delete','import-preview','import-commit']
    password: SecretStr=Field(repr=False,exclude=True)
    key: str=Field(default='',max_length=180)
    revision: str=Field(default='',max_length=64)
    payload: dict=Field(default_factory=dict)
    file: str=Field(default='',max_length=2800000,repr=False)
    filename: str=Field(default='',max_length=240)
    preview_digest: str=Field(default='',max_length=64)

def revision(row):
    data={k:v for k,v in row.items() if k!='_adminRevision'}
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def attach_revisions(rows):
    return [dict(row,_adminRevision=revision(row)) for row in rows]

def _key(value):
    # SELFPAY:: is the original API's explicit prefix; remaining key is one Firebase child.
    core=value[len('SELFPAY::'):] if value.startswith('SELFPAY::') else value
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,150}',core):
        raise HTTPException(422,'預約識別碼不正確，請重新整理')
    return value

def _payload(value,create=False,personal_only=False):
    allowed={'name','phone','plan','date','time','source','birth','id_number','note','veg'}
    if personal_only:allowed={'name','phone','birth','id_number','source','note'}
    if set(value)-allowed:raise HTTPException(422,'預約欄位不正確')
    limits={'name':100,'phone':15,'plan':1,'date':10,'time':5,'source':80,'birth':7,'id_number':12,'note':2000,'veg':1}
    p={}
    for key,val in value.items():
        if not isinstance(val,str) or len(val)>limits[key]:raise HTTPException(422,'預約欄位長度或格式不正確')
        p[key]=val.strip()
    if not all(p.get(k) for k in (('name','phone') if personal_only else ('name','phone','plan','date','time'))):raise HTTPException(422,'請填寫姓名、手機、方案、日期及時段')
    if not re.fullmatch(r'09\d{8}',p['phone']):raise HTTPException(422,'手機號碼請輸入 09 開頭的 10 碼數字')
    if not personal_only:
        if p['plan'] not in ('A','B','C'):raise HTTPException(422,'健檢方案不正確')
        try:
            if date.fromisoformat(p['date']).isoformat()!=p['date']:raise ValueError()
            if datetime.strptime(p['time'],'%H:%M').strftime('%H:%M')!=p['time']:raise ValueError()
        except ValueError:raise HTTPException(422,'預約日期或時間格式不正確') from None
        if p.get('veg','葷') not in ('葷','素'):raise HTTPException(422,'葷素選項不正確')
    if p.get('birth') and not re.fullmatch(r'\d{5,7}',p['birth']):raise HTTPException(422,'生日請輸入民國年月日數字')
    if 'id_number' in p:p['id_number']=p['id_number'].upper()
    if create and not p.get('id_number'):raise HTTPException(422,'手動新增請填寫身分證字號，以避免覆寫既有資料')
    if p.get('id_number'):
        if p['id_number'].startswith('SELFPAY::'):raise HTTPException(422,'身分證字號格式不正確')
        _key(p['id_number'])
    return p

def _upstream(backend,method,key,password,payload=None):
    url=backend._legacy_url_for('/api/admin/appointments')
    if key:url+='/'+_key(key)
    request=urllib.request.Request(url,
        data=json.dumps(payload,ensure_ascii=False).encode() if payload is not None else None,
        headers={'Accept':'application/json','Content-Type':'application/json','X-Admin-Password':password},method=method)
    try:
        # No retries: a timeout may occur after the original service has committed.
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),backend._NoRedirect()).open(request,timeout=20) as response:
            raw=response.read(8193)
            if len(raw)>8192:raise ValueError()
            data=json.loads(raw)
            if not isinstance(data,dict) or data.get('status')!='success':raise ValueError()
            return data
    except urllib.error.HTTPError as e:
        if e.code in (401,403):raise HTTPException(403,'原山林管理密碼驗證失敗') from None
        raise HTTPException(502,'原預約服務未確認完成，請重新整理核對，勿直接重複操作') from None
    except (OSError,ValueError,TypeError):
        raise HTTPException(502,'預約操作結果尚未確認，請重新整理核對，勿直接重複操作') from None

def act(backend,request,body,sess):
    backend._question_owner(sess)
    if body.action=='import-preview':return _excel_upstream(backend,sess,body,'')
    password=body.password.get_secret_value()
    backend._question_reauthenticate(request,sess,password)
    # Only serialize this bridge's writes. Original API does not offer cross-client atomic revisions.
    with _write_lock:
        if body.action=='import-commit':
            result=_excel_upstream(backend,sess,body,password)
            backend.audit('shanlin_appointment_import',sess.get('username',''),'shanlin')
            return result
        rows=backend.fetch_shanlin_live_appointments(sess)['appointments']
        current=None
        if body.action!='create':
            _key(body.key)
            current=next((r for r in rows if r.get('_key')==body.key),None)
            if current is None:raise HTTPException(409,'這筆預約已不存在，請重新整理')
            if not body.revision or body.revision!=revision(current):raise HTTPException(409,'這筆預約資料已變更，請重新整理後再操作')
        if body.action=='delete':
            result=_upstream(backend,'DELETE',body.key,password)
        else:
            personal_only=body.action=='update' and (body.key.startswith('SELFPAY::') or current.get('_pureSelfPay') or str(current.get('plan','')).upper()=='SELF_PAY')
            payload=_payload(body.payload,body.action=='create',personal_only=personal_only)
            if body.action=='update' and not personal_only and current.get('plan') not in ('A','B','C'):
                raise HTTPException(422,'此類紀錄原系統尚未支援修改')
            identifier=payload.get('id_number','')
            if personal_only and any(r.get('_key')!=body.key and (
                (payload.get('phone') and payload['phone']!=str(current.get('phone','')).strip() and str(r.get('phone','')).strip()==payload['phone']) or
                (identifier and identifier!=str(current.get('idNumber','')).upper() and str(r.get('idNumber','')).upper()==identifier)) for r in rows):
                raise HTTPException(409,'此手機或證號已有其他預約，請先核對資料，避免合併到其他紀錄')
            if identifier and any(r.get('_key')!=body.key and not r.get('_pureSelfPay') and
                (r.get('_key')==identifier or str(r.get('idNumber','')).upper()==identifier) for r in rows):
                raise HTTPException(409,'這個身分證字號已有健檢預約，請使用修改功能')
            result=_upstream(backend,'POST' if body.action=='create' else 'PUT',body.key if body.action=='update' else '',password,payload)
        backend.audit('shanlin_appointment_'+body.action,sess.get('username',''),'shanlin')
        return {'success':True,'clinicId':'shanlin','action':body.action}

def install_routes(router):
    import pilot_backend as backend
    @router.post(PATH,include_in_schema=False)
    def appointment_action(request:Request,body:AppointmentAction,sess=Depends(backend.require_clinic_mutation)):
        return JSONResponse(act(backend,request,body,sess),headers=HEADERS)


def _once(s,old,new):
    if s.count(old)!=1:raise RuntimeError('預約管理頁版本不同，請核對安裝檔案')
    return s.replace(old,new,1)

def appointment_frame(source):
    source=_once(source,'山林正式預約 · 唯讀','山林正式預約')
    source=_once(source,r'^(openCreateModal|openImportModal|openClinicModal)\(',r'^(openImportModal|openClinicModal)\(')
    source=_once(source,'<th>自費項目</th>','<th>自費項目</th>\n            <th>問診回答</th>')
    source=_once(source,'<td>${selfPayCell}</td>','<td>${selfPayCell}</td>\n      <td class="answer-col">${renderAnswers(a.extraAnswers)}</td>')
    start=source.index('    const editBtn = (LIVE_READ_ONLY')
    end=source.index('\n\n    tr.innerHTML',start)
    source=source[:start]+'''    const editBtn = !isInactive && (knownPlan || isPure || isSelfPayPlan)
      ? '<button class="icon-btn stage-edit" type="button">修改</button>' : '';
    const deleteBtn = '<button class="icon-btn danger stage-cancel" type="button">刪除</button>';'''+source[end:]
    # Enable these three operations only. Clinic configuration/import stay read-only.
    for name in ('openCreateModal','openEditModal','openDeleteModal'):
        start=source.index('function '+name+'(')
        end=source.index('\n}',start)+2
        block=source[start:end]
        block=block.replace("  if (LIVE_READ_ONLY) { showToast('目前僅供查看正式預約', true); return; }\n",'',1)
        if name=='openCreateModal':
            block=block.replace("  editingKey = null;","  editingKey = null;document.getElementById('fAdminPassword').value='';",1)
        if name=='openEditModal':
            block=block.replace('  editingKey = a._key;',"  editingKey = a._key;document.getElementById('fAdminPassword').value='';",1)
            block=block.replace("document.getElementById('fSource').value = a.source||'電話';","setExistingSource(a.source||'電話');")
            block=block.replace("document.getElementById('fVeg').value = a.veg||'葷';","document.getElementById('fVeg').value = String(a.veg||'').includes('素')?'素':'葷';")
        if name=='openDeleteModal':block=block.replace('  deleteKey = key;',"  deleteKey = key;document.getElementById('deleteAdminPassword').value='';",1)
        block=block[:-2]+"\n  if(window.frameElement)window.frameElement.scrollIntoView({block:'start'});\n}"
        source=source[:start]+block+source[end:]
    for name in ('submitForm','confirmDelete'):
        start=source.index('async function '+name+'(')
        end=source.index('\n}',start)+2
        source=source[:start]+source[end:]
    source=_once(source,'<label class="form-label">身分證字號</label>','<label class="form-label">身分證字號（新增必填）</label>')
    source=_once(source,'<div class="modal-title">取消預約</div>','<div class="modal-title">刪除預約紀錄</div>')
    source=_once(source,'確定要取消 <strong id="deleteTargetName" style="color:var(--ink)">—</strong> 的預約嗎？取消後會釋出名額，並保留原預約紀錄。',
        '確定要刪除 <strong id="deleteTargetName" style="color:var(--ink)">—</strong> 的這筆預約紀錄嗎？此操作無法復原。另存的自費預約不會一併刪除。')
    source=_once(source,'onclick="confirmDelete()">確認取消預約</button>','id="deleteSubmitBtn" onclick="confirmDelete()">確定刪除</button>')
    for modal,input_id,anchor in [('formModal','fAdminPassword','    <div class="modal-foot">'),('deleteModal','deleteAdminPassword','    <div class="modal-foot">')]:
        start=source.index('<div class="modal-ov" id="'+modal+'">')
        end=source.index(anchor,start)
        markup='<div class="appointment-auth"><label for="'+input_id+'">原山林管理密碼</label><input class="form-input" type="password" autocomplete="off" id="'+input_id+'" maxlength="256"><p>儲存或刪除時驗證；密碼不會保存。</p></div>\n'
        source=source[:end]+markup+source[end:]
    source=source.replace("function closeFormModal() { document.getElementById('formModal').classList.remove('open'); }", "function closeFormModal() { if(appointmentBusy)return; document.getElementById('fAdminPassword').value='';document.getElementById('formModal').classList.remove('open'); }")
    source=source.replace("function closeDeleteModal() { document.getElementById('deleteModal').classList.remove('open'); deleteKey = null; }", "function closeDeleteModal() { if(appointmentBusy)return;document.getElementById('deleteAdminPassword').value='';document.getElementById('deleteModal').classList.remove('open');deleteKey=null; }")
    # SHANLIN-SELFPAY-PERSONAL-V1
    source=_once(source,'<div class="modal-title" id="formModalTitle">新增預約</div>',
        '<div class="modal-title" id="formModalTitle">新增預約</div>')
    start=source.index('<div class="modal-ov" id="formModal">')
    at=source.index('<div class="modal-body">',start)+len('<div class="modal-body">')
    source=source[:at]+'<section id="selfpayPersonalSummary" class="selfpay-personal-summary" hidden><div class="selfpay-summary-head"><strong>原預約內容</strong><span>唯讀</span></div><div id="selfpayPersonalItems"></div><p id="selfpayPersonalSlot"></p></section>'+source[at:]
    source=_once(source,'</style>',FRAME_STYLE+'\n</style>')
    source=_once(source,'</script>',FRAME_SCRIPT+'\n</script>')
    return export_frame(excel_import_frame(source))

FRAME_STYLE='''
.answer-col{min-width:220px;max-width:350px;white-space:normal;font-size:13px;line-height:1.7;overflow-wrap:anywhere}
.appointment-auth{padding:0 24px 16px}.appointment-auth label{display:block;margin-bottom:8px;font-weight:700}
.appointment-auth p{font-size:13px;color:var(--ink-soft);margin:6px 0}
.unified-embedded .modal-ov{padding:18px;box-sizing:border-box}
.unified-embedded .modal-box{width:min(100%,640px);max-width:640px}
.row-actions{white-space:nowrap}
/* SHANLIN-SELFPAY-PERSONAL-V1: visible on desktop without hover. */
html body #apptTable tbody tr .row-actions .icon-btn{opacity:1!important;visibility:visible!important}
#formModal .form-row[hidden],#formModal .form-field[hidden],.selfpay-personal-summary[hidden]{display:none!important}
.selfpay-personal-summary{background:#f1f5f7;border:1px solid #d5e1e8;border-radius:10px;padding:16px 18px;margin-bottom:22px;overflow-wrap:anywhere}
.selfpay-summary-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px}
.selfpay-summary-head span{font-size:13px;background:#e1e9ee;border-radius:20px;padding:3px 10px}
#selfpayPersonalItems{display:flex;gap:8px;flex-wrap:wrap}
#selfpayPersonalItems span{background:white;border:1px solid #cbdde6;padding:5px 10px;border-radius:6px;max-width:100%}
#selfpayPersonalSlot{margin:10px 0 0;color:#526f81;font-size:14px}

'''
FRAME_SCRIPT=r'''
// SHANLIN-APPOINTMENT-ADMIN-V1: all writes use existing session/CSRF + transient password.
let appointmentBusy=false,appointmentUncertain=false;
function renderAnswers(list){
  if(!Array.isArray(list)||!list.length)return '—';
  return list.filter(a=>a&&typeof a==='object').map(a=>{
    const value=a.value===undefined||a.value===null||a.value===''?'未回答':Array.isArray(a.value)?a.value.join('、'):typeof a.value==='object'?JSON.stringify(a.value):String(a.value);
    return '<div><strong>'+esc(a.label||a.prompt||'問診回答')+'</strong>：'+esc(value)+'</div>';
  }).join('')||'—';
}
function setExistingSource(value){
  const select=document.getElementById('fSource');
  if(![...select.options].some(o=>o.value===value)){const option=document.createElement('option');option.value=value;option.textContent=value;select.append(option);}
  select.value=value;
}
function appointmentLock(locked){
  appointmentBusy=locked;
  document.querySelectorAll('#formModal button,#deleteModal button,#formModal input,#formModal select,#deleteModal input').forEach(b=>b.disabled=locked);
}
const originalLoadAppointments=loadAppointments;
loadAppointments=async function(){await originalLoadAppointments();if(appointmentsLoaded)appointmentUncertain=false;};
async function writeAppointment(action,key,payload,passwordField,modal){
  if(appointmentBusy)return;
  if(appointmentUncertain){showToast('請先重新整理核對上一筆操作結果，再繼續',true);return;}
  const field=document.getElementById(passwordField),password=field.value;
  if(!password){showToast('請輸入原山林管理密碼',true);field.focus();return;}
  const current=key?allAppts.find(a=>a._key===key):null;
  if(key&&!current?._adminRevision){showToast('請重新整理載入最新資料',true);return;}
  appointmentLock(true);field.value='';
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),45000);
  try{
    const res=await fetch('/api/pilot/admin/shanlin/appointment-admin',{
      method:'POST',headers:{'Content-Type':'application/json','X-Pilot-CSRF':adminPassword},
      body:JSON.stringify({action,key:key||'',revision:current?._adminRevision||'',payload:payload||{},password}),signal:controller.signal});
    const data=await res.json().catch(()=>({}));
    if(!res.ok||data.success!==true){
      if(res.status>=500||res.ok)appointmentUncertain=true;
      throw Error(typeof data.detail==='string'?data.detail:'操作未完成，請重新整理核對');
    }
    document.getElementById(modal).classList.remove('open');
    showToast(action==='create'?'預約已新增':action==='update'?'預約已更新':'已刪除這筆預約紀錄');
    await loadAppointments();
  }catch(error){
    if(error.name==='AbortError'||error instanceof TypeError)appointmentUncertain=true;
    showToast(appointmentUncertain?'操作結果尚未確認，請重新整理核對，勿直接重複操作':error.message,true);
  }finally{clearTimeout(timer);appointmentLock(false);}
}
async function submitForm(){
  if(appointmentBusy)return;
  const payload={};
  for(const [key,id] of Object.entries({name:'fName',phone:'fPhone',birth:'fBirth',id_number:'fIdNumber',plan:'fPlan',veg:'fVeg',date:'fDate',time:'fTime',source:'fSource',note:'fNote'}))payload[key]=document.getElementById(id).value.trim();
  const current=editingKey?allAppts.find(a=>a._key===editingKey):null;
  const personalOnly=current&&isSelfpayPersonal(current);
  if(personalOnly)for(const field of ['plan','veg','date','time'])delete payload[field];
  if(!payload.name||!/^09\d{8}$/.test(payload.phone)||(!personalOnly&&(!payload.date||!payload.time))){showToast('請填寫姓名、09 開頭的 10 碼手機、日期與時段',true);return;}
  if(!editingKey&&!payload.id_number){showToast('手動新增請填寫身分證字號',true);return;}
  return writeAppointment(editingKey?'update':'create',editingKey,payload,'fAdminPassword','formModal');
}
async function confirmDelete(){
  if(!deleteKey||appointmentBusy)return;
  return writeAppointment('delete',deleteKey,{},'deleteAdminPassword','deleteModal');
}
// SHANLIN-SELFPAY-PERSONAL-V1
function isSelfpayPersonal(row){return !!row&&(row._pureSelfPay===true||String(row._key||'').startsWith('SELFPAY::')||String(row.plan||'').toUpperCase()==='SELF_PAY');}
function selfpayPersonalFields(row){
  const personal=isSelfpayPersonal(row);
  for(const id of ['fPlan','fVeg','fDate','fTime'])document.getElementById(id).closest('.form-field').hidden=personal;
  for(const id of ['fPlan','fDate'])document.getElementById(id).closest('.form-row').hidden=personal;
  document.getElementById('selfpayPersonalSummary').hidden=!personal;
  if(personal){
    document.getElementById('formModalTitle').textContent='修改自費預約資料';
    const items=Array.isArray(row.selfPayItems)?row.selfPayItems:[];
    document.getElementById('selfpayPersonalItems').innerHTML=items.length?items.map(t=>'<span>'+esc(t)+'</span>').join(''):'未提供檢查項目';
    document.getElementById('selfpayPersonalSlot').textContent='預約日期／時段：'+[row.selfPayDate||row.date,row.selfPayTime||row.time].filter(Boolean).join(' ');
    if(!row.selfPayDate&&!row.date)document.getElementById('selfpayPersonalSlot').textContent='預約日期／時段：未提供';
  }
}
const originalOpenEditPersonal=openEditModal;
openEditModal=function(row){originalOpenEditPersonal(row);selfpayPersonalFields(row);};
const originalOpenCreatePersonal=openCreateModal;
openCreateModal=function(){originalOpenCreatePersonal();selfpayPersonalFields(null);};

'''

# SHANLIN-EXCEL-IMPORT-V1: same-origin authenticated bridge, fixed upstream only.
def _excel_upstream(backend,sess,body,password):
    filename=body.filename
    if not filename.lower().endswith('.xlsx') or not body.file:
        raise HTTPException(422,'請選擇 .xlsx Excel 檔案')
    preview=body.action=='import-preview'
    headers={'Accept':'application/json','Content-Type':'application/json'}
    if preview:
        token=sess.get('legacyReadToken')
        if not token:raise HTTPException(401,'請重新登入後台後再試')
        headers['X-DOUBTS-Read-Token']=token
    else:headers['X-Admin-Password']=password
    payload={'file':body.file,'filename':filename,'mode':'preview' if preview else 'commit','previewDigest':body.preview_digest}
    url=backend._legacy_url_for('/api/admin/appointments/import-batch')
    req=urllib.request.Request(url,data=json.dumps(payload).encode(),headers=headers,method='POST')
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),backend._NoRedirect()).open(req,timeout=45) as response:
            raw=response.read(1024*1024+1)
            if len(raw)>1024*1024:raise ValueError()
            data=json.loads(raw)
            if not isinstance(data,dict) or data.get('status')!='success':raise ValueError()
            return dict(data,success=True,clinicId='shanlin')
    except urllib.error.HTTPError as error:
        if error.code in (400,401,403,409,422):
            try:detail=json.loads(error.read(8192)).get('detail')
            except Exception:detail=None
            raise HTTPException(error.code,detail if isinstance(detail,str) else '匯入驗證失敗，請重新登入或檢查檔案') from None
        if error.code==404:raise HTTPException(503,'原預約服務尚未更新匯入功能，請先完成 main 分支部署') from None
        raise HTTPException(502,'匯入結果尚未確認，請重新整理核對，勿直接重複操作') from None
    except (OSError,ValueError,TypeError):
        raise HTTPException(502,'匯入結果尚未確認，請重新整理核對，勿直接重複操作') from None


def excel_import_frame(source):
    source=_once(source,r'^(openImportModal|openClinicModal)\(',r'^(openClinicModal)\(')
    # Older closed modal and submit functions are removed rather than shadowed.
    for name in ('openImportModal','closeImportModal','submitImport'):
        start=source.index(('async ' if name=='submitImport' else '')+'function '+name+'(')
        end=source.index('\n}',start)+2 if name!='closeImportModal' else source.index('\n',start)
        source=source[:start]+source[end:]
    start=source.index('<div class="modal-ov" id="importModal">')
    end=source.index('<!-- SHANLIN CLINIC SETTINGS MODAL',start)
    source=source[:start]+EXCEL_MODAL+'\n'+source[end:]
    source=_once(source,'</style>',EXCEL_STYLE+'\n</style>')
    source=_once(source,'</script>',EXCEL_SCRIPT+'\n</script>')
    # Import button was omitted entirely in the stage template.
    source=_once(source,'<button class="btn-primary" onclick="openCreateModal()">',
        '<button class="btn-secondary" type="button" onclick="openImportModal()">匯入 Excel</button>\n<button class="btn-primary" onclick="openCreateModal()">')
    return source

EXCEL_MODAL='''
<div class="modal-ov" id="importModal" role="dialog" aria-modal="true" aria-labelledby="importTitle">
 <div class="modal-box" style="max-width:700px">
  <div class="modal-head"><div class="modal-title" id="importTitle">匯入 Excel 預約資料</div><button class="modal-close" type="button" onclick="closeImportModal()" aria-label="關閉匯入視窗">✕</button></div>
  <div class="modal-body">
   <p class="excel-desc">使用統一範本批次新增老人健檢預約。先檢查內容，再確認匯入；重複紀錄會略過並保留原資料。</p>
   <button class="btn-secondary excel-template" type="button" onclick="downloadImportTemplate()">下載 Excel 範本</button>
   <p class="excel-desc">範本內有兩筆示範資料，請先刪除或替換。方案填 A、B、C；身分證字號可留白。每次最多 200 筆、檔案上限 2 MB。</p>
   <label class="form-label" for="importFileInput">選擇檔案（.xlsx）</label><input type="file" id="importFileInput" accept=".xlsx" onchange="resetImportPreview()">
   <div id="importResult" role="status" aria-live="polite" hidden></div>
   <div id="importCommitFields" hidden><label class="form-label" for="importAdminPassword">原山林管理密碼</label><input class="form-input" type="password" id="importAdminPassword" autocomplete="off" maxlength="256"><p class="excel-desc">確認匯入時驗證，密碼不會保存。</p><label class="excel-confirm"><input type="checkbox" id="importConfirm">我已核對以上預覽，確認新增這些預約。</label></div>
  </div>
  <div class="modal-foot"><button class="btn-modal-s" type="button" onclick="closeImportModal()">取消</button><button class="btn-modal-p" type="button" id="importSubmitBtn" onclick="submitImport()">檢查檔案</button></div>
 </div>
</div>
'''
EXCEL_STYLE='''
#importModal [hidden]{display:none!important}
#importFileInput{max-width:100%;width:100%;margin:8px 0 12px;font:inherit}
.excel-desc{font-size:14px;line-height:1.8;color:var(--ink-soft);margin:0 0 16px;overflow-wrap:anywhere}
.excel-template{margin-bottom:12px;white-space:normal}
#importResult{margin:12px 0 18px;padding:14px;background:#f0f5f8;border:1px solid #cbdde6;border-radius:8px;line-height:1.8;overflow-wrap:anywhere}
.excel-preview-scroll{overflow:auto;max-height:260px;margin-top:10px}
#importResult table{min-width:500px;width:100%;font-size:13px;border-collapse:collapse}
#importResult th,#importResult td{padding:8px;border-bottom:1px solid #cbdde6;text-align:left}
#importResult ul{padding-left:22px;font-size:13px}
.excel-confirm{display:flex;align-items:flex-start;gap:8px;font-size:14px;line-height:1.8;margin-top:12px}
.excel-confirm input{margin-top:6px;flex:none}
#importModal .modal-box{box-sizing:border-box;display:flex;flex-direction:column;max-height:calc(100dvh - 36px);overflow:hidden}
#importModal .modal-head,#importModal .modal-foot{flex:none}
#importModal .modal-body{overflow-y:auto;min-height:0}
'''
EXCEL_SCRIPT=r'''
let excelPreview=null,excelBusy=false,excelDone=false;
function resetImportPreview(){excelPreview=null;excelDone=false;document.getElementById('importResult').hidden=true;document.getElementById('importCommitFields').hidden=true;document.getElementById('importConfirm').checked=false;document.getElementById('importAdminPassword').value='';document.getElementById('importSubmitBtn').textContent='檢查檔案';document.getElementById('importSubmitBtn').disabled=false;}
function openImportModal(){if(appointmentBusy||excelBusy)return;resetImportPreview();document.getElementById('importFileInput').value='';document.getElementById('importModal').classList.add('open');if(window.frameElement)window.frameElement.scrollIntoView({block:'start'});document.getElementById('importFileInput').focus();}
function closeImportModal(){if(excelBusy)return;document.getElementById('importAdminPassword').value='';document.getElementById('importModal').classList.remove('open');}
function excelLock(value){excelBusy=value;appointmentBusy=value;document.querySelectorAll('#importModal button,#importModal input').forEach(el=>el.disabled=value);}
async function excelRequest(action,file,digest,password){
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),60000);
 try{
  const res=await fetch('/api/pilot/admin/shanlin/appointment-admin',{method:'POST',headers:{'Content-Type':'application/json','X-Pilot-CSRF':adminPassword},body:JSON.stringify({action,file,filename:document.getElementById('importFileInput').files[0].name,preview_digest:digest||'',password:password||''}),signal:controller.signal});
  const data=await res.json().catch(()=>({}));
  if(!res.ok||data.success!==true){const error=Error(typeof data.detail==='string'?data.detail:'匯入服務回應不完整');error.status=res.status;throw error;}return data;
 }finally{clearTimeout(timer);}
}
function showExcelPreview(data){
 const el=document.getElementById('importResult');el.hidden=false;
 let html='<strong>共 '+data.total+' 筆：可新增 '+data.ready+' 筆，略過 '+data.skipped+' 筆</strong>';
 if(data.issues?.length)html+='<ul>'+data.issues.map(e=>'<li>第 '+e.row+' 列：'+esc(e.reason)+'</li>').join('')+'</ul>';
 if(data.rows?.length)html+='<div class="excel-preview-scroll"><table><thead><tr><th>列</th><th>姓名／手機</th><th>生日／證號</th><th>方案／日期／時段</th><th>來源／備註</th></tr></thead><tbody>'+data.rows.map(r=>'<tr><td>'+r.row+'</td><td>'+esc(r.name)+'<br>'+esc(r.phone)+'</td><td>'+esc(r.birth||'—')+'<br>'+esc(r.idNumber||'—')+'</td><td>'+esc(r.plan)+'／'+esc(r.veg)+'<br>'+esc(r.date)+' '+esc(r.time)+'</td><td>'+esc(r.source)+'<br>'+esc(r.note||'—')+'</td></tr>').join('')+'</tbody></table></div>';
 el.innerHTML=html;document.getElementById('importCommitFields').hidden=!data.ready;
 document.getElementById('importSubmitBtn').textContent=data.ready?'確認匯入 '+data.ready+' 筆':'請重新選擇檔案';
 document.getElementById('importSubmitBtn').disabled=!data.ready;
}
async function submitImport(){
 if(excelBusy||appointmentBusy||excelDone)return;
 if(appointmentUncertain){showToast('請先重新整理核對上一筆操作結果',true);return;}
 const file=document.getElementById('importFileInput').files[0],result=document.getElementById('importResult');
 if(!file||!file.name.toLowerCase().endsWith('.xlsx')||file.size>2*1024*1024){showToast('請選擇 2 MB 以內的 .xlsx 檔案',true);return;}
 const commit=!!excelPreview;
 let password='';
 if(commit){
  if(!document.getElementById('importConfirm').checked){showToast('請先核對預覽並勾選確認',true);return;}
  password=document.getElementById('importAdminPassword').value;
  if(!password){showToast('請輸入原山林管理密碼',true);document.getElementById('importAdminPassword').focus();return;}
 }
 excelLock(true);document.getElementById('importSubmitBtn').textContent=commit?'匯入中…':'檢查中…';document.getElementById('importAdminPassword').value='';
 try{
  if(!commit){
   const bytes=new Uint8Array(await file.arrayBuffer());let binary='';for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
   const encoded=btoa(binary),data=await excelRequest('import-preview',encoded,'','');
   excelPreview={encoded,digest:data.previewDigest,data};excelLock(false);showExcelPreview(data);
  }else{
   const data=await excelRequest('import-commit',excelPreview.encoded,excelPreview.digest,password);
   excelDone=true;excelPreview=null;excelLock(false);document.getElementById('importCommitFields').hidden=true;
   result.hidden=false;result.textContent='匯入完成：成功新增 '+data.imported+' 筆，略過 '+data.skipped+' 筆。既有預約未覆寫。';document.getElementById('importSubmitBtn').textContent='匯入完成';document.getElementById('importSubmitBtn').disabled=true;
   await loadAppointments();showToast('已匯入 '+data.imported+' 筆預約');
  }
 }catch(error){
  excelLock(false);result.hidden=false;result.textContent=error.message;
  if(commit&&(!error.status||error.status>=500||error.status===200)){appointmentUncertain=true;result.textContent='匯入結果尚未確認，請按重新整理核對，勿直接重複操作。';document.getElementById('importSubmitBtn').disabled=true;}
  else{excelPreview=null;document.getElementById('importCommitFields').hidden=true;document.getElementById('importSubmitBtn').textContent='重新檢查檔案';}
 }
}
function downloadImportTemplate(){const bytes=Uint8Array.from(atob(EXCEL_TEMPLATE),c=>c.charCodeAt(0));const url=URL.createObjectURL(new Blob([bytes],{type:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}));const a=document.createElement('a');a.href=url;a.download='Appointment import template.xlsx';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
'''

EXCEL_SCRIPT="const EXCEL_TEMPLATE="+"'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';\n"+EXCEL_SCRIPT

# SHANLIN-EXPORT-CHOICES-V1

def export_frame(source):
    start=source.index('/* ══ 匯出（Excel / CSV / XML）══ */')
    end=source.index('/* ══ 新增 / 編輯 ══ */',start)
    source=source[:start]+EXPORT_SCRIPT+'\n\n'+source[end:]
    start=source.index('<div class="export-menu" id="exportMenu">')
    end=source.index('</div>',start)+len('</div>')
    source=source[:start]+'<div class="export-menu" id="exportMenu" role="menu" aria-label="匯出選項"></div>'+source[end:]
    source=_once(source,'onclick="toggleExportMenu(event)"','id="bookingExportButton" type="button" aria-haspopup="menu" aria-expanded="false" onclick="toggleExportMenu(event)"')
    source=_once(source,'</style>',EXPORT_STYLE+'\n</style>')
    return source

EXPORT_SCRIPT='// SHANLIN-EXPORT-CHOICES-V1: filtered display export; no API/database writes.\nconst EXPORT_HEALTH_HEADERS=[\'編號\',\'身分證號\',\'姓名\',\'生日\',\'電話\',\'手機號碼\',\'地址\',\'檢查日期\',\'體檢方案\',\'預約人\',\'長者身分別\',\'行政區\'];\nlet bookingExportKind=null;\nfunction closeBookingExportMenu(focus=false){document.getElementById(\'exportMenu\').classList.remove(\'open\');document.getElementById(\'bookingExportButton\').setAttribute(\'aria-expanded\',\'false\');if(focus)document.getElementById(\'bookingExportButton\').focus();}\nfunction bookingExportKinds(){\n bookingExportKind=null;\n const menu=document.getElementById(\'exportMenu\');\n menu.innerHTML=\'<div class="export-step">選擇匯出內容</div><button class="export-item export-choice" type="button" role="menuitem" onclick="chooseBookingExport(\\\'health\\\')"><strong>衛生局老人健檢格式</strong><small>固定 12 欄，只匯出老人健檢</small></button><button class="export-item export-choice" type="button" role="menuitem" onclick="chooseBookingExport(\\\'general\\\')"><strong>一般格式</strong><small>依目前篩選與畫面欄位，包含自費</small></button>\';\n}\nfunction toggleExportMenu(event){\n event.stopPropagation();const menu=document.getElementById(\'exportMenu\');\n if(menu.classList.contains(\'open\')){closeBookingExportMenu();return;}\n if(!appointmentsLoaded){showToast(\'正式預約尚未載入，無法匯出\',true);return;}\n bookingExportKinds();menu.classList.add(\'open\');document.getElementById(\'bookingExportButton\').setAttribute(\'aria-expanded\',\'true\');menu.querySelector(\'button\').focus();\n}\nfunction chooseBookingExport(kind){\n if(![\'health\',\'general\'].includes(kind))return;\n bookingExportKind=kind;\n const filtered=getFilteredAppts(),count=kind===\'health\'?filtered.filter(a=>!isSelfPayOnlyRecord(a)).length:filtered.length;\n const menu=document.getElementById(\'exportMenu\'),label=kind===\'health\'?\'衛生局老人健檢格式\':\'一般格式\';\n menu.innerHTML=\'<button class="export-back" type="button" role="menuitem" onclick="bookingExportKinds();document.querySelector(\\\'#exportMenu button\\\').focus()">← 返回內容選擇</button><div class="export-step">\'+label+\'<small>目前篩選結果 \'+count+\' 筆</small></div>\'+[[\'xlsx\',\'Excel（.xlsx）\'],[\'csv\',\'CSV（.csv）\'],[\'xml\',\'XML（.xml）\']].map(([format,title])=>\'<button class="export-item" type="button" role="menuitem" onclick="exportData(\\\'\'+format+\'\\\')">匯出 \'+title+\'</button>\').join(\'\');\n menu.querySelectorAll(\'.export-item\')[0].focus();\n}\ndocument.addEventListener(\'click\',event=>{if(!event.composedPath().includes(document.querySelector(\'.export-wrap\')))closeBookingExportMenu();});\ndocument.getElementById(\'exportMenu\').addEventListener(\'keydown\',event=>{\n const buttons=[...event.currentTarget.querySelectorAll(\'button\')];const current=buttons.indexOf(document.activeElement);\n if(event.key===\'Escape\'){event.preventDefault();closeBookingExportMenu(true);}\n else if(event.key===\'ArrowDown\'||event.key===\'ArrowUp\'){event.preventDefault();buttons[(current+(event.key===\'ArrowDown\'?1:buttons.length-1))%buttons.length]?.focus();}\n else if(event.key===\'Tab\')closeBookingExportMenu();\n});\nfunction buildExportRows(){\n // Retain the old bureau mapping, defaults and self-pay exclusion exactly.\n return getFilteredAppts().filter(a=>!isSelfPayOnlyRecord(a)).map((a,index)=>({\n \'編號\':index+1,\'身分證號\':a.idNumber||\'\',\'姓名\':a.name||\'\',\'生日\':a.birth||\'\',\'電話\':\'\',\'手機號碼\':a.phone||\'\',\'地址\':\'\',\'檢查日期\':a.date||\'\',\'體檢方案\':a.plan?`${a.plan}方案`:\'\',\'預約人\':\'本人\',\'長者身分別\':\'一般老人\',\'行政區\':\'文山區\'}));\n}\nfunction bookingExportDataset(kind){\n if(kind===\'health\'){const rows=buildExportRows();return {kind,headers:EXPORT_HEALTH_HEADERS,values:rows.map(row=>EXPORT_HEALTH_HEADERS.map(h=>row[h])),sheet:\'受檢者作業清冊\',stem:\'山林診所_老人健檢批量匯入清冊\'};}\n // Render with the same filter and sort, then extract actual displayed text.\n // No stored fields, hidden metadata, or action-button labels are substituted.\n renderTable();\n const headers=[...document.querySelectorAll(\'#apptTable thead th\')].slice(0,-1).map(cell=>cell.innerText.trim());\n const values=getFilteredAppts().length?[...document.querySelectorAll(\'#tableBody tr\')].map(row=>[...row.cells].slice(0,-1).map(cell=>cell.innerText.trim())):[];\n if(values.some(row=>row.length!==headers.length))throw Error(\'表格欄位與資料不一致，請重新整理後再匯出\');\n return {kind:\'general\',headers,values,sheet:\'預約資料\',stem:\'山林診所_預約資料\'};\n}\nfunction exportFileName(ext,kind=bookingExportKind){\n const parts=Object.fromEntries(new Intl.DateTimeFormat(\'en-US\',{timeZone:\'Asia/Taipei\',year:\'numeric\',month:\'2-digit\',day:\'2-digit\'}).formatToParts(new Date()).map(p=>[p.type,p.value]));\n const stem=kind===\'health\'?\'山林診所_老人健檢批量匯入清冊\':\'山林診所_預約資料\';return `${stem}_${parts.year}${parts.month}${parts.day}.${ext}`;\n}\nfunction exportData(format){\n if(!appointmentsLoaded){showToast(\'正式預約尚未載入，無法匯出\',true);return;}\n if(![\'health\',\'general\'].includes(bookingExportKind)||![\'xlsx\',\'csv\',\'xml\'].includes(format))return;\n try{\n  const dataset=bookingExportDataset(bookingExportKind);\n  if(!dataset.values.length){showToast(bookingExportKind===\'health\'?\'目前篩選結果沒有老人健檢資料；純自費預約請選「一般格式」\':\'目前篩選結果沒有資料可以匯出\',true);return;}\n  if(format===\'xlsx\')exportXlsx(dataset);else if(format===\'csv\')exportCsv(dataset);else exportXml(dataset);\n  closeBookingExportMenu(true);showToast(`已匯出 ${dataset.values.length} 筆資料`);\n }catch(error){showToast(error.message||\'匯出失敗，請重新整理後再試\',true);}\n}\nfunction csvCell(value){\n let s=String(value??\'\');\n // CSV has no text cell type. Stop spreadsheet formula evaluation of patient input.\n if(/^[\\s\\uFEFF]*[=+\\-@]/.test(s)||/^[\\t\\r]/.test(s))s="\'"+s;\n return /[",\\n\\r]/.test(s)?\'"\'+s.replace(/"/g,\'""\')+\'"\':s;\n}\nfunction exportCsv(data){downloadBlob(\'\\uFEFF\'+[data.headers,...data.values].map(row=>row.map(csvCell).join(\',\')).join(\'\\r\\n\'),exportFileName(\'csv\',data.kind),\'text/csv;charset=utf-8;\');}\nfunction exportXmlText(value){return String(value??\'\').replace(/[\\x00-\\x08\\x0B\\x0C\\x0E-\\x1F\\uFFFE\\uFFFF]/g,\'\').replace(/&/g,\'&amp;\').replace(/</g,\'&lt;\').replace(/>/g,\'&gt;\').replace(/"/g,\'&quot;\').replace(/\'/g,\'&apos;\');}\nfunction exportXml(data){\n let xml=\'<?xml version="1.0" encoding="UTF-8"?>\\n\';\n if(data.kind===\'health\'){\n  xml+=\'<受檢者作業清冊>\\n\'+data.values.map(row=>\'  <受檢者>\\n\'+data.headers.map((h,i)=>`    <${h}>${exportXmlText(row[i])}</${h}>`).join(\'\\n\')+\'\\n  </受檢者>\').join(\'\\n\')+\'\\n</受檢者作業清冊>\';\n }else{\n  xml+=\'<預約資料>\\n\'+data.values.map(row=>\'  <預約>\\n\'+data.headers.map((h,i)=>`    <欄位 名稱="${exportXmlText(h)}">${exportXmlText(row[i])}</欄位>`).join(\'\\n\')+\'\\n  </預約>\').join(\'\\n\')+\'\\n</預約資料>\';\n }\n downloadBlob(xml,exportFileName(\'xml\',data.kind),\'application/xml;charset=utf-8;\');\n}\n// A small uncompressed ZIP writer for standard OOXML. No CDN or extra dependency.\nfunction bookingExportZip(files){\n const encoder=new TextEncoder(),local=[],central=[];let offset=0;\n const crcTable=Array.from({length:256},(_,n)=>{for(let k=0;k<8;k++)n=n&1?0xedb88320^(n>>>1):n>>>1;return n>>>0;});\n const crc32=bytes=>{let c=0xffffffff;for(const b of bytes)c=crcTable[(c^b)&255]^(c>>>8);return(c^0xffffffff)>>>0;};\n for(const [filename,content] of files){\n  const name=encoder.encode(filename),bytes=encoder.encode(content),crc=crc32(bytes),head=new Uint8Array(30+name.length),view=new DataView(head.buffer);\n  view.setUint32(0,0x04034b50,true);view.setUint16(4,20,true);view.setUint16(6,0x0800,true);view.setUint16(12,0x21,true);view.setUint32(14,crc,true);view.setUint32(18,bytes.length,true);view.setUint32(22,bytes.length,true);view.setUint16(26,name.length,true);head.set(name,30);\n  local.push(head,bytes);\n  const dir=new Uint8Array(46+name.length),dv=new DataView(dir.buffer);\n  dv.setUint32(0,0x02014b50,true);dv.setUint16(4,20,true);dv.setUint16(6,20,true);dv.setUint16(8,0x0800,true);dv.setUint16(14,0x21,true);dv.setUint32(16,crc,true);dv.setUint32(20,bytes.length,true);dv.setUint32(24,bytes.length,true);dv.setUint16(28,name.length,true);dv.setUint32(42,offset,true);dir.set(name,46);central.push(dir);offset+=head.length+bytes.length;\n }\n const size=central.reduce((n,b)=>n+b.length,0),end=new Uint8Array(22),v=new DataView(end.buffer);\n v.setUint32(0,0x06054b50,true);v.setUint16(8,files.length,true);v.setUint16(10,files.length,true);v.setUint32(12,size,true);v.setUint32(16,offset,true);\n return new Blob([...local,...central,end],{type:\'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\'});\n}\nfunction exportXlsx(data){\n if(data.values.length+1>1048576)throw Error(\'超過 Excel 列數上限，請縮小篩選範圍\');\n const ns=\'http://schemas.openxmlformats.org/spreadsheetml/2006/main\';\n const columnName=index=>{let s=\'\';for(index++;index;index=Math.floor((index-1)/26))s=String.fromCharCode(65+(index-1)%26)+s;return s;};\n const grid=[data.headers,...data.values];\n const sheetRows=grid.map((row,r)=>\'<row r="\'+(r+1)+\'"\'+(data.kind===\'general\'?\' ht="\'+Math.min(409,Math.max(28,...row.map(v=>String(v??\'\').split(\'\\n\').length*16+8)))+\'" customHeight="1"\':\'\')+\'>\'+row.map((value,c)=>{\n  const text=String(value??\'\');if(text.length>32767)throw Error(\'第 \'+(r+1)+\' 列「\'+data.headers[c]+\'」超過 Excel 單格字數上限，請改用 CSV 或 XML\');\n  const ref=columnName(c)+(r+1),style=r===0&&data.kind===\'general\'?1:0;\n  if(r>0&&c===0&&/^\\d+$/.test(text))return \'<c r="\'+ref+\'" s="0" t="n"><v>\'+text+\'</v></c>\';\n  return \'<c r="\'+ref+\'" s="\'+style+\'" t="inlineStr"><is><t xml:space="preserve">\'+exportXmlText(text)+\'</t></is></c>\';\n }).join(\'\')+\'</row>\').join(\'\');\n const last=columnName(data.headers.length-1)+grid.length;\n const widths=data.kind===\'health\'?data.headers.map((_,i)=>i===10?12.83203125:10.83203125):[8,10,16,12,16,16,34,10,30,48,24,10,24];\n const views=data.kind===\'general\'?\'<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>\':\'\';\n const sheet=\'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="\'+ns+\'"><dimension ref="A1:\'+last+\'"/>\'+views+\'<sheetFormatPr defaultRowHeight="15"/><cols>\'+data.headers.map((h,i)=>\'<col min="\'+(i+1)+\'" max="\'+(i+1)+\'" width="\'+(widths[i]||24)+\'" customWidth="1"/>\').join(\'\')+\'</cols><sheetData>\'+sheetRows+\'</sheetData>\'+(data.kind===\'general\'?\'<autoFilter ref="A1:\'+last+\'"/>\':\'\')+\'</worksheet>\';\n const styles=\'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="\'+ns+\'"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/><color rgb="FF1C3647"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF8BA8BA"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"><alignment vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0"><alignment vertical="top" wrapText="1"/></xf></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>\';\n const files=[\n [\'[Content_Types].xml\',\'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>\'],\n [\'_rels/.rels\',\'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>\'],\n [\'xl/workbook.xml\',\'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="\'+ns+\'" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="\'+exportXmlText(data.sheet)+\'" sheetId="1" r:id="rId1"/></sheets></workbook>\'],\n [\'xl/_rels/workbook.xml.rels\',\'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>\'],\n [\'xl/styles.xml\',data.kind===\'health\'?styles.replace(/<alignment vertical="top" wrapText="1"\\/>/g,\'\'):styles],[\'xl/worksheets/sheet1.xml\',sheet]];\n downloadBlob(bookingExportZip(files),exportFileName(\'xlsx\',data.kind),\'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\');\n}\nfunction downloadBlob(content,filename,mime){\n const url=URL.createObjectURL(new Blob([content],{type:mime})),link=document.createElement(\'a\');link.href=url;link.download=filename;document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);\n}\n'
EXPORT_STYLE='\n#exportMenu{min-width:275px;max-width:min(340px,calc(100vw - 24px))}\n#exportMenu .export-item{min-height:48px;font-size:14px;box-sizing:border-box;white-space:normal}\n#exportMenu .export-choice{display:flex;flex-direction:column;align-items:flex-start;gap:4px}\n#exportMenu small{display:block;font-size:12px;line-height:1.6;font-weight:400;color:var(--ink-soft)}\n#exportMenu .export-step{padding:12px 14px 8px;font-size:12px;font-weight:700;color:var(--ink-soft);background:var(--paper)}\n#exportMenu .export-back{width:100%;min-height:42px;border:0;border-bottom:1px solid var(--border);background:var(--white);color:var(--pine);text-align:left;padding:10px 14px;font:inherit;font-size:13px;cursor:pointer}\n#exportMenu button:focus-visible{outline:3px solid #365c73;outline-offset:-3px;background:#e9f2f6}\n@media(max-width:480px){.export-wrap{position:static}.head-btns{position:relative;flex-wrap:wrap;max-width:100%}#exportMenu{top:calc(100% + 6px);right:0;min-width:min(275px,calc(100vw - 24px))}}\n'
