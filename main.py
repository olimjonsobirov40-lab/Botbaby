import os
import json
import time
import logging
import threading
import asyncio
import html
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict, deque
from flask import Flask, jsonify, request

from telegram import (
    Update, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo,
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes, TypeHandler,
    CallbackQueryHandler, ChatMemberHandler, BusinessMessagesDeletedHandler,
)

# --- ФИКС для Python 3.14 ---
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

TOKEN = os.environ.get("BOT_TOKEN")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL")
LOG_CHANNEL = os.environ.get("LOG_CHANNEL_ID")
OWNER_ID = os.environ.get("OWNER_ID")
OWNER_ID_INT = int(OWNER_ID) if OWNER_ID and OWNER_ID.isdigit() else None

STATE_FILE = Path(__file__).with_name("state.json")

# --- НАСТРОЙКИ АДМИНКИ ---
# Замени на свою ссылку GitHub Pages (куда загрузишь admin.html)
MINI_APP_URL = "https://ТВОЙ_НИК.github.io/ИМЯ_РЕПО/game/admin.html"
# Секретный ключ для API (придумай любой)
SECRET_ADMIN_KEY = "my_super_secret_key_123"

SPAM_LIMIT = 50
HOWTO_BUSINESS_PHOTO_URL = "https://i.postimg.cc/502yX07Z/IMG-20260926-142218-709.jpg"


def btn(text: str, callback_data: str | None = None, url: str | None = None,
        style: str = "primary") -> InlineKeyboardButton:
    kwargs = {}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    try:
        return InlineKeyboardButton(text=text, style=style, **kwargs)
    except TypeError:
        return InlineKeyboardButton(text=text, **kwargs)


# ========== ГЛОБАЛЬНОЕ СОСТОЯНИЕ ==========
owners: dict[str, int] = {}
muted_business: dict[tuple[str, int], datetime | None] = {}
muted_groups: dict[tuple[int, int], datetime | None] = {}
warns: dict[tuple[int, int], int] = {}
filter_words: set[str] = set()
welcome_chats: set[int] = set()
welcome_texts: dict[int, str] = {}
known_users: dict[int, dict[str, int]] = {}
member_cache: dict[tuple[int, int], str] = {}
business_chats: dict[str, dict[int, str]] = {}
pending_action: dict[int, dict] = {}
business_message_cache: dict[tuple[str, int, int], dict] = {}

# Статистика для Админ-панели
known_users_stats: dict[int, dict] = {}
known_chats_set: set[int] = set()
business_users_set: set[int] = set()

antiflood_settings: dict[int, dict] = {}
ANTIFLOOD_DEFAULT = {"limit": 5, "window": 10, "mute_seconds": 3600}
antiflood_business: dict[str, dict] = {}
ANTIFLOOD_BUSINESS_DEFAULT = {"limit": 5, "window": 10, "mute_seconds": 600}

rules_text: dict[int, str] = {}
schedules: dict[int, list[dict]] = defaultdict(list)
autoreplies: dict[str, list[dict]] = defaultdict(list)

stats: dict[str, int] = {
    "mutes": 0, "bans": 0, "kicks": 0, "warns": 0,
    "deleted": 0, "business_deleted": 0, "antiflood_triggers": 0,
}

flood_tracker: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=50))
flood_tracker_business: dict[tuple[str, int], deque] = defaultdict(lambda: deque(maxlen=50))
_last_auto_unmute_ts = 0.0


