from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import base64
import io
import json
import os
import queue
import random
import threading
import time

from flask import Flask, request
import pyzipper
import requests
import telebot
from telebot import types

# Load credentials strictly from environment variables
TOKEN = os.environ.get("BOT_TOKEN")
FIREBASE_URL = os.environ.get("FIREBASE_URL")
WEBHOOK_BASE_URL = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")

if not TOKEN:
    raise ValueError("BOT_TOKEN environment variable is missing!")
if not FIREBASE_URL:
    raise ValueError("FIREBASE_URL environment variable is missing!")
if not ADMIN_PASSWORD:
    raise ValueError("ADMIN_PASSWORD environment variable is missing!")

FIREBASE_URL = FIREBASE_URL.rstrip("/")

# Enable multi-threading so concurrent users do not block each other
bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=16)

# Persistent HTTP session for faster Firebase & Telegram API calls
http_session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
http_session.mount("https://", adapter)
http_session.mount("http://", adapter)

# Bounded worker pool for background I/O & Firebase syncs
bg_executor = ThreadPoolExecutor(max_workers=8)

# Concurrency locks to prevent race conditions on balance, stock & deposits
state_lock = threading.RLock()
purchase_lock = threading.Lock()
deposit_lock = threading.Lock()

# Background update queue for fast webhook ACK
update_queue = queue.Queue(maxsize=5000)

# Support Username, Admin IDs & Developer IDs
support_admin_username = os.environ.get("SUPPORT_USERNAME", "@longzu01")
ADMIN_IDS = [8516400686]
DEV_IDS = [6911427937]

# Feature / Maintenance Flags & Notes (synced with Firebase `bot_flags`)
DEPOSIT_DISABLED = False
ADMIN_SHUTDOWN_ENABLED = False
DEPOSIT_NOTE = ""
ADMIN_SHUTDOWN_NOTE = ""

# History Retention Limit: 2 hours (7200 seconds)
HISTORY_TTL_SECONDS = 2 * 60 * 60
CLEANUP_INTERVAL_SECONDS = 5 * 60

# In-memory Database & State Management
user_amounts = {}
user_states = {}
user_balances = {}
user_purchases = {}
user_deposits = {}
pending_deposits = {}
used_txids = set()
user_languages = {}
all_users = set()
temp_admin_data = {}

DEFAULT_PAYMENT_CONFIG = {
    "trc20": {
        "address": "TLvHfXADzmP8PBqoLWVBh6P7PrskMsGFKS",
        "min_deposit": 3.00
    },
    "bep20": {
        "address": "0x0d1EfB4513457Bc5f19B9066664cfaDeE4F27860",
        "min_deposit": 3.00
    }
}

payment_config = json.loads(json.dumps(DEFAULT_PAYMENT_CONFIG))


def is_dev(user_id):
    return int(user_id) in DEV_IDS


def is_admin(user_id):
    uid = int(user_id)
    return uid in ADMIN_IDS or uid in DEV_IDS


def is_deposit_disabled():
    with state_lock:
        return bool(DEPOSIT_DISABLED)


def is_admin_shutdown():
    with state_lock:
        return bool(ADMIN_SHUTDOWN_ENABLED)


def get_deposit_disabled_msg(lang_code="en"):
    with state_lock:
        note = (DEPOSIT_NOTE or "").strip()
    base = "⚠️ Deposit is currently disabled." if lang_code != "zh" else "⚠️ 用户充值目前已关闭。"
    note_lbl = "📝 Reason" if lang_code != "zh" else "📝 备注"
    return f"{base}\n{note_lbl}: {note}" if note else base


def get_admin_shutdown_msg(lang_code="en"):
    with state_lock:
        note = (ADMIN_SHUTDOWN_NOTE or "").strip()
    base = "⚠️ Admin panel is currently shut down." if lang_code != "zh" else "⚠️ 管理面板目前已关停。"
    note_lbl = "📝 Reason" if lang_code != "zh" else "📝 备注"
    return f"{base}\n{note_lbl}: {note}" if note else base


def get_admin_panel_text(user_id):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    return t["admin"]


def get_panel_deposit_control_text(user_id):
    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    with state_lock:
        dep_off = bool(DEPOSIT_DISABLED)
        shut_on = bool(ADMIN_SHUTDOWN_ENABLED)
        dep_note = (DEPOSIT_NOTE or "").strip()
        shut_note = (ADMIN_SHUTDOWN_NOTE or "").strip()

    if is_zh:
        return (
            f"🎛️ 面板与充值控制\n"
            f"──────────────────────\n"
            f"🛠️ 管理面板状态：{'🔴 已关停' if shut_on else '🟢 正常'}\n"
            f"📝 面板备注：{shut_note or '无'}\n"
            f"💳 用户充值状态：{'🔴 已关闭' if dep_off else '🟢 已开启'}\n"
            f"📝 充值备注：{dep_note or '无'}\n"
            f"──────────────────────\n"
            f"Dev IDs always bypass Admin Panel lock."
        )
    return (
        f"🎛️ Panel & Deposit Control\n"
        f"──────────────────────\n"
        f"🛠️ Admin Panel: {'🔴 DISABLED' if shut_on else '🟢 ENABLED'}\n"
        f"📝 Panel Note: {shut_note or 'None'}\n"
        f"💳 User Deposit: {'🔴 DISABLED' if dep_off else '🟢 ENABLED'}\n"
        f"📝 Deposit Note: {dep_note or 'None'}\n"
        f"──────────────────────\n"
        f"Dev IDs always bypass Admin Panel lock."
    )


def get_panel_deposit_control_keyboard(user_id):
    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    t = LANG[lang_code]
    with state_lock:
        dep_off = bool(DEPOSIT_DISABLED)
        shut_on = bool(ADMIN_SHUTDOWN_ENABLED)

    panel_btn = (
        ("🟢 开启管理面板" if shut_on else "🔴 关闭管理面板")
        if is_zh
        else ("🟢 Enable Admin Panel" if shut_on else "🔴 Disable Admin Panel")
    )
    panel_note_btn = "✏️ 编辑面板备注" if is_zh else "✏️ Edit Admin Panel Note"
    dep_btn = (
        ("🟢 开启用户充值" if dep_off else "🔴 关闭用户充值")
        if is_zh
        else ("🟢 Enable User Deposit" if dep_off else "🔴 Disable User Deposit")
    )
    dep_note_btn = "✏️ 编辑充值备注" if is_zh else "✏️ Edit User Deposit Note"

    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(panel_btn, callback_data="admin_toggle_shutdown"),
        types.InlineKeyboardButton(panel_note_btn, callback_data="admin_edit_shutdown_note"),
        types.InlineKeyboardButton(dep_btn, callback_data="admin_toggle_deposit"),
        types.InlineKeyboardButton(dep_note_btn, callback_data="admin_edit_deposit_note"),
        types.InlineKeyboardButton(t["back"], callback_data="admin_back"),
    )
    return markup


def get_payment_method_cfg(net_key):
    with state_lock:
        cfg = payment_config.get(net_key, {})
        default_cfg = DEFAULT_PAYMENT_CONFIG.get(net_key, {"address": "", "min_deposit": 3.00})
        addr = str(cfg.get("address") or default_cfg["address"]).strip()
        try:
            min_dep = round(float(cfg.get("min_deposit", default_cfg["min_deposit"])), 2)
        except Exception:
            min_dep = float(default_cfg["min_deposit"])
        return {"address": addr, "min_deposit": min_dep}


def get_global_min_deposit():
    trc = get_payment_method_cfg("trc20")["min_deposit"]
    bep = get_payment_method_cfg("bep20")["min_deposit"]
    return round(min(trc, bep), 2)


def submit_bg(fn, *args, **kwargs):
    try:
        bg_executor.submit(fn, *args, **kwargs)
    except Exception as e:
        print(f"Background task submit error: {e}")


def normalize_txid(raw_tx):
    if not raw_tx:
        return ""
    return " ".join(str(raw_tx).split()).strip().lower()


# ----------------- COUNTRY FLAG & CHINESE NAME HELPER -----------------
COUNTRY_ZH_NAMES = {
    "afghanistan": "阿富汗", "albania": "阿尔巴尼亚", "algeria": "阿尔及利亚", "andorra": "安道尔",
    "angola": "安哥拉", "argentina": "阿根廷", "armenia": "亚美尼亚", "australia": "澳大利亚",
    "austria": "奥地利", "azerbaijan": "阿塞拜疆", "bahamas": "巴哈马", "bahrain": "巴林",
    "bangladesh": "孟加拉国", "barbados": "巴巴多斯", "belarus": "白俄罗斯", "belgium": "比利时",
    "belize": "伯利兹", "benin": "贝宁", "bhutan": "不丹", "bolivia": "玻利维亚",
    "bosnia": "波斯尼亚", "botswana": "博茨瓦纳", "brazil": "巴西", "brunei": "文莱",
    "bulgaria": "保加利亚", "burkina faso": "布基纳法索", "burundi": "布隆迪", "cambodia": "柬埔寨",
    "cameroon": "喀麦隆", "canada": "加拿大", "chad": "乍得", "chile": "智利",
    "china": "中国", "colombia": "哥伦比亚", "congo": "刚果", "costa rica": "哥斯达黎加",
    "croatia": "克罗地亚", "cuba": "古巴", "cyprus": "塞浦路斯", "czech republic": "捷克",
    "czechia": "捷克", "denmark": "丹麦", "djibouti": "吉布提", "dominican republic": "多米尼加",
    "ecuador": "厄瓜多尔", "egypt": "埃及", "el salvador": "萨尔瓦多", "estonia": "爱沙尼亚",
    "ethiopia": "埃塞俄比亚", "fiji": "斐济", "finland": "芬兰", "france": "法国",
    "gabon": "加蓬", "gambia": "冈比亚", "georgia": "格鲁吉亚", "germany": "德国",
    "ghana": "加纳", "greece": "希腊", "guatemala": "危地马拉", "guinea": "几内亚",
    "haiti": "海地", "honduras": "洪都拉斯", "hong kong": "中国香港", "hungary": "匈牙利",
    "iceland": "冰岛", "india": "印度", "indonesia": "印度尼西亚", "iran": "伊朗",
    "iraq": "伊拉克", "ireland": "爱尔兰", "israel": "以色列", "italy": "意大利",
    "ivory coast": "科特迪瓦", "jamaica": "牙买加", "japan": "日本", "jordan": "约旦",
    "kazakhstan": "哈萨克斯坦", "kenya": "肯尼亚", "kuwait": "科威特", "kyrgyzstan": "吉尔吉斯斯坦",
    "laos": "老挝", "latvia": "拉脱维亚", "lebanon": "黎巴嫩", "liberia": "利比里亚",
    "libya": "利比亚", "lithuania": "立陶宛", "luxembourg": "卢森堡", "macau": "中国澳门",
    "madagascar": "马达加斯加", "malawi": "马拉维", "malaysia": "马来西亚", "maldives": "马尔代夫",
    "mali": "马里", "malta": "马耳他", "mauritania": "毛里塔尼亚", "mauritius": "毛里求斯",
    "mexico": "墨西哥", "moldova": "摩尔多瓦", "monaco": "摩纳哥", "mongolia": "蒙古",
    "montenegro": "黑山", "morocco": "摩洛哥", "mozambique": "莫桑比克", "myanmar": "缅甸",
    "burma": "缅甸", "namibia": "纳米比亚", "nepal": "尼泊尔", "netherlands": "荷兰",
    "new zealand": "新西兰", "nicaragua": "尼加拉瓜", "niger": "尼日尔", "nigeria": "尼日利亚",
    "north korea": "朝鲜", "north macedonia": "北马其顿", "norway": "挪威", "oman": "阿曼",
    "pakistan": "巴基斯坦", "palestine": "巴勒斯坦", "panama": "巴拿马", "papua new guinea": "巴布亚新几亚",
    "paraguay": "巴拉圭", "peru": "秘鲁", "philippines": "菲律宾", "poland": "波兰",
    "portugal": "葡萄牙", "puerto rico": "波多黎各", "qatar": "卡塔尔", "romania": "罗马尼亚",
    "russia": "俄罗斯", "rwanda": "卢旺达", "saudi arabia": "沙特阿拉伯", "senegal": "塞内加尔",
    "serbia": "塞尔维亚", "sierra leone": "塞拉利昂", "singapore": "新加坡", "slovakia": "斯洛伐克",
    "slovenia": "斯洛文尼亚", "somalia": "索马里", "south africa": "南非", "south korea": "韩国",
    "korea": "韩国", "south sudan": "南苏丹", "spain": "西班牙", "sri lanka": "斯里兰卡",
    "sudan": "苏丹", "sweden": "瑞典", "switzerland": "瑞士", "syria": "叙利亚",
    "taiwan": "中国台湾", "tajikistan": "塔吉克斯坦", "tanzania": "坦桑尼亚", "thailand": "泰国",
    "togo": "多哥", "trinidad and tobago": "特立尼达和多巴哥", "tunisia": "突尼斯", "turkey": "土耳其",
    "turkmenistan": "土库曼斯坦", "uganda": "乌干达", "ukraine": "乌克兰", "uae": "阿联酋",
    "united arab emirates": "阿联酋", "uk": "英国", "united kingdom": "英国",
    "usa": "美国", "united states": "美国", "uruguay": "乌拉圭", "uzbekistan": "乌兹别克斯坦",
    "venezuela": "委内瑞拉", "vietnam": "越南", "yemen": "也门", "zambia": "赞比亚",
    "zimbabwe": "津巴布韦"
}

COUNTRY_FLAGS_BY_NAME = {
    "afghanistan": "🇦🇫", "albania": "🇦🇱", "algeria": "🇩🇿", "andorra": "🇦🇩",
    "angola": "🇦🇴", "argentina": "🇦🇷", "armenia": "🇦🇲", "australia": "🇦🇺",
    "austria": "🇦🇹", "azerbaijan": "🇦🇿", "bahamas": "🇧🇸", "bahrain": "🇧🇭",
    "bangladesh": "🇧🇩", "barbados": "🇧🇧", "belarus": "🇧🇾", "belgium": "🇧🇪",
    "belize": "🇧🇿", "benin": "🇧🇯", "bhutan": "🇧🇹", "bolivia": "🇧🇴",
    "bosnia": "🇧🇦", "botswana": "🇧🇼", "brazil": "🇧🇷", "brunei": "🇧🇳",
    "bulgaria": "🇧🇬", "burkina faso": "🇧🇫", "burundi": "🇧🇮", "cambodia": "🇰🇭",
    "cameroon": "🇨🇲", "canada": "🇨🇦", "chad": "🇹🇩", "chile": "🇨🇱",
    "china": "🇨🇳", "colombia": "🇨🇴", "congo": "🇨🇬", "costa rica": "🇨🇷",
    "croatia": "🇭🇷", "cuba": "🇨🇺", "cyprus": "🇨🇾", "czech republic": "🇨🇿",
    "czechia": "🇨🇿", "denmark": "🇩🇰", "djibouti": "🇩🇯", "dominican republic": "🇩🇴",
    "ecuador": "🇪🇨", "egypt": "🇪🇬", "el salvador": "🇸🇻", "estonia": "🇪🇪",
    "ethiopia": "🇪🇹", "fiji": "🇫🇯", "finland": "🇫🇮", "france": "🇫🇷",
    "gabon": "🇬🇦", "gambia": "🇬🇲", "georgia": "🇬🇪", "germany": "🇩🇪",
    "ghana": "🇬🇭", "greece": "🇬🇷", "guatemala": "🇬🇹", "guinea": "🇬🇳",
    "haiti": "🇭🇹", "honduras": "🇭🇳", "hong kong": "🇭🇰", "hungary": "🇭🇺",
    "iceland": "🇮🇸", "india": "🇮🇳", "indonesia": "🇮🇩", "iran": "🇮🇷",
    "iraq": "🇮🇶", "ireland": "🇮🇪", "israel": "🇮🇱", "italy": "🇮🇹",
    "ivory coast": "🇨🇮", "jamaica": "🇯🇲", "japan": "🇯🇵", "jordan": "🇯🇴",
    "kazakhstan": "🇰🇿", "kenya": "🇰🇪", "kuwait": "🇰🇼", "kyrgyzstan": "🇰🇬",
    "laos": "🇱🇦", "latvia": "🇱🇻", "lebanon": "🇱🇧", "liberia": "🇱🇷",
    "libya": "🇱🇾", "lithuania": "🇱🇹", "luxembourg": "🇱🇺", "macau": "🇲🇴",
    "madagascar": "🇲🇬", "malawi": "🇲🇼", "malaysia": "🇲🇾", "maldives": "🇲🇻",
    "mali": "🇲🇱", "malta": "🇲🇹", "mauritania": "🇲🇷", "mauritius": "🇲🇺",
    "mexico": "🇲🇽", "moldova": "🇲🇩", "monaco": "🇲🇨", "mongolia": "🇲🇳",
    "montenegro": "🇲🇪", "morocco": "🇲🇦", "mozambique": "🇲🇿", "myanmar": "🇲🇲",
    "burma": "🇲🇲", "namibia": "🇳🇦", "nepal": "🇳🇵", "netherlands": "🇳🇱",
    "new zealand": "🇳🇿", "nicaragua": "🇳🇮", "niger": "🇳🇪", "nigeria": "🇳🇬",
    "north korea": "🇰🇵", "north macedonia": "🇲🇰", "norway": "🇳🇴", "oman": "🇴🇲",
    "pakistan": "🇵🇰", "palestine": "🇵🇸", "panama": "🇵🇦", "papua new guinea": "🇵🇬",
    "paraguay": "🇵🇾", "peru": "🇵🇪", "philippines": "🇵🇭", "poland": "🇵🇱",
    "portugal": "🇵🇹", "puerto rico": "🇵🇷", "qatar": "🇶🇦", "romania": "🇷🇴",
    "russia": "🇷🇺", "rwanda": "🇷🇼", "saudi arabia": "🇸🇦", "senegal": "🇸🇳",
    "serbia": "🇷🇸", "sierra leone": "🇸🇱", "singapore": "🇸🇬", "slovakia": "🇸🇰",
    "slovenia": "🇸🇮", "somalia": "🇸🇴", "south africa": "🇿🇦", "south korea": "🇰🇷",
    "korea": "🇰🇷", "south sudan": "🇸🇸", "spain": "🇪🇸", "sri lanka": "🇱🇰",
    "sudan": "🇸🇩", "sweden": "🇸🇪", "switzerland": "🇨🇭", "syria": "🇸🇾",
    "taiwan": "🇹🇼", "tajikistan": "🇹🇯", "tanzania": "🇹🇿", "thailand": "🇹🇭",
    "togo": "🇹🇬", "trinidad and tobago": "🇹🇹", "tunisia": "🇹🇳", "turkey": "🇹🇷",
    "turkmenistan": "🇹🇲", "uganda": "🇺🇬", "ukraine": "🇺🇦", "uae": "🇦🇪",
    "united arab emirates": "🇦🇪", "uk": "🇬🇧", "united kingdom": "🇬🇧",
    "usa": "🇺🇸", "united states": "🇺🇸", "uruguay": "🇺🇾", "uzbekistan": "🇺🇿",
    "venezuela": "🇻🇪", "vietnam": "🇻🇳", "yemen": "🇾🇪", "zambia": "🇿🇲",
    "zimbabwe": "🇿🇼"
}

