import os
import re
import time
import json
import sqlite3
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

import requests
from flask import Flask
import telebot
from telebot.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Message,
    CallbackQuery,
)

# ==============================================================================
# CONFIGURATION
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8893847182:AAEcCxrQhI9lG_ER3cMCapoAGDv9XStq5PY")
OTP_GROUP_ID = int(os.getenv("OTP_GROUP_ID", "-1003831659062"))
ADMIN_ID = int(os.getenv("ADMIN_ID", "8239001454"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "number7295_bot").lstrip("@")
ZENEX_API_KEY = os.getenv("ZENEX_API_KEY", "ZNX_BQ1X0WJNU96ULZQN6C4Z6FDD")

DEFAULT_GROUP_URL = (
    f"https://t.me/c/{str(abs(OTP_GROUP_ID))[3:]}"
    if str(OTP_GROUP_ID).startswith("-100")
    else "https://t.me/number7295_bot"
)
OTP_GROUP_URL = os.getenv("OTP_GROUP_URL", DEFAULT_GROUP_URL)

ZENEX_BASE_URL = "https://api.zenexnetwork.com"
ZENEX_HEADERS = {
    "mapikey": ZENEX_API_KEY,
    "Content-Type": "application/json",
    "Accept": "application/json",
}

DB_PATH = os.getenv("DB_PATH", "bot_data.db")
PORT = int(os.getenv("PORT", "10000"))
BD_TZ = timezone(timedelta(hours=6))

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("wa_zenex_bot")

# ==============================================================================
# FLASK KEEP-ALIVE (Render Free)
# ==============================================================================
app = Flask(__name__)

@app.route("/")
def health_check():
    return "WhatsApp Zenex OTP Bot is running!", 200

@app.route("/health")
def health_json():
    return {"status": "ok", "service": "WHATSAPP_ONLY", "time": datetime.now(BD_TZ).isoformat()}, 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)

# ==============================================================================
# COUNTRY & FORMATTING HELPERS
# ==============================================================================
COUNTRY_PREFIX_MAP: List[Tuple[str, str, str, str]] = [
    ("255", "Tanzania", "🇹🇿", "TZ"),
    ("261", "Madagascar", "🇲🇬", "MG"),
    ("964", "Iraq", "🇮🇶", "IQ"),
    ("967", "Yemen", "🇾🇪", "YE"),
    ("249", "Sudan", "🇸🇩", "SD"),
    ("966", "Saudi Arabia", "🇸🇦", "SA"),
    ("962", "Jordan", "🇯🇴", "JO"),
    ("972", "Israel", "🇮🇱", "IL"),
    ("221", "Senegal", "🇸🇳", "SN"),
    ("223", "Mali", "🇲🇱", "ML"),
    ("880", "Bangladesh", "🇧🇩", "BD"),
    ("60", "Malaysia", "🇲🇾", "MY"),
    ("94", "Sri Lanka", "🇱🇰", "LK"),
    ("93", "Afghanistan", "🇦🇫", "AF"),
    ("44", "United Kingdom", "🇬🇧", "GB"),
    ("1", "USA / Canada", "🇺🇸", "US"),
]

COUNTRY_FLAG_BY_NAME: Dict[str, Tuple[str, str]] = {
    name.lower(): (flag, iso) for _, name, flag, iso in COUNTRY_PREFIX_MAP
}

def infer_country_from_range(range_code: str, fallback_name: str = "") -> Tuple[str, str, str]:
    clean = re.sub(r"[^0-9]", "", str(range_code or ""))
    for prefix, name, flag, iso in sorted(COUNTRY_PREFIX_MAP, key=lambda x: len(x[0]), reverse=True):
        if clean.startswith(prefix):
            return name, flag, iso
    if fallback_name:
        meta = COUNTRY_FLAG_BY_NAME.get(fallback_name.lower())
        if meta:
            return fallback_name, meta[0], meta[1]
        return fallback_name, "🌍", fallback_name[:2].upper()
    return f"Range {clean[:4] or 'WA'}", "🌍", "XX"

def extract_otp_code(text: str) -> str:
    if not text:
        return "N/A"
    m = re.search(r"\b(\d{3}[-\s]\d{3})\b", text)
    if m:
        return m.group(1)
    m2 = re.search(r"\b(\d{4,8})\b", text)
    if m2:
        return m2.group(1)
    return text.strip()[:20]

