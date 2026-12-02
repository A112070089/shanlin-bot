import os
import json
import hmac
import hashlib
import base64
from datetime import datetime
import secrets
import time
from threading import RLock

from fastapi import FastAPI, Request, HTTPException, Header, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional
import io

import httpx
import firebase_admin
from firebase_admin import credentials, db
from openpyxl import load_workbook

# 本機測試用：自動讀取 .env（線上 Railway 沒有這個檔案，會直接用環境變數）
try:
    from dotenv import load_dotenv
    _here = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(os.path.join(_here, ".env"))
    load_dotenv(os.path.join(_here, "website", ".env"))  # 跟語音預約網站共用同一組 Firebase 金鑰
except Exception:
    pass

app = FastAPI(title="頤典 診所預約 LINE Bot API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

CHANNEL_SECRET       = os.environ.get("CHANNEL_SECRET", "")
CHANNEL_ACCESS_TOKEN = os.environ.get("CHANNEL_ACCESS_TOKEN", "")
FIREBASE_URL         = os.environ.get("FIREBASE_URL", "")

# 資料隔離：本機的頤典示範環境（8001）不可連到山林診所的正式 Firebase。
# 山林的正式服務部署在 Railway（Railway 會自動帶入 RAILWAY_ 開頭的環境變數），所以在 Railway 上放行；
# 若要在其他主機執行山林正式服務，請設定環境變數 ALLOW_SHANLIN_FIREBASE=1。
from urllib.parse import urlparse

SHANLIN_FIREBASE_HOST = "shanlin-clinic-default-rtdb.firebaseio.com"
firebase_host = (urlparse(FIREBASE_URL).hostname or "").lower()
IS_SHANLIN = firebase_host == SHANLIN_FIREBASE_HOST
_ON_RAILWAY = any(k.startswith("RAILWAY_") for k in os.environ)

if IS_SHANLIN and not (_ON_RAILWAY or os.environ.get("ALLOW_SHANLIN_FIREBASE") == "1"):
    raise RuntimeError(
        "安全保護：本機的頤典示範環境不可連接山林 Firebase，"
        "請先設定頤典專屬資料來源"
    )
LIFF_VERIFY_URL      = os.environ.get("LIFF_URL", "https://liff.line.me/2010169963-KEjAbfsW")
LIFF_APPT_URL        = os.environ.get("LIFF_APPT_URL", "https://liff.line.me/2010169963-n8zZXE1V")
# 管理密碼只從環境變數讀取，程式裡不放預設值（這個 repo 是公開的）
ADMIN_PASSWORD       = os.environ.get("ADMIN_PASSWORD", "")
DIFY_API_KEY         = os.environ.get("DIFY_API_KEY", "")
DIFY_API_URL         = "https://api.dify.ai/v1"
LINE_API             = "https://api.line.me/v2/bot/message"

SELFPAY_KEY_PREFIX = "SELFPAY::"

firebase_cred_json = os.environ.get("FIREBASE_CREDENTIALS", "")
try:
    if firebase_cred_json and firebase_cred_json != "{}" and not firebase_admin._apps:
        cred_dict = json.loads(firebase_cred_json)
        if cred_dict.get("type") == "service_account":
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred, {"databaseURL": FIREBASE_URL})
except Exception as e:
    print(f"Firebase init skipped: {e}")


def verify_signature(body: bytes, signature: str) -> bool:
    hash_ = hmac.new(CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    expected = base64.b64encode(hash_).decode()
    return hmac.compare_digest(expected, signature)


async def push_message(user_id: str, messages: list):
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{LINE_API}/push",
            headers={"Authorization": f"Bearer {CHANNEL_ACCESS_TOKEN}"},
            json={"to": user_id, "messages": messages}
        )
        print(f"Push status: {res.status_code}, body: {res.text}")
        return res.status_code == 200


async def reply_message(reply_token: str, messages: list):
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{LINE_API}/reply",
            headers={"Authorization": f"Bearer {CHANNEL_ACCESS_TOKEN}"},
            json={"replyToken": reply_token, "messages": messages}
        )
        print(f"Reply status: {res.status_code}, body: {res.text}")


def make_liff_button(label: str, url: str) -> dict:
    return {
        "type": "template",
        "altText": label,
        "template": {
            "type": "buttons",
            "text": label,
            "actions": [{
                "type": "uri",
                "label": label[:20],
                "uri": url
            }]
        }
    }