# ========== ПЕРСИСТЕНТНОСТЬ ==========
def load_state() -> None:
    if not STATE_FILE.is_file():
        return
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Не удалось прочитать state.json")
        return
    for cid, oid in raw.get("owners", {}).items():
        owners[str(cid)] = int(oid)
    now = datetime.now(timezone.utc)
    for item in raw.get("muted_business", []):
        key = (str(item["connection_id"]), int(item["chat_id"]))
        until = datetime.fromisoformat(item["until"]) if item.get("until") else None
        if until and until <= now: continue
        muted_business[key] = until
    for item in raw.get("muted_groups", []):
        key = (int(item["chat_id"]), int(item["user_id"]))
        until = datetime.fromisoformat(item["until"]) if item.get("until") else None
        if until and until <= now: continue
        muted_groups[key] = until
    for item in raw.get("warns", []):
        warns[(int(item["chat_id"]), int(item["user_id"]))] = int(item["count"])
    filter_words.update(raw.get("filter_words", []))
    welcome_chats.update(int(x) for x in raw.get("welcome_chats", []))
    for item in raw.get("welcome_texts", []):
        welcome_texts[int(item["chat_id"])] = str(item["text"])
    for cid, users in raw.get("known_users", {}).items():
        known_users[int(cid)] = {u: int(uid) for u, uid in users.items()}
    for cid, chats in raw.get("business_chats", {}).items():
        business_chats[str(cid)] = {int(k): str(v) for k, v in chats.items()}
    for item in raw.get("antiflood_settings", []):
        antiflood_settings[int(item["chat_id"])] = {
            "limit": int(item["limit"]), "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"]),
        }
    for item in raw.get("antiflood_business", []):
        antiflood_business[str(item["connection_id"])] = {
            "limit": int(item["limit"]), "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"]),
        }
    for item in raw.get("rules_text", []):
        rules_text[int(item["chat_id"])] = str(item["text"])
    for item in raw.get("schedules", []):
        schedules[int(item["chat_id"])].append({
            "time": str(item["time"]), "text": str(item["text"]),
            "last_sent": item.get("last_sent"),
        })
    for item in raw.get("autoreplies", []):
        autoreplies[str(item["connection_id"])].append({
            "trigger": str(item["trigger"]), "response": str(item["response"]),
        })
    for k, v in raw.get("stats", {}).items():
        stats[k] = int(v)
    
    # Загрузка админ-статистики
    for item in raw.get("known_users_stats", []):
        known_users_stats[int(item["user_id"])] = {
            "last_active": item["last_active"],
            "is_business": item.get("is_business", False)
        }
    known_chats_set.update(int(x) for x in raw.get("known_chats", []))
    business_users_set.update(int(x) for x in raw.get("business_users", []))


def save_state() -> None:
    payload = {
        "owners": owners,
        "muted_business": [
            {"connection_id": cid, "chat_id": chat_id,
             "until": u.isoformat() if u else None}
            for (cid, chat_id), u in muted_business.items()],
        "muted_groups": [
            {"chat_id": cid, "user_id": uid,
             "until": u.isoformat() if u else None}
            for (cid, uid), u in muted_groups.items()],
        "warns": [
            {"chat_id": cid, "user_id": uid, "count": cnt}
            for (cid, uid), cnt in warns.items()],
        "filter_words": sorted(filter_words),
        "welcome_chats": sorted(welcome_chats),
        "welcome_texts": [
            {"chat_id": cid, "text": txt} for cid, txt in welcome_texts.items()],
        "known_users": {str(cid): users for cid, users in known_users.items()},
        "business_chats": {
            str(cid): {str(k): v for k, v in chats.items()}
            for cid, chats in business_chats.items()},
        "antiflood_settings": [
            {"chat_id": cid, **s} for cid, s in antiflood_settings.items()],
        "antiflood_business": [
            {"connection_id": cid, **s} for cid, s in antiflood_business.items()],
        "rules_text": [
            {"chat_id": cid, "text": txt} for cid, txt in rules_text.items()],
        "schedules": [
            {"chat_id": cid, "time": s["time"], "text": s["text"],
             "last_sent": s.get("last_sent")}
            for cid, lst in schedules.items() for s in lst],
        "autoreplies": [
            {"connection_id": cid, "trigger": a["trigger"],
             "response": a["response"]}
            for cid, lst in autoreplies.items() for a in lst],
        "stats": stats,
        "known_users_stats": [
            {"user_id": uid, "last_active": data["last_active"], "is_business": data["is_business"]}
            for uid, data in known_users_stats.items()
        ],
        "known_chats": sorted(known_chats_set),
        "business_users": sorted(business_users_set),
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ========== УТИЛИТЫ ==========
def parse_duration(s: str) -> int | None:
    s = (s or "").lower().strip()
    if not s: return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if s[-1] in units:
        num = s[:-1]
        if num.isdigit(): return int(num) * units[s[-1]]
        return None
    if s.isdigit(): return int(s) * 60
    return None


def format_duration(sec: int) -> str:
    if sec < 60: return f"{sec} сек."
    if sec < 3600: return f"{sec // 60} мин."
    if sec < 86400: return f"{sec // 3600} ч."
    return f"{sec // 86400} дн."


def full_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True,
        can_send_other_messages=True, can_add_web_page_previews=True)


def mute_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=False, can_send_audios=False, can_send_documents=False,
        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False,
        can_send_other_messages=False, can_add_web_page_previews=False)