def mask_number(num: str) -> str:
    s = re.sub(r"[^0-9]", "", str(num or ""))
    if len(s) <= 6:
        return s
    return f"+{s[:4]}XXX{s[-3:]}"

def now_bd_str() -> str:
    return datetime.now(BD_TZ).strftime("%H : %M : %S")

# ==============================================================================
# DATABASE (SQLite)
# ==============================================================================
db_lock = threading.Lock()

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_numbers (
                full_number TEXT PRIMARY KEY,
                display_number TEXT,
                user_id INTEGER NOT NULL,
                range_code TEXT,
                country TEXT,
                flag TEXT,
                iso TEXT,
                created_at INTEGER
            )
        """)
        cur.execute("CREATE TABLE IF NOT EXISTS seen_nids (nid TEXT PRIMARY KEY, created_at INTEGER)")
        cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_seen INTEGER)")
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", ("otp_group_id", str(OTP_GROUP_ID)))
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", ("otp_group_url", OTP_GROUP_URL))
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", ("custom_ranges", "[]"))
        conn.commit()
        conn.close()

def get_setting(key: str, default: str = "") -> str:
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        conn.close()
        return row[0] if row else default

def set_setting(key: str, value: str):
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
        conn.close()

def get_active_otp_group_id() -> int:
    raw = get_setting("otp_group_id", str(OTP_GROUP_ID)).strip()
    try:
        return int(raw)
    except ValueError:
        return OTP_GROUP_ID

def touch_user(user):
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO users (user_id, username, first_name, last_seen) VALUES (?, ?, ?, ?)",
            (user.id, user.username or "", user.first_name or "", int(time.time())),
        )
        conn.commit()
        conn.close()

def clear_user_numbers(user_id: int):
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("DELETE FROM user_numbers WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()

def save_user_number(user_id: int, full_number: str, display_number: str, range_code: str, country: str, flag: str, iso: str):
    clean = re.sub(r"[^0-9]", "", str(full_number))
    if not clean:
        return
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO user_numbers
            (full_number, display_number, user_id, range_code, country, flag, iso, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (clean, display_number, user_id, range_code, country, flag, iso, int(time.time())))
        conn.commit()
        conn.close()

def find_owner_by_number(incoming_number: str) -> Optional[dict]:
    clean = re.sub(r"[^0-9]", "", str(incoming_number or ""))
    if not clean:
        return None
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT full_number, display_number, user_id, country, flag, iso FROM user_numbers")
        rows = cur.fetchall()
        conn.close()
    for full_num, disp_num, uid, country, flag, iso in rows:
        if clean == full_num or clean.endswith(full_num) or full_num.endswith(clean):
            return {"full_number": full_num, "display_number": disp_num, "user_id": uid, "country": country, "flag": flag, "iso": iso}
    return None

def is_nid_seen(nid: str) -> bool:
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM seen_nids WHERE nid = ?", (nid,))
        exists = cur.fetchone() is not None
        conn.close()
        return exists

def mark_nid_seen(nid: str):
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT OR IGNORE INTO seen_nids (nid, created_at) VALUES (?, ?)", (nid, int(time.time())))
        conn.commit()
        conn.close()

def get_stats() -> Tuple[int, int, int]:
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        users_cnt = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        nums_cnt = cur.execute("SELECT COUNT(*) FROM user_numbers").fetchone()[0]
        otps_cnt = cur.execute("SELECT COUNT(*) FROM seen_nids").fetchone()[0]
        conn.close()
    return users_cnt, nums_cnt, otps_cnt

# ==============================================================================
# ZENEX API V4.0
# ==============================================================================
ranges_cache = {"ts": 0.0, "data": []}
ranges_lock = threading.Lock()

def fetch_whatsapp_ranges(force: bool = False) -> List[dict]:
    with ranges_lock:
        if not force and (time.time() - ranges_cache["ts"] < 65) and ranges_cache["data"]:
            return ranges_cache["data"]

    result: List[dict] = []
    try:
        r = requests.get(f"{ZENEX_BASE_URL}/v1/active-ranges", headers=ZENEX_HEADERS, timeout=15)
        if r.status_code == 200:
            raw_ranges = r.json().get("data", {}).get("active_ranges", []) or []
            for item in raw_ranges:
                service = str(item.get("service", "")).strip().lower()
                if "whatsapp" in service or service == "wa":
                    rng = str(item.get("range", "")).strip()
                    if rng:
                        country_name, flag, iso = infer_country_from_range(rng)
                        result.append({
                            "range": rng, "country": country_name, "flag": flag, "iso": iso,
                            "tag": item.get("tag", ""), "hits": item.get("hits", 0),
                        })
    except Exception as e:
        logger.error("active-ranges error: %s", e)

    try:
        custom_list = json.loads(get_setting("custom_ranges", "[]"))
        existing = {x["range"] for x in result}
        for rng in custom_list:
            rng = str(rng).strip()
            if rng and rng not in existing:
                country_name, flag, iso = infer_country_from_range(rng)
                result.append({"range": rng, "country": country_name, "flag": flag, "iso": iso, "tag": "Custom", "hits": 0})
    except Exception as e:
        logger.error("custom_ranges error: %s", e)

    result.sort(key=lambda x: int(x.get("hits", 0) or 0), reverse=True)
    with ranges_lock:
        ranges_cache["ts"] = time.time()
        ranges_cache["data"] = result
    return result

def provision_number(range_code: str) -> Optional[dict]:
    try:
        r = requests.post(
            f"{ZENEX_BASE_URL}/v1/getnum",
            headers=ZENEX_HEADERS,
            json={"range": range_code, "is_national": False, "remove_plus": False},
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json().get("data", {})
            if data and (data.get("full_number") or data.get("number")):
                return data
    except Exception as e:
        logger.error("getnum error: %s", e)
    return None

def provision_three_numbers(range_code: str) -> List[dict]:
    nums, seen = [], set()
    for i in range(4):
        if len(nums) >= 3:
            break
        data = provision_number(range_code)
        if data:
            clean = re.sub(r"[^0-9]", "", str(data.get("full_number") or data.get("number") or ""))
            if clean and clean not in seen:
                seen.add(clean)
                nums.append(data)
        if i < 3 and len(nums) < 3:
            time.sleep(0.5)
    return nums

def fetch_live_otps() -> List[dict]:
    try:
        r = requests.get(f"{ZENEX_BASE_URL}/v1/numsuccess/info", headers=ZENEX_HEADERS, timeout=15)
        if r.status_code == 200:
            return r.json().get("data", {}).get("otps", []) or []
        if r.status_code == 429:
            time.sleep(10)
    except Exception as e:
        logger.error("numsuccess/info error: %s", e)
    return []

# ==============================================================================
# BOT & UI
# ==============================================================================
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

def build_country_menu_markup(ranges: List[dict], is_admin: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    btns = [InlineKeyboardButton(f"{x['flag']} {x['country']}", callback_data=f"rng:{x['range']}") for x in ranges[:20]]
    for i in range(0, len(btns), 2):
        kb.row(btns[i], btns[i + 1]) if i + 1 < len(btns) else kb.row(btns[i])
    kb.row(
        InlineKeyboardButton("🔄 Refresh", callback_data="refresh_countries"),
        InlineKeyboardButton("🪪 Chat ID", callback_data="show_chat_id"),
    )
    kb.row(InlineKeyboardButton("📢 OTP Group", url=get_setting("otp_group_url", OTP_GROUP_URL)))
    if is_admin:
        kb.row(InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel"))
    return kb

def build_country_menu_text(ranges: List[dict]) -> str:
    txt = (
        "<b>NOW READY YOUR NUMBER</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🕒 <b>Updated:</b> <code>{now_bd_str()}</code>\n"
        "🟢 <b>Service:</b> <code>WHATSAPP ONLY</code>\n"
        f"📢 <b>OTP Group:</b> <code>{get_active_otp_group_id()}</code>\n"
    )
    if not ranges:
        txt += "\n⚠️ এই মুহূর্তে কোনো অ্যাক্টিভ WhatsApp রেঞ্জ পাওয়া যায়নি।"
    return txt

def build_numbers_markup(numbers: List[dict], range_code: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    for item in numbers:
        disp = item.get("copy") or item.get("number") or f"+{item.get('full_number', '')}"
        clean = re.sub(r"[^0-9]", "", disp)
        # কপি বাটনে কোনো ইমোজি নেই—পরিষ্কার টেক্সট
        kb.add(InlineKeyboardButton(disp, callback_data=f"copy:{clean}"))
    kb.add(InlineKeyboardButton("» Change Country", callback_data="change_country"))
    kb.add(InlineKeyboardButton("🔄 Refresh", callback_data=f"refnum:{range_code}"))
    kb.add(InlineKeyboardButton("OTP Group ↗", url=get_setting("otp_group_url", OTP_GROUP_URL)))
    return kb

def build_group_otp_message(flag: str, iso: str, country: str, number: str, otp_code: str, full_sms: str, is_fake: bool = False):
    prefix = "🧪 [TEST] " if is_fake else ""
    text = (
        f"{prefix}{flag} <b>#{iso}</b>  🟢 <b>WHATSAPP</b>  <code>{mask_number(number)}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🌍 <b>Country:</b> {country}\n"
        f"🔐 <b>OTP Code:</b> <code>{otp_code}</code>\n"
        f"📩 <b>Message:</b> <i>{full_sms}</i>"
    )
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🟢 WHATSAPP", callback_data=f"copy:{re.sub(r'[^0-9]', '', otp_code)}"))
    return text, kb

def build_private_otp_message(flag: str, country: str, number: str, otp_code: str, full_sms: str, is_fake: bool = False) -> str:
    prefix = "🧪 <b>[TEST OTP]</b>\n" if is_fake else ""
    return (
        f"{prefix}━━━━━━━━━━━━━━━━━━━━\n"
        f"{flag} <b>WHATSAPP OTP RECEIVED!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🌍 <b>Country:</b> {country}\n"
        f"📞 <b>Number:</b> <code>{number}</code>\n"
        f"🔑 <b>OTP Code:</b> <code>{otp_code}</code>\n"
        f"📩 <b>SMS:</b> <i>{full_sms}</i>"
    )

def send_admin_panel(chat_id: int, message_id: Optional[int] = None):
    users_cnt, nums_cnt, otps_cnt = get_stats()
    active_group_id = get_active_otp_group_id()
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("🧪 চেক (Send Fake Test OTP)", callback_data="admin_fake_otp"))
    kb.add(InlineKeyboardButton("➕ Add Custom WA Range", callback_data="admin_add_range"))
    kb.add(InlineKeyboardButton("🗑️ Clear Custom Ranges", callback_data="admin_clear_ranges"))
    kb.add(InlineKeyboardButton("📢 Set OTP Group ID", callback_data="admin_set_group_id"))
    kb.add(InlineKeyboardButton("🔗 Set OTP Group Link", callback_data="admin_set_group_url"))
    kb.add(InlineKeyboardButton("🔙 Back to Menu", callback_data="change_country"))
    text = (
        "<b>⚙️ WHATSAPP BOT ADMIN PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Users: {users_cnt} | 📱 Numbers: {nums_cnt} | 📩 OTPs: {otps_cnt}\n"
        f"📢 Group ID: <code>{active_group_id}</code>\n"
        f"🔗 Group Link: {get_setting('otp_group_url', OTP_GROUP_URL)}"
    )
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=kb)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=kb)

# ==============================================================================
# HANDLERS
# ==============================================================================
@bot.message_handler(commands=["start"])
def handle_start(msg: Message):
    touch_user(msg.from_user)
    ranges = fetch_whatsapp_ranges(force=False)
    bot.send_message(
        msg.chat.id,
        build_country_menu_text(ranges),
        reply_markup=build_country_menu_markup(ranges, is_admin=(msg.from_user.id == ADMIN_ID)),
    )

@bot.message_handler(commands=["admin"])
def handle_admin_cmd(msg: Message):
    if msg.from_user.id == ADMIN_ID:
        send_admin_panel(msg.chat.id)

@bot.callback_query_handler(func=lambda c: c.data == "show_chat_id")
def cb_show_chat_id(call: CallbackQuery):
    touch_user(call.from_user)
    bot.answer_callback_query(call.id)
    bot.send_message(
        call.message.chat.id,
        f"🪪 <b>Chat ID:</b> <code>{call.message.chat.id}</code>\n👤 <b>User ID:</b> <code>{call.from_user.id}</code>",
    )

@bot.callback_query_handler(func=lambda c: c.data in ("refresh_countries", "change_country"))
def cb_country_list(call: CallbackQuery):
    touch_user(call.from_user)
    force = (call.data == "refresh_countries")
    ranges = fetch_whatsapp_ranges(force=force)
    try:
        bot.edit_message_text(
            build_country_menu_text(ranges),
            call.message.chat.id,
            call.message.message_id,
            reply_markup=build_country_menu_markup(ranges, is_admin=(call.from_user.id == ADMIN_ID)),
        )
    except Exception:
        pass
    bot.answer_callback_query(call.id, "Updated!" if force else "")

@bot.callback_query_handler(func=lambda c: c.data.startswith("rng:") or c.data.startswith("refnum:"))
def cb_select_range(call: CallbackQuery):
    touch_user(call.from_user)
    user_id = call.from_user.id
    range_code = call.data.split(":", 1)[1]
    bot.answer_callback_query(call.id, "নম্বর আনা হচ্ছে...")
    clear_user_numbers(user_id)

    country_name, flag, iso = infer_country_from_range(range_code)
    numbers = provision_three_numbers(range_code)

    if not numbers:
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("🔄 Retry", callback_data=f"refnum:{range_code}"))
        kb.add(InlineKeyboardButton("» Change Country", callback_data="change_country"))
        bot.edit_message_text(
            f"<b>COUNTRY:</b> {flag} {country_name}\n<b>STATUS:</b> ❌ নম্বর পাওয়া যায়নি।",
            call.message.chat.id, call.message.message_id, reply_markup=kb,
        )
        return

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        f"<b>COUNTRY:</b> {flag} {country_name}",
        "<b>STATUS:</b> Waiting for OTP...",
        "",
    ]
    for item in numbers:
        full_num = str(item.get("full_number") or item.get("number") or "")
        disp = item.get("copy") or item.get("number") or f"+{full_num}"
        c_name = item.get("country") or country_name
        c_iso = (item.get("iso") or iso).upper()
        c_flag = COUNTRY_FLAG_BY_NAME.get(c_name.lower(), (flag, c_iso))[0]
        save_user_number(user_id, full_num, disp, range_code, c_name, c_flag, c_iso)
        lines.append(f"<code>{disp}</code>")

    header = "\n".join(lines) + "\n"
    bot.edit_message_text(header, call.message.chat.id, call.message.message_id, reply_markup=build_numbers_markup(numbers, range_code))

@bot.callback_query_handler(func=lambda c: c.data.startswith("copy:"))
def cb_copy_hint(call: CallbackQuery):
    val = call.data.split(":", 1)[1]
    bot.answer_callback_query(call.id, val)

@bot.callback_query_handler(func=lambda c: c.data == "admin_panel")
def cb_admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    send_admin_panel(call.message.chat.id, call.message.message_id)
    bot.answer_callback_query(call.id)

@bot.callback_query_handler(func=lambda c: c.data == "admin_fake_otp")
def cb_admin_fake_otp(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    target_group_id = get_active_otp_group_id()
    sms = "Your WhatsApp code: 482-915. You can also tap on this link to verify."
    grp_text, grp_kb = build_group_otp_message("🇾🇪", "YE", "Yemen", "+967771234567", "482-915", sms, is_fake=True)
    priv_text = build_private_otp_message("🇾🇪", "Yemen", "+967771234567", "482-915", sms, is_fake=True)
    try:
        bot.send_message(target_group_id, grp_text, reply_markup=grp_kb)
        bot.send_message(ADMIN_ID, priv_text)
        bot.answer_callback_query(call.id, "✅ ফেক টেস্ট OTP পাঠানো হয়েছে!", show_alert=True)
    except Exception as e:
        bot.answer_callback_query(call.id, f"Error: {e}", show_alert=True)

@bot.callback_query_handler(func=lambda c: c.data == "admin_add_range")
def cb_admin_add_range(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    msg = bot.send_message(call.message.chat.id, "📝 WhatsApp রেঞ্জ পাঠাও (যেমন: <code>261345XXX</code>):")
    bot.register_next_step_handler(msg, process_add_range)
    bot.answer_callback_query(call.id)

def process_add_range(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    items = [x.strip() for x in (msg.text or "").split(",") if x.strip()]
    if not items:
        return
    current = json.loads(get_setting("custom_ranges", "[]"))
    for x in items:
        if x not in current:
            current.append(x)
    set_setting("custom_ranges", json.dumps(current))
    with ranges_lock:
        ranges_cache["ts"] = 0.0
    bot.reply_to(msg, f"✅ যোগ হয়েছে: <code>{', '.join(items)}</code>")

@bot.callback_query_handler(func=lambda c: c.data == "admin_clear_ranges")
def cb_admin_clear_ranges(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    set_setting("custom_ranges", "[]")
    with ranges_lock:
        ranges_cache["ts"] = 0.0
    bot.answer_callback_query(call.id, "কাস্টম রেঞ্জ মুছে ফেলা হয়েছে।", show_alert=True)
    send_admin_panel(call.message.chat.id, call.message.message_id)

@bot.callback_query_handler(func=lambda c: c.data == "admin_set_group_id")
def cb_admin_set_group_id(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    msg = bot.send_message(call.message.chat.id, "📢 নতুন OTP Group ID পাঠাও (যেমন: <code>-1003831659062</code>):")
    bot.register_next_step_handler(msg, process_set_group_id)
    bot.answer_callback_query(call.id)

def process_set_group_id(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    raw = (msg.text or "").strip()
    try:
        gid = int(raw)
    except ValueError:
        bot.reply_to(msg, "❌ সঠিক Group ID দিন।")
        return
    set_setting("otp_group_id", str(gid))
    bot.reply_to(msg, f"✅ OTP Group ID আপডেট হয়েছে: <code>{gid}</code>")

@bot.callback_query_handler(func=lambda c: c.data == "admin_set_group_url")
def cb_admin_set_group_url(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    msg = bot.send_message(call.message.chat.id, "🔗 নতুন OTP Group Link পাঠাও (যেমন: <code>https://t.me/c/3831659062</code>):")
    bot.register_next_step_handler(msg, process_set_group_url)
    bot.answer_callback_query(call.id)

def process_set_group_url(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    url = (msg.text or "").strip()
    if not url.startswith("http"):
        bot.reply_to(msg, "❌ সঠিক লিংক দিন।")
        return
    set_setting("otp_group_url", url)
    bot.reply_to(msg, f"✅ OTP Group Link আপডেট হয়েছে: {url}")

# ==============================================================================
# OTP POLLER
# ==============================================================================
def otp_poller_loop():
    while True:
        try:
            target_group_id = get_active_otp_group_id()
            for item in fetch_live_otps():
                nid = str(item.get("nid", "")).strip()
                if not nid or is_nid_seen(nid):
                    continue
                otp_text = str(item.get("otp", "")).strip()
                number = str(item.get("number", "")).strip()
                country = str(item.get("country", "")).strip()
                mark_nid_seen(nid)

                if "whatsapp" not in otp_text.lower():
                    continue

                inferred_country, flag, iso = infer_country_from_range(number, fallback_name=country)
                otp_code = extract_otp_code(otp_text)

                try:
                    grp_text, grp_kb = build_group_otp_message(flag, iso, inferred_country, number, otp_code, otp_text)
                    bot.send_message(target_group_id, grp_text, reply_markup=grp_kb)
                except Exception as e:
                    logger.error("Group send error: %s", e)

                owner = find_owner_by_number(number)
                if owner:
                    try:
                        priv_text = build_private_otp_message(
                            owner.get("flag") or flag,
                            owner.get("country") or inferred_country,
                            owner.get("display_number") or f"+{number}",
                            otp_code,
                            otp_text,
                        )
                        bot.send_message(owner["user_id"], priv_text)
                    except Exception as e:
                        logger.error("Forward error: %s", e)
        except Exception as e:
            logger.error("Poller error: %s", e)
        time.sleep(4)

if __name__ == "__main__":
    init_db()
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=otp_poller_loop, daemon=True).start()
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True)
        except Exception as e:
            logger.error("Polling restart: %s", e)
            time.sleep(5)