def check_admin(x_admin_password: Optional[str]):
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="管理密碼尚未設定")
    if not isinstance(x_admin_password, str) or not hmac.compare_digest(
            x_admin_password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
        raise HTTPException(status_code=401, detail="密碼錯誤")


# 預約「唯讀」授權：只存在記憶體，寫入類 API 一律不接受。
# 單一行程的 token 儲存；服務重啟後需重新登入。
_APPOINTMENT_READ_TOKENS = {}
_APPOINTMENT_READ_LOCK = RLock()
_APPOINTMENT_READ_TTL = 7200


def check_appointment_reader(password, token):
    if token:
        with _APPOINTMENT_READ_LOCK:
            expires = _APPOINTMENT_READ_TOKENS.get(hashlib.sha256(token.encode()).hexdigest(), 0)
        if expires > time.time():
            return
        raise HTTPException(401, "正式預約檢視授權已到期，請重新登入")
    check_admin(password)


# ══════════════════════════════════════
#  LINE Webhook
# ══════════════════════════════════════
async def call_dify(user_id: str, message: str) -> str:
    """呼叫 Dify AI，回傳回覆文字"""
    if not DIFY_API_KEY:
        return "AI 助理目前無法使用，請稍後再試。"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.post(
                f"{DIFY_API_URL}/chat-messages",
                headers={
                    "Authorization": f"Bearer {DIFY_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "inputs": {},
                    "query": message,
                    "response_mode": "blocking",
                    "conversation_id": "",
                    "user": user_id
                }
            )
            if res.status_code == 200:
                data = res.json()
                return data.get("answer", "抱歉，我暫時無法回答這個問題。")
            else:
                print(f"Dify error: {res.status_code}, {res.text}")
                return f"AI 助理暫時無法使用，請撥打 {get_clinic()['phone']} 洽詢。"
    except Exception as e:
        print(f"Dify exception: {e}")
        return f"AI 助理暫時無法使用，請撥打 {get_clinic()['phone']} 洽詢。"


@app.post("/webhook")
async def webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("X-Line-Signature", "")

    if CHANNEL_SECRET and not verify_signature(body, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    data = json.loads(body)

    for event in data.get("events", []):
        event_type  = event.get("type")
        user_id     = event.get("source", {}).get("userId", "")
        reply_token = event.get("replyToken", "")

        if event_type == "follow":
            await handle_follow(user_id, reply_token)
        elif event_type == "message" and event["message"]["type"] == "text":
            text = event["message"]["text"].strip()
            await handle_text(user_id, reply_token, text)

    return JSONResponse({"status": "ok"})


async def handle_follow(user_id: str, reply_token: str):
    c = get_clinic()
    await reply_message(reply_token, [
        {
            "type": "text",
            "text": (
                f"感謝您成為{c['name']}好友 💗\n\n"
                "⭐ 門診時間\n"
                f"{c['hours']}\n\n"
                f"⭐ 診所位置：{c['address']}\n"
                f"⭐ 連絡電話：{c['phone']}\n\n"
                "請使用下方選單選擇服務 👇"
            )
        }
    ])


# DOUBTS-LINE-CLINIC-CONTACT-V1: canonical clinic settings, never Dify's old phone.
def _is_clinic_phone_question(text: str) -> bool:
    import re
    query = re.sub(r'\s+', '', str(text or '')).lower()
    # Personal booking details and LINE account help keep their existing routes.
    if re.search(r'我(?:的)?(?:電話|手機|號碼)|(?:修改|更改|更新|變更|更換).{0,8}(?:電話|手機|號碼)', query):
        return False
    if any(word in query for word in ('電話', '电话', '市話', '專線', 'phone', 'telephone')):
        return True
    if 'line' in query:
        return False
    return any(word in query for word in ('聯絡方式', '連絡方式', '聯繫方式', '怎麼聯絡', '如何聯絡', '怎樣聯絡', '怎麼連絡', '如何連絡', '怎麼聯繫', '如何聯繫', '打幾號', '撥幾號'))


def _clinic_contact_messages(*, address=False, hours=False):
    # Read once per question, including across workers. Do not serve defaults on failure.
    try:
        clinic = db.reference('booking_config/clinic').get()
        if not isinstance(clinic, dict):
            raise ValueError('clinic settings unavailable')
    except Exception:
        return [{'type': 'text', 'text': '診所聯絡資料暫時無法讀取，請稍後再試。'}]
    def field(key):
        value = clinic.get(key, '')
        return value.strip() if isinstance(value, str) else ''
    lines = []
    if address:
        location = field('address')
        lines.append('📍 ' + location if location else '診所尚未公告地址。')
        if field('addressNote'):
            lines.append('（' + field('addressNote') + '）')
    phone = field('phone')
    lines.append('📞 診所電話：' + phone if phone else '診所尚未公告聯絡電話。')
    if hours:
        lines.append('⭐ 門診時間\n' + field('hours') if field('hours') else '診所尚未公告門診時間。')
    return [{'type': 'text', 'text': '\n\n'.join(lines)}]


async def handle_text(user_id: str, reply_token: str, text: str):
    keywords_booking = ["預約", "體檢", "健檢", "掛號"]
    keywords_verify  = ["綁定", "驗證", "身分證"]
    keywords_query   = ["我的預約", "查詢預約", "預約資料", "預約紀錄", "查預約"]
    keywords_report  = ["報告", "檢查結果"]
    keywords_hours   = ["時間", "門診", "幾點"]
    keywords_address = ["地址", "位置", "在哪", "怎麼去"]

    if any(k in text for k in keywords_query):
        appt_data = None
        try:
            all_appts = db.reference("appointments").get() or {}
            for id_num, data in all_appts.items():
                if isinstance(data, dict) and data.get("lineUserId") == user_id:
                    appt_data = data
                    break
        except Exception as e:
            print(f"query error: {e}")

        if appt_data:
            plan_names = {
                "A": "A 方案（腦肺方案）",
                "B": "B 方案（腹部方案）",
                "C": "C 方案（骨密肌力方案）"
            }
            await reply_message(reply_token, [{
                "type": "text",
                "text": (
                    f"📋 您的預約資料\n\n"
                    f"👤 姓名：{appt_data.get('name', '—')}\n"
                    f"📅 日期：{appt_data.get('date', '—')}\n"
                    f"⏰ 時段：{appt_data.get('time', '—')}\n"
                    f"🏥 方案：{plan_names.get(appt_data.get('plan', ''), appt_data.get('plan', '—'))}\n\n"
                    f"如需修改請撥打 {get_clinic()['phone']}"
                )
            }])
        else:
            await reply_message(reply_token, [{
                "type": "text",
                "text": f"目前查無您的預約紀錄。\n如需預約請說「預約」，或撥打 {get_clinic()['phone']} 😊"
            }])

    elif any(k in text for k in keywords_booking):
        await reply_message(reply_token, [
            {
                "type": "text",
                "text": "您好！請點下方按鈕進行健檢預約 📋"
            },
            make_liff_button("📅 立即預約健檢", LIFF_APPT_URL)
        ])

    elif any(k in text for k in keywords_verify):
        await reply_message(reply_token, [
            {
                "type": "text",
                "text": (
                    "如果您已在診所完成預約，\n"
                    "請點下方按鈕綁定 LINE 帳號，\n"
                    "之後即可收到禁食提醒與報告通知 🔔"
                )
            },
            make_liff_button("🔐 綁定 LINE 帳號", LIFF_VERIFY_URL)
        ])

    elif any(k in text for k in keywords_report):
        await reply_message(reply_token, [
            {
                "type": "text",
                "text": "您的健檢報告可在綁定後查閱，AI 會用白話文解讀紅字數值 📋"
            },
            make_liff_button("📄 查看我的報告", LIFF_VERIFY_URL)
        ])

    elif IS_SHANLIN and _is_staff_question(text):
        # Deterministic fresh staff data; do not let Dify's fixed roster override it.
        await reply_message(reply_token, _staff_line_messages(text))

    elif IS_SHANLIN and _is_clinic_phone_question(text):
        await reply_message(reply_token, _clinic_contact_messages(
            address=any(k in text for k in keywords_address),
            hours=any(k in text for k in keywords_hours) or '營業' in text
        ))

    elif any(k in text for k in keywords_hours):
        await reply_message(reply_token, [{
            "type": "text",
            "text": (
                "⭐ 門診時間\n"
                f"{get_clinic()['hours']}"
            )
        }])

    elif IS_SHANLIN and any(k in text for k in keywords_address):
        await reply_message(reply_token, _clinic_contact_messages(address=True))

    elif any(k in text for k in keywords_address):
        await reply_message(reply_token, [{
            "type": "text",
            "text": (
                f"📍 {get_clinic()['address']}\n"
                + (f"（{get_clinic()['addressNote']}）\n" if get_clinic()['addressNote'] else "")
                + f"\n📞 {get_clinic()['phone']}"
            )
        }])

    else:
        # 其他問題轉發給 Dify AI 智能回覆
        ai_reply = await call_dify(user_id, text)
        await reply_message(reply_token, [{
            "type": "text",
            "text": ai_reply
        }])


# ══════════════════════════════════════
#  LIFF 身分驗證綁定 API
# ══════════════════════════════════════
class VerifyRequest(BaseModel):
    id_number:    str
    phone:        str
    line_user_id: str


@app.post("/api/liff/verify")
async def liff_verify(req: VerifyRequest):
    id_num = req.id_number.upper().strip()
    phone  = req.phone.strip()

    try:
        ref  = db.reference(f"appointments/{id_num}")
        data = ref.get()
    except Exception:
        raise HTTPException(status_code=404, detail="查無資料")

    if not data:
        raise HTTPException(status_code=404, detail="查無此身分證資料")

    stored_phone = str(data.get("phone", ""))
    if not stored_phone.startswith("0"):
        stored_phone = "0" + stored_phone
    if stored_phone != phone:
        raise HTTPException(status_code=401, detail="手機號碼不符")

    ref.update({"lineUserId": req.line_user_id, "boundAt": datetime.now().isoformat()})

    await push_message(req.line_user_id, [
        {
            "type": "text",
            "text": (
                f"✅ LINE 帳號綁定成功！\n\n"
                f"您好，{data.get('name', '')}！\n"
                f"之後健檢前我們會主動提醒您禁食注意事項，\n"
                f"健檢完成後也可以在 LINE 查看報告 📋"
            )
        }
    ])

    return {
        "name": data.get("name"),
        "date": data.get("date"),
        "time": data.get("time"),
        "plan": data.get("plan"),
    }


# ══════════════════════════════════════
#  語音預約 API
# ══════════════════════════════════════
class AppointmentRequest(BaseModel):
    name:         str
    phone:        str
    plan:         str
    date:         str
    time_slot:    str
    line_user_id: str = ""
    birth:        str = ""
    id_number:    str = ""
    veg:          str = "葷"


@app.post("/api/appointment/book")
async def book_appointment(req: AppointmentRequest):
    plan_names = {
        "A": "A 方案（腦肺方案）",
        "B": "B 方案（腹部方案）",
        "C": "C 方案（骨密肌力方案）"
    }

    phone = req.phone.strip()
    if not phone.startswith("0"):
        phone = "0" + phone

    try:
        all_appts = db.reference("appointments").get() or {}
        target_key = None
        for id_num, data in all_appts.items():
            if isinstance(data, dict):
                stored = str(data.get("phone", ""))
                if not stored.startswith("0"):
                    stored = "0" + stored
                if stored == phone:
                    target_key = id_num
                    break

        record = {
            "name":     req.name,
            "phone":    phone,
            "plan":     req.plan,
            "date":     req.date,
            "time":     req.time_slot,
            "bookedAt": datetime.now().isoformat(),
            "source":   "LINE",
        }
        if req.birth:
            record["birth"] = req.birth
        if req.id_number:
            record["idNumber"] = req.id_number.upper()
        if req.veg:
            record["veg"] = req.veg
        if req.line_user_id:
            record["lineUserId"] = req.line_user_id

        if target_key:
            db.reference(f"appointments/{target_key}").update(record)
        else:
            new_key = req.id_number.upper().strip() if req.id_number else f"LIFF_{datetime.now().strftime('%Y%m%d%H%M%S')}"
            db.reference(f"appointments/{new_key}").set(record)

    except Exception as e:
        print(f"book error: {e}")

    if req.line_user_id:
        await push_message(req.line_user_id, [{
            "type": "text",
            "text": (
                f"✅ 預約成功！\n\n"
                f"📋 方案：{plan_names.get(req.plan, req.plan)}\n"
                f"📅 日期：{req.date}\n"
                f"⏰ 時段：{req.time_slot}\n\n"
                f"健檢前我們會提醒您禁食注意事項 😊"
            )
        }])

    return {"status": "success", "message": "預約成功"}


# ══════════════════════════════════════
#  診前提醒
# ══════════════════════════════════════
@app.api_route("/api/reminder/send", methods=["GET", "POST"])
async def send_reminders(token: str = ""):
    """每天由外部排程（Railway Cron / cron-job.org）呼叫一次，推播「明天」的預約提醒。
    若有設定環境變數 CRON_SECRET，呼叫時必須帶 ?token=<CRON_SECRET>。"""
    import datetime as dt
    cron_secret = os.environ.get("CRON_SECRET", "")
    if cron_secret and token != cron_secret:
        raise HTTPException(status_code=401, detail="token 錯誤")

    # 以台北時間計算「明天」（Railway 伺服器是 UTC，直接 today() 會差一天）
    tz = dt.timezone(dt.timedelta(hours=8))
    tomorrow = (dt.datetime.now(tz).date() + dt.timedelta(days=1)).isoformat()

    try:
        all_appts = db.reference("appointments").get() or {}
    except Exception:
        return {"status": "error", "message": "Firebase 連線失敗"}

    clinic_name = get_clinic()["name"]
    sent = 0
    skipped = 0
    for key, data in all_appts.items():
        if not isinstance(data, dict) or not data.get("lineUserId"):
            continue
        checkup_tomorrow = data.get("date") == tomorrow
        selfpay_tomorrow = data.get("selfPayDate") == tomorrow
        if not (checkup_tomorrow or selfpay_tomorrow):
            continue

        name = data.get("name", "您好")
        lines = [f"⏰ 預約提醒\n\n{name}，明天 {tomorrow} 您在{clinic_name}有預約！\n"]
        if checkup_tomorrow:
            lines.append(f"🏥 健檢時間：{data.get('time', '')}")
        if selfpay_tomorrow:
            lines.append(f"🧪 自費檢查時間：{data.get('selfPayTime', '')}")
        lines.append(
            "\n📌 注意事項：\n"
            "• 今晚 10 點後請禁食禁水\n"
            "• 請攜帶健保卡與身分證\n"
            "• 穿著輕便衣物\n\n"
            "請準時到達，謝謝您 🙏"
        )
        try:
            ok = await push_message(data["lineUserId"], [{"type": "text", "text": "\n".join(lines)}])
            if ok:
                sent += 1
            else:
                skipped += 1
        except Exception as e:
            skipped += 1
            print(f"Reminder push failed for {key}: {e}")

    print(f"Reminder run: date={tomorrow}, sent={sent}, failed={skipped}")
    return {"status": "success", "date": tomorrow, "sent": sent, "failed": skipped}


# ══════════════════════════════════════
#  後台管理 API
# ══════════════════════════════════════
@app.post("/api/admin/login")
async def admin_login(payload: dict):
    check_admin(payload.get("password"))
    return {"status": "ok"}


def _extract_self_pay_items(raw: dict) -> list:
    """把 self_pay_booking 裡的 selfPayItems 整理成一個字串陣列（項目名稱）。
    Firebase 有時會把陣列存成 {0: ..., 1: ...} 這種物件形式，這裡一併處理。"""
    items = raw.get("selfPayItems")
    if not items:
        return []
    if isinstance(items, dict):
        try:
            items = [items[k] for k in sorted(items.keys(), key=lambda x: str(x))]
        except Exception:
            items = list(items.values())
    result = []
    for it in items:
        if isinstance(it, dict):
            name = it.get("name") or it.get("item") or it.get("itemName") or it.get("title")
            result.append(str(name) if name else json.dumps(it, ensure_ascii=False))
        elif it is not None:
            result.append(str(it))
    return result


@app.get("/api/admin/appointments")
async def admin_list_appointments(x_admin_password: Optional[str] = Header(None),
                                  x_doubts_read_token: Optional[str] = Header(None)):
    check_appointment_reader(x_admin_password, x_doubts_read_token)
    try:
        all_appts = db.reference("appointments").get() or {}
    except Exception:
        raise HTTPException(503, "無法讀取預約資料，請稍後重試") from None
    try:
        all_selfpay = db.reference("self_pay_booking").get() or {}
    except Exception:
        raise HTTPException(503, "無法讀取自費預約資料，請稍後重試") from None

    def _norm_phone(p):
        p = str(p or "").strip()
        if p and not p.startswith("0"):
            p = "0" + p
        return p

    # self_pay_booking 的 key 有時候是身分證字號、有時候是手機號碼，不固定，
    # 所以除了直接用 key 對應之外，再額外用「身分證字號」「手機號碼」欄位本身
    # 建立索引，兩邊都對不到才算真的沒有自費資料，避免同一個人被拆成
    # 「appointments 裡沒有自費項目」+「另一筆獨立的純自費」兩筆紀錄
    selfpay_by_idnumber = {}
    selfpay_by_phone = {}
    if isinstance(all_selfpay, dict):
        for sp_key, sp_val in all_selfpay.items():
            if not isinstance(sp_val, dict):
                continue
            sp_id = str(sp_val.get("idNumber") or "").strip().upper()
            sp_phone = _norm_phone(sp_val.get("phone"))
            if sp_id and sp_id not in selfpay_by_idnumber:
                selfpay_by_idnumber[sp_id] = sp_key
            if sp_phone and sp_phone not in selfpay_by_phone:
                selfpay_by_phone[sp_phone] = sp_key

    def _find_selfpay_key(appt_key, appt_data):
        if isinstance(all_selfpay, dict) and isinstance(all_selfpay.get(appt_key), dict):
            return appt_key
        appt_id = str(appt_data.get("idNumber") or "").strip().upper()
        if appt_id and appt_id in selfpay_by_idnumber:
            return selfpay_by_idnumber[appt_id]
        appt_phone = _norm_phone(appt_data.get("phone"))
        if appt_phone and appt_phone in selfpay_by_phone:
            return selfpay_by_phone[appt_phone]
        return None

    result = []
    matched_selfpay_keys = set()

    # 一般健檢預約（有些人同時也有自費項目，用身分證字號／手機號碼對應 self_pay_booking）
    for key, data in all_appts.items():
        if not isinstance(data, dict):
            continue
        item = dict(data)
        item["_key"] = key
        item["_bound"] = bool(data.get("lineUserId"))
        item["_pureSelfPay"] = False

        # 有些預約是「健檢＋自費」合在同一筆 appointments 資料裡，自費欄位
        # （selfPayItems / selfPayDate / ...）直接內嵌在這筆資料本身，根本不需要
        # 也不會出現在 self_pay_booking 節點裡。這種情況要優先採用，
        # 不然下面「去 self_pay_booking 找不到就清空」的邏輯會把它已經有的自費資料蓋掉。
        own_sp_items = _extract_self_pay_items(data)
        has_own_selfpay = bool(own_sp_items) or bool(data.get("selfPayDate")) or bool(data.get("selfPayTotal"))

        if has_own_selfpay:
            item["selfPayItems"] = own_sp_items
            item["selfPayTotal"] = data.get("selfPayTotal")
            item["selfPayCount"] = data.get("selfPayCount")
            item["selfPayDate"]  = data.get("selfPayDate")
            item["selfPayTime"]  = data.get("selfPayTime")
            item["_hasSelfPay"]  = bool(own_sp_items)
            # 如果剛好也能對應到 self_pay_booking 裡的一筆，順便標記掉，
            # 避免它又被當成一筆獨立的「純自費」重複出現
            sp_key = _find_selfpay_key(key, data)
            if sp_key:
                matched_selfpay_keys.add(sp_key)
        else:
            sp_key = _find_selfpay_key(key, data)
            sp = all_selfpay.get(sp_key) if sp_key and isinstance(all_selfpay, dict) else None
            if isinstance(sp, dict):
                matched_selfpay_keys.add(sp_key)
                sp_items = _extract_self_pay_items(sp)
                item["selfPayItems"] = sp_items
                item["selfPayTotal"] = sp.get("selfPayTotal")
                item["selfPayCount"] = sp.get("selfPayCount")
                item["selfPayDate"]  = sp.get("selfPayDate")
                item["selfPayTime"]  = sp.get("selfPayTime")
                item["_hasSelfPay"]  = bool(sp_items)
            else:
                item["selfPayItems"] = []
                item["_hasSelfPay"] = False

        result.append(item)

    # 純自費（沒有對應健檢預約）的紀錄，一樣顯示在同一張表，標記起來方便前端區分
    if isinstance(all_selfpay, dict):
        for key, sp in all_selfpay.items():
            if key in matched_selfpay_keys or not isinstance(sp, dict):
                continue
            sp_items = _extract_self_pay_items(sp)
            item = {
                "_key":         f"{SELFPAY_KEY_PREFIX}{key}",
                "_bound":       False,
                "_pureSelfPay": True,
                "_hasSelfPay":  bool(sp_items),
                "name":         sp.get("name", ""),
                "phone":        sp.get("phone", ""),
                "idNumber":     sp.get("idNumber", key),
                "birth":        sp.get("birth", ""),
                "plan":         "",
                "date":         "",
                "time":         "",
                "veg":          "",
                "source":       sp.get("source", "SELF_PAY_BOOKING"),
                "bookedAt":     sp.get("bookedAt", ""),
                "selfPayItems": sp_items,
                "selfPayTotal": sp.get("selfPayTotal"),
                "selfPayCount": sp.get("selfPayCount"),
                "selfPayDate":  sp.get("selfPayDate"),
                "selfPayTime":  sp.get("selfPayTime"),
                "note":         sp.get("note", ""),
                "extraAnswers": sp.get("extraAnswers"),
            }
            result.append(item)

    result.sort(key=lambda x: x.get("date") or x.get("selfPayDate") or "", reverse=True)
    return {"appointments": result}


class AdminCreateRequest(BaseModel):
    name:      str
    phone:     str
    plan:      str
    date:      str
    time:      str
    source:    str = "電話"
    birth:     str = ""
    id_number: str = ""
    note:      str = ""
    veg:       str = "葷"


@app.post("/api/admin/appointments")
async def admin_create_appointment(req: AdminCreateRequest, x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)

    phone = req.phone.strip()
    if phone and not phone.startswith("0"):
        phone = "0" + phone

    record = {
        "name":     req.name,
        "phone":    phone,
        "plan":     req.plan,
        "date":     req.date,
        "time":     req.time,
        "source":   req.source,
        "bookedAt": datetime.now().isoformat(),
    }
    if req.birth:
        record["birth"] = req.birth
    if req.id_number:
        record["idNumber"] = req.id_number.upper()
    if req.note:
        record["note"] = req.note
    if req.veg:
        record["veg"] = req.veg

    key = req.id_number.upper().strip() if req.id_number else f"ADMIN_{datetime.now().strftime('%Y%m%d%H%M%S')}"

    try:
        # 用 update 而非 set：若這個身分證字號原本就有資料（例如之前 Excel 匯入過），
        # update 只會覆蓋這次填寫的欄位，不會把其他既有欄位清空
        db.reference(f"appointments/{key}").update(record)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "success", "key": key}


class AdminUpdateRequest(BaseModel):
    name:      Optional[str] = None
    phone:     Optional[str] = None
    plan:      Optional[str] = None
    date:      Optional[str] = None
    time:      Optional[str] = None
    source:    Optional[str] = None
    birth:     Optional[str] = None
    id_number: Optional[str] = None
    note:      Optional[str] = None
    veg:       Optional[str] = None


# SHANLIN-SELFPAY-PERSONAL-V1: update only personal fields at the existing record key.
def _admin_update_selfpay_personal(key, req):
    import re
    real_key = key[len(SELFPAY_KEY_PREFIX):]
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,150}', real_key):
        raise HTTPException(422, '自費預約識別碼不正確')
    values = req.dict(exclude_unset=True)
    allowed = {'name', 'phone', 'birth', 'id_number', 'source', 'note'}
    if not values or set(values) - allowed:
        raise HTTPException(422, '自費預約僅可修改個人資料，不能修改檢查項目或日期時段')
    limits = {'name':100, 'phone':15, 'birth':7, 'id_number':12, 'source':80, 'note':2000}
    updates = {}
    for field, value in values.items():
        if not isinstance(value, str) or len(value) > limits[field]:
            raise HTTPException(422, '個人資料格式或長度不正確')
        value = value.strip()
        if field == 'name' and not value:
            raise HTTPException(422, '姓名不可空白')
        if field == 'phone' and not re.fullmatch(r'09\d{8}', value):
            raise HTTPException(422, '手機號碼請輸入 09 開頭的 10 碼數字')
        if field == 'birth' and value and not re.fullmatch(r'\d{5,7}', value):
            raise HTTPException(422, '生日請輸入民國年月日數字')
        if field == 'id_number':
            value = value.upper()
            if value and not re.fullmatch(r'[A-Za-z0-9_-]{1,12}', value):
                raise HTTPException(422, '身分證字號格式不正確')
        updates['idNumber' if field == 'id_number' else field] = value
    def update_personal(current):
        if not isinstance(current, dict):
            raise HTTPException(404, '這筆自費預約已不存在，請重新整理')
        result = dict(current)
        result.update(updates)
        return result
    try:
        db.reference(f'self_pay_booking/{real_key}').transaction(update_personal)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, '自費資料更新結果尚未確認，請重新整理核對') from None
    return {'status':'success'}