COUNTRY_FLAGS_BY_CODE = {
    "+93": "🇦🇫", "+355": "🇦🇱", "+213": "🇩🇿", "+376": "🇦🇩", "+244": "🇦🇴",
    "+54": "🇦🇷", "+374": "🇦🇲", "+61": "🇦🇺", "+43": "🇦🇹", "+994": "🇦🇿",
    "+973": "🇧🇭", "+880": "🇧🇩", "+375": "🇧🇾", "+32": "🇧🇪", "+501": "🇧🇿",
    "+229": "🇧🇯", "+975": "🇧🇹", "+591": "🇧🇴", "+387": "🇧🇦", "+267": "🇧🇼",
    "+55": "🇧🇷", "+673": "🇧🇳", "+359": "🇧🇬", "+226": "🇧🇫", "+257": "🇧🇮",
    "+855": "🇰🇭", "+237": "🇨🇲", "+235": "🇹🇩", "+56": "🇨🇱", "+86": "🇨🇳",
    "+57": "🇨🇴", "+506": "🇨🇷", "+385": "🇭🇷", "+53": "🇨🇺", "+357": "🇨🇾",
    "+420": "🇨🇿", "+45": "🇩🇰", "+253": "🇩🇯", "+593": "🇪🇨", "+20": "🇪🇬",
    "+503": "🇸🇻", "+372": "🇪🇪", "+251": "🇪🇹", "+679": "🇫🇯", "+358": "🇫🇮",
    "+33": "🇫🇷", "+241": "🇬🇦", "+220": "🇬🇲", "+995": "🇬🇪", "+49": "🇩🇪",
    "+233": "🇬🇭", "+30": "🇬🇷", "+502": "🇬🇹", "+224": "🇬🇳", "+509": "🇭🇹",
    "+504": "🇭🇳", "+852": "🇭🇰", "+36": "🇭🇺", "+354": "🇮🇸", "+91": "🇮🇳",
    "+62": "🇮🇩", "+98": "🇮🇷", "+964": "🇮🇶", "+353": "🇮🇪", "+972": "🇮🇱",
    "+39": "🇮🇹", "+225": "🇨🇮", "+81": "🇯🇵", "+962": "🇯🇴", "+7": "🇷🇺",
    "+254": "🇰🇪", "+965": "🇰🇼", "+996": "🇰🇬", "+856": "🇱🇦", "+371": "🇱🇻",
    "+961": "🇱🇧", "+231": "🇱🇷", "+218": "🇱🇾", "+370": "🇱🇹", "+352": "🇱🇺",
    "+853": "🇲🇴", "+261": "🇲🇬", "+265": "🇲🇼", "+60": "🇲🇾", "+960": "🇲🇻",
    "+223": "🇲🇱", "+356": "🇲🇹", "+222": "🇲🇷", "+230": "🇲🇺", "+52": "🇲🇽",
    "+373": "🇲🇩", "+377": "🇲🇨", "+976": "🇲🇳", "+382": "🇲🇪", "+212": "🇲🇦",
    "+258": "🇲🇿", "+95": "🇲🇲", "+264": "🇳🇦", "+977": "🇳🇵", "+31": "🇳🇱",
    "+64": "🇳🇿", "+505": "🇳🇮", "+227": "🇳🇪", "+234": "🇳🇬", "+850": "🇰🇵",
    "+389": "🇲🇰", "+47": "🇳🇴", "+968": "🇴🇲", "+92": "🇵🇰", "+970": "🇵🇸",
    "+507": "🇵🇦", "+675": "🇵🇬", "+595": "🇵🇾", "+51": "🇵🇪", "+63": "🇵🇭",
    "+48": "🇵🇱", "+351": "🇵🇹", "+974": "🇶🇦", "+40": "🇷🇴", "+250": "🇷🇼",
    "+966": "🇸🇦", "+221": "🇸🇳", "+381": "🇷🇸", "+232": "🇸🇱", "+65": "🇸🇬",
    "+421": "🇸🇰", "+386": "🇸🇮", "+252": "🇸🇴", "+27": "🇿🇦", "+82": "🇰🇷",
    "+211": "🇸🇸", "+34": "🇪🇸", "+94": "🇱🇰", "+249": "🇸🇩", "+46": "🇸🇪",
    "+41": "🇨🇭", "+963": "🇸🇾", "+886": "🇹🇼", "+992": "🇹🇯", "+255": "🇹🇿",
    "+66": "🇹🇭", "+228": "🇹🇬", "+216": "🇹🇳", "+90": "🇹🇷", "+993": "🇹🇲",
    "+256": "🇺🇬", "+380": "🇺🇦", "+971": "🇦🇪", "+44": "🇬🇧", "+1": "🇺🇸",
    "+598": "🇺🇾", "+998": "🇺🇿", "+58": "🇻🇪", "+84": "🇻🇳", "+967": "🇾🇪",
    "+260": "🇿🇲", "+263": "🇿🇼"
}


def strip_leading_flag(text):
    s = str(text).strip()
    if len(s) >= 2 and 0x1F1E6 <= ord(s[0]) <= 0x1F1FF and 0x1F1E6 <= ord(s[1]) <= 0x1F1FF:
        return s[2:].strip()
    return s


def format_country_display_name(country_key, raw_name, lang_code="en"):
    clean_en = strip_leading_flag(country_key)
    clean_raw = strip_leading_flag(raw_name if raw_name else country_key)
    if lang_code == "zh":
        if clean_raw and any('\u4e00' <= ch <= '\u9fff' for ch in clean_raw):
            return clean_raw
        key_lower = clean_en.lower()
        if key_lower in COUNTRY_ZH_NAMES:
            return COUNTRY_ZH_NAMES[key_lower]
        for k, zh_val in COUNTRY_ZH_NAMES.items():
            if k in key_lower:
                return zh_val
        raw_lower = clean_raw.lower()
        if raw_lower in COUNTRY_ZH_NAMES:
            return COUNTRY_ZH_NAMES[raw_lower]
        for k, zh_val in COUNTRY_ZH_NAMES.items():
            if k in raw_lower:
                return zh_val
        return clean_raw
    else:
        if clean_raw:
            return clean_raw[0].upper() + clean_raw[1:]
        return clean_en


def get_country_flag(country_name, country_code=""):
    clean_name = strip_leading_flag(country_name).lower()
    if clean_name in COUNTRY_FLAGS_BY_NAME:
        return COUNTRY_FLAGS_BY_NAME[clean_name]
    for key, flg in COUNTRY_FLAGS_BY_NAME.items():
        if key in clean_name:
            return flg
    code_clean = str(country_code).strip()
    if not code_clean.startswith("+") and code_clean:
        code_clean = "+" + code_clean
    if code_clean in COUNTRY_FLAGS_BY_CODE:
        return COUNTRY_FLAGS_BY_CODE[code_clean]
    return "🌐"


# ----------------- COUNTRY CODE & NAME SEARCH HELPER -----------------
def _normalize_dial_code(raw_code):
    s = str(raw_code or "").strip()
    digits = "".join(ch for ch in s if ch.isdigit())
    return f"+{digits}" if digits else ""


def is_country_search_query(raw_text):
    if not raw_text:
        return False
    s = raw_text.strip()
    if not s or s.startswith("/"):
        return False
    if s.startswith("+"):
        digits = "".join(ch for ch in s[1:] if ch.isdigit())
        return len(digits) >= 1
    if s.isdigit():
        return len(s) >= 1
    clean_s = strip_leading_flag(s).lower()
    if len(clean_s) >= 2:
        with state_lock:
            items_snapshot = list(product_inventory.get("Countries", {}).get("items", {}).items())
        for country_key, data in items_snapshot:
            names = data.get("names", {}) or {}
            candidates = [
                strip_leading_flag(country_key).lower(),
                strip_leading_flag(names.get("en", "")).lower(),
                strip_leading_flag(names.get("zh", "")).lower(),
            ]
            if any(clean_s in c or c in clean_s for c in candidates if c):
                return True
        if clean_s in COUNTRY_ZH_NAMES or any(clean_s in k for k in COUNTRY_ZH_NAMES):
            return True
    return False


def search_countries_by_query(raw_text, lang_code="en"):
    s = (raw_text or "").strip()
    s_lower = strip_leading_flag(s).lower()
    query_dial = _normalize_dial_code(s) if (s.startswith("+") or s.isdigit()) else ""

    with state_lock:
        items_snapshot = list(product_inventory.get("Countries", {}).get("items", {}).items())

    exact_matches = []
    partial_matches = []

    for country_key, data in items_snapshot:
        c_code = str(data.get("code", "") or "").strip()
        c_dial = _normalize_dial_code(c_code)
        price = float(data.get("price", 1.00))
        names = data.get("names", {}) or {}
        en_name = strip_leading_flag(names.get("en", country_key)).lower()
        zh_name = strip_leading_flag(names.get("zh", "")).lower()
        key_name = strip_leading_flag(country_key).lower()
        mapped_zh = COUNTRY_ZH_NAMES.get(key_name, "").lower()

        zip_stock_count = sum(len(zf.get("extracted_files", [])) for zf in (data.get("zip_files") or []))
        total_stock = len(data.get("accounts") or []) + zip_stock_count

        entry = {
            "country_key": country_key,
            "code": c_code,
            "price": price,
            "stock": total_stock,
            "flag": get_country_flag(country_key, c_code),
            "display_name": format_country_display_name(country_key, names.get(lang_code, country_key), lang_code),
        }

        if query_dial:
            if c_dial == query_dial:
                exact_matches.append(entry)
            elif c_dial.startswith(query_dial):
                partial_matches.append(entry)
        else:
            all_names = [n for n in [key_name, en_name, zh_name, mapped_zh] if n]
            if any(s_lower == n for n in all_names):
                exact_matches.append(entry)
            elif any(s_lower in n for n in all_names):
                partial_matches.append(entry)

    return exact_matches if exact_matches else partial_matches


