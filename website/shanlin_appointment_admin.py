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
    action: Literal['create','update','delete']
    password: SecretStr=Field(repr=False,exclude=True)
    key: str=Field(default='',max_length=180)
    revision: str=Field(default='',max_length=64)
    payload: dict=Field(default_factory=dict)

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
    password=body.password.get_secret_value()
    backend._question_reauthenticate(request,sess,password)
    # Only serialize this bridge's writes. Original API does not offer cross-client atomic revisions.
    with _write_lock:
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
    return source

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