@app.put("/api/admin/appointments/{key}")
async def admin_update_appointment(key: str, req: AdminUpdateRequest, x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)

    if key.startswith(SELFPAY_KEY_PREFIX):
        return _admin_update_selfpay_personal(key, req)

    update_data = {}
    if req.name is not None: update_data["name"] = req.name
    if req.phone is not None:
        p = req.phone.strip()
        if p and not p.startswith("0"):
            p = "0" + p
        update_data["phone"] = p
    if req.plan is not None: update_data["plan"] = req.plan
    if req.date is not None: update_data["date"] = req.date
    if req.time is not None: update_data["time"] = req.time
    if req.source is not None: update_data["source"] = req.source
    if req.birth is not None: update_data["birth"] = req.birth
    if req.id_number is not None: update_data["idNumber"] = req.id_number.upper()
    if req.note is not None: update_data["note"] = req.note
    if req.veg is not None: update_data["veg"] = req.veg

    try:
        db.reference(f"appointments/{key}").update(update_data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "success"}


@app.delete("/api/admin/appointments/{key}")
async def admin_delete_appointment(key: str, x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)
    try:
        if key.startswith(SELFPAY_KEY_PREFIX):
            real_key = key[len(SELFPAY_KEY_PREFIX):]
            db.reference(f"self_pay_booking/{real_key}").delete()
        else:
            db.reference(f"appointments/{key}").delete()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "success"}