def send_country_search_results(chat_id, user_id, query_text):
    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    t = LANG[lang_code]
    clean_q = query_text.strip()
    matches = search_countries_by_query(clean_q, lang_code)

    if is_zh:
        header = (
            f"🔍 搜索结果：<code>{clean_q}</code>\n"
            f"──────────────────────\n"
            f"💡 <i>大批量采购前请先小额测试下单。</i>"
        )
    else:
        header = (
            f"🔍 Search: <code>{clean_q}</code>\n"
            f"──────────────────────\n"
            f"💡 <i>If new to our shop, please test with a small order first.</i>"
        )

    if not matches:
        not_found_txt = (
            f"{header}\n\n❌ 未找到与 <code>{clean_q}</code> 匹配的国家或区号。"
            if is_zh
            else f"{header}\n\n❌ No country or code found matching <code>{clean_q}</code>."
        )
        send_colored_main_menu_back(chat_id, not_found_txt, user_id)
        return

    styles_cycle = ["success", "primary", "danger"]
    inline_keyboard = []
    for idx, m in enumerate(matches):
        btn_text = f"{m['flag']} {m['code']} {m['display_name']}  •  ${m['price']:.2f}  |  📦 {m['stock']}"
        inline_keyboard.append([{
            "text": btn_text,
            "callback_data": f"select_country_{m['country_key']}",
            "style": styles_cycle[idx % len(styles_cycle)]
        }])

    inline_keyboard.append([
        {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
    ])

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": header,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Search result colored keyboard warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=1)
    for m in matches:
        btn_text = f"{m['flag']} {m['code']} {m['display_name']}  •  ${m['price']:.2f}  |  📦 {m['stock']}"
        markup.add(types.InlineKeyboardButton(btn_text, callback_data=f"select_country_{m['country_key']}"))
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    bot.send_message(chat_id, header, parse_mode="HTML", reply_markup=markup)


# ----------------- FLASK WEB SERVER & ASYNC WEBHOOK WORKER -----------------
app = Flask(__name__)


def _webhook_worker():
    while True:
        json_string = update_queue.get()
        try:
            update = telebot.types.Update.de_json(json_string)
            bot.process_new_updates([update])
        except Exception as e:
            print(f"Webhook worker error: {e}")
        finally:
            update_queue.task_done()


threading.Thread(target=_webhook_worker, daemon=True).start()


@app.route('/')
def home():
    return "Telegram Bot is Running via Webhook!"


@app.route(f'/{TOKEN}', methods=['POST'])
def webhook():
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        try:
            update_queue.put_nowait(json_string)
        except queue.Full:
            submit_bg(lambda raw=json_string: bot.process_new_updates([telebot.types.Update.de_json(raw)]))
        return '', 200
    return '', 403


@app.route('/<path:subpath>', methods=['POST', 'GET'])
def handle_stale_webhook(subpath):
    if subpath.startswith("8908618066"):
        return "Ignored stale webhook", 200
    return "Not Found", 404


# --------------------------------------------------------------------------

DEFAULT_DATABASE = {
    "support_admin": "@longzu01",
    "payment_config": json.loads(json.dumps(DEFAULT_PAYMENT_CONFIG)),
    "product_inventory": {
        "Countries": {
            "type": "countries",
            "items": {
                "Bangladesh": {
                    "code": "+880",
                    "price": 1.50,
                    "names": {"en": "Bangladesh", "zh": "孟加拉国"},
                    "accounts": [], "zip_files": []
                },
                "India": {
                    "code": "+91",
                    "price": 1.20,
                    "names": {"en": "India", "zh": "印度"},
                    "accounts": [], "zip_files": []
                },
                "Usa": {
                    "code": "+1",
                    "price": 3.00,
                    "names": {"en": "USA", "zh": "美国"},
                    "accounts": [], "zip_files": []
                },
                "Brazil": {
                    "code": "+55",
                    "price": 2.00,
                    "names": {"en": "Brazil", "zh": "巴西"},
                    "accounts": [], "zip_files": []
                },
                "Pakistan": {
                    "code": "+92",
                    "price": 1.50,
                    "names": {"en": "Pakistan", "zh": "巴基斯坦"},
                    "accounts": [], "zip_files": []
                },
                "Indonesia": {
                    "code": "+62",
                    "price": 2.20,
                    "names": {"en": "Indonesia", "zh": "印度尼西亚"},
                    "accounts": [], "zip_files": []
                }
            }
        }
    }
}

product_inventory = DEFAULT_DATABASE["product_inventory"]


# ----------------- FIREBASE HELPER FUNCTIONS -----------------
def fb_get(path):
    try:
        response = http_session.get(f"{FIREBASE_URL}/{path}.json", timeout=10)
        if response.status_code == 200:
            return response.json()
    except Exception as e:
        print(f"Firebase GET Error ({path}): {e}")
    return None


def fb_put(path, data):
    try:
        response = http_session.put(f"{FIREBASE_URL}/{path}.json", json=data, timeout=15)
        if response.status_code != 200:
            print(f"Firebase PUT Failed ({path}): {response.status_code} - {response.text}")
        return response.status_code == 200
    except Exception as e:
        print(f"Firebase PUT Error ({path}): {e}")
    return False


def fb_delete(path):
    try:
        response = http_session.delete(f"{FIREBASE_URL}/{path}.json", timeout=10)
        return response.status_code == 200
    except Exception as e:
        print(f"Firebase DELETE Error ({path}): {e}")
    return False


def save_bot_flags(updated_by=None):
    with state_lock:
        payload = {
            "deposit_disabled": bool(DEPOSIT_DISABLED),
            "deposit_note": DEPOSIT_NOTE,
            "admin_shutdown": bool(ADMIN_SHUTDOWN_ENABLED),
            "shutdown_note": ADMIN_SHUTDOWN_NOTE,
            "updated_by": updated_by,
            "updated_at": int(time.time()),
        }
    return fb_put("bot_flags", payload)


def _prune_records_older_than(records, cutoff_ts):
    if not isinstance(records, list):
        return [], False
    kept = []
    changed = False
    for item in records:
        if isinstance(item, dict):
            ts = item.get("timestamp")
            if ts is not None:
                try:
                    if float(ts) < cutoff_ts:
                        changed = True
                        continue
                except Exception:
                    pass
        kept.append(item)
    return kept, changed


def cleanup_old_histories(max_age_seconds=HISTORY_TTL_SECONDS):
    cutoff_ts = time.time() - max_age_seconds
    impacted_users = set()

    with state_lock:
        for uid in list(user_purchases.keys()):
            pruned, changed = _prune_records_older_than(user_purchases.get(uid, []), cutoff_ts)
            if changed:
                user_purchases[uid] = pruned
                impacted_users.add(int(uid))

        for uid in list(user_deposits.keys()):
            pruned, changed = _prune_records_older_than(user_deposits.get(uid, []), cutoff_ts)
            if changed:
                user_deposits[uid] = pruned
                impacted_users.add(int(uid))

    for uid in impacted_users:
        with state_lock:
            pur_copy = list(user_purchases.get(uid, []))
            dep_copy = list(user_deposits.get(uid, []))
        fb_put(f"user_purchases/{uid}", pur_copy)
        fb_put(f"user_deposits/{uid}", dep_copy)
        time.sleep(0.05)

    if impacted_users:
        print(f"[History Cleanup] Pruned >2h history for {len(impacted_users)} user(s).")
    return len(impacted_users)


def start_history_cleanup_scheduler():
    def _worker():
        while True:
            time.sleep(CLEANUP_INTERVAL_SECONDS)
            try:
                cleanup_old_histories()
            except Exception as e:
                print(f"[History Cleanup Error]: {e}")

    threading.Thread(target=_worker, daemon=True).start()


def load_data_from_firebase():
    global user_balances, user_purchases, user_deposits, user_languages, all_users
    global product_inventory, support_admin_username, pending_deposits, used_txids, payment_config
    global DEPOSIT_DISABLED, ADMIN_SHUTDOWN_ENABLED, DEPOSIT_NOTE, ADMIN_SHUTDOWN_NOTE

    with state_lock:
        flags = fb_get("bot_flags")
        if isinstance(flags, dict):
            if "deposit_disabled" in flags:
                DEPOSIT_DISABLED = bool(flags["deposit_disabled"])
            if "admin_shutdown" in flags:
                ADMIN_SHUTDOWN_ENABLED = bool(flags["admin_shutdown"])
            DEPOSIT_NOTE = str(flags.get("deposit_note") or "")
            ADMIN_SHUTDOWN_NOTE = str(flags.get("shutdown_note") or "")

        b = fb_get("user_balances")
        if b and isinstance(b, dict):
            user_balances = {int(k): float(v) for k, v in b.items() if v is not None}

        p = fb_get("user_purchases")
        if p and isinstance(p, dict):
            user_purchases = {int(k): v for k, v in p.items() if v is not None}

        d = fb_get("user_deposits")
        if d and isinstance(d, dict):
            user_deposits = {int(k): v for k, v in d.items() if v is not None}

        l = fb_get("user_languages")
        if l and isinstance(l, dict):
            user_languages = {int(k): v for k, v in l.items() if v is not None}

        u = fb_get("all_users")
        if u and isinstance(u, dict):
            all_users = set(int(k) for k, v in u.items() if v)

        pd = fb_get("pending_deposits")
        if pd and isinstance(pd, dict):
            pending_deposits = pd

        tx = fb_get("used_txids")
        if tx and isinstance(tx, list):
            used_txids = set(normalize_txid(x) for x in tx if normalize_txid(x))
        elif tx and isinstance(tx, dict):
            used_txids = set(normalize_txid(k) for k in tx.keys() if normalize_txid(k))

        pcfg = fb_get("payment_config")
        merged_cfg = json.loads(json.dumps(DEFAULT_PAYMENT_CONFIG))
        if pcfg and isinstance(pcfg, dict):
            for net_k in ("trc20", "bep20"):
                if isinstance(pcfg.get(net_k), dict):
                    if pcfg[net_k].get("address"):
                        merged_cfg[net_k]["address"] = str(pcfg[net_k]["address"]).strip()
                    if pcfg[net_k].get("min_deposit") is not None:
                        try:
                            val = float(pcfg[net_k]["min_deposit"])
                            if val >= 0:
                                merged_cfg[net_k]["min_deposit"] = round(val, 2)
                        except Exception:
                            pass
        payment_config = merged_cfg

        inv = fb_get("product_inventory")
        if inv and isinstance(inv, dict):
            if "Countries" in inv and "items" in inv["Countries"]:
                for c_key, c_val in inv["Countries"]["items"].items():
                    if "names" not in c_val or not isinstance(c_val["names"], dict):
                        c_val["names"] = {
                            "en": format_country_display_name(c_key, c_key, "en"),
                            "zh": format_country_display_name(c_key, c_key, "zh")
                        }
                    else:
                        c_val["names"].setdefault("en", format_country_display_name(c_key, c_key, "en"))
                        c_val["names"]["zh"] = format_country_display_name(
                            c_key, c_val["names"].get("zh", c_key), "zh"
                        )
                    if "accounts" not in c_val or c_val["accounts"] is None:
                        c_val["accounts"] = []
                    if "zip_files" not in c_val or c_val["zip_files"] is None:
                        c_val["zip_files"] = []
                    else:
                        for zf in c_val["zip_files"]:
                            if "extracted_files" not in zf or zf["extracted_files"] is None:
                                zf["extracted_files"] = []
            product_inventory = inv

        sup = fb_get("support_admin_username")
        if sup:
            support_admin_username = sup

    cleanup_old_histories()


def ensure_user_registered(user_id):
    is_new = False
    with state_lock:
        if user_id not in all_users:
            all_users.add(user_id)
            is_new = True
        if user_id not in user_balances:
            user_balances[user_id] = 0.00
        if user_id not in user_purchases:
            user_purchases[user_id] = []
        if user_id not in user_deposits:
            user_deposits[user_id] = []
    if is_new:
        submit_bg(save_user_data, user_id)


def save_user_data(user_id):
    with state_lock:
        bal = user_balances.get(user_id, 0.0)
        pur = list(user_purchases.get(user_id, []))
        dep = list(user_deposits.get(user_id, []))
        lang = user_languages.get(user_id, "en")
    fb_put(f"user_balances/{user_id}", bal)
    fb_put(f"user_purchases/{user_id}", pur)
    fb_put(f"user_deposits/{user_id}", dep)
    fb_put(f"user_languages/{user_id}", lang)
    fb_put(f"all_users/{user_id}", True)


def save_inventory():
    with state_lock:
        inv_snapshot = json.loads(json.dumps(product_inventory))
    return fb_put("product_inventory", inv_snapshot)


def save_support():
    with state_lock:
        sup = support_admin_username
    fb_put("support_admin_username", sup)


def save_payment_config():
    with state_lock:
        cfg_snapshot = json.loads(json.dumps(payment_config))
    return fb_put("payment_config", cfg_snapshot)


def save_pending_deposit(dep_id, data):
    fb_put(f"pending_deposits/{dep_id}", data)


def remove_pending_deposit(dep_id):
    fb_delete(f"pending_deposits/{dep_id}")


def save_used_txids():
    with state_lock:
        tx_list = sorted(list(used_txids))
    if not fb_put("used_txids", tx_list):
        print("Warning: Failed to sync used_txids to Firebase")


print("Initializing & Loading data from Firebase...")
load_data_from_firebase()
start_history_cleanup_scheduler()


def setup_bot_startup():
    try:
        commands = [
            telebot.types.BotCommand("/start", "Re-start Bot & Open Menu"),
            telebot.types.BotCommand("/stock", "View Available Products & Stock")
        ]
        bot.set_my_commands(commands)
        if WEBHOOK_BASE_URL:
            clean_base_url = WEBHOOK_BASE_URL.rstrip("/")
            current_webhook = bot.get_webhook_info().url
            target_webhook = f"{clean_base_url}/{TOKEN}"
            if current_webhook != target_webhook:
                bot.set_webhook(url=target_webhook)
                print(f"Webhook set to: {target_webhook}")
    except Exception as e:
        print(f"Startup webhook/command setup warning: {e}")


submit_bg(setup_bot_startup)
# ----------------- END FIREBASE & STARTUP HELPERS -----------------


LANG = {
    "en": {
        "welcome": (
            "╔══════════════════════╗\n"
            "   ✨ <b>@Session_Tdata_ShopBot</b>\n"
            "╚══════════════════════╝\n\n"
            "💎 <i>Your trusted marketplace for Telegram Accounts (Session+Json/TData).</i>\n\n"
            "📦 <b>AVAILABLE SERVICES</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔹 <b>Format:</b> Session+Json / TData\n"
            "🔹 <b>Scale:</b> Wholesale &amp; Retail\n"
            "🔹 <b>Speed:</b> Instant Automated Delivery\n"
            "🔹 <b>System:</b> Auto Balance &amp; Order Flow\n\n"
            "📖 <b>QUICK GUIDE</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ Send /start to open the main menu.\n"
            "2️⃣ Recharge your wallet balance.\n"
            "3️⃣ Browse countries &amp; live stock.\n"
            "4️⃣ Buy &amp; receive files immediately.\n\n"
            "⚠️ <b>IMPORTANT NOTICE</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔸 <i>Test with a small order before bulk buying.</i>\n"
            "🔸 <i>Verify your order right after delivery.</i>\n"
            "🔸 <i>Report any issue to support promptly.</i>\n\n"
            "👨‍💻 <b>Support:</b> {support_user}\n"
            "📊 <b>Live Stock:</b> Use /stock anytime\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🚀 <i>Thank you for choosing <b>@Session_Tdata_ShopBot</b>!</i>\n"
            "💙 <i>Wishing you smooth &amp; profitable business!</i>"
        ),
        "products": (
            "✨ <b>AVAILABLE COUNTRIES &amp; STOCK</b> ✨\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🌍 Select a country below or type a country code (e.g. <code>+95</code>) to search:"
        ),
        "account": (
            "╔══════════════════════╗\n"
            "   👤 <b>PERSONAL CENTER</b>\n"
            "╚══════════════════════╝\n\n"
            "🆔 <b>User ID:</b> <code>{user_id}</code>\n"
            "👤 <b>Username:</b> {username}\n"
            "💰 <b>Balance:</b> <code>${balance:.2f}</code>\n"
            "📦 <b>Purchased:</b> <code>{purchased_total}</code> pcs\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <i>Manage your balance &amp; orders below:</i>"
        ),
        "deposit": (
            "╔══════════════════════╗\n"
            "   💰 <b>RECHARGE BALANCE</b>\n"
            "╚══════════════════════╝\n\n"
            "✅ <i>Please make sure to pay the exact amount shown on your invoice.</i>\n\n"
            "💳 <b>Available Payment Methods:</b>\n"
            "• 🔗 <b>USDT (TRC20)</b> — Min <code>${trc_min:.2f}</code>\n"
            "• 🔗 <b>USDT (BEP20)</b> — Min <code>${bep_min:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>Select your recharge amount below, then choose a payment network:</i>"
        ),
        "support": "👉 {support_user}",
        "rules": (
            "╔══════════════════════╗\n"
            "   ⚠️ <b>PLATFORM RULES &amp; NOTICE</b>\n"
            "╚══════════════════════╝\n\n"
            "📌 <b>Terms &amp; Guidelines</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <b>Quality Checked:</b> All digital products are verified before delivery.\n"
            "2️⃣ <b>Instant Check:</b> Please verify your account immediately after purchase.\n"
            "3️⃣ <b>No Refunds:</b> Deposits are non-refundable once credited to your balance.\n"
            "4️⃣ <b>Exact Payment:</b> Always send the exact USDT amount on the selected network.\n"
            "5️⃣ <b>24/7 Support:</b> For any issues, contact {support_user}\n\n"
            "🛡️ <b>PRECAUTIONS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔸 <i>Only lawful digital items.</i>\n"
            "🔸 <i>Obey local laws &amp; platform terms.</i>\n"
            "🔸 <i>Download zip immediately after purchase.</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <i>Thank you for following our community rules!</i>"
        ),
        "language": "🌐 Language switched to English!",
        "admin": "🛠️ Welcome to Admin Panel\n\nChoose an option below:",
        "menu_products": "🛒 Products",
        "menu_account": "👤 Personal Center",
        "menu_deposit": "🪙 Recharge",
        "menu_support": "📞 Contact Customer Service",
        "menu_lang": "🌐 Language",
        "menu_rules": "⚠️ Rules",
        "menu_admin": "🛠️ Admin Panel",
        "select_qty": "🔢 Select Quantity:\n\nChoose how many items you want to buy:",
        "select_country": "🌍 Select a country & phone code:",
        "back": "< Back",
        "main_menu": "< Main Menu",
        "other_amt": "✏️ Other Amount",
        "other_qty": "✏️ Other Quantity",
        "cancel": "< Cancel",
        "stock": "Stock",
        "price": "Price",
        "purchase_success": "✅ Purchase Successful!",
        "insufficient_stock": (
            "╔══════════════════════╗\n"
            "   ⚠️ <b>INSUFFICIENT STOCK</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>Available Stock:</b> <code>{stock}</code> pcs\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "😔 <i>Sorry, this country is currently out of stock or has fewer items than requested.</i>\n\n"
            "💡 <i>Please select another country or contact support for restock updates.</i>"
        ),
        "insufficient_balance": (
            "╔══════════════════════╗\n"
            "   💳 <b>INSUFFICIENT BALANCE</b>\n"
            "╚══════════════════════╝\n\n"
            "💵 <b>Required Amount:</b> <code>${required:.2f}</code>\n"
            "💰 <b>Current Balance:</b> <code>${balance:.2f}</code>\n"
            "📉 <b>Shortage:</b> <code>${shortage:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <i>Please recharge your wallet to complete this order.</i>"
        ),
        "deposit_select_amt": (
            "╔══════════════════════╗\n"
            "   ✏️ <b>CUSTOM RECHARGE</b>\n"
            "╚══════════════════════╝\n\n"
            "💵 <b>Minimum Deposit:</b> <code>${min_limit:.2f} USDT</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>Enter your desired deposit amount (e.g., 3, 15, 25):</i>"
        ),
        "min_network": "❌ Minimum deposit for this network is ${min_limit:.2f}!",
        "min_deposit_err": "❌ Minimum deposit amount is ${min_limit:.2f}. Please enter again:",
        "invalid_amount": "❌ Invalid amount. Please enter a valid number (e.g., 3 or 10):",
        "selected_amount_pay": (
            "╔══════════════════════╗\n"
            "   💳 <b>SELECT PAYMENT METHOD</b>\n"
            "╚══════════════════════╝\n\n"
            "💰 <b>Selected Amount:</b> <code>${amount:.2f} USDT</code>\n"
            "⚡ <b>Verification:</b> Fast Manual/Admin Review\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>Please select your preferred payment network:</i>"
        ),
        "pay_trc20": "💵 USDT (TRC20)  •  Min ${trc_min:.2f}",
        "pay_bep20": "💵 USDT (BEP20)  •  Min ${bep_min:.2f}",
        "send_txid_btn": "📤 Send Order Id / TxID",
        "txid_prompt": (
            "╔══════════════════════╗\n"
            "   📤 <b>PAYMENT VERIFICATION</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>Order ID:</b> <code>{order_id}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✍️ <i>Please send your payment <b>Transaction ID (TxID)</b> or <b>Payment Screenshot</b> now:</i>"
        ),
        "proof_sent": (
            "╔══════════════════════╗\n"
            "   ✅ <b>PROOF SUBMITTED</b>\n"
            "╚══════════════════════╝\n\n"
            "📤 <i>Your payment proof / Order ID has been sent to the admin successfully.</i>\n"
            "⏳ <b>Status:</b> Pending Verification\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <i>Your balance will be credited once verified.</i>"
        ),
        "txid_used": (
            "╔══════════════════════╗\n"
            "   🚫 <b>DUPLICATE TxID / ORDER ID</b>\n"
            "╚══════════════════════╝\n\n"
            "❌ <i>This Transaction ID (TxID) or Order ID has already been used!</i>\n"
            "🔒 <i>Each TxID / Order ID can only be used once.</i>"
        ),
        "country_detail": (
            "╔══════════════════════╗\n"
            "   {flag} <b>{name}</b> ({code})\n"
            "╚══════════════════════╝\n\n"
            "💎 <b>Format:</b> Session+Json / TData\n"
            "💰 <b>Unit Price:</b> <code>${price:.2f}</code>\n"
            "📦 <b>Available Stock:</b> <code>{stock}</code> pcs\n"
            "⚡ <b>Delivery:</b> Instant Automatic\n\n"
            "👇 Click below to select quantity:"
        ),
        "select_qty_btn": "🛒 Select Quantity",
        "qty_header": (
            "╔══════════════════════╗\n"
            "   🔢 <b>SELECT QUANTITY</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>Country:</b> {flag} <b>{name}</b>\n"
            "💰 <b>Unit Price:</b> <code>${price:.2f}</code>\n"
            "📦 <b>Available Stock:</b> <code>{stock}</code> pcs\n"
            "💳 <b>Your Balance:</b> <code>${balance:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>Choose how many items you want to buy:</i>"
        ),
        "enter_custom_qty": "🔢 Please enter the quantity you want to buy (e.g., 4, 15):",
        "invalid_qty_zero": "❌ Please enter a valid quantity greater than 0:",
        "invalid_qty_num": "❌ Invalid number! Please enter a valid integer (e.g., 2, 5):",
        "product_not_found": "❌ Product not found.",
        "deliver_zip_caption": (
            "╔══════════════════════╗\n"
            "   ✅ <b>PURCHASE SUCCESSFUL</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>Country:</b> {flag} <b>{name}</b>\n"
            "📦 <b>File:</b> <code>{file}</code>\n"
            "🔐 <b>2FA &amp; ZIP Password:</b> <code>{tfa}</code>\n"
            "💵 <b>Paid:</b> <code>${price:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💳 <b>Remaining Balance:</b> <code>${balance:.2f}</code>\n"
            "⚡ <i>Please download &amp; verify your file immediately.</i>"
        ),
        "deliver_acc_text": (
            "╔══════════════════════╗\n"
            "   ✅ <b>PURCHASE SUCCESSFUL</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>Country:</b> {flag} <b>{name}</b>\n"
            "📱 <b>Telegram Number:</b> <code>{num}</code>\n"
            "🔐 <b>2FA Code:</b> <code>{tfa}</code>\n"
            "💵 <b>Paid:</b> <code>${price:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💳 <b>Remaining Balance:</b> <code>${balance:.2f}</code>\n"
            "⚡ <i>Please log in &amp; verify your account immediately.</i>"
        ),
        "deliver_err": "❌ Error delivering item: {err}",
        "cancel_op": "❌ Current operation cancelled.",
        "dep_accepted_user": (
            "╔══════════════════════╗\n"
            "   ✅ <b>DEPOSIT ACCEPTED</b>\n"
            "╚══════════════════════╝\n\n"
            "💰 <b>Credited:</b> <code>+${amount:.2f} USDT</code>\n"
            "💳 <b>New Balance:</b> <code>${new_balance:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🎉 <i>Your deposit has been verified and credited to your account!</i>"
        ),
        "dep_rejected_user": (
            "╔══════════════════════╗\n"
            "   ❌ <b>DEPOSIT REJECTED</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>Order ID:</b> <code>{order_id}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "😔 <i>Sorry, your deposit request was rejected by admin.</i>\n"
            "💡 <i>Please contact support if you need assistance.</i>"
        ),
        "order_box": (
            "╔══════════════════════╗\n"
            "   🧾 <b>ORDER CREATED</b> • {currency}\n"
            "╚══════════════════════╝\n\n"
            "📤 <b>Send:</b> <code>{send_num}</code> USDT\n"
            "💰 <b>Credit:</b> <code>{credit}</code>\n"
            "📦 <b>Order:</b> <code>{order_id}</code>\n"
            "🌐 <b>Network:</b> <b>{network}</b>\n"
            "📍 <b>Address:</b> <code>{address}</code>\n"
            "🕒 <b>Created:</b> <code>{expires}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <i>Send exactly <b>{send_val}</b>, including all decimals. This amount was converted from <b>${amount:.2f}</b> at the Binance price when the order was created and ends in a unique identifier; <b>${amount:.2f}</b> is credited when it arrives.</i>\n\n"
            "🔗 <i>Send native assets/tokens on the <b>{network}</b> network only.</i>\n"
            "💎 <i>Your balance will be credited by admin once verified.</i>"
        )
    },
    "zh": {
        "welcome": (
            "╔══════════════════════╗\n"
            "   ✨ <b>@Session_Tdata_ShopBot</b>\n"
            "╚══════════════════════╝\n\n"
            "💎 <i>您值得信赖的账号交易中心（支持 Session+Json / TData 格式）。</i>\n\n"
            "📦 <b>核心服务</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔹 <b>账号格式：</b> Session+Json / TData\n"
            "🔹 <b>供货模式：</b> 批发与零售兼营\n"
            "🔹 <b>发货速度：</b> 全自动秒级发货\n"
            "🔹 <b>交易系统：</b> 自动余额与订单管理\n\n"
            "📖 <b>使用流程</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ 发送 /start 打开主菜单。\n"
            "2️⃣ 为您的钱包充值余额。\n"
            "3️⃣ 浏览国家列表与实时库存。\n"
            "4️⃣ 下单后立即获取对应文件。\n\n"
            "⚠️ <b>重要提醒</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔸 <i>大批量采购前请先小额测试下单。</i>\n"
            "🔸 <i>收货后请立即检查并验证账号。</i>\n"
            "🔸 <i>如遇问题请尽快联系客服处理。</i>\n\n"
            "👨‍💻 <b>官方客服：</b> {support_user}\n"
            "📊 <b>实时库存：</b> 随时发送 /stock 查看\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🚀 <i>感谢选择 <b>@Session_Tdata_ShopBot</b>！</i>\n"
            "💙 <i>祝您财源广进、生意兴隆！</i>"
        ),
        "products": (
            "✨ <b>可用国家与实时库存</b> ✨\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🌍 请点击下方国家，或直接输入国家区号（如 <code>+95</code>）进行搜索："
        ),
        "account": (
            "╔══════════════════════╗\n"
            "   👤 <b>个人中心 / 账户详情</b>\n"
            "╚══════════════════════╝\n\n"
            "🆔 <b>用户编号：</b> <code>{user_id}</code>\n"
            "👤 <b>用户名：</b> {username}\n"
            "💰 <b>当前余额：</b> <code>${balance:.2f}</code>\n"
            "📦 <b>已购数量：</b> <code>{purchased_total}</code> 件\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <i>在下方管理您的账户余额与订单：</i>"
        ),
        "deposit": (
            "╔══════════════════════╗\n"
            "   💰 <b>账户余额充值</b>\n"
            "╚══════════════════════╝\n\n"
            "✅ <i>请务必按照账单显示的准确金额进行支付。</i>\n\n"
            "💳 <b>可用支付方式：</b>\n"
            "• 🔗 <b>USDT (TRC20)</b> — 最低 <code>${trc_min:.2f}</code>\n"
            "• 🔗 <b>USDT (BEP20)</b> — 最低 <code>${bep_min:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>请在下方选择充值金额，然后选择支付网络：</i>"
        ),
        "support": "👉 {support_user}",
        "rules": (
            "╔══════════════════════╗\n"
            "   ⚠️ <b>平台规则与使用须知</b>\n"
            "╚══════════════════════╝\n\n"
            "📌 <b>服务条款与规范</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <b>严格检测：</b> 所有数字商品在发货前均经过严格检测。\n"
            "2️⃣ <b>及时验证：</b> 购买后请立即检查并验证您的账户。\n"
            "3️⃣ <b>充值说明：</b> 充值金额一旦入账至您的余额，恕不退款。\n"
            "4️⃣ <b>准确转账：</b> 请务必在所选网络上转账准确的 USDT 金额。\n"
            "5️⃣ <b>全天客服：</b> 如有任何问题，请联系 {support_user}\n\n"
            "🛡️ <b>安全注意事项</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔸 <i>仅限合法数字商品。</i>\n"
            "🔸 <i>遵守当地法律及平台规范。</i>\n"
            "🔸 <i>购买后请立即下载压缩包。</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <i>感谢您遵守平台使用规范！</i>"
        ),
        "language": "🌐 语言已切换为中文！",
        "admin": "🛠️ 欢迎来到管理面板\n\n请在下方选择一个选项：",
        "menu_products": "🛒 商品中心",
        "menu_account": "👤 个人中心",
        "menu_deposit": "🪙 余额充值",
        "menu_support": "📞 联系客服",
        "menu_lang": "🌐 语言设置",
        "menu_rules": "⚠️ 平台规则",
        "menu_admin": "🛠️ 管理面板",
        "select_qty": "🔢 选择数量：\n\n请选择您要购买的数量：",
        "select_country": "🌍 选择国家及电话区号：",
        "back": "< 返回",
        "main_menu": "< 主菜单",
        "other_amt": "✏️ 其他金额",
        "other_qty": "✏️ 其他数量",
        "cancel": "< 取消",
        "stock": "库存",
        "price": "价格",
        "purchase_success": "✅ 购买成功！",
        "insufficient_stock": (
            "╔══════════════════════╗\n"
            "   ⚠️ <b>商品库存不足</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>当前可用库存：</b> <code>{stock}</code> 件\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "😔 <i>抱歉，该国家当前库存不足或少于您请求的数量。</i>\n\n"
            "💡 <i>请选择其他国家或联系客服了解补货时间。</i>"
        ),
        "insufficient_balance": (
            "╔══════════════════════╗\n"
            "   💳 <b>账户余额不足</b>\n"
            "╚══════════════════════╝\n\n"
            "💵 <b>订单所需金额：</b> <code>${required:.2f}</code>\n"
            "💰 <b>当前可用余额：</b> <code>${balance:.2f}</code>\n"
            "📉 <b>尚差金额：</b> <code>${shortage:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <i>请先充值余额后再完成购买。</i>"
        ),
        "balance_text": "剩余余额：",
        "deposit_select_amt": (
            "╔══════════════════════╗\n"
            "   ✏️ <b>自定义充值金额</b>\n"
            "╚══════════════════════╝\n\n"
            "💵 <b>最低充值：</b> <code>${min_limit:.2f} USDT</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>请输入您要充值的金额（例如：3、15、25）：</i>"
        ),
        "min_network": "❌ 该网络最低充值金额为 ${min_limit:.2f}！",
        "min_deposit_err": "❌ 最低充值金额为 ${min_limit:.2f}，请重新输入：",
        "invalid_amount": "❌ 金额无效，请输入有效的数字（例如：3 或 10）：",
        "selected_amount_pay": (
            "╔══════════════════════╗\n"
            "   💳 <b>选择支付方式</b>\n"
            "╚══════════════════════╝\n\n"
            "💰 <b>已选金额：</b> <code>${amount:.2f} USDT</code>\n"
            "⚡ <b>到账说明：</b> 管理员审核后即时入账\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>请选择您的首选付款网络：</i>"
        ),
        "pay_trc20": "💵 USDT (TRC20)  •  最低 ${trc_min:.2f}",
        "pay_bep20": "💵 USDT (BEP20)  •  最低 ${bep_min:.2f}",
        "send_txid_btn": "📤 提交订单号 / 交易哈希",
        "txid_prompt": (
            "╔══════════════════════╗\n"
            "   📤 <b>提交付款凭证</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>订单编号：</b> <code>{order_id}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✍️ <i>请发送您的付款<b>交易哈希 / 单号</b>或<b>付款截图</b>：</i>"
        ),
        "proof_sent": (
            "╔══════════════════════╗\n"
            "   ✅ <b>凭证已提交</b>\n"
            "╚══════════════════════╝\n\n"
            "📤 <i>您的付款凭证 / 订单号已成功发送给管理员。</i>\n"
            "⏳ <b>状态：</b> 等待审核验证\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <i>验证通过后余额将立即为您入账。</i>"
        ),
        "txid_used": (
            "╔══════════════════════╗\n"
            "   🚫 <b>重复的交易单号 / 订单号</b>\n"
            "╚══════════════════════╝\n\n"
            "❌ <i>此交易单号或订单号已被使用！</i>\n"
            "🔒 <i>每个单号仅限使用一次。</i>"
        ),
        "country_detail": (
            "╔══════════════════════╗\n"
            "   {flag} <b>{name}</b> ({code})\n"
            "╚══════════════════════╝\n\n"
            "💎 <b>格式：</b> Session+Json / TData\n"
            "💰 <b>单价：</b> <code>${price:.2f}</code>\n"
            "📦 <b>可用库存：</b> <code>{stock}</code> 件\n"
            "⚡ <b>发货方式：</b> 自动秒发\n\n"
            "👇 请点击下方按钮选择购买数量："
        ),
        "select_qty_btn": "🛒 选择数量",
        "qty_header": (
            "╔══════════════════════╗\n"
            "   🔢 <b>选择购买数量</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>国家：</b> {flag} <b>{name}</b>\n"
            "💰 <b>单价：</b> <code>${price:.2f}</code>\n"
            "📦 <b>可用库存：</b> <code>{stock}</code> 件\n"
            "💳 <b>当前余额：</b> <code>${balance:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 <i>请选择您要购买的数量：</i>"
        ),
        "enter_custom_qty": "🔢 请输入您要购买的数量（例如：4、15）：",
        "invalid_qty_zero": "❌ 请输入大于 0 的有效数量：",
        "invalid_qty_num": "❌ 数字无效！请输入有效的整数（例如：2、5）：",
        "product_not_found": "❌ 未找到该商品。",
        "deliver_zip_caption": (
            "╔══════════════════════╗\n"
            "   ✅ <b>购买成功</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>国家：</b> {flag} <b>{name}</b>\n"
            "📦 <b>文件：</b> <code>{file}</code>\n"
            "🔐 <b>二次验证及压缩包密码：</b> <code>{tfa}</code>\n"
            "💵 <b>实付金额：</b> <code>${price:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💳 <b>剩余余额：</b> <code>${balance:.2f}</code>\n"
            "⚡ <i>请立即下载文件并及时验证。</i>"
        ),
        "deliver_acc_text": (
            "╔══════════════════════╗\n"
            "   ✅ <b>购买成功</b>\n"
            "╚══════════════════════╝\n\n"
            "🌍 <b>国家：</b> {flag} <b>{name}</b>\n"
            "📱 <b>账号号码：</b> <code>{num}</code>\n"
            "🔐 <b>二次验证码：</b> <code>{tfa}</code>\n"
            "💵 <b>实付金额：</b> <code>${price:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💳 <b>剩余余额：</b> <code>${balance:.2f}</code>\n"
            "⚡ <i>请立即登录并检查您的账户。</i>"
        ),
        "deliver_err": "❌ 发货时出错：{err}",
        "cancel_op": "❌ 当前操作已取消。",
        "dep_accepted_user": (
            "╔══════════════════════╗\n"
            "   ✅ <b>充值已通过</b>\n"
            "╚══════════════════════╝\n\n"
            "💰 <b>到账金额：</b> <code>+${amount:.2f} USDT</code>\n"
            "💳 <b>当前余额：</b> <code>${new_balance:.2f}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🎉 <i>您的充值已审核通过并入账到您的账户！</i>"
        ),
        "dep_rejected_user": (
            "╔══════════════════════╗\n"
            "   ❌ <b>充值已拒绝</b>\n"
            "╚══════════════════════╝\n\n"
            "📦 <b>订单编号：</b> <code>{order_id}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "😔 <i>抱歉，您的充值申请已被管理员拒绝。</i>\n"
            "💡 <i>如需帮助，请联系客服。</i>"
        ),
        "order_box": (
            "╔══════════════════════╗\n"
            "   🧾 <b>订单已创建</b> • {currency}\n"
            "╚══════════════════════╝\n\n"
            "📤 <b>转账金额：</b> <code>{send_num}</code> USDT\n"
            "💰 <b>到账金额：</b> <code>{credit}</code>\n"
            "📦 <b>订单编号：</b> <code>{order_id}</code>\n"
            "🌐 <b>转账网络：</b> <b>{network}</b>\n"
            "📍 <b>收款地址：</b> <code>{address}</code>\n"
            "🕒 <b>创建时间：</b> <code>{expires}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <i>请准确转账 <b>{send_val}</b>（包含所有小数位）。该金额按创建订单时的汇率由 <b>${amount:.2f}</b> 换算并带有唯一识别尾数；到账后将为您充值 <b>${amount:.2f}</b>。</i>\n\n"
            "🔗 <i>请仅通过 <b>{network}</b> 网络转账原生资产/代币。</i>\n"
            "💎 <i>管理员验证通过后将立即为您增加账户余额。</i>"
        )
    }
}


def get_deposit_menu_text(user_id):
    t = LANG[get_lang(user_id)]
    trc_min = get_payment_method_cfg("trc20")["min_deposit"]
    bep_min = get_payment_method_cfg("bep20")["min_deposit"]
    return t["deposit"].format(trc_min=trc_min, bep_min=bep_min)


def get_lang(user_id):
    with state_lock:
        return user_languages.get(user_id, "en")


def toggle_user_language(user_id):
    with state_lock:
        current_lang = user_languages.get(user_id, "en")
        if current_lang == "en":
            user_languages[user_id] = "zh"
            alert_text = "语言已成功切换为中文！"
        else:
            user_languages[user_id] = "en"
            alert_text = "Language successfully changed to English!"
    submit_bg(save_user_data, user_id)
    return alert_text


def build_colored_reply_keyboard_payload(user_id):
    t = LANG[get_lang(user_id)]
    keyboard_rows = [
        [
            {"text": t["menu_products"], "style": "primary"},
            {"text": t["menu_deposit"], "style": "success"}
        ],
        [
            {"text": t["menu_support"], "style": "danger"},
            {"text": t["menu_account"], "style": "primary"}
        ],
        [
            {"text": t["menu_lang"], "style": "success"},
            {"text": t["menu_rules"], "style": "danger"}
        ]
    ]
    if is_admin(user_id):
        keyboard_rows.append([
            {"text": t["menu_admin"], "style": "primary"}
        ])

    return json.dumps({
        "keyboard": keyboard_rows,
        "resize_keyboard": True,
        "is_persistent": True
    })


def get_main_reply_keyboard(user_id):
    t = LANG[get_lang(user_id)]
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton(t["menu_products"]),
        types.KeyboardButton(t["menu_deposit"]),
        types.KeyboardButton(t["menu_support"]),
        types.KeyboardButton(t["menu_account"]),
        types.KeyboardButton(t["menu_lang"]),
        types.KeyboardButton(t["menu_rules"])
    )
    if is_admin(user_id):
        markup.add(types.KeyboardButton(t["menu_admin"]))
    return markup