async def log_action(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if not LOG_CHANNEL: return
    try:
        await context.bot.send_message(chat_id=int(LOG_CHANNEL), text=text)
    except Exception:
        logging.exception("Не удалось отправить в лог-канал")


async def get_member_status(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> str:
    cached = member_cache.get((chat_id, user_id))
    if cached is not None: return cached
    try:
        m = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        member_cache[(chat_id, user_id)] = m.status
        return m.status
    except Exception:
        return "unknown"


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int | None = None) -> bool:
    chat = update.effective_chat
    uid = user_id or (update.effective_user.id if update.effective_user else None)
    if not uid or chat.type not in ("group", "supergroup"): return False
    status = await get_member_status(chat.id, uid, context)
    return status in ("administrator", "creator")


def resolve_target(chat_id: int, target: str) -> int | None:
    if target.startswith("@"):
        return known_users.get(chat_id, {}).get(target[1:].lower())
    if target.lstrip("-").isdigit(): return int(target)
    return None


async def owner_id(context: ContextTypes.DEFAULT_TYPE, connection_id: str) -> int | None:
    cached = owners.get(connection_id)
    if cached is not None: return cached
    conn = await context.bot.get_business_connection(connection_id)
    if not conn.is_enabled: return None
    owners[conn.id] = conn.user.id
    save_state()
    return conn.user.id


def find_connection_for_owner(user_id: int) -> str | None:
    for cid, oid in owners.items():
        if oid == user_id: return cid
    return None


def find_connection_by_short(user_id: int, short: str) -> str | None:
    for cid, oid in owners.items():
        if oid == user_id and cid.startswith(short): return cid
    return None


def schedule_group_unmute(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, when: datetime) -> None:
    if not context.job_queue: return
    name = f"unmute_g_{chat_id}_{user_id}"
    for j in context.job_queue.get_jobs_by_name(name): j.schedule_removal()
    context.job_queue.run_once(scheduled_group_unmute, when=when, data={"chat_id": chat_id, "user_id": user_id}, name=name)


def schedule_business_unmute(context: ContextTypes.DEFAULT_TYPE, connection_id: str, chat_id: int, when: datetime) -> None:
    if not context.job_queue: return
    name = f"unmute_b_{connection_id}_{chat_id}"
    for j in context.job_queue.get_jobs_by_name(name): j.schedule_removal()
    context.job_queue.run_once(scheduled_business_unmute, when=when, data={"connection_id": connection_id, "chat_id": chat_id}, name=name)


async def scheduled_group_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    cid, uid = data["chat_id"], data["user_id"]
    if (cid, uid) not in muted_groups: return
    try:
        await context.bot.restrict_chat_member(chat_id=cid, user_id=uid, permissions=full_permissions())
    except Exception: pass
    muted_groups.pop((cid, uid), None)
    save_state()
    try:
        await context.bot.send_message(chat_id=cid, text="🔊 Время мута истекло, мут снят автоматически.")
    except Exception: pass


async def scheduled_business_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    connection_id, chat_id = data["connection_id"], data["chat_id"]
    key = (connection_id, chat_id)
    if key not in muted_business: return
    muted_business.pop(key, None)
    save_state()
    try:
        await context.bot.send_message(chat_id=chat_id, text="🔊 Время мута истекло, мут снят автоматически.", business_connection_id=connection_id)
    except Exception: pass


async def auto_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(timezone.utc)
    changed = False
    for (cid, uid), until in list(muted_groups.items()):
        if until and until <= now:
            try: await context.bot.restrict_chat_member(chat_id=cid, user_id=uid, permissions=full_permissions())
            except Exception: pass
            del muted_groups[(cid, uid)]
            changed = True
            try: await context.bot.send_message(chat_id=cid, text="🔊 Время мута истекло, мут снят автоматически.")
            except Exception: pass
    for (connection_id, chat_id), until in list(muted_business.items()):
        if until and until <= now:
            del muted_business[(connection_id, chat_id)]
            changed = True
            try: await context.bot.send_message(chat_id=chat_id, text="🔊 Время мута истекло, мут снят автоматически.", business_connection_id=connection_id)
            except Exception: pass
    if changed: save_state()


async def maybe_auto_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_auto_unmute_ts
    now_ts = time.time()
    if now_ts - _last_auto_unmute_ts < 30: return
    _last_auto_unmute_ts = now_ts
    try: await auto_unmute(context)
    except Exception: logging.exception("auto_unmute с ошибкой")


async def track_member_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cmu = update.chat_member or update.my_chat_member
    if not cmu: return
    member_cache[(cmu.chat.id, cmu.new_chat_member.user.id)] = cmu.new_chat_member.status


# ========== АДМИН-ПАНЕЛЬ И API ==========
web_app = Flask(__name__)

@web_app.route("/api/admin_stats")
def api_admin_stats():
    if request.args.get("key") != SECRET_ADMIN_KEY:
        return jsonify({"error": "Unauthorized"}), 401
    now = datetime.now(timezone.utc)
    active_24h = 0
    for data in known_users_stats.values():
        last = datetime.fromisoformat(data["last_active"])
        if (now - last).total_seconds() < 86400: active_24h += 1
    return jsonify({
        "total_users": len(known_users_stats),
        "active_24h": active_24h,
        "total_chats": len(known_chats_set),
        "business_users": len(business_users_set)
    })

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or (OWNER_ID_INT and user.id != OWNER_ID_INT): return
    url_with_key = f"{MINI_APP_URL}?key={SECRET_ADMIN_KEY}"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Открыть статистику", web_app=WebAppInfo(url=url_with_key))],
    ])
    await update.message.reply_text("👑 *Админ-панель*\n\nНажми кнопку ниже, чтобы открыть Mini App.", parse_mode="Markdown", reply_markup=kb)