# ══════════════════════════════════════
#  診所設定（公版化）：名稱、電話、地址、門診時間、老人健檢可預約日期與時段
#  資料存放：Firebase  booking_config/clinic
#  沒設定時一律使用 CLINIC_DEFAULTS（也就是頤典診所原本的資料）
# ══════════════════════════════════════
CLINIC_DEFAULTS = {
    # 連到山林正式資料庫時，預設名稱是山林診所；其餘（本機示範）是頤典診所
    "name":         "山林診所" if IS_SHANLIN else "頤典診所",
    "phone":        "02-2933-2010",
    "address":      "臺北市文山區羅斯福路六段407號2樓",
    "addressNote":  "由車前路門口上樓",
    "hours":        "週一至週五 早上 8:30-12:30、下午 13:30-17:30\n週六 早上 8:30-12:30\n週日公休\n國定假日門診半天",
    "elderlyDates": ["2026-11-02", "2026-11-04", "2026-11-09"],
    "elderlyTimes": ["08:00", "09:00", "10:00"],
    # 共用門診：星期 × 上午／下午／晚上，控制老人與自費健檢可預約日期
    "selfPayWeekly": {
        "sun": [], "mon": ["morning", "afternoon"], "tue": ["morning", "afternoon"],
        "wed": ["morning", "afternoon"], "thu": ["morning", "afternoon"],
        "fri": ["morning", "afternoon"], "sat": ["morning"],
    },
    "selfPaySessions": {"morning": "08:30-12:30", "afternoon": "13:30-17:30", "evening": "18:30-21:00"},
    "closedDates": [],
    "selfPayDailyLimit": 0,
    "elderlyDailyLimit": 0,
    "capacityBySlot": {},
    "scheduleUnified": False,
    "autoHours": False,
}

CLINIC_REQUIRED = {"name", "phone", "elderlyDates", "elderlyTimes"}

_clinic_cache = {"data": None, "at": 0.0}


def get_clinic(force: bool = False) -> dict:
    """讀取診所設定（快取 60 秒）；讀不到就用預設值。"""
    import time as _time
    now = _time.time()
    if not force and _clinic_cache["data"] and now - _clinic_cache["at"] < 60:
        return _clinic_cache["data"]
    merged = dict(CLINIC_DEFAULTS)
    try:
        saved = db.reference("booking_config/clinic").get() or {}
        if isinstance(saved, dict):
            for k, v in saved.items():
                if k not in CLINIC_DEFAULTS or v is None:
                    continue
                # 名稱、電話、日期、時段不可空白（空白就用預設）；地址補充等選填欄位允許留空
                if k in CLINIC_REQUIRED and v in ("", []):
                    continue
                merged[k] = v
    except Exception as e:
        print(f"讀取診所設定失敗，使用預設值：{e}")
    _clinic_cache.update(data=merged, at=now)
    return merged


class ClinicConfig(BaseModel):
    name:         str
    phone:        str
    address:      str = ""
    addressNote:  str = ""
    hours:        str = ""
    elderlyDates: list[str] = []
    elderlyTimes: list[str] = []
    selfPayWeekly: dict[str, list[str]] = {}
    selfPaySessions: dict[str, str] = {}
    closedDates: list[str] = []
    selfPayDailyLimit: int = 0
    elderlyDailyLimit: int = 0
    capacityBySlot: Optional[dict] = None
    scheduleUnified: Optional[bool] = None
    autoHours: Optional[bool] = None


@app.get("/api/clinic-config")
async def public_clinic_config():
    """公開讀取（後台登入頁、LINE 頁面顯示診所名稱用）"""
    return {"status": "success", "clinic": get_clinic()}


@app.get("/api/admin/clinic-config")
async def admin_get_clinic_config(x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)
    # configured = 這家診所是否已經在後台儲存過設定（沒有的話，後台會顯示首次設定引導）
    try:
        configured = bool(db.reference("booking_config/clinic").get())
    except Exception:
        configured = False
    return {"clinicId": "shanlin" if IS_SHANLIN else "yidian", "clinic": get_clinic(force=True), "defaults": CLINIC_DEFAULTS, "configured": configured}


@app.put("/api/admin/clinic-config")
async def admin_save_clinic_config(cfg: ClinicConfig, x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)
    changes=cfg.model_dump() if hasattr(cfg,'model_dump') else cfg.dict()
    saved=_clinic_save(changes)
    return {'status':'success','clinic':saved}


# ══════════════════════════════════════
#  問診題目設定 API（診所後台可自行新增 / 修改 AI 要問的題目）
#  資料存放：Firebase  booking_config/questions
#  語音預約網站（website/main.py）會從同一位置讀取
# ══════════════════════════════════════
QUESTION_TYPES = {"text", "number", "choice", "yesno", "bmi"}
QUESTION_SCOPES = {"all", "elderly", "self_pay"}


class BookingQuestion(BaseModel):
    id:        str
    label:     str                     # 欄位名稱，例如「BMI」「過敏史」
    prompt:    str                     # AI 實際說出的問句
    type:      str = "text"            # text / number / choice / yesno / bmi
    options:   list[str] = []          # 單選題的選項
    unit:      str = ""                # 數字題單位，例如「公斤」
    min:       Optional[float] = None
    max:       Optional[float] = None
    followUp:  str = ""                # 是否題：回答「是／有」時追問
    required:  bool = True
    appliesTo: str = "all"             # all / elderly / self_pay
    enabled:   bool = True


class QuestionConfig(BaseModel):
    questions: list[BookingQuestion]


def _clean_questions(items: list[BookingQuestion]) -> list[dict]:
    cleaned, seen = [], set()
    for q in items:
        d = q.model_dump() if hasattr(q, "model_dump") else q.dict()
        d["id"] = (d.get("id") or "").strip()
        d["label"] = (d.get("label") or "").strip()
        d["prompt"] = (d.get("prompt") or "").strip()
        if not d["id"] or not d["label"] or not d["prompt"]:
            raise HTTPException(status_code=400, detail="每一題都需要填寫「欄位名稱」與「AI 問句」")
        if d["id"] in seen:
            raise HTTPException(status_code=400, detail=f"題目代號重複：{d['id']}")
        seen.add(d["id"])
        if d["type"] not in QUESTION_TYPES:
            d["type"] = "text"
        if d["appliesTo"] not in QUESTION_SCOPES:
            d["appliesTo"] = "all"
        d["options"] = [str(o).strip() for o in (d.get("options") or []) if str(o).strip()]
        if d["type"] == "choice" and len(d["options"]) < 2:
            raise HTTPException(status_code=400, detail=f"「{d['label']}」是選擇題，至少需要 2 個選項")
        cleaned.append(d)
    return cleaned


@app.get("/api/admin/questions")
async def admin_get_questions(x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)
    try:
        data = db.reference("booking_config/questions").get() or {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"讀取題目失敗：{e}")
    items = data.get("items") if isinstance(data, dict) else data
    if isinstance(items, dict):  # Firebase 有時會把陣列存成 {0:...,1:...}
        items = [items[k] for k in sorted(items, key=lambda x: int(x))]
    return {
        "questions": [q for q in (items or []) if isinstance(q, dict)],
        "updatedAt": data.get("updatedAt", "") if isinstance(data, dict) else "",
    }


# SHANLIN-PUBLISHED-QUESTIONS-V1: public question definitions only, never patient data.
@app.get("/api/booking-questions")
def public_booking_questions(mode: str = "", clinic: str = "shanlin"):
    if clinic != "shanlin":
        raise HTTPException(status_code=404, detail="此服務僅提供山林診所題目")
    if mode not in ("", "elderly", "self_pay"):
        raise HTTPException(status_code=422, detail="問診流程不正確")
    try:
        data = db.reference("booking_config/questions").get()
        if data is None:
            raise ValueError("missing published question configuration")
        items = data.get("items", []) if isinstance(data, dict) else data
        if isinstance(items, dict):
            items = [items[k] for k in sorted(items, key=lambda x: int(x))]
        if not isinstance(items, list) or any(not isinstance(q, dict) for q in items):
            raise ValueError("invalid question list")
        fields = ("id", "label", "prompt", "type", "options", "unit", "min", "max",
                  "followUp", "required", "enabled", "appliesTo")
        questions = []
        for q in items:
            if not q.get("enabled", True):
                continue
            if mode and q.get("appliesTo", "all") not in ("all", mode):
                continue
            questions.append({key: q[key] for key in fields if key in q})
        return JSONResponse({"status": "success", "clinicId": "shanlin",
            "source": "shanlin_admin_questions", "questions": questions,
            "updatedAt": data.get("updatedAt", "") if isinstance(data, dict) else ""},
            headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})
    except HTTPException:
        raise
    except Exception:
        # Never substitute an old sample list when the actual source is unavailable.
        raise HTTPException(status_code=503, detail="目前無法讀取已發布問診題目，請稍後重試") from None