def send_colored_main_menu(chat_id, text, user_id):
    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": build_colored_reply_keyboard_payload(user_id)
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored reply keyboard warning: {e}")

    bot.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        reply_markup=get_main_reply_keyboard(user_id)
    )


def open_main_menu(chat_id, user_id):
    with state_lock:
        user_states.pop(user_id, None)
    ensure_user_registered(user_id)
    lang_code = get_lang(user_id)
    welcome_text = LANG[lang_code]["welcome"].format(support_user=support_admin_username)
    send_colored_main_menu(chat_id, welcome_text, user_id)


def get_main_menu_inline_back(user_id):
    t = LANG[get_lang(user_id)]
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    return markup


def send_colored_main_menu_back(chat_id, text, user_id):
    t = LANG[get_lang(user_id)]
    inline_keyboard = [
        [{"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}]
    ]
    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": json.dumps({"inline_keyboard": inline_keyboard})
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored back menu warning: {e}")

    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=get_main_menu_inline_back(user_id))


def send_colored_insufficient_balance(chat_id, user_id, required_amount, current_balance):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    shortage = round(max(0.0, required_amount - current_balance), 2)
    msg_text = t["insufficient_balance"].format(
        required=required_amount,
        balance=current_balance,
        shortage=shortage
    )

    inline_keyboard = [
        [
            {"text": t["menu_deposit"], "callback_data": "menu_deposit", "style": "success"},
            {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
        ]
    ]

    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg_text,
                "parse_mode": "HTML",
                "reply_markup": json.dumps({"inline_keyboard": inline_keyboard})
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored insufficient balance warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(t["menu_deposit"], callback_data="menu_deposit"),
        types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu")
    )
    bot.send_message(chat_id, msg_text, parse_mode="HTML", reply_markup=markup)


def send_colored_deposit_status(target_uid, text, accepted=True):
    t = LANG[get_lang(target_uid)]
    if accepted:
        inline_keyboard = [
            [
                {"text": t["menu_products"], "callback_data": "menu_products", "style": "success"},
                {"text": t["menu_account"], "callback_data": "menu_account", "style": "danger"}
            ],
            [
                {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
            ]
        ]
    else:
        inline_keyboard = [
            [
                {"text": t["menu_support"], "callback_data": "menu_support", "style": "danger"},
                {"text": t["menu_deposit"], "callback_data": "menu_deposit", "style": "success"}
            ],
            [
                {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
            ]
        ]

    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": target_uid,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": json.dumps({"inline_keyboard": inline_keyboard})
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored deposit status warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    if accepted:
        markup.add(
            types.InlineKeyboardButton(t["menu_products"], callback_data="menu_products"),
            types.InlineKeyboardButton(t["menu_account"], callback_data="menu_account")
        )
    else:
        markup.add(
            types.InlineKeyboardButton(t["menu_support"], callback_data="menu_support"),
            types.InlineKeyboardButton(t["menu_deposit"], callback_data="menu_deposit")
        )
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    bot.send_message(target_uid, text, parse_mode="HTML", reply_markup=markup)


def get_select_amount_keyboard(user_id):
    t = LANG[get_lang(user_id)]
    markup = types.InlineKeyboardMarkup(row_width=3)
    markup.add(
        types.InlineKeyboardButton("3 USDT", callback_data="amt_3"),
        types.InlineKeyboardButton("5 USDT", callback_data="amt_5"),
        types.InlineKeyboardButton("10 USDT", callback_data="amt_10"),
        types.InlineKeyboardButton("20 USDT", callback_data="amt_20"),
        types.InlineKeyboardButton("50 USDT", callback_data="amt_50"),
        types.InlineKeyboardButton("100 USDT", callback_data="amt_100"),
        types.InlineKeyboardButton(t["other_amt"], callback_data="amt_other"),
        types.InlineKeyboardButton(t["cancel"], callback_data="dep_cancel")
    )
    return markup


def send_colored_select_amount_menu(chat_id, user_id, message_id=None):
    t = LANG[get_lang(user_id)]
    text = get_deposit_menu_text(user_id)

    inline_keyboard = [
        [
            {"text": "3 USDT", "callback_data": "amt_3", "style": "success"},
            {"text": "5 USDT", "callback_data": "amt_5", "style": "primary"},
            {"text": "10 USDT", "callback_data": "amt_10", "style": "success"}
        ],
        [
            {"text": "20 USDT", "callback_data": "amt_20", "style": "primary"},
            {"text": "50 USDT", "callback_data": "amt_50", "style": "success"},
            {"text": "100 USDT", "callback_data": "amt_100", "style": "primary"}
        ],
        [
            {"text": t["other_amt"], "callback_data": "amt_other", "style": "danger"},
            {"text": t["cancel"], "callback_data": "dep_cancel", "style": "primary"}
        ]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored select amount warning: {e}")

    fallback = get_select_amount_keyboard(user_id)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, parse_mode="HTML", reply_markup=fallback)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=fallback)


def get_payment_methods_keyboard(user_id):
    t = LANG[get_lang(user_id)]
    trc_min = get_payment_method_cfg("trc20")["min_deposit"]
    bep_min = get_payment_method_cfg("bep20")["min_deposit"]
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(t["pay_trc20"].format(trc_min=trc_min), callback_data="order_usdt_trc20"),
        types.InlineKeyboardButton(t["pay_bep20"].format(bep_min=bep_min), callback_data="order_usdt_bep20"),
        types.InlineKeyboardButton(t["cancel"], callback_data="dep_cancel")
    )
    return markup


def send_colored_payment_methods(chat_id, user_id, amount, message_id=None):
    t = LANG[get_lang(user_id)]
    trc_min = get_payment_method_cfg("trc20")["min_deposit"]
    bep_min = get_payment_method_cfg("bep20")["min_deposit"]
    text = t["selected_amount_pay"].format(amount=amount)

    inline_keyboard = [
        [{"text": t["pay_trc20"].format(trc_min=trc_min), "callback_data": "order_usdt_trc20", "style": "success"}],
        [{"text": t["pay_bep20"].format(bep_min=bep_min), "callback_data": "order_usdt_bep20", "style": "primary"}],
        [{"text": t["cancel"], "callback_data": "dep_cancel", "style": "danger"}]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored payment methods warning: {e}")

    fallback = get_payment_methods_keyboard(user_id)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, parse_mode="HTML", reply_markup=fallback)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=fallback)


def get_order_created_keyboard(net_code, order_id, user_id):
    t = LANG[get_lang(user_id)]
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(t["send_txid_btn"], callback_data=f"send_order_id_{order_id}"))
    markup.add(types.InlineKeyboardButton(t["back"], callback_data="dep_confirm"))
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    return markup