# ========== МЕНЮ ==========
def main_menu_keyboard(user_id: int = 0) -> InlineKeyboardMarkup:
    buttons = [
        [btn("🔌 Как подключить", callback_data="howto:start", style="primary")],
        [btn("📋 Команды", callback_data="menu:commands", style="primary"), btn("📖 Правила", callback_data="menu:rules", style="primary")],
        [btn("❓ Помощь", callback_data="menu:help", style="primary"), btn("📊 Статистика", callback_data="menu:stats", style="primary")],
        [btn("💼 Business", callback_data="menu:business", style="primary"), btn("🎛 Управление", callback_data="biz:list", style="danger")],
    ]
    if OWNER_ID_INT and user_id == OWNER_ID_INT:
        buttons.insert(0, [btn("👑 Админ-панель", callback_data="admin:panel", style="danger")])
    return InlineKeyboardMarkup(buttons)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message: return
    user = update.effective_user
    if user:
        known_chats_set.add(update.effective_chat.id) # Учитываем чат
        known_users_stats[user.id] = {"last_active": datetime.now(timezone.utc).isoformat(), "is_business": False}
    await update.message.reply_text(MENU_GREETING, parse_mode="Markdown", reply_markup=main_menu_keyboard(user.id if user else 0))


MENU_GREETING = (
    "\U0001F916 *Привет! Я бот-модератор.*\n\n"
    "Я умею:\n"
    "• Мутить, банить, кикать нарушителей\n"
    "• Автоматически удалять спам и флуд\n"
    "• Вести варны, стоп-слова, приветствия\n"
    "• Работать в личке с другом через Business\n\n"
    "🔌 *Не знаешь, как подключить?*\n"
    "Нажми кнопку ниже — покажу пошагово.\n\n"
    "Команды в группах — только для админов и создателя."
)

# ... (Здесь должны быть все остальные функции: howto_callback, menu_callback, group_mute, group_ban, business_handler, normal_handler и т.д.)

def main() -> None:
    if not TOKEN: raise SystemExit("Задайте BOT_TOKEN")
    load_state()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()
    
    # РЕГИСТРАЦИЯ АДМИН-ПАНЕЛИ
    app.add_handler(CommandHandler("adminpanel", admin_panel))
    
    # Остальные обработчики (как у тебя было)
    app.add_handler(TypeHandler(Update, business_handler), group=1)
    app.add_handler(BusinessMessagesDeletedHandler(business_deleted_handler), group=2)
    app.add_handler(TypeHandler(Update, normal_handler), group=3)
    app.add_handler(CallbackQueryHandler(callback_handler), group=0)
    
    print("Бот запущен...")
    app.run_webhook(
        listen="0.0.0.0",
        port=int(os.environ.get("PORT", 10000)),
        url_path=TOKEN,
        webhook_url=f"{WEBHOOK_URL}/{TOKEN}",
        drop_pending_updates=True,
        allowed_updates=[
            "message", "edited_message", "callback_query",
            "business_connection", "business_message",
            "edited_business_message", "deleted_business_messages",
        ]
    )

if __name__ == "__main__":
    main()