@app.put("/api/admin/questions")
async def admin_save_questions(cfg: QuestionConfig, x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)
    cleaned = _clean_questions(cfg.questions)
    payload = {"items": cleaned, "updatedAt": datetime.now().isoformat(timespec="seconds")}
    try:
        db.reference("booking_config/questions").set(payload)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存題目失敗：{e}")
    return {"status": "success", "count": len(cleaned), "updatedAt": payload["updatedAt"]}


# ══════════════════════════════════════
#  山林正式預約的唯讀檢視授權（給公版平台用）
#  只在這個服務確實連到山林資料庫、且診所名稱是山林診所時才發放
# ══════════════════════════════════════
@app.post("/api/admin/appointments/read-session")
async def create_appointment_read_session(payload: dict):
    password = payload.get("password")
    if not isinstance(password, str) or not password:
        raise HTTPException(401, "密碼錯誤")
    check_admin(password)
    if not IS_SHANLIN:
        raise HTTPException(503, "山林診所資料來源尚未核對")
    # IS_SHANLIN verifies the fixed database identity independently of editable display name.
    now = time.time()
    with _APPOINTMENT_READ_LOCK:
        for digest, expires in list(_APPOINTMENT_READ_TOKENS.items()):
            if expires <= now:
                _APPOINTMENT_READ_TOKENS.pop(digest, None)
        if len(_APPOINTMENT_READ_TOKENS) >= 1024:
            raise HTTPException(503, "檢視工作階段已滿，請稍後重試")
        token = secrets.token_urlsafe(36)
        _APPOINTMENT_READ_TOKENS[hashlib.sha256(token.encode()).hexdigest()] = now + _APPOINTMENT_READ_TTL
    return JSONResponse({"clinicId": "shanlin", "readToken": token,
                         "expiresIn": _APPOINTMENT_READ_TTL},
                        headers={"Cache-Control": "no-store"})