def send_colored_order_created(chat_id, user_id, order_text, order_id, message_id=None):
    t = LANG[get_lang(user_id)]
    inline_keyboard = [
        [{"text": t["send_txid_btn"], "callback_data": f"send_order_id_{order_id}", "style": "success"}],
        [{"text": t["back"], "callback_data": "dep_confirm", "style": "danger"}],
        [{"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": order_text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": order_text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored order created warning: {e}")

    fallback = get_order_created_keyboard("tron", order_id, user_id)
    if message_id:
        try:
            bot.edit_message_text(order_text, chat_id, message_id, parse_mode="HTML", reply_markup=fallback)
            return
        except Exception:
            pass
    bot.send_message(chat_id, order_text, parse_mode="HTML", reply_markup=fallback)


def get_quantity_keyboard(item_key, user_id):
    t = LANG[get_lang(user_id)]
    markup = types.InlineKeyboardMarkup(row_width=3)
    markup.add(
        types.InlineKeyboardButton("1", callback_data=f"qty_{item_key}_1"),
        types.InlineKeyboardButton("2", callback_data=f"qty_{item_key}_2"),
        types.InlineKeyboardButton("3", callback_data=f"qty_{item_key}_3"),
        types.InlineKeyboardButton("5", callback_data=f"qty_{item_key}_5"),
        types.InlineKeyboardButton("10", callback_data=f"qty_{item_key}_10"),
        types.InlineKeyboardButton(t["other_qty"], callback_data=f"qty_other_{item_key}"),
        types.InlineKeyboardButton(t["back"], callback_data="back_to_products_menu")
    )
    return markup


def send_colored_quantity_menu(chat_id, user_id, country, message_id=None):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    with state_lock:
        c_data = product_inventory["Countries"]["items"].get(country, {})
        balance_val = user_balances.get(user_id, 0.00)
    flag = get_country_flag(country, c_data.get("code", ""))
    clean_name = format_country_display_name(country, c_data.get("names", {}).get(lang_code, country), lang_code)
    price = c_data.get("price", 1.00)
    zip_stock_count = sum(len(zf.get("extracted_files", [])) for zf in c_data.get("zip_files", []))
    stock_count = len(c_data.get("accounts", [])) + zip_stock_count

    qty_text = t["qty_header"].format(
        flag=flag,
        name=clean_name,
        price=price,
        stock=stock_count,
        balance=balance_val
    )

    inline_keyboard = [
        [
            {"text": "1", "callback_data": f"qty_{country}_1", "style": "success"},
            {"text": "2", "callback_data": f"qty_{country}_2", "style": "primary"},
            {"text": "3", "callback_data": f"qty_{country}_3", "style": "success"}
        ],
        [
            {"text": "5", "callback_data": f"qty_{country}_5", "style": "primary"},
            {"text": "10", "callback_data": f"qty_{country}_10", "style": "success"},
            {"text": t["other_qty"], "callback_data": f"qty_other_{country}", "style": "danger"}
        ],
        [
            {"text": t["back"], "callback_data": "back_to_products_menu", "style": "primary"}
        ]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": qty_text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": qty_text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored quantity menu warning: {e}")

    fallback_markup = get_quantity_keyboard(country, user_id)
    if message_id:
        try:
            bot.edit_message_text(qty_text, chat_id, message_id, parse_mode="HTML", reply_markup=fallback_markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, qty_text, parse_mode="HTML", reply_markup=fallback_markup)


def get_account_keyboard(user_id):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    return markup


def send_colored_account_menu(chat_id, user_obj, user_id, message_id=None):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    no_user_str = "无" if lang_code == "zh" else "N/A"
    username = f"@{user_obj.username}" if getattr(user_obj, "username", None) else no_user_str
    with state_lock:
        balance_val = user_balances.get(user_id, 0.00)
        purchased_total = len(user_purchases.get(user_id, []))

    account_text = t["account"].format(
        user_id=user_id,
        username=username,
        balance=balance_val,
        purchased_total=purchased_total
    )

    inline_keyboard = [
        [
            {"text": t["menu_deposit"], "callback_data": "menu_deposit", "style": "success"},
            {"text": t["menu_products"], "callback_data": "menu_products", "style": "danger"}
        ],
        [
            {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
        ]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": account_text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": account_text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored account menu warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(t["menu_deposit"], callback_data="menu_deposit"),
        types.InlineKeyboardButton(t["menu_products"], callback_data="menu_products")
    )
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    if message_id:
        try:
            bot.edit_message_text(account_text, chat_id, message_id, parse_mode="HTML", reply_markup=markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, account_text, parse_mode="HTML", reply_markup=markup)


def send_colored_rules_menu(chat_id, user_id, message_id=None):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    rules_msg = t["rules"].format(support_user=support_admin_username)

    inline_keyboard = [
        [
            {"text": t["menu_support"], "callback_data": "menu_support", "style": "danger"},
            {"text": t["menu_products"], "callback_data": "menu_products", "style": "success"}
        ],
        [
            {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
        ]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": rules_msg,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup_json
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": rules_msg,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored rules menu warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(t["menu_support"], callback_data="menu_support"),
        types.InlineKeyboardButton(t["menu_products"], callback_data="menu_products")
    )
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    if message_id:
        try:
            bot.edit_message_text(rules_msg, chat_id, message_id, parse_mode="HTML", reply_markup=markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, rules_msg, parse_mode="HTML", reply_markup=markup)


def send_colored_insufficient_stock(chat_id, user_id, stock_count):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    msg_text = t["insufficient_stock"].format(stock=stock_count)

    inline_keyboard = [
        [
            {"text": t["menu_products"], "callback_data": "menu_products", "style": "success"},
            {"text": t["menu_support"], "callback_data": "menu_support", "style": "danger"}
        ],
        [
            {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
        ]
    ]

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        res = http_session.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg_text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            },
            timeout=10
        )
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored insufficient stock warning: {e}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(t["menu_products"], callback_data="menu_products"),
        types.InlineKeyboardButton(t["menu_support"], callback_data="menu_support")
    )
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    bot.send_message(chat_id, msg_text, parse_mode="HTML", reply_markup=markup)


def get_products_countries_keyboard(user_id):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    markup = types.InlineKeyboardMarkup(row_width=1)
    with state_lock:
        items_snapshot = list(product_inventory.get("Countries", {}).get("items", {}).items())
    for country, data in items_snapshot:
        c_code = data.get("code", "")
        price = data.get("price", 1.00)
        raw_name = data.get("names", {}).get(lang_code, country)
        clean_name = format_country_display_name(country, raw_name, lang_code)
        flag = get_country_flag(country, c_code)
        zip_stock_count = sum(len(zf.get("extracted_files", [])) for zf in data.get("zip_files", []))
        total_stock = len(data.get("accounts", [])) + zip_stock_count
        btn_text = f"{flag} {clean_name} ({c_code})  •  ${price:.2f}  |  📦 {total_stock}"
        markup.add(types.InlineKeyboardButton(btn_text, callback_data=f"select_country_{country}"))
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    return markup


def send_colored_countries_menu(chat_id, user_id, message_id=None):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    header_text = t["products"]
    styles_cycle = ["primary", "success", "danger"]

    inline_keyboard = []
    with state_lock:
        items_snapshot = list(product_inventory.get("Countries", {}).get("items", {}).items())

    for idx, (country, data) in enumerate(items_snapshot):
        c_code = data.get("code", "")
        price = data.get("price", 1.00)
        raw_name = data.get("names", {}).get(lang_code, country)
        clean_name = format_country_display_name(country, raw_name, lang_code)
        flag = get_country_flag(country, c_code)
        zip_stock_count = sum(len(zf.get("extracted_files", [])) for zf in data.get("zip_files", []))
        total_stock = len(data.get("accounts", [])) + zip_stock_count

        btn_text = f"{flag} {clean_name} ({c_code})  •  ${price:.2f}  |  📦 {total_stock}"
        btn_style = styles_cycle[idx % len(styles_cycle)]
        inline_keyboard.append([
            {"text": btn_text, "callback_data": f"select_country_{country}", "style": btn_style}
        ])

    inline_keyboard.append([
        {"text": t["main_menu"], "callback_data": "go_main_menu", "style": "primary"}
    ])

    reply_markup_json = json.dumps({"inline_keyboard": inline_keyboard})
    try:
        if message_id:
            payload = {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": header_text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup_json
            }
            res = http_session.post(f"https://api.telegram.org/bot{TOKEN}/editMessageText", data=payload, timeout=10)
            if res.status_code == 200:
                return
        payload = {
            "chat_id": chat_id,
            "text": header_text,
            "parse_mode": "HTML",
            "reply_markup": reply_markup_json
        }
        res = http_session.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=payload, timeout=10)
        if res.status_code == 200:
            return
    except Exception as e:
        print(f"Colored countries menu warning: {e}")

    fallback_markup = get_products_countries_keyboard(user_id)
    if message_id:
        try:
            bot.edit_message_text(header_text, chat_id, message_id, parse_mode="HTML", reply_markup=fallback_markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, header_text, parse_mode="HTML", reply_markup=fallback_markup)


def get_language_keyboard(user_id):
    t = LANG[get_lang(user_id)]
    current_lang = get_lang(user_id)
    btn_text = "🇨🇳 切换到中文" if current_lang == "en" else "🇬🇧 切换为英文"
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(btn_text, callback_data="lang_toggle"))
    markup.add(types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu"))
    return markup


def get_admin_panel_keyboard(user_id):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]
    is_zh = lang_code == "zh"
    markup = types.InlineKeyboardMarkup(row_width=1)
    if is_dev(user_id):
        ctrl_label = "🎛️ 面板与充值控制" if is_zh else "🎛️ Panel & Deposit Control"
        markup.add(types.InlineKeyboardButton(ctrl_label, callback_data="admin_panel_deposit_control"))
    markup.add(
        types.InlineKeyboardButton("📢 全员群发消息" if is_zh else "📢 Broadcast Message", callback_data="admin_broadcast_start"),
        types.InlineKeyboardButton("👥 用户与余额管理" if is_zh else "👥 Management (Users & Balance)", callback_data="admin_management"),
        types.InlineKeyboardButton("💳 支付设置 (TRC20 / BEP20)" if is_zh else "💳 Payment Settings (TRC20 / BEP20)", callback_data="admin_payment_settings"),
        types.InlineKeyboardButton("➕ 添加新国家" if is_zh else "➕ Add New Country", callback_data="admin_add_country"),
        types.InlineKeyboardButton("🗂️ 上传压缩包库存" if is_zh else "🗂️ Add Zip File Stock", callback_data="admin_add_zip_menu"),
        types.InlineKeyboardButton("✏️ 编辑 / 删除国家" if is_zh else "✏️ Edit / Delete Countries", callback_data="admin_edit_delete_countries_menu"),
        types.InlineKeyboardButton("📞 修改客服账号" if is_zh else "📞 Change Support Username", callback_data="admin_change_support"),
        types.InlineKeyboardButton(t["main_menu"], callback_data="go_main_menu")
    )
    return markup


def get_payment_settings_text(lang_code="en"):
    trc = get_payment_method_cfg("trc20")
    bep = get_payment_method_cfg("bep20")
    if lang_code == "zh":
        return (
            f"💳 支付方式设置 (TRC20 / BEP20)\n"
            f"──────────────────────\n"
            f"🔹 <b>USDT (TRC20)</b>\n"
            f"   📍 地址：<code>{trc['address']}</code>\n"
            f"   💵 最低充值：<code>${trc['min_deposit']:.2f}</code>\n\n"
            f"🔹 <b>USDT (BEP20)</b>\n"
            f"   📍 地址：<code>{bep['address']}</code>\n"
            f"   💵 最低充值：<code>${bep['min_deposit']:.2f}</code>\n"
            f"──────────────────────\n"
            f"请选择要修改的地址或最低充值金额："
        )
    return (
        f"💳 Payment Settings (TRC20 / BEP20)\n"
        f"──────────────────────\n"
        f"🔹 <b>USDT (TRC20)</b>\n"
        f"   📍 Address: <code>{trc['address']}</code>\n"
        f"   💵 Min Deposit: <code>${trc['min_deposit']:.2f}</code>\n\n"
        f"🔹 <b>USDT (BEP20)</b>\n"
        f"   📍 Address: <code>{bep['address']}</code>\n"
        f"   💵 Min Deposit: <code>${bep['min_deposit']:.2f}</code>\n"
        f"──────────────────────\n"
        f"Select a wallet address or minimum deposit to update:"
    )


def get_payment_settings_keyboard(lang_code="en"):
    is_zh = lang_code == "zh"
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("✏️ 修改 TRC20 收款地址" if is_zh else "✏️ Edit TRC20 Wallet Address", callback_data="admin_edit_pay_addr_trc20"),
        types.InlineKeyboardButton("💵 修改 TRC20 最低充值" if is_zh else "💵 Edit TRC20 Min Deposit", callback_data="admin_edit_pay_min_trc20"),
        types.InlineKeyboardButton("✏️ 修改 BEP20 收款地址" if is_zh else "✏️ Edit BEP20 Wallet Address", callback_data="admin_edit_pay_addr_bep20"),
        types.InlineKeyboardButton("💵 修改 BEP20 最低充值" if is_zh else "💵 Edit BEP20 Min Deposit", callback_data="admin_edit_pay_min_bep20"),
        types.InlineKeyboardButton("🛠️ 返回管理面板" if is_zh else "🛠️ Back to Admin Panel", callback_data="admin_back")
    )
    return markup


def get_management_keyboard(user_id):
    is_zh = get_lang(user_id) == "zh"
    markup = types.InlineKeyboardMarkup(row_width=1)
    with state_lock:
        total_users = len(all_users)
    markup.add(types.InlineKeyboardButton(f"👥 全部用户列表 ({total_users})" if is_zh else f"👥 All Users List ({total_users})", callback_data="mgmt_users_0"))
    markup.add(types.InlineKeyboardButton("🔍 按用户编号搜索" if is_zh else "🔍 Search User by ID", callback_data="mgmt_search_user"))
    markup.add(types.InlineKeyboardButton("💰 余额排行榜" if is_zh else "💰 Top Balance Users", callback_data="mgmt_top_balance"))
    markup.add(types.InlineKeyboardButton("🛠️ 返回管理面板" if is_zh else "🛠️ Back to Admin Panel", callback_data="admin_back"))
    return markup


def get_users_list_keyboard(page=0, per_page=10, lang_code="en"):
    is_zh = lang_code == "zh"
    markup = types.InlineKeyboardMarkup(row_width=1)
    with state_lock:
        users_sorted = sorted(list(all_users), reverse=True)
        balances_copy = dict(user_balances)
    total = len(users_sorted)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 1
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    end = start + per_page
    for uid in users_sorted[start:end]:
        bal = balances_copy.get(int(uid), 0.0)
        crown = " 👑" if is_admin(uid) else ""
        markup.add(types.InlineKeyboardButton(f"👤 {uid}{crown} | 💰 ${bal:.2f}", callback_data=f"mgmt_user_{uid}"))
    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton("⬅️ 上一页" if is_zh else "⬅️ Prev", callback_data=f"mgmt_users_{page-1}"))
    if page < total_pages - 1:
        nav.append(types.InlineKeyboardButton("下一页 ➡️" if is_zh else "Next ➡️", callback_data=f"mgmt_users_{page+1}"))
    if nav:
        markup.add(*nav)
    page_lbl = f"📄 第 {page+1}/{total_pages} 页 | 共 {total} 人" if is_zh else f"📄 Page {page+1}/{total_pages} | Total: {total}"
    back_lbl = "🔙 返回用户管理" if is_zh else "🔙 Back to Management"
    markup.add(types.InlineKeyboardButton(page_lbl, callback_data="noop"))
    markup.add(types.InlineKeyboardButton(back_lbl, callback_data="admin_management"))
    return markup, total_pages, total


def get_user_detail_keyboard(target_uid, lang_code="en"):
    is_zh = lang_code == "zh"
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("➕ 增加余额" if is_zh else "➕ Add Balance", callback_data=f"mgmt_bal_add_{target_uid}"),
        types.InlineKeyboardButton("➖ 扣减余额" if is_zh else "➖ Subtract Balance", callback_data=f"mgmt_bal_sub_{target_uid}"),
        types.InlineKeyboardButton("✏️ 设置余额" if is_zh else "✏️ Set Balance", callback_data=f"mgmt_bal_set_{target_uid}"),
        types.InlineKeyboardButton("🔄 重置为 $0" if is_zh else "🔄 Reset to $0", callback_data=f"mgmt_bal_reset_{target_uid}"),
    )
    markup.add(
        types.InlineKeyboardButton("📦 购买记录" if is_zh else "📦 Purchase History", callback_data=f"mgmt_hist_pur_{target_uid}"),
        types.InlineKeyboardButton("💰 充值记录" if is_zh else "💰 Deposit History", callback_data=f"mgmt_hist_dep_{target_uid}"),
    )
    markup.add(types.InlineKeyboardButton("🔙 返回用户列表" if is_zh else "🔙 Back to Users List", callback_data="mgmt_users_0"))
    markup.add(types.InlineKeyboardButton("🛠️ 返回管理面板" if is_zh else "🛠️ Back to Admin Panel", callback_data="admin_back"))
    return markup


def get_user_detail_text(target_uid, lang_code="en"):
    with state_lock:
        bal = user_balances.get(int(target_uid), 0.0)
        pur = list(user_purchases.get(int(target_uid), []))
        dep = list(user_deposits.get(int(target_uid), []))
        lang = user_languages.get(int(target_uid), "en")
    if lang_code == "zh":
        is_adm = "是 👑" if is_admin(target_uid) else "否"
        lang_disp = "中文" if lang == "zh" else "英文"
        return (
            f"👤 用户管理详情\n"
            f"──────────────────────\n"
            f"🆔 用户编号：{target_uid}\n"
            f"💰 当前余额：${bal:.2f}\n"
            f"🌐 语言设置：{lang_disp}\n"
            f"👑 管理员：{is_adm}\n"
            f"📦 购买次数：{len(pur)}\n"
            f"💰 充值次数：{len(dep)}\n"
            f"──────────────────────\n"
            f"请选择余额操作选项："
        )
    is_adm = "Yes 👑" if is_admin(target_uid) else "No"
    return (
        f"👤 User Management\n"
        f"──────────────────────\n"
        f"🆔 User ID: {target_uid}\n"
        f"💰 Balance: ${bal:.2f}\n"
        f"🌐 Language: {lang}\n"
        f"👑 Admin: {is_adm}\n"
        f"📦 Total Purchases: {len(pur)}\n"
        f"💰 Total Deposits: {len(dep)}\n"
        f"──────────────────────\n"
        f"Select an option to edit balance:"
    )


def _run_broadcast_worker(admin_chat_id, source_message_id, target_uids):
    success_count = 0
    fail_count = 0
    for idx, uid in enumerate(target_uids):
        try:
            bot.copy_message(chat_id=uid, from_chat_id=admin_chat_id, message_id=source_message_id)
            success_count += 1
        except Exception as e:
            err_str = str(e)
            if "429" in err_str or "Too Many Requests" in err_str:
                time.sleep(2)
                try:
                    bot.copy_message(chat_id=uid, from_chat_id=admin_chat_id, message_id=source_message_id)
                    success_count += 1
                except Exception:
                    fail_count += 1
            else:
                fail_count += 1
        if (idx + 1) % 20 == 0:
            time.sleep(0.2)

    done_msg = (
        f"✅ 群发已完成！\n\n👥 发送成功：{success_count} 位用户\n❌ 发送失败（已屏蔽机器人）：{fail_count} 位用户"
        if get_lang(admin_chat_id) == "zh"
        else f"✅ Broadcast Completed!\n\n👥 Successfully sent: {success_count} users\n❌ Failed (Blocked bot): {fail_count} users"
    )
    send_colored_main_menu_back(admin_chat_id, done_msg, admin_chat_id)


@bot.message_handler(commands=['start'])
def send_welcome(message):
    user_id = message.from_user.id if getattr(message, 'from_user', None) else message.chat.id
    open_main_menu(message.chat.id, user_id)


@bot.message_handler(commands=['stock'])
def stock_command(message):
    user_id = message.from_user.id
    with state_lock:
        user_states.pop(user_id, None)
    ensure_user_registered(user_id)
    send_colored_countries_menu(message.chat.id, user_id)


@bot.message_handler(commands=['admin'])
def admin_command(message):
    user_id = message.from_user.id
    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    if not is_admin(user_id):
        msg = "❌ 您无权访问管理面板。" if is_zh else "❌ You are not authorized to use the admin panel."
        bot.send_message(message.chat.id, msg)
        return
    if is_admin_shutdown() and not is_dev(user_id):
        bot.send_message(message.chat.id, get_admin_shutdown_msg(lang_code))
        return
    with state_lock:
        user_states[user_id] = "waiting_for_admin_password"
    bot.send_message(message.chat.id, "🔐 请输入管理面板密码：" if is_zh else "🔐 Please enter the Admin Panel password:")


@bot.message_handler(commands=['cancel'])
def cancel_operation(message):
    user_id = message.from_user.id
    with state_lock:
        user_states.pop(user_id, None)
    t = LANG[get_lang(user_id)]
    send_colored_main_menu_back(message.chat.id, t["cancel_op"], user_id)


@bot.message_handler(content_types=['document'])
def handle_document_uploads(message):
    user_id = message.from_user.id
    is_zh = get_lang(user_id) == "zh"
    with state_lock:
        current_state = user_states.get(user_id)
        country_name = temp_admin_data.get(user_id)
        items_map = product_inventory.get("Countries", {}).get("items", {})

    if current_state == "waiting_for_zip_file" and is_admin(user_id):
        if country_name in items_map:
            try:
                file_info = bot.get_file(message.document.file_id)
                downloaded_file = bot.download_file(file_info.file_path)
            except Exception as e:
                err_txt = f"❌ 下载压缩包失败：{str(e)}" if is_zh else f"❌ Failed to download ZIP file: {str(e)}"
                bot.send_message(message.chat.id, err_txt)
                return
            with state_lock:
                temp_admin_data[f"zip_bytes_{user_id}"] = downloaded_file
                user_states[user_id] = "waiting_for_zip_2fa"
            disp_c = format_country_display_name(country_name, items_map[country_name].get("names", {}).get("zh" if is_zh else "en", country_name), "zh" if is_zh else "en")
            response_msg = (
                f"✅ {disp_c} 的压缩包已上传成功！\n\n🔐 现在请输入该压缩包的密码 / 二次验证码："
                if is_zh
                else f"✅ ZIP File uploaded successfully for {disp_c}!\n\n🔐 Now, please send the Password / 2FA Code for this ZIP file so it can be verified and read properly:"
            )
            bot.send_message(message.chat.id, response_msg)
        else:
            bot.send_message(message.chat.id, "❌ 选择的国家无效。" if is_zh else "❌ Invalid country selected.")
            with state_lock:
                user_states.pop(user_id, None)
        return

    handle_all_messages(message)


@bot.message_handler(content_types=['text', 'photo', 'video', 'document', 'audio'])
def handle_all_messages(message):
    global support_admin_username, DEPOSIT_DISABLED, ADMIN_SHUTDOWN_ENABLED, DEPOSIT_NOTE, ADMIN_SHUTDOWN_NOTE
    user_id = message.from_user.id
    ensure_user_registered(user_id)

    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    t = LANG[lang_code]
    text = message.text if message.text else ""

    # 1. ReplyKeyboard button handling
    is_products = text in [LANG["en"]["menu_products"], LANG["zh"]["menu_products"], "🛍️ Products", "🛍️ 产品中心"]
    is_account = text in [LANG["en"]["menu_account"], LANG["zh"]["menu_account"]]
    is_deposit = text in [LANG["en"]["menu_deposit"], LANG["zh"]["menu_deposit"], "💰 Recharge", "💰 账户充值"]
    is_support = text in [LANG["en"]["menu_support"], LANG["zh"]["menu_support"], "💬 Contact Customer Service", "💬 联系客服"]
    is_lang = text in [LANG["en"]["menu_lang"], LANG["zh"]["menu_lang"], "🌐 Language", "🌐 语言设置"]
    is_rules = text in [LANG["en"]["menu_rules"], LANG["zh"]["menu_rules"]]
    is_admin_menu = text in [LANG["en"]["menu_admin"], LANG["zh"]["menu_admin"]]

    if any([is_products, is_account, is_deposit, is_support, is_lang, is_rules, is_admin_menu]):
        with state_lock:
            user_states.pop(user_id, None)

        if is_lang:
            toggle_user_language(user_id)
            open_main_menu(message.chat.id, user_id)
            return
        elif is_admin_menu:
            if not is_admin(user_id):
                bot.send_message(message.chat.id, "❌ 无权访问。" if is_zh else "❌ Unauthorized.")
                return
            if is_admin_shutdown() and not is_dev(user_id):
                bot.send_message(message.chat.id, get_admin_shutdown_msg(lang_code))
                return
            with state_lock:
                user_states[user_id] = "waiting_for_admin_password"
            bot.send_message(message.chat.id, "🔐 请输入管理面板密码：" if is_zh else "🔐 Please enter the Admin Panel password:")
            return
        elif is_products:
            send_colored_countries_menu(message.chat.id, user_id)
            return
        elif is_deposit:
            if is_deposit_disabled() and not is_dev(user_id):
                bot.send_message(message.chat.id, get_deposit_disabled_msg(lang_code))
                return
            with state_lock:
                user_states[user_id] = "waiting_for_deposit"
            send_colored_select_amount_menu(message.chat.id, user_id)
            return
        elif is_account:
            send_colored_account_menu(message.chat.id, message.from_user, user_id)
            return
        elif is_support:
            support_msg = t["support"].format(support_user=support_admin_username)
            bot.send_message(message.chat.id, support_msg, reply_markup=get_account_keyboard(user_id))
            return
        elif is_rules:
            send_colored_rules_menu(message.chat.id, user_id)
            return

    with state_lock:
        state = user_states.get(user_id, "")

    # 2. Dev note editing states
    if state in ("waiting_for_dev_deposit_note_edit", "waiting_for_dev_shutdown_note_edit") and is_dev(user_id):
        raw_note = text.strip()
        clean_note = "" if raw_note.lower() in ("-", "skip", "none", "clear") else raw_note[:200]
        with state_lock:
            user_states.pop(user_id, None)
            if state == "waiting_for_dev_deposit_note_edit":
                DEPOSIT_NOTE = clean_note
                saved_msg = ("✅ 用户充值备注已更新！" if is_zh else "✅ User Deposit Note updated!")
            else:
                ADMIN_SHUTDOWN_NOTE = clean_note
                saved_msg = ("✅ 管理面板备注已更新！" if is_zh else "✅ Admin Panel Note updated!")
        submit_bg(save_bot_flags, user_id)
        bot.send_message(
            message.chat.id,
            f"{saved_msg}\n\n{get_panel_deposit_control_text(user_id)}",
            reply_markup=get_panel_deposit_control_keyboard(user_id)
        )
        return

    # 3. Admin-only states
    if state == "waiting_for_admin_password" and is_admin(user_id):
        with state_lock:
            user_states.pop(user_id, None)
        if is_admin_shutdown() and not is_dev(user_id):
            bot.send_message(message.chat.id, get_admin_shutdown_msg(lang_code))
            return
        if text.strip() == ADMIN_PASSWORD:
            bot.send_message(message.chat.id, get_admin_panel_text(user_id), reply_markup=get_admin_panel_keyboard(user_id))
        else:
            err_pw = "❌ 密码错误！请重新输入管理面板密码（或发送 /cancel）：" if is_zh else "❌ Incorrect password! Please enter the Admin Panel password again (or send /cancel):"
            bot.send_message(message.chat.id, err_pw)
        return

    if state.startswith("waiting_for_pay_addr_") and is_admin(user_id):
        net_key = state.replace("waiting_for_pay_addr_", "", 1)
        new_addr = text.strip()
        if net_key not in ("trc20", "bep20") or not new_addr:
            err_a = "❌ 请输入有效的钱包地址：" if is_zh else "❌ Please enter a valid wallet address:"
            bot.send_message(message.chat.id, err_a)
            return
        with state_lock:
            if net_key not in payment_config or not isinstance(payment_config[net_key], dict):
                payment_config[net_key] = dict(DEFAULT_PAYMENT_CONFIG[net_key])
            payment_config[net_key]["address"] = new_addr
            user_states.pop(user_id, None)
        submit_bg(save_payment_config)
        net_label = "USDT (TRC20)" if net_key == "trc20" else "USDT (BEP20)"
        ok_a = (
            f"✅ {net_label} 收款地址已更新为：\n<code>{new_addr}</code>"
            if is_zh
            else f"✅ {net_label} wallet address updated to:\n<code>{new_addr}</code>"
        )
        bot.send_message(
            message.chat.id,
            f"{ok_a}\n\n{get_payment_settings_text(lang_code)}",
            parse_mode="HTML",
            reply_markup=get_payment_settings_keyboard(lang_code)
        )
        return

    if state.startswith("waiting_for_pay_min_") and is_admin(user_id):
        net_key = state.replace("waiting_for_pay_min_", "", 1)
        if net_key not in ("trc20", "bep20"):
            return
        try:
            new_min = round(float(text.strip()), 2)
            if new_min <= 0:
                raise ValueError()
        except Exception:
            err_m = "❌ 最低充值金额无效！请输入大于 0 的数字（例如：3 或 5.50）：" if is_zh else "❌ Invalid minimum deposit! Enter a positive number (e.g., 3 or 5.50):"
            bot.send_message(message.chat.id, err_m)
            return
        with state_lock:
            if net_key not in payment_config or not isinstance(payment_config[net_key], dict):
                payment_config[net_key] = dict(DEFAULT_PAYMENT_CONFIG[net_key])
            payment_config[net_key]["min_deposit"] = new_min
            user_states.pop(user_id, None)
        submit_bg(save_payment_config)
        net_label = "USDT (TRC20)" if net_key == "trc20" else "USDT (BEP20)"
        ok_m = (
            f"✅ {net_label} 最低充值金额已更新为 <code>${new_min:.2f}</code>！"
            if is_zh
            else f"✅ {net_label} minimum deposit updated to <code>${new_min:.2f}</code>!"
        )
        bot.send_message(
            message.chat.id,
            f"{ok_m}\n\n{get_payment_settings_text(lang_code)}",
            parse_mode="HTML",
            reply_markup=get_payment_settings_keyboard(lang_code)
        )
        return

    if state == "waiting_for_new_support_username" and is_admin(user_id):
        if not text:
            bot.send_message(message.chat.id, "❌ 请输入有效的用户名：" if is_zh else "❌ Please enter a valid username:")
            return
        new_support = text.strip()
        if not new_support.startswith("@"):
            new_support = "@" + new_support
        with state_lock:
            support_admin_username = new_support
            user_states.pop(user_id, None)
        submit_bg(save_support)
        upd_sup = f"✅ 客服账号已更新为：{support_admin_username}" if is_zh else f"✅ Support admin username successfully updated to: {support_admin_username}"
        bot.send_message(message.chat.id, upd_sup, reply_markup=get_admin_panel_keyboard(user_id))
        return

    if state == "waiting_for_mgmt_search" and is_admin(user_id):
        with state_lock:
            user_states.pop(user_id, None)
        try:
            target = int(text.strip())
        except Exception:
            inv_uid = "❌ 用户编号无效！请仅输入数字（例如：123456789）：" if is_zh else "❌ Invalid User ID! Please enter numbers only (e.g., 123456789):"
            bot.send_message(message.chat.id, inv_uid, reply_markup=get_admin_panel_keyboard(user_id))
            return
        ensure_user_registered(target)
        bot.send_message(message.chat.id, get_user_detail_text(target, lang_code), reply_markup=get_user_detail_keyboard(target, lang_code))
        return

    if state.startswith("waiting_for_mgmt_bal_") and is_admin(user_id):
        rest = state.replace("waiting_for_mgmt_bal_", "", 1)
        if "_" not in rest:
            return
        action, target_str = rest.rsplit("_", 1)
        try:
            target_uid = int(target_str)
            amount = float(text.strip())
            if amount < 0:
                raise ValueError()
        except Exception:
            inv_amt = "❌ 金额无效！请输入正数（例如：10 或 5.50）：" if is_zh else "❌ Invalid amount! Please enter a positive number (e.g., 10 or 5.50):"
            bot.send_message(message.chat.id, inv_amt)
            return
        with state_lock:
            old_bal = user_balances.get(target_uid, 0.0)
            if action == "add":
                new_bal = old_bal + amount
                msg_action = f"➕ 增加 ${amount:.2f}" if is_zh else f"➕ Added ${amount:.2f}"
            elif action == "sub":
                new_bal = max(0.0, old_bal - amount)
                msg_action = f"➖ 扣减 ${amount:.2f}" if is_zh else f"➖ Subtracted ${amount:.2f}"
            elif action == "set":
                new_bal = amount
                msg_action = f"✏️ 设为 ${amount:.2f}" if is_zh else f"✏️ Set to ${amount:.2f}"
            else:
                return
            new_bal = round(new_bal, 2)
            user_balances[target_uid] = new_bal
            user_states.pop(user_id, None)
        submit_bg(save_user_data, target_uid)
        upd_bal_txt = (
            f"✅ 余额已更新！\n\n👤 用户编号：{target_uid}\n{msg_action}\n💰 原余额：${old_bal:.2f}\n💰 新余额：${new_bal:.2f}"
            if is_zh
            else f"✅ Balance Updated!\n\n👤 User ID: {target_uid}\n{msg_action}\n💰 Old Balance: ${old_bal:.2f}\n💰 New Balance: ${new_bal:.2f}"
        )
        bot.send_message(message.chat.id, upd_bal_txt, reply_markup=get_user_detail_keyboard(target_uid, lang_code))
        try:
            target_lang = get_lang(target_uid)
            notify_txt = (
                f"💰 管理员已更新您的账户余额！\n\n当前余额：${new_bal:.2f}"
                if target_lang == "zh"
                else f"💰 Your balance has been updated by Admin!\n\nNew Balance: ${new_bal:.2f}"
            )
            bot.send_message(target_uid, notify_txt)
        except Exception:
            pass
        return

    if state == "waiting_for_new_country" and is_admin(user_id):
        if not text:
            bot.send_message(message.chat.id, "❌ 请输入国家名称：" if is_zh else "❌ Please enter a country name:")
            return
        c_name = strip_leading_flag(text.strip()).capitalize()
        with state_lock:
            exists = c_name in product_inventory["Countries"]["items"]
            if not exists:
                temp_admin_data[user_id] = c_name
                user_states[user_id] = "waiting_for_country_code"
            else:
                user_states.pop(user_id, None)
        if not exists:
            zh_c = format_country_display_name(c_name, c_name, "zh")
            prompt_code = f"📱 请输入 {zh_c} 的国家区号（例如：+880）：" if is_zh else f"📱 Now enter country phone code for {c_name} (e.g., +880):"
            bot.send_message(message.chat.id, prompt_code)
        else:
            ex_msg = f"⚠️ 国家 {c_name} 已存在。" if is_zh else f"⚠️ Country {c_name} already exists."
            bot.send_message(message.chat.id, ex_msg)
        return

    if state == "waiting_for_country_code" and is_admin(user_id):
        c_code = text.strip()
        with state_lock:
            c_name = temp_admin_data.pop(user_id, None)
            if c_name and c_code:
                zh_name = format_country_display_name(c_name, c_name, "zh")
                product_inventory["Countries"]["items"][c_name] = {
                    "code": c_code,
                    "price": 1.00,
                    "names": {"en": c_name, "zh": zh_name},
                    "accounts": [],
                    "zip_files": []
                }
            user_states.pop(user_id, None)
        if c_name and c_code:
            submit_bg(save_inventory)
            flag = get_country_flag(c_name, c_code)
            disp_c = format_country_display_name(c_name, c_name, "zh" if is_zh else "en")
            add_ok = f"✅ 已成功添加国家 {flag} {disp_c} ({c_code})！" if is_zh else f"✅ Country {flag} {disp_c} ({c_code}) added successfully!"
            bot.send_message(message.chat.id, add_ok, reply_markup=get_admin_panel_keyboard(user_id))
        return

    if state.startswith("waiting_for_edit_price_") and is_admin(user_id):
        country_name = state.replace("waiting_for_edit_price_", "", 1)
        try:
            new_price = float(text.strip())
            if new_price < 0:
                raise ValueError()
            with state_lock:
                found = country_name in product_inventory["Countries"]["items"]
                if found:
                    product_inventory["Countries"]["items"][country_name]["price"] = new_price
                user_states.pop(user_id, None)
            if found:
                submit_bg(save_inventory)
                disp_c = format_country_display_name(country_name, country_name, "zh" if is_zh else "en")
                p_ok = f"✅ {disp_c} 的价格已更新为 ${new_price:.2f}！" if is_zh else f"✅ Price for {disp_c} successfully updated to ${new_price:.2f}!"
                bot.send_message(message.chat.id, p_ok, reply_markup=get_admin_panel_keyboard(user_id))
            else:
                bot.send_message(message.chat.id, "❌ 未找到该国家。" if is_zh else "❌ Country not found.")
        except ValueError:
            inv_p = "❌ 价格无效！请输入有效数字（例如：1.50 或 2）：" if is_zh else "❌ Invalid price! Please enter a valid number (e.g., 1.50 or 2):"
            bot.send_message(message.chat.id, inv_p)
            with state_lock:
                user_states.pop(user_id, None)
        return

    if state.startswith("waiting_for_rename_country_") and is_admin(user_id):
        old_country = state.replace("waiting_for_rename_country_", "", 1)
        new_country = strip_leading_flag(text.strip()).capitalize()
        with state_lock:
            proto_items = product_inventory["Countries"]["items"]
            if new_country in proto_items:
                msg = f"⚠️ 国家 {new_country} 已存在！" if is_zh else f"⚠️ Country {new_country} already exists!"
                should_save = False
            elif old_country in proto_items:
                proto_items[new_country] = proto_items.pop(old_country)
                if "names" in proto_items[new_country]:
                    proto_items[new_country]["names"]["en"] = new_country
                    proto_items[new_country]["names"]["zh"] = format_country_display_name(new_country, new_country, "zh")
                msg = f"✅ 已将国家 {old_country} 重命名为 {new_country}！" if is_zh else f"✅ Successfully renamed country {old_country} to {new_country}!"
                should_save = True
            else:
                msg = "❌ 未找到该国家。" if is_zh else "❌ Country not found."
                should_save = False
            user_states.pop(user_id, None)
        if should_save:
            submit_bg(save_inventory)
        bot.send_message(message.chat.id, msg, reply_markup=get_admin_panel_keyboard(user_id))
        return

    if state == "waiting_for_broadcast_message" and is_admin(user_id):
        with state_lock:
            user_states.pop(user_id, None)
            target_uids = list(all_users)
        bc_start = f"⏳ 正在后台向 {len(target_uids)} 位用户群发消息..." if is_zh else f"⏳ Broadcasting message to {len(target_uids)} users in background..."
        bot.send_message(message.chat.id, bc_start)
        threading.Thread(
            target=_run_broadcast_worker,
            args=(message.chat.id, message.message_id, target_uids),
            daemon=True
        ).start()
        return

    if state == "waiting_for_zip_2fa" and is_admin(user_id):
        tfa_code = text.strip()
        with state_lock:
            country_name = temp_admin_data.pop(user_id, None)
            raw_zip_bytes = temp_admin_data.pop(f"zip_bytes_{user_id}", None)
            user_states.pop(user_id, None)
        if country_name and raw_zip_bytes and tfa_code:
            zip_bytes = io.BytesIO(raw_zip_bytes)
            disp_c = format_country_display_name(country_name, country_name, "zh" if is_zh else "en")
            try:
                with pyzipper.AESZipFile(zip_bytes, 'r') as zf:
                    zf.setpassword(tfa_code.encode('utf-8'))
                    file_list = zf.namelist()
                    valid_files = [f for f in file_list if not f.endswith('/')]
                    if not valid_files:
                        empty_z = "❌ 压缩包内没有有效文件。" if is_zh else "❌ The ZIP archive contains no valid files."
                        bot.send_message(message.chat.id, empty_z, reply_markup=get_admin_panel_keyboard(user_id))
                    else:
                        zip_b64 = base64.b64encode(raw_zip_bytes).decode('utf-8')
                        with state_lock:
                            if "zip_files" not in product_inventory["Countries"]["items"][country_name]:
                                product_inventory["Countries"]["items"][country_name]["zip_files"] = []
                            product_inventory["Countries"]["items"][country_name]["zip_files"].append({
                                "zip_b64": zip_b64,
                                "2fa": tfa_code,
                                "extracted_files": valid_files
                            })
                        saved = save_inventory()
                        if saved:
                            z_ok = (
                                f"✅ 已成功添加并保存 {disp_c} 的压缩包库存！\n📁 有效文件数：{len(valid_files)}\n🔐 密码 / 二次验证：{tfa_code}"
                                if is_zh
                                else f"✅ Successfully added & saved ZIP stock for {disp_c}!\n📁 Total valid files: {len(valid_files)}\n🔐 Password / 2FA: {tfa_code}"
                            )
                            bot.send_message(message.chat.id, z_ok, reply_markup=get_admin_panel_keyboard(user_id))
                        else:
                            z_warn = (
                                "⚠️ 库存已加入内存，但保存到数据库失败！请检查文件大小或数据库权限。"
                                if is_zh
                                else "⚠️ Stock added in memory but failed to save to Firebase! Check file size or Firebase permissions."
                            )
                            bot.send_message(message.chat.id, z_warn, reply_markup=get_admin_panel_keyboard(user_id))
            except Exception as e:
                pw_err = f"❌ 密码错误！\n错误详情：{str(e)}" if is_zh else f"❌ Password Error!\nError details: {str(e)}"
                bot.send_message(message.chat.id, pw_err, reply_markup=get_admin_panel_keyboard(user_id))
        return

    # 4. User Input States
    if state.startswith("waiting_for_txid_"):
        if is_deposit_disabled() and not is_dev(user_id):
            with state_lock:
                user_states.pop(user_id, None)
            bot.send_message(message.chat.id, get_deposit_disabled_msg(lang_code))
            return

        order_id = state.replace("waiting_for_txid_", "", 1)
        trx_text_clean = normalize_txid(text) if text else ""

        with deposit_lock:
            with state_lock:
                if trx_text_clean and trx_text_clean in used_txids:
                    bot.send_message(message.chat.id, t["txid_used"], parse_mode="HTML")
                    return
                if trx_text_clean:
                    used_txids.add(trx_text_clean)
                user_states.pop(user_id, None)
                dep_amt = user_amounts.get(user_id, get_global_min_deposit())
                dep_id = f"dep_{user_id}_{int(time.time())}_{random.randint(100, 999)}"
                dep_data = {
                    "user_id": user_id,
                    "amount": dep_amt,
                    "order_id": order_id,
                    "txid": trx_text_clean
                }
                pending_deposits[dep_id] = dep_data

        if trx_text_clean:
            submit_bg(save_used_txids)
        submit_bg(save_pending_deposit, dep_id, dep_data)

        admin_id = ADMIN_IDS[0]
        user_name = message.from_user.first_name or "N/A"
        username = f"@{message.from_user.username}" if message.from_user.username else "N/A"

        admin_markup = types.InlineKeyboardMarkup(row_width=2)
        admin_markup.add(
            types.InlineKeyboardButton("✅ Accept", callback_data=f"dep_accept_{dep_id}"),
            types.InlineKeyboardButton("❌ Reject", callback_data=f"dep_reject_{dep_id}")
        )

        trx_info = trx_text_clean if trx_text_clean else "Screenshot / Media"
        admin_notification = (
            f"💰 New Deposit Request!\n"
            f"──────────────────────\n"
            f"👤 User: {user_name} ({username})\n"
            f"🆔 User ID: {user_id}\n"
            f"📦 Order ID: {order_id}\n"
            f"💵 Amount: ${dep_amt:.2f}\n"
            f"Trx: {trx_info}\n"
            f"──────────────────────\n"
            f"Click buttons below to Accept or Reject:"
        )
        try:
            bot.copy_message(chat_id=admin_id, from_chat_id=message.chat.id, message_id=message.message_id)
            bot.send_message(admin_id, admin_notification, reply_markup=admin_markup)
        except Exception as e:
            print(f"Failed to send proof to admin: {e}")

        send_colored_main_menu_back(message.chat.id, t["proof_sent"], user_id)
        return

    if state.startswith("waiting_for_custom_qty_"):
        item_key = state.replace("waiting_for_custom_qty_", "", 1)
        try:
            qty = int(text.strip())
            if qty <= 0:
                bot.send_message(message.chat.id, t["invalid_qty_zero"])
                return
            with state_lock:
                user_states.pop(user_id, None)
            process_product_purchase(message.chat.id, user_id, item_key, qty)
        except ValueError:
            bot.send_message(message.chat.id, t["invalid_qty_num"])
        return

    if state == "waiting_for_custom_amount":
        if is_deposit_disabled() and not is_dev(user_id):
            with state_lock:
                user_states.pop(user_id, None)
            bot.send_message(message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        try:
            custom_amount = float(text.strip())
            min_limit = get_global_min_deposit()
            if custom_amount < min_limit:
                bot.send_message(message.chat.id, t["min_deposit_err"].format(min_limit=min_limit))
                return
            with state_lock:
                user_amounts[user_id] = custom_amount
                user_states[user_id] = "waiting_for_payment_method"
            send_colored_payment_methods(message.chat.id, user_id, custom_amount)
        except ValueError:
            bot.send_message(message.chat.id, t["invalid_amount"])
        return

    # 5. Country Code / Country Name Search when idle
    if not state and text and is_country_search_query(text):
        send_country_search_results(message.chat.id, user_id, text)
        return


def process_product_purchase(chat_id, user_id, item_key, qty):
    lang_code = get_lang(user_id)
    t = LANG[lang_code]

    with purchase_lock:
        with state_lock:
            if "Countries" in product_inventory and item_key in product_inventory["Countries"]["items"]:
                c_data = product_inventory["Countries"]["items"][item_key]
                price_per_unit = float(c_data.get("price", 1.00))
                zip_list = c_data.get("zip_files", [])
                accounts_list = c_data.get("accounts", [])
            else:
                c_data = None

            if not c_data:
                bot.send_message(chat_id, t["product_not_found"])
                return

            zip_total_files = sum(len(zf.get("extracted_files", [])) for zf in zip_list)
            total_stock = len(accounts_list) + zip_total_files
            if total_stock < qty:
                send_colored_insufficient_stock(chat_id, user_id, total_stock)
                return

            total_price = round(price_per_unit * qty, 2)
            user_balance = float(user_balances.get(user_id, 0.00))
            if user_balance < total_price:
                send_colored_insufficient_balance(chat_id, user_id, total_price, user_balance)
                return

            zip_snapshot = json.loads(json.dumps(zip_list))
            accounts_snapshot = json.loads(json.dumps(accounts_list))

            flag = get_country_flag(item_key, c_data.get("code", ""))
            display_country_name = format_country_display_name(
                item_key, c_data.get("names", {}).get(lang_code, item_key), lang_code
            )
            clean_en_name = format_country_display_name(item_key, item_key, "en")

            staged_deliveries = []
            try:
                for _ in range(qty):
                    while len(zip_snapshot) > 0 and len(zip_snapshot[0].get("extracted_files", [])) == 0:
                        zip_snapshot.pop(0)

                    if len(zip_snapshot) > 0:
                        zip_item = zip_snapshot[0]
                        if "zip_b64" in zip_item:
                            orig_zip_bytes = base64.b64decode(zip_item["zip_b64"])
                        else:
                            orig_zip_bytes = bytes(zip_item["zip_bytes"])
                        tfa_code = zip_item["2fa"]
                        files_in_zip = zip_item["extracted_files"]
                        target_file_name = files_in_zip.pop(0)
                        if len(files_in_zip) == 0:
                            zip_snapshot.pop(0)

                        single_zip_buffer = io.BytesIO()
                        with pyzipper.AESZipFile(
                            single_zip_buffer, 'w', compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
                        ) as new_zip:
                            new_zip.setpassword(tfa_code.encode('utf-8'))
                            with pyzipper.AESZipFile(io.BytesIO(orig_zip_bytes), 'r') as orig_zip:
                                orig_zip.setpassword(tfa_code.encode('utf-8'))
                                file_data = orig_zip.read(target_file_name)
                                new_zip.writestr(os.path.basename(target_file_name), file_data)
                        single_zip_buffer.seek(0)

                        staged_deliveries.append({
                            "kind": "zip",
                            "buffer": single_zip_buffer,
                            "file_short_name": os.path.basename(target_file_name),
                            "tfa": tfa_code,
                            "price": price_per_unit,
                            "purchase_text": f"Bought {clean_en_name} (ZIP file) for ${price_per_unit:.2f}"
                        })
                    elif len(accounts_snapshot) > 0:
                        purchased_item = accounts_snapshot.pop(0)
                        acc_num = purchased_item.get("number", "N/A")
                        acc_2fa = purchased_item.get("2fa", "N/A")

                        staged_deliveries.append({
                            "kind": "acc",
                            "num": acc_num,
                            "tfa": acc_2fa,
                            "price": price_per_unit,
                            "purchase_text": f"Bought {clean_en_name}: {acc_num} for ${price_per_unit:.2f}"
                        })
            except Exception as e:
                print(f"Error preparing product: {e}")
                bot.send_message(chat_id, t["deliver_err"].format(err=str(e)))
                return

            c_data["zip_files"] = zip_snapshot
            c_data["accounts"] = accounts_snapshot
            new_balance = round(user_balance - total_price, 2)
            user_balances[user_id] = new_balance
            now_ts = time.time()

            items_to_deliver = []
            for item in staged_deliveries:
                user_purchases.setdefault(user_id, []).append({
                    "text": item["purchase_text"],
                    "timestamp": now_ts
                })
                entry = dict(item)
                entry["balance"] = new_balance
                items_to_deliver.append(entry)

    for entry in items_to_deliver:
        try:
            if entry["kind"] == "zip":
                caption_txt = t["deliver_zip_caption"].format(
                    flag=flag,
                    name=display_country_name,
                    file=entry["file_short_name"],
                    tfa=entry["tfa"],
                    price=entry["price"],
                    balance=entry["balance"]
                )
                bot.send_document(
                    chat_id,
                    document=entry["buffer"],
                    visible_file_name=f"{display_country_name}_{entry['file_short_name']}.zip",
                    caption=caption_txt,
                    parse_mode="HTML"
                )
            else:
                success_text = t["deliver_acc_text"].format(
                    flag=flag,
                    name=display_country_name,
                    num=entry["num"],
                    tfa=entry["tfa"],
                    price=entry["price"],
                    balance=entry["balance"]
                )
                bot.send_message(chat_id, success_text, parse_mode="HTML")
        except Exception as e:
            print(f"Error sending item: {e}")

    if items_to_deliver:
        submit_bg(save_user_data, user_id)
        submit_bg(save_inventory)


@bot.callback_query_handler(func=lambda call: True)
def handle_inline_clicks(call):
    global DEPOSIT_DISABLED, ADMIN_SHUTDOWN_ENABLED, DEPOSIT_NOTE, ADMIN_SHUTDOWN_NOTE
    user_id = call.from_user.id
    ensure_user_registered(user_id)

    lang_code = get_lang(user_id)
    is_zh = lang_code == "zh"
    t = LANG[lang_code]

    # Dev Panel & Deposit Control Sub-Menu
    if call.data == "admin_panel_deposit_control":
        if not is_dev(user_id):
            bot.answer_callback_query(call.id, "Dev only", show_alert=True)
            return
        with state_lock:
            user_states.pop(user_id, None)
        bot.answer_callback_query(call.id)
        try:
            bot.edit_message_text(
                get_panel_deposit_control_text(user_id),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_panel_deposit_control_keyboard(user_id)
            )
        except Exception:
            bot.send_message(
                call.message.chat.id,
                get_panel_deposit_control_text(user_id),
                reply_markup=get_panel_deposit_control_keyboard(user_id)
            )
        return

    if call.data == "admin_toggle_shutdown":
        if not is_dev(user_id):
            bot.answer_callback_query(call.id, "Dev only", show_alert=True)
            return
        with state_lock:
            user_states.pop(user_id, None)
            ADMIN_SHUTDOWN_ENABLED = not ADMIN_SHUTDOWN_ENABLED
            now_shut = ADMIN_SHUTDOWN_ENABLED
        submit_bg(save_bot_flags, user_id)
        bot.answer_callback_query(
            call.id,
            ("管理面板已关停" if now_shut else "管理面板已开启") if is_zh else ("Admin Panel Disabled" if now_shut else "Admin Panel Enabled"),
            show_alert=False
        )
        try:
            bot.edit_message_text(
                get_panel_deposit_control_text(user_id),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_panel_deposit_control_keyboard(user_id)
            )
        except Exception:
            pass
        return

    if call.data == "admin_edit_shutdown_note":
        if not is_dev(user_id):
            bot.answer_callback_query(call.id, "Dev only", show_alert=True)
            return
        with state_lock:
            user_states[user_id] = "waiting_for_dev_shutdown_note_edit"
            cur_note = ADMIN_SHUTDOWN_NOTE
        bot.answer_callback_query(call.id)
        prompt = (
            f"✏️ 编辑管理面板备注\n\n当前备注：{cur_note or '无'}\n\n请输入新备注（清除请发送 `-`）："
            if is_zh
            else f"✏️ Edit Admin Panel Note\n\nCurrent Note: {cur_note or 'None'}\n\nEnter new note (send `-` to clear):"
        )
        bot.send_message(call.message.chat.id, prompt)
        return

    if call.data == "admin_toggle_deposit":
        if not is_dev(user_id):
            bot.answer_callback_query(call.id, "Dev only", show_alert=True)
            return
        with state_lock:
            user_states.pop(user_id, None)
            DEPOSIT_DISABLED = not DEPOSIT_DISABLED
            now_dep_off = DEPOSIT_DISABLED
        submit_bg(save_bot_flags, user_id)
        bot.answer_callback_query(
            call.id,
            ("用户充值已关闭" if now_dep_off else "用户充值已开启") if is_zh else ("User Deposit Disabled" if now_dep_off else "User Deposit Enabled"),
            show_alert=False
        )
        try:
            bot.edit_message_text(
                get_panel_deposit_control_text(user_id),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_panel_deposit_control_keyboard(user_id)
            )
        except Exception:
            pass
        return

    if call.data == "admin_edit_deposit_note":
        if not is_dev(user_id):
            bot.answer_callback_query(call.id, "Dev only", show_alert=True)
            return
        with state_lock:
            user_states[user_id] = "waiting_for_dev_deposit_note_edit"
            cur_note = DEPOSIT_NOTE
        bot.answer_callback_query(call.id)
        prompt = (
            f"✏️ 编辑用户充值备注\n\n当前备注：{cur_note or '无'}\n\n请输入新备注（清除请发送 `-`）："
            if is_zh
            else f"✏️ Edit User Deposit Note\n\nCurrent Note: {cur_note or 'None'}\n\nEnter new note (send `-` to clear):"
        )
        bot.send_message(call.message.chat.id, prompt)
        return

    # Main Menu Callbacks
    if call.data == "menu_products":
        bot.answer_callback_query(call.id)
        send_colored_countries_menu(call.message.chat.id, user_id, call.message.message_id)
        return

    if call.data == "menu_deposit":
        if is_deposit_disabled() and not is_dev(user_id):
            bot.answer_callback_query(call.id, "Deposit disabled", show_alert=False)
            bot.send_message(call.message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        with state_lock:
            user_states[user_id] = "waiting_for_deposit"
        bot.answer_callback_query(call.id)
        send_colored_select_amount_menu(call.message.chat.id, user_id, call.message.message_id)
        return

    if call.data == "menu_support":
        bot.answer_callback_query(call.id)
        support_msg = t["support"].format(support_user=support_admin_username)
        try:
            bot.edit_message_text(support_msg, call.message.chat.id, call.message.message_id, reply_markup=get_account_keyboard(user_id))
        except Exception:
            bot.send_message(call.message.chat.id, support_msg, reply_markup=get_account_keyboard(user_id))
        return

    if call.data == "menu_account":
        bot.answer_callback_query(call.id)
        send_colored_account_menu(call.message.chat.id, call.from_user, user_id, call.message.message_id)
        return

    if call.data in ["menu_lang", "lang_toggle"]:
        with state_lock:
            user_states.pop(user_id, None)
        alert_text = toggle_user_language(user_id)
        bot.answer_callback_query(call.id, alert_text)
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        open_main_menu(call.message.chat.id, user_id)
        return

    if call.data == "menu_rules":
        bot.answer_callback_query(call.id)
        send_colored_rules_menu(call.message.chat.id, user_id, call.message.message_id)
        return

    if call.data == "menu_admin":
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, "无权访问" if is_zh else "Unauthorized", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        if is_admin_shutdown() and not is_dev(user_id):
            bot.send_message(call.message.chat.id, get_admin_shutdown_msg(lang_code))
            return
        with state_lock:
            user_states[user_id] = "waiting_for_admin_password"
        bot.send_message(call.message.chat.id, "🔐 请输入管理面板密码：" if is_zh else "🔐 Please enter the Admin Panel password:")
        return

    if call.data == "admin_payment_settings":
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, "无权访问" if is_zh else "Unauthorized", show_alert=True)
            return
        with state_lock:
            user_states.pop(user_id, None)
        bot.answer_callback_query(call.id, "支付设置" if is_zh else "Payment Settings")
        try:
            bot.edit_message_text(
                get_payment_settings_text(lang_code),
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=get_payment_settings_keyboard(lang_code)
            )
        except Exception:
            bot.send_message(
                call.message.chat.id,
                get_payment_settings_text(lang_code),
                parse_mode="HTML",
                reply_markup=get_payment_settings_keyboard(lang_code)
            )
        return

    if call.data.startswith("admin_edit_pay_addr_"):
        if not is_admin(user_id):
            return
        net_key = call.data.replace("admin_edit_pay_addr_", "", 1)
        if net_key not in ("trc20", "bep20"):
            return
        current_addr = get_payment_method_cfg(net_key)["address"]
        with state_lock:
            user_states[user_id] = f"waiting_for_pay_addr_{net_key}"
        net_label = "USDT (TRC20)" if net_key == "trc20" else "USDT (BEP20)"
        bot.answer_callback_query(call.id, net_label)
        try:
            prompt_a = (
                f"✏️ 修改 {net_label} 收款地址\n\n当前地址：<code>{current_addr}</code>\n\n请输入新的钱包地址："
                if is_zh
                else f"✏️ Edit {net_label} Wallet Address\n\nCurrent Address: <code>{current_addr}</code>\n\nPlease send the new wallet address:"
            )
            bot.edit_message_text(prompt_a, call.message.chat.id, call.message.message_id, parse_mode="HTML")
        except Exception:
            pass
        return

    if call.data.startswith("admin_edit_pay_min_"):
        if not is_admin(user_id):
            return
        net_key = call.data.replace("admin_edit_pay_min_", "", 1)
        if net_key not in ("trc20", "bep20"):
            return
        current_min = get_payment_method_cfg(net_key)["min_deposit"]
        with state_lock:
            user_states[user_id] = f"waiting_for_pay_min_{net_key}"
        net_label = "USDT (TRC20)" if net_key == "trc20" else "USDT (BEP20)"
        bot.answer_callback_query(call.id, net_label)
        try:
            prompt_m = (
                f"💵 修改 {net_label} 最低充值金额\n\n当前最低充值：<code>${current_min:.2f}</code>\n\n请输入新的最低充值金额（例如：3 或 5）："
                if is_zh
                else f"💵 Edit {net_label} Minimum Deposit\n\nCurrent Min Deposit: <code>${current_min:.2f}</code>\n\nPlease send new minimum deposit (e.g., 3 or 5):"
            )
            bot.edit_message_text(prompt_m, call.message.chat.id, call.message.message_id, parse_mode="HTML")
        except Exception:
            pass
        return

    if call.data == "admin_change_support":
        if not is_admin(user_id):
            return
        with state_lock:
            user_states[user_id] = "waiting_for_new_support_username"
        bot.answer_callback_query(call.id, "修改客服账号" if is_zh else "Change Support Username")
        try:
            sup_prompt = (
                "📞 修改客服账号\n\n请输入新的客服用户名（例如：@YourUsername）："
                if is_zh
                else "📞 Change Support Username\n\nPlease send new support username (e.g., @YourUsername):"
            )
            bot.edit_message_text(sup_prompt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    if call.data.startswith("dep_accept_") or call.data.startswith("dep_reject_"):
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, "无权访问" if is_zh else "Unauthorized", show_alert=True)
            return

        if call.data.startswith("dep_accept_"):
            action = "accept"
            dep_id = call.data.replace("dep_accept_", "", 1)
        else:
            action = "reject"
            dep_id = call.data.replace("dep_reject_", "", 1)

        with deposit_lock:
            with state_lock:
                dep_info = pending_deposits.pop(dep_id, None)
                if dep_info is not None:
                    target_uid = int(dep_info["user_id"])
                    amount = float(dep_info["amount"])
                    order_id = dep_info["order_id"]
                    if action == "accept":
                        old_bal = user_balances.get(target_uid, 0.0)
                        new_bal = round(old_bal + amount, 2)
                        user_balances[target_uid] = new_bal
                        user_deposits.setdefault(target_uid, []).append({
                            "text": f"Deposited ${amount:.2f} (Order: {order_id})",
                            "timestamp": time.time()
                        })
                    else:
                        txid_val = normalize_txid(dep_info.get("txid", ""))
                        if txid_val and txid_val in used_txids:
                            used_txids.remove(txid_val)

        if dep_info is not None:
            submit_bg(remove_pending_deposit, dep_id)
            target_t = LANG[get_lang(target_uid)]

            if action == "accept":
                submit_bg(save_user_data, target_uid)
                bot.answer_callback_query(call.id, "充值已通过并入账！" if is_zh else "Deposit Accepted & Credited!", show_alert=True)
                try:
                    acc_adm_txt = (
                        f"✅ 充值已通过！\n订单编号：{order_id}\n已为用户 {target_uid} 入账：${amount:.2f}"
                        if is_zh
                        else f"✅ Deposit Accepted!\nOrder ID: {order_id}\nCredited Amount: ${amount:.2f} to User {target_uid}"
                    )
                    bot.edit_message_text(acc_adm_txt, call.message.chat.id, call.message.message_id)
                except Exception:
                    pass
                try:
                    accepted_msg = target_t["dep_accepted_user"].format(amount=amount, new_balance=new_bal)
                    send_colored_deposit_status(target_uid, accepted_msg, accepted=True)
                except Exception:
                    pass
            else:
                submit_bg(save_used_txids)
                bot.answer_callback_query(call.id, "充值已拒绝！" if is_zh else "Deposit Rejected!", show_alert=True)
                try:
                    rej_adm_txt = (
                        f"❌ 充值已拒绝！\n订单编号：{order_id}（用户：{target_uid}）"
                        if is_zh
                        else f"❌ Deposit Rejected!\nOrder ID: {order_id} for User {target_uid}"
                    )
                    bot.edit_message_text(rej_adm_txt, call.message.chat.id, call.message.message_id)
                except Exception:
                    pass
                try:
                    rejected_msg = target_t["dep_rejected_user"].format(order_id=order_id)
                    send_colored_deposit_status(target_uid, rejected_msg, accepted=False)
                except Exception:
                    pass
        else:
            bot.answer_callback_query(call.id, "该申请已处理或已过期！" if is_zh else "Request already processed or expired!", show_alert=True)
        return

    if call.data.startswith("send_order_id_"):
        if is_deposit_disabled() and not is_dev(user_id):
            bot.answer_callback_query(call.id, "Deposit disabled", show_alert=False)
            bot.send_message(call.message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        order_id = call.data.replace("send_order_id_", "", 1)
        with state_lock:
            user_states[user_id] = f"waiting_for_txid_{order_id}"
        bot.answer_callback_query(call.id)

        prompt_text = t["txid_prompt"].format(order_id=order_id)
        try:
            bot.edit_message_text(prompt_text, call.message.chat.id, call.message.message_id, parse_mode="HTML")
        except Exception:
            bot.send_message(call.message.chat.id, prompt_text, parse_mode="HTML")
        return

    if call.data == "admin_management":
        if not is_admin(user_id):
            bot.answer_callback_query(call.id, "无权访问" if is_zh else "Unauthorized", show_alert=True)
            return
        bot.answer_callback_query(call.id, "用户管理" if is_zh else "Management")
        with state_lock:
            total_users = len(all_users)
        text = (
            f"👥 用户与余额管理\n──────────────────────\n👥 总用户数：{total_users}\n──────────────────────\n请选择下方选项："
            if is_zh
            else f"👥 Management\n──────────────────────\n👥 Total Users: {total_users}\n──────────────────────\nSelect option below:"
        )
        try:
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=get_management_keyboard(user_id))
        except Exception:
            bot.send_message(call.message.chat.id, text, reply_markup=get_management_keyboard(user_id))
        return

    if call.data.startswith("mgmt_users_"):
        if not is_admin(user_id):
            return
        try:
            page = int(call.data.replace("mgmt_users_", "", 1))
        except Exception:
            page = 0
        bot.answer_callback_query(call.id, f"第 {page+1} 页" if is_zh else f"Page {page+1}")
        markup, total_pages, total = get_users_list_keyboard(page, lang_code=lang_code)
        text = (
            f"👥 全部用户列表\n──────────────────────\n总用户数：{total}\n点击用户可编辑余额："
            if is_zh
            else f"👥 All Users List\n──────────────────────\nTotal Users: {total}\nClick a user to edit balance:"
        )
        try:
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    if call.data == "mgmt_search_user":
        if not is_admin(user_id):
            return
        with state_lock:
            user_states[user_id] = "waiting_for_mgmt_search"
        bot.answer_callback_query(call.id, "搜索用户" if is_zh else "Search User")
        try:
            s_txt = "🔍 搜索用户\n\n请输入用户编号（例如：123456789）：" if is_zh else "🔍 Search User\n\nPlease send User ID (e.g., 123456789):"
            bot.edit_message_text(s_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    if call.data == "mgmt_top_balance":
        if not is_admin(user_id):
            return
        bot.answer_callback_query(call.id, "余额排行" if is_zh else "Top Balance")
        with state_lock:
            top = sorted(all_users, key=lambda u: user_balances.get(int(u), 0.0), reverse=True)[:10]
            balances_copy = dict(user_balances)
        markup = types.InlineKeyboardMarkup(row_width=1)
        for uid in top:
            bal = balances_copy.get(int(uid), 0.0)
            markup.add(types.InlineKeyboardButton(f"👤 {uid} | 💰 ${bal:.2f}", callback_data=f"mgmt_user_{uid}"))
        markup.add(types.InlineKeyboardButton("🔙 返回用户管理" if is_zh else "🔙 Back to Management", callback_data="admin_management"))
        try:
            top_hdr = "💰 余额前 10 用户：" if is_zh else "💰 Top 10 Balance Users:"
            bot.edit_message_text(top_hdr, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    if call.data.startswith("mgmt_user_"):
        if not is_admin(user_id):
            return
        try:
            target_uid = int(call.data.replace("mgmt_user_", "", 1))
        except Exception:
            return
        bot.answer_callback_query(call.id, f"用户 {target_uid}" if is_zh else f"User {target_uid}")
        try:
            bot.edit_message_text(get_user_detail_text(target_uid, lang_code), call.message.chat.id, call.message.message_id, reply_markup=get_user_detail_keyboard(target_uid, lang_code))
        except Exception:
            bot.send_message(call.message.chat.id, get_user_detail_text(target_uid, lang_code), reply_markup=get_user_detail_keyboard(target_uid, lang_code))
        return

    if call.data.startswith("mgmt_bal_add_") or call.data.startswith("mgmt_bal_sub_") or call.data.startswith("mgmt_bal_set_"):
        if not is_admin(user_id):
            return
        rest = call.data.replace("mgmt_bal_", "", 1)
        if "_" not in rest:
            return
        action, target_str = rest.rsplit("_", 1)
        try:
            target_uid_int = int(target_str)
        except Exception:
            return
        with state_lock:
            user_states[user_id] = f"waiting_for_mgmt_bal_{action}_{target_uid_int}"
            old_bal = user_balances.get(target_uid_int, 0.0)
        label = (
            {"add": "➕ 增加余额", "sub": "➖ 扣减余额", "set": "✏️ 设置余额"}.get(action, "余额操作")
            if is_zh
            else {"add": "➕ Add Balance", "sub": "➖ Subtract Balance", "set": "✏️ Set Balance"}.get(action, "Balance")
        )
        bot.answer_callback_query(call.id, label)
        try:
            bal_prompt = (
                f"{label}\n\n👤 用户编号：{target_uid_int}\n💰 当前余额：${old_bal:.2f}\n\n请输入金额（例如：10）："
                if is_zh
                else f"{label}\n\n👤 User ID: {target_uid_int}\n💰 Current Balance: ${old_bal:.2f}\n\nPlease send amount (e.g., 10):"
            )
            bot.edit_message_text(bal_prompt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    if call.data.startswith("mgmt_bal_reset_"):
        if not is_admin(user_id):
            return
        try:
            target_uid = int(call.data.replace("mgmt_bal_reset_", "", 1))
        except Exception:
            return
        with state_lock:
            old_bal = user_balances.get(target_uid, 0.0)
            user_balances[target_uid] = 0.0
        submit_bg(save_user_data, target_uid)
        bot.answer_callback_query(call.id, "余额已重置为 $0" if is_zh else "Balance Reset to $0", show_alert=True)
        try:
            rst_adm = (
                f"✅ 余额已重置！\n\n👤 用户编号：{target_uid}\n💰 原余额：${old_bal:.2f} → 新余额：$0.00"
                if is_zh
                else f"✅ Balance Reset!\n\n👤 User ID: {target_uid}\n💰 Old: ${old_bal:.2f} → New: $0.00"
            )
            bot.edit_message_text(rst_adm, call.message.chat.id, call.message.message_id, reply_markup=get_user_detail_keyboard(target_uid, lang_code))
        except Exception:
            pass
        try:
            target_lang = get_lang(target_uid)
            reset_txt = "💰 管理员已将您的余额重置为 $0.00。" if target_lang == "zh" else "💰 Your balance has been reset to $0.00 by Admin."
            bot.send_message(target_uid, reset_txt)
        except Exception:
            pass
        return

    if call.data.startswith("mgmt_hist_pur_"):
        if not is_admin(user_id):
            return
        try:
            target_uid = int(call.data.replace("mgmt_hist_pur_", "", 1))
        except Exception:
            return
        with state_lock:
            pur = list(user_purchases.get(target_uid, []))
        empty_p = "暂无购买记录。" if is_zh else "No purchases yet."
        txt = "\n".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in pur[-20:]]) or empty_p
        bot.answer_callback_query(call.id, "购买记录" if is_zh else "Purchase History")
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔙 返回" if is_zh else "🔙 Back", callback_data=f"mgmt_user_{target_uid}"))
        try:
            pur_hdr = f"📦 购买记录 - {target_uid}\n──────────────────────\n{txt}" if is_zh else f"📦 Purchase History - {target_uid}\n──────────────────────\n{txt}"
            bot.edit_message_text(pur_hdr, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    if call.data.startswith("mgmt_hist_dep_"):
        if not is_admin(user_id):
            return
        try:
            target_uid = int(call.data.replace("mgmt_hist_dep_", "", 1))
        except Exception:
            return
        with state_lock:
            dep = list(user_deposits.get(target_uid, []))
        empty_d = "暂无充值记录。" if is_zh else "No deposits yet."
        txt = "\n".join([d.get("text", "") if isinstance(d, dict) else str(d) for d in dep[-20:]]) or empty_d
        bot.answer_callback_query(call.id, "充值记录" if is_zh else "Deposit History")
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔙 返回" if is_zh else "🔙 Back", callback_data=f"mgmt_user_{target_uid}"))
        try:
            dep_hdr = f"💰 充值记录 - {target_uid}\n──────────────────────\n{txt}" if is_zh else f"💰 Deposit History - {target_uid}\n──────────────────────\n{txt}"
            bot.edit_message_text(dep_hdr, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    if call.data == "back_to_account":
        bot.answer_callback_query(call.id)
        send_colored_account_menu(call.message.chat.id, call.from_user, user_id, call.message.message_id)
        return

    if call.data.startswith("qty_other_"):
        item_key = call.data.replace("qty_other_", "", 1)
        with state_lock:
            user_states[user_id] = f"waiting_for_custom_qty_{item_key}"
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, t["enter_custom_qty"])
        return

    if call.data.startswith("qty_"):
        remainder = call.data.replace("qty_", "", 1)
        if "_" not in remainder:
            return
        item_key, qty_str = remainder.rsplit("_", 1)
        try:
            qty = int(qty_str)
            if qty <= 0:
                return
        except ValueError:
            return
        bot.answer_callback_query(call.id)
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        process_product_purchase(call.message.chat.id, user_id, item_key, qty)
        return

    elif call.data.startswith("select_country_"):
        country = call.data.replace("select_country_", "", 1)
        with state_lock:
            c_data = dict(product_inventory["Countries"]["items"].get(country, {}))
        price = c_data.get("price", 1.00)
        c_code = c_data.get("code", "")
        flag = get_country_flag(country, c_code)
        clean_name = format_country_display_name(country, c_data.get("names", {}).get(lang_code, country), lang_code)
        bot.answer_callback_query(call.id, clean_name)
        zip_stock_count = sum(len(zf.get("extracted_files", [])) for zf in c_data.get("zip_files", []))
        stock_count = len(c_data.get("accounts", [])) + zip_stock_count

        country_detail_text = t["country_detail"].format(
            flag=flag,
            name=clean_name,
            code=c_code,
            price=price,
            stock=stock_count
        )
        detail_kb = [
            [{"text": t["select_qty_btn"], "callback_data": f"buy_country_{country}", "style": "success"}],
            [{"text": t["back"], "callback_data": "back_to_products_menu", "style": "primary"}]
        ]
        try:
            res = http_session.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": call.message.chat.id,
                    "message_id": call.message.message_id,
                    "text": country_detail_text,
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps({"inline_keyboard": detail_kb})
                },
                timeout=10
            )
            if res.status_code == 200:
                return
        except Exception:
            pass

        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton(t["select_qty_btn"], callback_data=f"buy_country_{country}"),
            types.InlineKeyboardButton(t["back"], callback_data="back_to_products_menu")
        )
        try:
            bot.edit_message_text(country_detail_text, call.message.chat.id, call.message.message_id, parse_mode="HTML", reply_markup=markup)
        except Exception:
            pass
        return

    elif call.data.startswith("buy_country_"):
        country = call.data.replace("buy_country_", "", 1)
        with state_lock:
            c_data = dict(product_inventory["Countries"]["items"].get(country, {}))
        clean_name = format_country_display_name(country, c_data.get("names", {}).get(lang_code, country), lang_code)
        bot.answer_callback_query(call.id, clean_name)
        send_colored_quantity_menu(call.message.chat.id, user_id, country, call.message.message_id)
        return

    elif call.data == "admin_broadcast_start":
        if not is_admin(user_id):
            return
        with state_lock:
            user_states[user_id] = "waiting_for_broadcast_message"
        bot.answer_callback_query(call.id, "群发模式" if is_zh else "Broadcast Mode")
        try:
            bc_txt = (
                "📢 全员群发系统\n\n请发送您想群发给所有用户的文字、图片、视频或文件："
                if is_zh
                else "📢 Broadcast System\n\nPlease send the message, photo, video or file that you want to send to all users:"
            )
            bot.edit_message_text(bc_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    elif call.data == "admin_add_country":
        if not is_admin(user_id):
            return
        with state_lock:
            user_states[user_id] = "waiting_for_new_country"
        bot.answer_callback_query(call.id, "添加国家" if is_zh else "Add Country")
        try:
            ac_txt = "🌍 请输入新国家名称（例如：Canada）：" if is_zh else "🌍 Enter new country name (e.g., Canada):"
            bot.edit_message_text(ac_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    elif call.data == "admin_edit_delete_countries_menu":
        if not is_admin(user_id):
            return
        markup = types.InlineKeyboardMarkup(row_width=1)
        with state_lock:
            proto_items = list(product_inventory.get("Countries", {}).get("items", {}).items())
        if proto_items:
            for c_name, c_val in proto_items:
                flag = get_country_flag(c_name, c_val.get("code", ""))
                clean_c = format_country_display_name(c_name, c_val.get("names", {}).get("zh" if is_zh else "en", c_name), "zh" if is_zh else "en")
                markup.add(
                    types.InlineKeyboardButton(f"💵 修改价格：{flag} {clean_c}" if is_zh else f"💵 Edit Price: {flag} {clean_c}", callback_data=f"admin_edit_price_{c_name}"),
                    types.InlineKeyboardButton(f"✏️ 重命名：{flag} {clean_c}" if is_zh else f"✏️ Rename: {flag} {clean_c}", callback_data=f"admin_rename_country_{c_name}"),
                    types.InlineKeyboardButton(f"❌ 删除：{flag} {clean_c}" if is_zh else f"❌ Delete: {flag} {clean_c}", callback_data=f"admin_delete_country_{c_name}")
                )
        markup.add(types.InlineKeyboardButton(t["back"], callback_data="admin_back"))
        bot.answer_callback_query(call.id, "国家管理" if is_zh else "Countries Edit Menu")
        try:
            ed_hdr = "🌐 国家管理：\n请在下方选择要操作的国家功能：" if is_zh else "🌐 Manage Countries:\nSelect an option for a country below:"
            bot.edit_message_text(ed_hdr, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    elif call.data.startswith("admin_edit_price_"):
        if not is_admin(user_id):
            return
        country_name = call.data.replace("admin_edit_price_", "", 1)
        with state_lock:
            user_states[user_id] = f"waiting_for_edit_price_{country_name}"
            c_info = product_inventory["Countries"]["items"].get(country_name, {})
            current_price = c_info.get("price", 1.00)
            disp_c = format_country_display_name(country_name, c_info.get("names", {}).get("zh" if is_zh else "en", country_name), "zh" if is_zh else "en")
        bot.answer_callback_query(call.id, f"修改价格 {disp_c}" if is_zh else f"Edit Price {disp_c}")
        try:
            ep_txt = (
                f"💵 修改 {disp_c} 的价格\n\n当前价格：${current_price:.2f}\n\n请输入新价格（例如：1.50 或 2）："
                if is_zh
                else f"💵 Edit Price for {disp_c}\n\nCurrent Price: ${current_price:.2f}\n\nPlease send new price (e.g., 1.50 or 2):"
            )
            bot.edit_message_text(ep_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    elif call.data.startswith("admin_rename_country_"):
        if not is_admin(user_id):
            return
        country_name = call.data.replace("admin_rename_country_", "", 1)
        with state_lock:
            user_states[user_id] = f"waiting_for_rename_country_{country_name}"
            c_info = product_inventory["Countries"]["items"].get(country_name, {})
            disp_c = format_country_display_name(country_name, c_info.get("names", {}).get("zh" if is_zh else "en", country_name), "zh" if is_zh else "en")
        bot.answer_callback_query(call.id, f"重命名 {disp_c}" if is_zh else f"Rename {disp_c}")
        try:
            rn_txt = f"✏️ 请输入 {disp_c} 的新名称：" if is_zh else f"✏️ Enter new name for country {disp_c}:"
            bot.edit_message_text(rn_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    elif call.data.startswith("admin_delete_country_"):
        if not is_admin(user_id):
            return
        country_name = call.data.replace("admin_delete_country_", "", 1)
        with state_lock:
            proto_items = product_inventory.get("Countries", {}).get("items", {})
            deleted = False
            if country_name in proto_items:
                del proto_items[country_name]
                deleted = True
            remaining_items = list(proto_items.items())
        if deleted:
            submit_bg(save_inventory)
            bot.answer_callback_query(call.id, f"已删除 {country_name}" if is_zh else f"Deleted {country_name}")
            markup = types.InlineKeyboardMarkup(row_width=1)
            for c, c_val in remaining_items:
                flag = get_country_flag(c, c_val.get("code", ""))
                clean_c = format_country_display_name(c, c_val.get("names", {}).get("zh" if is_zh else "en", c), "zh" if is_zh else "en")
                markup.add(
                    types.InlineKeyboardButton(f"💵 修改价格：{flag} {clean_c}" if is_zh else f"💵 Edit Price: {flag} {clean_c}", callback_data=f"admin_edit_price_{c}"),
                    types.InlineKeyboardButton(f"✏️ 重命名：{flag} {clean_c}" if is_zh else f"✏️ Rename: {flag} {clean_c}", callback_data=f"admin_rename_country_{c}"),
                    types.InlineKeyboardButton(f"❌ 删除：{flag} {clean_c}" if is_zh else f"❌ Delete: {flag} {clean_c}", callback_data=f"admin_delete_country_{c}")
                )
            markup.add(types.InlineKeyboardButton(t["back"], callback_data="admin_back"))
            try:
                dl_txt = (
                    f"✅ 已成功删除国家 {country_name}！\n\n🌐 国家管理："
                    if is_zh
                    else f"✅ Country {country_name} deleted successfully!\n\n🌐 Manage Countries:"
                )
                bot.edit_message_text(dl_txt, call.message.chat.id, call.message.message_id, reply_markup=markup)
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "未找到该国家" if is_zh else "Country not found", show_alert=True)
        return

    elif call.data == "admin_add_zip_menu":
        if not is_admin(user_id):
            return
        markup = types.InlineKeyboardMarkup(row_width=1)
        with state_lock:
            items_snapshot = list(product_inventory["Countries"]["items"].items())
        for c, c_val in items_snapshot:
            flag = get_country_flag(c, c_val.get("code", ""))
            clean_c = format_country_display_name(c, c_val.get("names", {}).get("zh" if is_zh else "en", c), "zh" if is_zh else "en")
            markup.add(types.InlineKeyboardButton(f"🗂️ {flag} {clean_c}", callback_data=f"select_zip_country_{c}"))
        markup.add(types.InlineKeyboardButton(t["back"], callback_data="admin_back"))
        bot.answer_callback_query(call.id, "上传压缩包" if is_zh else "ZIP Menu")
        try:
            zm_txt = "请选择要上传压缩包库存的国家：" if is_zh else "Select country to upload ZIP file stock:"
            bot.edit_message_text(zm_txt, call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception:
            pass
        return

    elif call.data.startswith("select_zip_country_"):
        if not is_admin(user_id):
            return
        country_name = call.data.replace("select_zip_country_", "", 1)
        with state_lock:
            temp_admin_data[user_id] = country_name
            user_states[user_id] = "waiting_for_zip_file"
            c_info = product_inventory["Countries"]["items"].get(country_name, {})
            disp_c = format_country_display_name(country_name, c_info.get("names", {}).get("zh" if is_zh else "en", country_name), "zh" if is_zh else "en")
        bot.answer_callback_query(call.id, disp_c)
        try:
            sz_txt = f"📁 请发送 {disp_c} 的 .zip 压缩包文件：" if is_zh else f"📁 Please send the .zip file for {disp_c}:"
            bot.edit_message_text(sz_txt, call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        return

    elif call.data == "admin_back":
        if not is_admin(user_id):
            return
        with state_lock:
            user_states.pop(user_id, None)
        try:
            bot.edit_message_text(get_admin_panel_text(user_id), call.message.chat.id, call.message.message_id, reply_markup=get_admin_panel_keyboard(user_id))
        except Exception:
            pass
        return

    elif call.data == "noop":
        bot.answer_callback_query(call.id)
        return

    if call.data in ["btn_deposit_open", "dep_confirm", "▲ Deposit"]:
        if is_deposit_disabled() and not is_dev(user_id):
            bot.answer_callback_query(call.id, "Deposit disabled", show_alert=False)
            bot.send_message(call.message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        bot.answer_callback_query(call.id)
        send_colored_select_amount_menu(call.message.chat.id, user_id, call.message.message_id)
        return

    elif call.data.startswith("amt_"):
        if is_deposit_disabled() and not is_dev(user_id):
            bot.answer_callback_query(call.id, "Deposit disabled", show_alert=False)
            bot.send_message(call.message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        if call.data == "amt_other":
            with state_lock:
                user_states[user_id] = "waiting_for_custom_amount"
            bot.answer_callback_query(call.id)
            min_limit = get_global_min_deposit()
            send_colored_main_menu_back(call.message.chat.id, t["deposit_select_amt"].format(min_limit=min_limit), user_id)
        else:
            try:
                selected_val = float(call.data.split("_", 1)[1])
                with state_lock:
                    user_amounts[user_id] = selected_val
                    user_states[user_id] = "waiting_for_payment_method"
                bot.answer_callback_query(call.id)
                send_colored_payment_methods(call.message.chat.id, user_id, selected_val, call.message.message_id)
            except Exception:
                pass
        return

    elif call.data in ["order_usdt_trc20", "order_usdt_bep20"]:
        if is_deposit_disabled() and not is_dev(user_id):
            bot.answer_callback_query(call.id, "Deposit disabled", show_alert=False)
            bot.send_message(call.message.chat.id, get_deposit_disabled_msg(lang_code))
            return
        with state_lock:
            current_amount = user_amounts.get(user_id, get_global_min_deposit())

        if call.data == "order_usdt_trc20":
            net_cfg = get_payment_method_cfg("trc20")
            if current_amount < net_cfg["min_deposit"]:
                bot.answer_callback_query(call.id, t["min_network"].format(min_limit=net_cfg["min_deposit"]), show_alert=True)
                return
            order_id = f"ORD-{random.randint(100000, 999999)}"
            current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            calculated_val = current_amount * (10.016 / 10.0)
            send_val = f"{calculated_val:.3f} USDT"
            credit_val = f"${current_amount:.2f}"
            currency_type = "USDT · TRC20"
            wallet_address = net_cfg["address"]
            network_name = "Tron (TRC20)"
        else:
            net_cfg = get_payment_method_cfg("bep20")
            if current_amount < net_cfg["min_deposit"]:
                bot.answer_callback_query(call.id, t["min_network"].format(min_limit=net_cfg["min_deposit"]), show_alert=True)
                return
            order_id = f"ORD-{random.randint(100000, 999999)}"
            current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            calculated_val = current_amount * (10.076 / 10.0)
            send_val = f"{calculated_val:.3f} USDT"
            credit_val = f"${current_amount:.2f}"
            currency_type = "USDT · BEP20"
            wallet_address = net_cfg["address"]
            network_name = "BNB Smart Chain (BEP20)"

        with state_lock:
            temp_admin_data[f"order_temp_{user_id}"] = {"order_id": order_id, "method": currency_type}
            deposit_text = f"Order: {order_id} | Amt: ${current_amount:.2f} ({currency_type}) | Time: {current_time}"
            user_deposits.setdefault(user_id, []).append({"text": deposit_text, "timestamp": time.time()})

        submit_bg(save_user_data, user_id)

        order_text = t["order_box"].format(
            currency=currency_type,
            send_num=f"{calculated_val:.3f}",
            credit=credit_val,
            order_id=order_id,
            network=network_name,
            address=wallet_address,
            expires=current_time,
            send_val=send_val,
            amount=current_amount
        )
        bot.answer_callback_query(call.id)
        send_colored_order_created(call.message.chat.id, user_id, order_text, order_id, call.message.message_id)
        return

    elif call.data == "back_to_products_menu":
        bot.answer_callback_query(call.id)
        send_colored_countries_menu(call.message.chat.id, user_id, call.message.message_id)
        return

    elif call.data in ["go_main_menu", "dep_cancel"]:
        bot.answer_callback_query(call.id)
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        open_main_menu(call.message.chat.id, user_id)


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 8080))
    print(f"Webhook Bot is running on port {port}...")
    app.run(host='0.0.0.0', port=port, threaded=True)