# ══════════════════════════════════════
#  Excel 批次匯入 API
#  欄位順序對應範本：姓名、手機號碼、身分證字號、出生年月日(民國)、
#  健檢方案(A/B/C)、葷素(葷/素)、預約日期、預約時段、來源、備註
# ══════════════════════════════════════
# SHANLIN-EXCEL-IMPORT-V1: bounded XLSX preview + insert-only atomic batch.
def _excel_import_rows(payload):
    import re as _re, zipfile as _zip
    from datetime import date as _date, time as _time
    if not isinstance(payload,dict) or set(payload)-{'file','filename','mode','previewDigest'}:
        raise HTTPException(422,'匯入欄位不正確')
    encoded=payload.get('file','')
    if not isinstance(encoded,str) or not 1<=len(encoded)<=2800000:
        raise HTTPException(422,'請選擇 2 MB 以內的 Excel 檔案')
    if not str(payload.get('filename','')).lower().endswith('.xlsx'):
        raise HTTPException(422,'請使用 .xlsx 檔案；舊版 .xls 請另存為 .xlsx')
    try:
        content=base64.b64decode(encoded,validate=True)
        if len(content)>2*1024*1024:raise ValueError()
        with _zip.ZipFile(io.BytesIO(content)) as z:
            info=z.infolist()
            if len(info)>500 or sum(i.file_size for i in info)>12*1024*1024:raise ValueError()
            for i in info:
                if i.filename.lower().endswith('.xml'):
                    xml=z.read(i)
                    if b'\x00' in xml or b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper():raise ValueError()
        wb=load_workbook(io.BytesIO(content),read_only=True,data_only=False,keep_links=False)
    except Exception:
        raise HTTPException(422,'無法讀取此 Excel，請使用範本另存為 .xlsx 後再試') from None
    expected=['姓名','手機號碼','身分證字號','出生年月日(民國)','健檢方案(A/B/C)','葷素(葷/素)','預約日期(YYYY-MM-DD)','預約時段(HH:MM)','來源','備註']
    records=[];issues=[];total=0
    def text(cell):
        v=cell.value
        if v is None:return ''
        if isinstance(v,bool):raise ValueError('欄位不可填 TRUE／FALSE')
        if isinstance(v,float) and v.is_integer():v=int(v)
        return str(v).strip()
    try:
        sheet=wb['預約資料'] if '預約資料' in wb.sheetnames else wb.worksheets[0]
        # Do not trust the dimension attribute from external spreadsheet writers.
        sheet.reset_dimensions()
        rows=sheet.iter_rows(max_col=11)
        header=next(rows,None)
        if not header or [text(c).replace('（','(').replace('）',')') for c in header[:10]]!=expected:
            raise HTTPException(422,'欄位名稱或順序與範本不同，請使用「下載 Excel 範本」')
        for number,row in enumerate(rows,2):
            if number>1001:raise HTTPException(422,'工作表超過 1000 列，請刪除多餘空白列或分批匯入')
            if not any(c.value is not None and str(c.value).strip() for c in row):continue
            total+=1
            if total>200:raise HTTPException(422,'每次最多匯入 200 筆，請分批處理')
            try:
                if row[10].value is not None:raise ValueError('請勿在範本外增加欄位')
                if any(c.data_type in ('f','e') for c in row[:10]):raise ValueError('請移除公式或錯誤值，改填實際資料')
                name,phone,identifier,birth,plan,veg,day,slot,source,note=[text(c) for c in row[:10]]
                if _re.fullmatch(r'9\d{8}',phone):phone='0'+phone
                identifier=identifier.upper();plan=plan.upper();veg=veg or '葷';source=source or 'Excel匯入'
                if not name or len(name)>100:raise ValueError('姓名必填，最多 100 字')
                if not _re.fullmatch(r'09\d{8}',phone):raise ValueError('手機需為 09 開頭的 10 碼')
                if identifier and not _re.fullmatch(r'[A-Z][12]\d{8}',identifier):raise ValueError('身分證需為 1 碼英文字及 9 碼數字')
                if birth:
                    if not _re.fullmatch(r'\d{5,7}',birth):raise ValueError('生日請填民國年月日，例如 500619')
                    try:_date(int(birth[:-4])+1911,int(birth[-4:-2]),int(birth[-2:]))
                    except ValueError:raise ValueError('民國生日不是有效日期') from None
                if plan not in ('A','B','C'):raise ValueError('方案只能填 A、B 或 C')
                if veg not in ('葷','素'):raise ValueError('葷素只能填「葷」或「素」')
                if isinstance(row[6].value,(datetime,_date)):day=row[6].value.strftime('%Y-%m-%d')
                if isinstance(row[7].value,(datetime,_time)):slot=row[7].value.strftime('%H:%M')
                try:
                    if _date.fromisoformat(day).isoformat()!=day:raise ValueError()
                    if datetime.strptime(slot,'%H:%M').strftime('%H:%M')!=slot:raise ValueError()
                except ValueError:raise ValueError('日期請填 YYYY-MM-DD，時段請填 HH:MM') from None
                if len(source)>80 or len(note)>2000:raise ValueError('來源最多 80 字，備註最多 2000 字')
                record=dict(name=name,phone=phone,idNumber=identifier,birth=birth,plan=plan,veg=veg,date=day,time=slot,source=source,note=note)
                # Stable per-record key supports safe retry even when ID is optional.
                record['_importKey']=identifier or 'IMPORT_'+hashlib.sha256(json.dumps(record,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:40]
                records.append({'row':number,'record':record})
            except ValueError as error:issues.append({'row':number,'reason':str(error)})
    finally:wb.close()
    if not total:raise HTTPException(422,'工作表沒有預約資料，請先填入資料')
    return records,issues,total


def _excel_import_plan(current,records,issues,total):
    if current is None:current={}
    if not isinstance(current,dict):raise HTTPException(503,'既有預約格式異常，未匯入')
    ids={str(v.get('idNumber','')).strip().upper() for v in current.values() if isinstance(v,dict)}- {''}
    identities={(str(v.get('name','')).strip(),str(v.get('phone','')).strip()) for v in current.values() if isinstance(v,dict)}
    ready=[];skipped=list(issues)
    keys=set(current)
    for entry in records:
        r=entry['record'];key=r['_importKey'];identity=(r['name'],r['phone'])
        if key in keys or (r['idNumber'] and r['idNumber'] in ids) or identity in identities:
            skipped.append({'row':entry['row'],'reason':'已有相同證號，或相同姓名與手機的預約；略過以保留原資料'})
            continue
        ready.append(entry);keys.add(key);identities.add(identity)
        if r['idNumber']:ids.add(r['idNumber'])
    digest=hashlib.sha256(json.dumps(ready,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    return {'status':'success','total':total,'ready':len(ready),'skipped':len(skipped),'issues':sorted(skipped,key=lambda x:x['row']),
            'rows':[dict(row=e['row'],**{k:v for k,v in e['record'].items() if not k.startswith('_')}) for e in ready],
            'previewDigest':digest},ready


@app.post('/api/admin/appointments/import-batch')
def admin_import_batch(payload:dict,x_admin_password:Optional[str]=Header(None),x_doubts_read_token:Optional[str]=Header(None)):
    mode=payload.get('mode')
    if mode=='preview':check_appointment_reader(x_admin_password,x_doubts_read_token)
    elif mode=='commit':check_admin(x_admin_password)
    else:raise HTTPException(422,'匯入步驟不正確')
    records,issues,total=_excel_import_rows(payload)
    try:
        reference=db.reference('appointments')
        if mode=='preview':
            report,_=_excel_import_plan(reference.get(),records,issues,total)
            return JSONResponse(report,headers={'Cache-Control':'no-store, private'})
        digest=payload.get('previewDigest','')
        if not isinstance(digest,str) or len(digest)!=64:raise HTTPException(409,'請先檢查檔案，再確認匯入')
        # Callback has no side effects: Firebase can retry it after concurrent writes.
        stamp=datetime.now().isoformat()
        def insert_only(current):
            report,ready=_excel_import_plan(current,records,issues,total)
            if not hmac.compare_digest(digest,report['previewDigest']):
                raise HTTPException(409,'預約資料已變更，請重新檢查檔案後再匯入')
            result=dict(current or {})
            for entry in ready:
                row={k:v for k,v in entry['record'].items() if not k.startswith('_')}
                row['bookedAt']=stamp
                result[entry['record']['_importKey']]=row
            return result
        saved=reference.transaction(insert_only) or {}
        imported=sum(1 for key in {e['record']['_importKey'] for e in records}
                     if isinstance(saved.get(key),dict) and saved[key].get('bookedAt')==stamp)
        return JSONResponse({'status':'success','imported':imported,'skipped':total-imported,'total':total},headers={'Cache-Control':'no-store, private'})
    except HTTPException:raise
    except Exception:
        raise HTTPException(503,'匯入結果尚未確認，請重新整理核對，勿直接重複操作') from None

# END SHANLIN-EXCEL-IMPORT-V1


@app.post("/api/admin/import")
async def admin_import_excel(file: UploadFile = File(...), x_admin_password: Optional[str] = Header(None)):
    check_admin(x_admin_password)

    if not file.filename.endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="請上傳 Excel 檔案（.xlsx 或 .xls）")

    contents = await file.read()
    try:
        wb = load_workbook(io.BytesIO(contents), data_only=True)
        sheet = wb.worksheets[0]
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"無法讀取 Excel 檔案：{e}")

    rows = list(sheet.iter_rows(min_row=2, values_only=True))

    imported = 0
    skipped = 0
    errors = []

    for idx, row in enumerate(rows, start=2):
        if not row or not row[0]:
            continue

        try:
            name      = str(row[0]).strip() if row[0] else ""
            phone     = str(row[1]).strip() if len(row) > 1 and row[1] else ""
            id_number = str(row[2]).strip().upper() if len(row) > 2 and row[2] else ""
            birth     = str(row[3]).strip() if len(row) > 3 and row[3] else ""
            plan      = str(row[4]).strip().upper() if len(row) > 4 and row[4] else ""
            veg       = str(row[5]).strip() if len(row) > 5 and row[5] else "葷"
            date_val  = row[6] if len(row) > 6 else None
            time_val  = row[7] if len(row) > 7 else None
            source    = str(row[8]).strip() if len(row) > 8 and row[8] else "Excel匯入"
            note      = str(row[9]).strip() if len(row) > 9 and row[9] else ""

            if not name or not phone or plan not in ("A", "B", "C"):
                skipped += 1
                errors.append(f"第 {idx} 列：缺少必填欄位或方案格式錯誤")
                continue

            # 葷素欄位標準化，避免 Excel 填寫時多打字或格式不一致
            if "葷" in veg:
                veg = "葷"
            elif "素" in veg:
                veg = "素"
            else:
                veg = "葷"

            # 處理日期格式（可能是 datetime 物件或字串）
            if hasattr(date_val, "strftime"):
                date_str = date_val.strftime("%Y-%m-%d")
            else:
                date_str = str(date_val).strip() if date_val else ""

            if hasattr(time_val, "strftime"):
                time_str = time_val.strftime("%H:%M")
            else:
                time_str = str(time_val).strip() if time_val else ""

            if not phone.startswith("0"):
                phone = "0" + phone

            record = {
                "name":     name,
                "phone":    phone,
                "plan":     plan,
                "date":     date_str,
                "time":     time_str,
                "veg":      veg,
                "source":   source,
                "bookedAt": datetime.now().isoformat(),
            }
            if birth:
                record["birth"] = birth
            if id_number:
                record["idNumber"] = id_number
            if note:
                record["note"] = note

            key = id_number if id_number else f"IMPORT_{datetime.now().strftime('%Y%m%d%H%M%S')}_{idx}"
            # 用 update 而非 set：同一位受檢者若被重複匯入（例如身分證字號相同），
            # 只會覆蓋這次表格帶來的欄位，不會清空該筆資料原本其他欄位
            db.reference(f"appointments/{key}").update(record)
            imported += 1

        except Exception as e:
            skipped += 1
            errors.append(f"第 {idx} 列：{str(e)}")

    return {
        "status": "success",
        "imported": imported,
        "skipped": skipped,
        "errors": errors[:20]
    }


@app.get("/")
async def root():
    return {"status": "ok", "service": f"{get_clinic()['name']} LINE Bot API"}


# SHANLIN-CLINIC-SETTINGS-V1: one canonical configuration for both admin screens.
def _clinic_revision(value):
    def normalized(v):
        if isinstance(v,dict):return {k:normalized(x) for k,x in v.items() if x is not None and x!=[] and x!={}}
        if isinstance(v,list):return [normalized(x) for x in v]
        return v
    return hashlib.sha256(json.dumps(normalized(value or {}), sort_keys=True, ensure_ascii=False,
        separators=(',', ':')).encode()).hexdigest()


def _clinic_hours(d):
    keys=('mon','tue','wed','thu','fri','sat','sun')
    labels=('一','二','三','四','五','六','日')
    session_labels={'morning':'上午','afternoon':'下午','evening':'晚上'}
    groups=[]
    for i,key in enumerate(keys):
        signature=tuple(d['selfPayWeekly'][key])
        text='、'.join(session_labels[s]+' '+d['selfPaySessions'][s] for s in signature) or '休診'
        if groups and groups[-1][2]==signature:
            groups[-1][1]=i
        else:
            groups.append([i,i,signature,text])
    text='\n'.join(('週'+labels[a]+('至週'+labels[b] if b!=a else ''))+'：'+v for a,b,_,v in groups)
    if d.get('closedDates'):
        text+='\n臨時休診：'+'、'.join(day.replace('-','/') for day in d['closedDates'])
    return text


def _clinic_validate(changes, current):
    import re as _re
    from copy import deepcopy as _copy
    from datetime import date as _date
    fields=set(CLINIC_DEFAULTS)
    if not isinstance(changes,dict) or set(changes)-fields:
        raise HTTPException(422,'診所設定欄位不正確')
    d=_copy(CLINIC_DEFAULTS)
    d.update(_copy(current or {}))
    d.update({k:v for k,v in changes.items() if v is not None})
    for k,limit in [('name',80),('phone',60),('address',250),('addressNote',500),('hours',12000)]:
        if not isinstance(d.get(k),str) or len(d[k])>limit:
            raise HTTPException(422,'診所基本資料長度或格式不正確')
        d[k]=d[k].strip()
    if not d['name'] or not d['phone']:
        raise HTTPException(422,'請填寫診所名稱與電話')
    def dates(key):
        values=d.get(key) or []
        if not isinstance(values,list) or len(values)>366:
            raise HTTPException(422,'日期清單過長或格式不正確')
        for value in values:
            try:
                if not isinstance(value,str) or _date.fromisoformat(value).isoformat()!=value:raise ValueError()
            except (TypeError,ValueError):raise HTTPException(422,'請輸入有效的 YYYY-MM-DD 日期') from None
        return sorted(set(values))
    d['elderlyDates']=dates('elderlyDates');d['closedDates']=dates('closedDates')
    slots=d.get('elderlyTimes')
    if not isinstance(slots,list) or not 1<=len(slots)<=48 or any(not isinstance(t,str) or not _re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',t) for t in slots):
        raise HTTPException(422,'請設定至少一個有效的 HH:MM 老人健檢時段')
    d['elderlyTimes']=sorted(set(slots))
    weekly=d.get('selfPayWeekly')
    keys=('sun','mon','tue','wed','thu','fri','sat');sessions=('morning','afternoon','evening')
    if not isinstance(weekly,dict) or set(weekly)-set(keys):raise HTTPException(422,'每週排班格式不正確')
    normalized={}
    for key in keys:
        selected=weekly.get(key) or []
        if not isinstance(selected,list) or any(v not in sessions for v in selected):raise HTTPException(422,'排班診別不正確')
        normalized[key]=[v for v in sessions if v in selected]
    d['selfPayWeekly']=normalized
    ranges=d.get('selfPaySessions')
    if not isinstance(ranges,dict) or set(ranges)-set(sessions):raise HTTPException(422,'診別時間格式不正確')
    for key in sessions:
        value=ranges.get(key,'')
        if not isinstance(value,str) or not _re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d',value) or value[:5]>=value[6:]:
            raise HTTPException(422,'診別時間請填 HH:MM-HH:MM，結束須晚於開始')
    d['selfPaySessions']={k:ranges[k] for k in sessions}
    weekday_keys=('mon','tue','wed','thu','fri','sat','sun')
    invalid=[day for day in d['elderlyDates'] if day in d['closedDates'] or not normalized[weekday_keys[_date.fromisoformat(day).weekday()]]]
    if invalid:raise HTTPException(422,'老人健檢日期包含休診日或未排班日期，請先移除：'+'、'.join(invalid[:5]))
    if not d['elderlyDates']:raise HTTPException(422,'請設定至少一個老人健檢日期')
    for key in ('selfPayDailyLimit','elderlyDailyLimit'):
        if type(d.get(key)) is not int or not 0<=d[key]<=10000:raise HTTPException(422,'每日名額請填 0 至 10000 的整數')
    for key in ('autoHours','scheduleUnified'):
        if type(d.get(key)) is not bool:raise HTTPException(422,'診所設定開關格式不正確')
    caps=d.get('capacityBySlot') or {}
    if not isinstance(caps,dict) or len(caps)>366:raise HTTPException(422,'時段名額格式不正確')
    for slots_map in caps.values():
        if not isinstance(slots_map,dict) or len(slots_map)>48 or any(type(n) is not int or not 0<=n<=10000 for n in slots_map.values()):
            raise HTTPException(422,'時段名額請填 0 至 10000 的整數')
    if caps:
        # Preserve existing quotas when the old admin does not send this field;
        # remove stale keys and initialize newly added slots consistently.
        d['capacityBySlot']={day:{slot:caps.get(day,{}).get(slot,5) for slot in d['elderlyTimes']} for day in d['elderlyDates']}
    else:d['capacityBySlot']={}
    if d['autoHours']:d['hours']=_clinic_hours(d)
    d['updatedAt']=datetime.now().isoformat(timespec='microseconds')
    return d


def _clinic_save(changes, expected=None):
    reference=db.reference('booking_config/clinic')
    def update(current):
        if current is not None and not isinstance(current,dict):raise HTTPException(503,'診所設定格式異常，尚未儲存')
        if expected is not None and not secrets.compare_digest(expected,_clinic_revision(current)):
            raise HTTPException(409,'設定已被另一個後台更新，請重新讀取後再編輯；本次未儲存')
        return _clinic_validate(changes,current)
    try:
        saved=reference.transaction(update)
    except HTTPException:raise
    except Exception:raise HTTPException(503,'儲存結果尚未確認，請重新讀取設定核對，勿直接重複儲存') from None
    _clinic_cache.update(data=None,at=0.0)
    return saved


@app.get('/api/admin/clinic-settings')
def clinic_settings_read(x_admin_password:Optional[str]=Header(None),x_doubts_read_token:Optional[str]=Header(None)):
    if not IS_SHANLIN:raise HTTPException(404)
    check_appointment_reader(x_admin_password,x_doubts_read_token)
    try:
        saved=db.reference('booking_config/clinic').get()
        if not isinstance(saved,dict):raise ValueError()
    except Exception:raise HTTPException(503,'無法讀取正式診所設定，請稍後再試') from None
    merged=dict(CLINIC_DEFAULTS);merged.update(saved)
    return JSONResponse({'clinicId':'shanlin','clinic':merged,'revision':_clinic_revision(saved)},headers={'Cache-Control':'no-store, private'})


@app.put('/api/admin/clinic-settings')
def clinic_settings_save(payload:dict,x_admin_password:Optional[str]=Header(None)):
    if not IS_SHANLIN:raise HTTPException(404)
    check_admin(x_admin_password)
    if set(payload)!={'clinic','revision'} or not isinstance(payload['revision'],str) or len(payload['revision'])!=64:
        raise HTTPException(422,'請重新載入診所設定')
    saved=_clinic_save(payload['clinic'],payload['revision'])
    return JSONResponse({'success':True,'clinicId':'shanlin','clinic':saved,'revision':_clinic_revision(saved)},headers={'Cache-Control':'no-store, private'})


# SHANLIN-STAFF-LINE-V1: canonical clinic staff, isolated from appointments/settings.
_STAFF_TOKENS = {}
_STAFF_TOKEN_LOCK = RLock()
_STAFF_TTL = 7200


def _staff_clean(value):
    import re
    if not isinstance(value, dict) or set(value) != {'departments','physicians'}:
        raise HTTPException(422, '科別與醫師欄位格式不正確')
    ds, ps = value['departments'], value['physicians']
    if not isinstance(ds,list) or not isinstance(ps,list) or len(ds)>40 or len(ps)>100:
        raise HTTPException(422, '科別最多 40 筆、醫師最多 100 筆')
    def string(v, limit, minimum=0):
        if not isinstance(v,str) or not minimum<=len(v.strip())<=limit or any(ord(c)<32 for c in v):
            raise HTTPException(422, '科別或醫師文字格式不正確')
        return v.strip()
    def description(item, target):
        if 'description' not in item:return
        v=item['description']
        if not isinstance(v,str) or len(v)>1500 or any(ord(c)<32 and c not in '\n\r\t' for c in v):
            raise HTTPException(422,'介紹最多 1500 個字，不可包含控制字元')
        target['description']=v.replace('\r\n','\n').replace('\r','\n').strip()
    def ident(v):
        if not isinstance(v,str) or not re.fullmatch(r'[a-z][a-z0-9_-]{2,39}',v):
            raise HTTPException(422, '科別或醫師識別碼格式不正確')
        return v
    departments=[]; physicians=[]
    for d in ds:
        if not isinstance(d,dict) or (not {'id','name','enabled'}<=set(d) or bool(set(d)-{'id','name','enabled','description'})) or type(d.get('enabled')) is not bool:
            raise HTTPException(422, '科別格式不正確')
        departments.append({'id':ident(d['id']),'name':string(d['name'],50,2),'enabled':d['enabled']})
        description(d,departments[-1])
    ids=[d['id'] for d in departments]
    if len(set(ids))!=len(ids):raise HTTPException(422,'科別識別碼不可重複')
    for p in ps:
        if not isinstance(p,dict) or (not {'id','name','departmentId','title','enabled'}<=set(p) or bool(set(p)-{'id','name','departmentId','title','enabled','description'})) or type(p.get('enabled')) is not bool:
            raise HTTPException(422,'醫師格式不正確')
        dep=ident(p['departmentId'])
        if dep not in ids:raise HTTPException(422,'醫師必須屬於本次儲存的科別')
        physicians.append({'id':ident(p['id']),'name':string(p['name'],60,2),
                           'departmentId':dep,'title':string(p['title'],70),'enabled':p['enabled']})
        description(p,physicians[-1])
    if len({p['id'] for p in physicians})!=len(physicians):raise HTTPException(422,'醫師識別碼不可重複')
    return {'departments':departments,'physicians':physicians}


def _staff_sections(saved):
    if saved is None:return {'departments':[],'physicians':[]}
    if not isinstance(saved,dict) or saved.get('clinicId')!='shanlin' or saved.get('version')!=1:
        raise HTTPException(503,'科別與醫師資料來源不正確')
    try:return _staff_clean({k:saved.get(k,[]) for k in ('departments','physicians')})
    except HTTPException:raise HTTPException(503,'科別與醫師資料格式不正確') from None


def _staff_revision(sections):
    return hashlib.sha256(json.dumps(sections,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _staff_read():
    if not IS_SHANLIN:raise HTTPException(404)
    try:saved=db.reference('booking_config/clinic_staff').get()
    except Exception:raise HTTPException(503,'暫時無法讀取科別與醫師資料') from None
    sections=_staff_sections(saved)
    return {'clinicId':'shanlin',**sections,'staffRevision':_staff_revision(sections),
            'staffInitialized':saved is not None,'updatedAt':(saved or {}).get('updatedAt')}


def _check_staff_token(token):
    if not IS_SHANLIN:raise HTTPException(404)
    if not isinstance(token,str) or len(token)>100:raise HTTPException(401,'請重新登入取得科別與醫師授權')
    digest=hashlib.sha256(token.encode()).hexdigest()
    with _STAFF_TOKEN_LOCK:expires=_STAFF_TOKENS.get(digest,0)
    if expires<=time.time():raise HTTPException(401,'科別與醫師授權已到期，請登出再登入')


@app.post('/api/admin/clinic-staff/session')
def staff_session(payload:dict):
    if not IS_SHANLIN:raise HTTPException(404)
    check_admin(payload.get('password'))
    now=time.time()
    with _STAFF_TOKEN_LOCK:
        for k,v in list(_STAFF_TOKENS.items()):
            if v<=now:_STAFF_TOKENS.pop(k,None)
        if len(_STAFF_TOKENS)>=1024:raise HTTPException(503,'科別與醫師工作階段已滿')
        token=secrets.token_urlsafe(36)
        _STAFF_TOKENS[hashlib.sha256(token.encode()).hexdigest()]=now+_STAFF_TTL
    return JSONResponse({'clinicId':'shanlin','staffToken':token,'scope':'clinic-staff:read-write','expiresIn':_STAFF_TTL},headers={'Cache-Control':'no-store, private'})


@app.get('/api/admin/clinic-staff')
def staff_read(x_doubts_staff_token:Optional[str]=Header(None)):
    _check_staff_token(x_doubts_staff_token)
    return JSONResponse(_staff_read(),headers={'Cache-Control':'no-store, private'})


@app.put('/api/admin/clinic-staff')
def staff_save(payload:dict,x_doubts_staff_token:Optional[str]=Header(None)):
    import re
    _check_staff_token(x_doubts_staff_token)
    if set(payload)!={'departments','physicians','expectedRevision'} or not isinstance(payload.get('expectedRevision'),str) or not re.fullmatch(r'[0-9a-f]{64}',payload['expectedRevision']):
        raise HTTPException(422,'請重新載入科別與醫師資料')
    sections=_staff_clean({k:payload[k] for k in ('departments','physicians')})
    def apply(old):
        current=_staff_sections(old)
        if _staff_revision(current)!=payload['expectedRevision']:
            raise HTTPException(409,'科別與醫師已有新版本，請重新登入或整理後再編輯；本次未儲存')
        # Older clients omitting introductions must never erase an existing one.
        for key in ('departments','physicians'):
            previous={x['id']:x for x in current[key]}
            for item in sections[key]:
                old_item=previous.get(item['id'],{})
                if 'description' not in item and 'description' in old_item:
                    item['description']=old_item['description']
        return {**(old or {}),'clinicId':'shanlin','version':1,**sections,'updatedAt':datetime.now().isoformat()}
    try:saved=db.reference('booking_config/clinic_staff').transaction(apply)
    except HTTPException:raise
    except Exception:raise HTTPException(503,'儲存結果尚未確認，請重新登入核對後再操作') from None
    actual=_staff_sections(saved)
    if actual!=sections:raise HTTPException(503,'儲存結果核對失敗，請重新登入確認')
    return JSONResponse({'success':True,'clinicId':'shanlin',**actual,'staffRevision':_staff_revision(actual),
                         'staffInitialized':True,'lineStaffLinked':True},headers={'Cache-Control':'no-store, private'})


@app.get('/api/clinic-staff')
def public_staff():
    data=_staff_read()
    departments=[d for d in data['departments'] if d['enabled']]
    ids={d['id'] for d in departments}
    physicians=[p for p in data['physicians'] if p['enabled'] and p['departmentId'] in ids]
    return JSONResponse({'clinicId':'shanlin','staffInitialized':data['staffInitialized'],
                         'departments':departments,'physicians':physicians},headers={'Cache-Control':'no-store'})


def _staff_schedule_request(text):
    return any(w in text for w in ('時間','有看診','有門診','週幾','周幾','哪幾天','幾時','看診時間','門診時間','看診時段','門診時段','排班','班表','時段','星期','禮拜','週一','週二','週三','週四','週五','週六','週日','週天','周一','周二','周三','周四','周五','周六','周日','今天','明天','幾點','何時','什麼時候','甚麼時候','有班','上班','下班','出診','值班','哪天','哪一天'))


def _staff_schedule_matches(text, physicians):
    # Support exact names first; a surname + professional title is ambiguous if shared.
    import re
    exact=_staff_matches(text,physicians)
    if exact:return exact
    found=[]
    q=re.sub(r'\s+','',text)
    for p in physicians:
        base=re.sub(r'(?:先生|小姐|醫師|醫生|營養師)$','',p['name'])
        if not base:continue
        aliases=[base+'醫師',base+'醫生']
        if '營養師' in p.get('title',''):aliases=[base+'營養師']
        if any(alias in q for alias in aliases):found.append(p)
    return found


def _staff_schedule_lines(description, item, physicians, require_name=False):
    """Quote explicit schedule text only; never turn clinic hours into a doctor's roster."""
    import re
    result=[];in_schedule=False
    parts=re.split(r'[。！？!?；;\n]+',description or '')
    day=r'(?:每[週周]|[週周]|星期|禮拜)[一二三四五六日天1-7]'
    clock=r'(?:[01]?\d|2[0-3])[:：][0-5]\d|(?:\d{1,2}|[一二三四五六七八九十兩]+)點(?:半|\d{1,2}分)?'
    period=r'上午|下午|晚上|早上|中午|晚間|全天|全日|休診|停診|不看診|沒有看診'
    schedule_label=r'(?:看診|門診|出診|駐診|值班|上班|服務|諮詢|診療|排班|坐診)(?:的)?(?:時間|時段|日期|日|安排|時程|班表)'
    for raw in parts:
        part=raw.strip()
        if not part:continue
        named=_staff_matches(part,physicians)
        if item.get('departmentId') and any(p['id']!=item['id'] for p in named):
            in_schedule=False;continue
        if require_name and item['name'] not in part:
            continue
        label=re.search(schedule_label,part)
        weekday=re.search(day,part)
        has_clock=bool(re.search(clock,part))
        has_period=bool(re.search(period,part))
        valid=bool((weekday and (has_period or has_clock or re.search(r'看診|門診|出診|有班|值班',part))) or (has_clock and (label or has_period)))
        if valid:
            # Leave introductory qualifications out of a schedule-only answer.
            start=min(m.start() for m in (label,weekday) if m) if label or weekday else 0
            # Do not drop a restriction/negation immediately preceding a date.
            if re.search(r'不|未|暫停|取消|停止|只有|僅',part[:start]):start=0
            quoted=part[start:].strip(' ,，：:')
            if quoted and quoted not in result:result.append(quoted)
            in_schedule=True
        elif in_schedule and re.search(r'^(?:其餘|其他時段|其[他餘]時間|其[他餘]日期|週日|周日|星期日|例假日|國定假日|若遇|如遇)',part):
            if part not in result:result.append(part)
        else:in_schedule=False
    return result


def _staff_schedule_reply(text, ds, ps, md, mp):
    doctor_words=any(w in text for w in ('醫師','醫生','營養師'))
    if mp and md and any(p['departmentId'] not in {d['id'] for d in md} for p in mp):
        return _staff_text_messages(['您提到的醫師與科別不一致，請確認想查詢哪位醫師或哪個科別的看診時間。'])
    selected=mp or md
    if not mp and md and doctor_words:
        selected=[p for p in ps if p['departmentId'] in {d['id'] for d in md}]
    if not selected and '營養師' in text:
        selected=[p for p in ps if '營養師' in p.get('title','')]
    if len(selected)!=1:
        return _staff_text_messages(['請提供想查詢的醫師姓名或科別名稱，以確認對應的看診時間。'])
    item=selected[0]
    lines=_staff_schedule_lines(item.get('description',''),item,ps)
    # A department's general hours are not a person's hours. Only an explicit
    # name + schedule in the same sentence can serve as a secondary source.
    if not lines and item in ps:
        parent=next((d for d in ds if d['id']==item['departmentId']),None)
        if parent:lines=_staff_schedule_lines(parent.get('description',''),item,ps,require_name=True)
    if not lines:
        return _staff_text_messages([item['name']+'｜看診時間','目前介紹中沒有可明確辨識的看診時間，請聯絡診所確認。'])
    return _staff_text_messages([item['name']+'｜介紹中公告的看診時間','',*lines,'','以上為固定看診資訊，當日是否有臨時異動請向診所確認。'])


def _staff_intro_request(text):
    return any(w in text for w in ('介紹','是什麼','是誰','資訊','專長','經歷','擅長','背景','學歷','資歷','服務內容','做什麼','在幹嘛','在做什麼','看什麼','治療什麼','了解','瞭解'))


def _staff_matches(text, items):
    # Exact published names only. Prefer the longest match when names overlap.
    import re
    compact=lambda s:re.sub(r'[\s／/]+','',s)
    q=compact(text)
    found=[x for x in items if compact(x['name']) and compact(x['name']) in q]
    return [x for x in found if not any(x['id']!=y['id'] and compact(x['name']) in compact(y['name']) and len(compact(y['name']))>len(compact(x['name'])) for y in found)]


def _is_staff_question(text):
    import re
    if _staff_schedule_request(text):
        # Resolve named staff before the generic clinic-hours branch, including
        # names such as "黃先生" which contain no professional title.
        if re.search(r'[\u4e00-\u9fff]{1,20}(?:先生|小姐|醫師|醫生|營養師)',text):return True
        if any(w in text for w in ('看診','有班','出診','排班')) and not any(w in text for w in ('診所','你們','營業')):return True
        try:
            data=_staff_read()
            if _staff_matches(text,data['departments']) or _staff_schedule_matches(text,data['physicians']):return True
        except Exception:
            if re.search(r'[\u4e00-\u9fff]{1,12}科',text):return True
    if any(w in text for w in ('科別','醫師','醫生','營養師','哪些科','什麼科','哪幾科','哪一科','哪個科')):return True
    if re.search(r'(?:有沒有|是否有|有|提供|開設).{0,25}科(?:嗎|呢|？|\?|$)',text):return True
    if not _staff_intro_request(text) and not any(w in text for w in ('營養諮詢',)):
        try:
            data=_staff_read()
            return any(text.strip(' ？?。！!')==item['name'] for item in data['departments']+data['physicians'])
        except Exception:return False
    if re.search(r'[\u4e00-\u9fff]{1,12}科',text) or '營養諮詢' in text:return True
    if any(w in text for w in ('你們','診所')):return True
    try:
        data=_staff_read()
        # Include unpublished/disabled names for routing only, never for disclosure.
        return bool(_staff_matches(text,data['departments']+data['physicians']))
    except Exception:
        return False


def _staff_text_messages(lines):
    # Bound every LINE message even when one introduction contains a long paragraph.
    text='\n'.join(lines)
    chunks=[]
    while text:
        units=0;end=0
        for char in text:
            size=2 if ord(char)>0xffff else 1
            if units+size>4000:break
            units+=size;end+=1
        if end==len(text):chunks.append(text);break
        cut=text.rfind('\n',0,end)
        if cut<1:cut=end
        chunks.append(text[:cut]);text=text[cut:].lstrip('\n')
    if len(chunks)>5:
        chunks=chunks[:5];chunks[-1]=chunks[-1][:1900]+'\n更多資訊請聯絡診所。'
    return [{'type':'text','text':chunk} for chunk in chunks]


def _staff_line_messages(text):
    try:
        data=_staff_read()
        if not data['staffInitialized']:return _staff_text_messages(['目前尚未公告科別與醫師資料，請聯絡診所確認。'])
        ds=[d for d in data['departments'] if d['enabled']]
        ids={d['id'] for d in ds}
        ps=[p for p in data['physicians'] if p['enabled'] and p['departmentId'] in ids]
        if not ds:return _staff_text_messages(['目前沒有已公告的科別與醫師資料，請聯絡診所確認。'])
        md=_staff_matches(text,ds);mp=_staff_matches(text,ps)
        if _staff_schedule_request(text):
            mp=_staff_schedule_matches(text,ps)
            return _staff_schedule_reply(text,ds,ps,md,mp)
        if _staff_intro_request(text):
            selected=mp or md
            if not mp and md and any(w in text for w in ('醫師','醫生','營養師')):
                selected=[p for p in ps if p['departmentId'] in {d['id'] for d in md}]
            if len(selected)!=1:
                if not selected and ('科' in text or '營養諮詢' in text) and not any(w in text for w in ('科別','醫師','醫生','哪','什麼科')):
                    return _staff_text_messages(['目前公告資料中找不到您詢問的科別或人員介紹，請聯絡診所確認。'])
                return _staff_text_messages(['請問您想了解哪個科別，或哪位醫師／營養師的介紹？請提供名稱。'])
            item=selected[0]
            person=item in ps
            desc=item.get('description','').strip()
            return _staff_text_messages([item['name']+'｜'+('人員介紹／專長' if person else '科別介紹'),'',desc or '目前尚未提供這項介紹，請聯絡診所確認。'])
        doctor=bool(mp) or any(w in text for w in ('醫師','醫生','營養師'))
        if doctor:
            selected=mp or [p for p in ps if not md or p['departmentId'] in {d['id'] for d in md}]
            if '營養師' in text and not mp:selected=[p for p in selected if '營養師' in p.get('title','')]
            if not selected:return _staff_text_messages(['目前尚未公告您詢問的醫師／營養師名單，請聯絡診所確認。'])
            lines=['🏥 醫師與人員名單（依診所最新公告）','']
            for i,p in enumerate(selected,1):
                dep=next(d['name'] for d in ds if d['id']==p['departmentId'])
                lines.append(str(i)+'. '+p['name']+('（'+p['title']+'）' if p['title'] else '')+'｜'+dep)
            return _staff_text_messages(lines)
        if md:return _staff_text_messages(['本診所目前公告的科別包含：'+'、'.join(d['name'] for d in md)+'。'])
        if any(w in text for w in ('哪些','什麼','哪幾','科別','哪一科','哪個科')):
            return _staff_text_messages(['🏥 診所科別（依診所最新公告）','']+[str(i)+'. '+d['name'] for i,d in enumerate(ds,1)])
        return _staff_text_messages(['目前公告資料中找不到您詢問的科別，請聯絡診所確認。'])
    except Exception:
        print('Clinic staff lookup unavailable')
        return _staff_text_messages(['目前暫時無法取得最新科別與醫師資訊，請稍後再試或直接聯絡診所。'])
