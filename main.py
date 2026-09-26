import os
import json
import time
import logging
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict, deque

from telegram import (
    Update, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes, TypeHandler,
    CallbackQueryHandler, ChatMemberHandler,
)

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

TOKEN = os.environ.get("BOT_TOKEN")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL")
LOG_CHANNEL = os.environ.get("LOG_CHANNEL_ID")
STATE_FILE = Path(__file__).with_name("state.json")

SPAM_LIMIT = 50  # максимум сообщений за раз

# ---------- Глобальное состояние ----------
owners: dict[str, int] = {}
muted_business: dict[tuple[str, int], datetime | None] = {}
muted_groups: dict[tuple[int, int], datetime | None] = {}
warns: dict[tuple[int, int], int] = {}
filter_words: set[str] = set()
welcome_chats: set[int] = set()
welcome_texts: dict[int, str] = {}
known_users: dict[int, dict[str, int]] = {}
member_cache: dict[tuple[int, int], str] = {}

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


# ---------- Персистентность ----------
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
        if until and until <= now:
            continue
        muted_business[key] = until

    for item in raw.get("muted_groups", []):
        key = (int(item["chat_id"]), int(item["user_id"]))
        until = datetime.fromisoformat(item["until"]) if item.get("until") else None
        if until and until <= now:
            continue
        muted_groups[key] = until

    for item in raw.get("warns", []):
        warns[(int(item["chat_id"]), int(item["user_id"]))] = int(item["count"])

    filter_words.update(raw.get("filter_words", []))
    welcome_chats.update(int(x) for x in raw.get("welcome_chats", []))

    for item in raw.get("welcome_texts", []):
        welcome_texts[int(item["chat_id"])] = str(item["text"])

    for cid, users in raw.get("known_users", {}).items():
        known_users[int(cid)] = {u: int(uid) for u, uid in users.items()}

    for item in raw.get("antiflood_settings", []):
        antiflood_settings[int(item["chat_id"])] = {
            "limit": int(item["limit"]),
            "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"]),
        }

    for item in raw.get("antiflood_business", []):
        antiflood_business[str(item["connection_id"])] = {
            "limit": int(item["limit"]),
            "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"]),
        }

    for item in raw.get("rules_text", []):
        rules_text[int(item["chat_id"])] = str(item["text"])

    for item in raw.get("schedules", []):
        schedules[int(item["chat_id"])].append({
            "time": str(item["time"]),
            "text": str(item["text"]),
            "last_sent": item.get("last_sent"),
        })

    for item in raw.get("autoreplies", []):
        autoreplies[str(item["connection_id"])].append({
            "trigger": str(item["trigger"]),
            "response": str(item["response"]),
        })

    for k, v in raw.get("stats", {}).items():
        stats[k] = int(v)


def save_state() -> None:
    payload = {
        "owners": owners,
        "muted_business": [
            {"connection_id": cid, "chat_id": chat_id,
             "until": u.isoformat() if u else None}
            for (cid, chat_id), u in muted_business.items()
        ],
        "muted_groups": [
            {"chat_id": cid, "user_id": uid,
             "until": u.isoformat() if u else None}
            for (cid, uid), u in muted_groups.items()
        ],
        "warns": [
            {"chat_id": cid, "user_id": uid, "count": cnt}
            for (cid, uid), cnt in warns.items()
        ],
        "filter_words": sorted(filter_words),
        "welcome_chats": sorted(welcome_chats),
        "welcome_texts": [
            {"chat_id": cid, "text": txt} for cid, txt in welcome_texts.items()
        ],
        "known_users": {
            str(cid): users for cid, users in known_users.items()
        },
        "antiflood_settings": [
            {"chat_id": cid, **s} for cid, s in antiflood_settings.items()
        ],
        "antiflood_business": [
            {"connection_id": cid, **s} for cid, s in antiflood_business.items()
        ],
        "rules_text": [
            {"chat_id": cid, "text": txt} for cid, txt in rules_text.items()
        ],
        "schedules": [
            {"chat_id": cid, "time": s["time"], "text": s["text"],
             "last_sent": s.get("last_sent")}
            for cid, lst in schedules.items() for s in lst
        ],
        "autoreplies": [
            {"connection_id": cid, "trigger": a["trigger"],
             "response": a["response"]}
            for cid, lst in autoreplies.items() for a in lst
        ],
        "stats": stats,
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------- Утилиты ----------
def parse_duration(s: str) -> int | None:
    s = (s or "").lower().strip()
    if not s:
        return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if s[-1] in units:
        num = s[:-1]
        if num.isdigit():
            return int(num) * units[s[-1]]
        return None
    if s.isdigit():
        return int(s) * 60
    return None


def format_duration(sec: int) -> str:
    if sec < 60:
        return f"{sec} сек."
    if sec < 3600:
        return f"{sec // 60} мин."
    if sec < 86400:
        return f"{sec // 3600} ч."
    return f"{sec // 86400} дн."


def full_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True,
        can_send_other_messages=True, can_add_web_page_previews=True,
    )


def mute_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=False, can_send_audios=False, can_send_documents=False,
        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False,
        can_send_other_messages=False, can_add_web_page_previews=False,
    )


async def log_action(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if not LOG_CHANNEL:
        return
    try:
        await context.bot.send_message(chat_id=int(LOG_CHANNEL), text=text)
    except Exception:
        logging.exception("Не удалось отправить в лог-канал")


async def get_member_status(chat_id: int, user_id: int,
                            context: ContextTypes.DEFAULT_TYPE) -> str:
    cached = member_cache.get((chat_id, user_id))
    if cached is not None:
        return cached
    try:
        m = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        member_cache[(chat_id, user_id)] = m.status
        return m.status
    except Exception as e:
        logging.warning("Не удалось получить статус %s в %s: %s", user_id, chat_id, e)
        return "unknown"


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE,
                   user_id: int | None = None) -> bool:
    chat = update.effective_chat
    uid = user_id or (update.effective_user.id if update.effective_user else None)
    if not uid or chat.type not in ("group", "supergroup"):
        return False
    status = await get_member_status(chat.id, uid, context)
    is_adm = status in ("administrator", "creator")
    if not is_adm:
        logging.info("Отказ: user=%s статус=%s в чате %s", uid, status, chat.id)
    return is_adm


def resolve_target(chat_id: int, target: str) -> int | None:
    if target.startswith("@"):
        return known_users.get(chat_id, {}).get(target[1:].lower())
    if target.lstrip("-").isdigit():
        return int(target)
    return None


async def owner_id(context: ContextTypes.DEFAULT_TYPE, connection_id: str) -> int | None:
    cached = owners.get(connection_id)
    if cached is not None:
        return cached
    conn = await context.bot.get_business_connection(connection_id)
    if not conn.is_enabled:
        return None
    owners[conn.id] = conn.user.id
    save_state()
    return conn.user.id


# ---------- Планирование снятия мута ----------
def schedule_group_unmute(context: ContextTypes.DEFAULT_TYPE,
                          chat_id: int, user_id: int,
                          when: datetime) -> None:
    if not context.job_queue:
        logging.error("JobQueue недоступен")
        return
    name = f"unmute_g_{chat_id}_{user_id}"
    for j in context.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    context.job_queue.run_once(
        scheduled_group_unmute,
        when=when,
        data={"chat_id": chat_id, "user_id": user_id},
        name=name,
    )


def schedule_business_unmute(context: ContextTypes.DEFAULT_TYPE,
                             connection_id: str, chat_id: int,
                             when: datetime) -> None:
    if not context.job_queue:
        return
    name = f"unmute_b_{connection_id}_{chat_id}"
    for j in context.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    context.job_queue.run_once(
        scheduled_business_unmute,
        when=when,
        data={"connection_id": connection_id, "chat_id": chat_id},
        name=name,
    )


async def scheduled_group_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    cid = data["chat_id"]
    uid = data["user_id"]
    if (cid, uid) not in muted_groups:
        return
    try:
        await context.bot.restrict_chat_member(
            chat_id=cid, user_id=uid, permissions=full_permissions())
    except Exception as e:
        logging.warning("Не удалось снять мут: %s", e)
    muted_groups.pop((cid, uid), None)
    save_state()
    try:
        await context.bot.send_message(
            chat_id=cid,
            text="🔊 Время мута истекло, мут снят автоматически.\n"
                 "⚠️ Пожалуйста, больше не нарушай правила чата!")
    except Exception as e:
        logging.exception("Не удалось отправить уведомление: %s", e)


async def scheduled_business_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    connection_id = data["connection_id"]
    chat_id = data["chat_id"]
    key = (connection_id, chat_id)
    if key not in muted_business:
        return
    muted_business.pop(key, None)
    save_state()
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="🔊 Время мута истекло, мут снят автоматически.\n"
                 "⚠️ Пожалуйста, больше не нарушай правила!",
            business_connection_id=connection_id)
    except Exception as e:
        logging.exception("Ошибка business-уведомления: %s", e)


async def auto_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(timezone.utc)
    changed = False
    for (cid, uid), until in list(muted_groups.items()):
        if until and until <= now:
            try:
                await context.bot.restrict_chat_member(
                    chat_id=cid, user_id=uid, permissions=full_permissions())
            except Exception:
                pass
            del muted_groups[(cid, uid)]
            changed = True
            try:
                await context.bot.send_message(
                    chat_id=cid,
                    text="🔊 Время мута истекло, мут снят автоматически.\n"
                         "⚠️ Пожалуйста, больше не нарушай правила чата!")
            except Exception:
                pass
    for (connection_id, chat_id), until in list(muted_business.items()):
        if until and until <= now:
            del muted_business[(connection_id, chat_id)]
            changed = True
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="🔊 Время мута истекло, мут снят автоматически.\n"
                         "⚠️ Пожалуйста, больше не нарушай правила!",
                    business_connection_id=connection_id)
            except Exception:
                pass
    if changed:
        save_state()


async def maybe_auto_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_auto_unmute_ts
    now_ts = time.time()
    if now_ts - _last_auto_unmute_ts < 30:
        return
    _last_auto_unmute_ts = now_ts
    try:
        await auto_unmute(context)
    except Exception:
        logging.exception("auto_unmute с ошибкой")


async def track_member_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cmu = update.chat_member or update.my_chat_member
    if not cmu:
        return
    chat_id = cmu.chat.id
    user_id = cmu.new_chat_member.user.id
    new_status = cmu.new_chat_member.status
    member_cache[(chat_id, user_id)] = new_status
    logging.info("Статус обновлён: user=%s chat=%s → %s",
                 user_id, chat_id, new_status)


# ==================== МЕНЮ ====================

def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Команды", callback_data="menu:commands"),
         InlineKeyboardButton("📖 Правила", callback_data="menu:rules")],
        [InlineKeyboardButton("❓ Помощь", callback_data="menu:help"),
         InlineKeyboardButton("📊 Статистика", callback_data="menu:stats")],
        [InlineKeyboardButton("💼 Business", callback_data="menu:business")],
    ])


def commands_category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Для групп", callback_data="menu:cmd_group")],
        [InlineKeyboardButton("💬 Для личных чатов", callback_data="menu:cmd_business")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="menu:main")],
    ])


def group_commands_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔇 /mute", callback_data="cmd:mute"),
         InlineKeyboardButton("🔇 /tmute", callback_data="cmd:tmute")],
        [InlineKeyboardButton("🔊 /unmute", callback_data="cmd:unmute"),
         InlineKeyboardButton("🔨 /ban", callback_data="cmd:ban")],
        [InlineKeyboardButton("👢 /kick", callback_data="cmd:kick"),
         InlineKeyboardButton("♻️ /unban", callback_data="cmd:unban")],
        [InlineKeyboardButton("⚠️ /warn", callback_data="cmd:warn"),
         InlineKeyboardButton("📋 /warns", callback_data="cmd:warns")],
        [InlineKeyboardButton("🧹 /unwarn", callback_data="cmd:unwarn"),
         InlineKeyboardButton("📜 /mutelist", callback_data="cmd:mutelist")],
        [InlineKeyboardButton("🔓 /unmuteall", callback_data="cmd:unmuteall"),
         InlineKeyboardButton("🌊 /antiflood", callback_data="cmd:antiflood")],
        [InlineKeyboardButton("👋 /setwelcome", callback_data="cmd:setwelcome"),
         InlineKeyboardButton("👋 /welcome", callback_data="cmd:welcome")],
        [InlineKeyboardButton("🚫 /addfilter", callback_data="cmd:addfilter"),
         InlineKeyboardButton("✅ /delfilter", callback_data="cmd:delfilter")],
        [InlineKeyboardButton("📜 /setrules", callback_data="cmd:setrules"),
         InlineKeyboardButton("📖 /rules", callback_data="cmd:rules")],
        [InlineKeyboardButton("⏰ /schedule", callback_data="cmd:schedule"),
         InlineKeyboardButton("🗑 /delschedule", callback_data="cmd:delschedule")],
        [InlineKeyboardButton("🧹 /demote", callback_data="cmd:demote"),
         InlineKeyboardButton("📊 /stats", callback_data="cmd:stats")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="menu:commands")],
    ])


def business_commands_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔇 .mute", callback_data="cmd:bmute"),
         InlineKeyboardButton("🔊 .unmute", callback_data="cmd:bunmute")],
        [InlineKeyboardButton("📜 .businesslist", callback_data="cmd:blist")],
        [InlineKeyboardButton("💬 .autoreply", callback_data="cmd:bautoreply"),
         InlineKeyboardButton("🌊 .antiflood", callback_data="cmd:bantiflood")],
        [InlineKeyboardButton("📨 .spam", callback_data="cmd:spam")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="menu:commands")],
    ])


MENU_GREETING = (
    "\U0001F916 *Привет! Я бот-модератор.*\n\n"
    "Выбери раздел ниже.\n\n"
    "Если ты в группе \u2014 сделай меня админом.\n"
    "Команды доступны только *админам* и *создателю группы*.\n"
    "Если хочешь мут в личке с другом \u2014 подключи через "
    "Настройки \u2192 Telegram Business \u2192 Чат-боты."
)

MENU_COMMANDS_HEADER = (
    "*\U0001F4CB Команды*\n\n"
    "Выбери категорию:\n"
    "\u2022 *Для групп* \u2014 команды с `/`.\n"
    "\u2022 *Для личных чатов* \u2014 команды с `.` (Business)."
)

MENU_HELP = (
    "*Как пользоваться:*\n\n"
    "1. Добавь меня в группу и сделай админом.\n"
    "2. Отключи Privacy Mode в @BotFather.\n"
    "3. Для мута в личке \u2014 подключи через Telegram Business.\n\n"
    "*Примеры:*\n"
    "\u2022 `/mute 30m` \u2014 мут на 30 минут\n"
    "\u2022 `/tmute @user 10m спам` \u2014 мут по юзернейму\n"
    "\u2022 `/antiflood 20 15 5m` \u2014 20 сообщ. за 15 сек, мут на 5 мин"
)

MENU_BUSINESS = (
    "*Telegram Business*\n\n"
    "Подключи в Настройки \u2192 Telegram Business \u2192 Чат-боты.\n\n"
    "Команды в личке с другом:\n"
    "\u2022 `.mute 5m` \u2014 мут на 5 минут\n"
    "\u2022 `.unmute` \u2014 снять\n"
    "\u2022 `.autoreply привет = Привет!` \u2014 автоответ\n"
    "\u2022 `.antiflood on` \u2014 авто-мут при флуде\n"
    "\u2022 `.spam 50 привет` \u2014 спам от твоего имени"
)


COMMAND_DETAILS = {
    "mute": (
        "*🔇 /mute*\n\n"
        "*Что делает:* запрещает пользователю писать.\n\n"
        "*Как:* ответь на сообщение и напиши команду.\n\n"
        "*Длительность:*\n"
        "\u2022 `/mute` \u2014 навсегда\n"
        "\u2022 `/mute 30` \u2014 30 минут\n"
        "\u2022 `/mute 5m` \u2014 5 минут\n"
        "\u2022 `/mute 2h` \u2014 2 часа\n"
        "\u2022 `/mute 1d` \u2014 1 день\n"
        "\u2022 `/mute 30m спам` \u2014 с причиной"
    ),
    "tmute": (
        "*🔇 /tmute*\n\n"
        "*Мут без ответа — по юзернейму или ID.*\n\n"
        "*Формат:*\n"
        "`/tmute @username 10m причина`\n"
        "`/tmute 123456789 30m спам`\n"
        "`/tmute @username` — навсегда"
    ),
    "unmute": "*🔊 /unmute*\n\nСнимает мут (ответом).",
    "ban": "*🔨 /ban*\n\nНавсегда банит (ответом).",
    "kick": "*👢 /kick*\n\nКикает (ответом).",
    "unban": "*♻️ /unban*\n\nСнимает бан. Ответом или по ID.",
    "warn": "*⚠️ /warn*\n\n3 предупреждения = автомут на 1 час.",
    "warns": "*📋 /warns*\n\nПоказывает предупреждения (ответом).",
    "unwarn": "*🧹 /unwarn*\n\nСбрасывает предупреждения (ответом).",
    "mutelist": "*📜 /mutelist*\n\nСписок замученных в чате.",
    "unmuteall": "*🔓 /unmuteall*\n\nСнять мут со всех.",
    "antiflood": (
        "*🌊 /antiflood*\n\n"
        "`/antiflood on` \u2014 вкл\n"
        "`/antiflood off` \u2014 выкл\n"
        "`/antiflood show` \u2014 показать\n"
        "`/antiflood 20 15 5m` \u2014 20 сообщ. за 15 сек, мут на 5 мин"
    ),
    "welcome": "*👋 /welcome*\n\n`/welcome on` / `off`",
    "setwelcome": (
        "*👋 /setwelcome*\n\n"
        "Задать приветствие новых участников.\n\n"
        "*Переменные:*\n"
        "• `{name}` — имя\n"
        "• `{chat}` — название чата\n"
        "• `{id}` — ID пользователя\n\n"
        "*Пример:*\n"
        "`/setwelcome Привет, {name}! Добро пожаловать в {chat}.`"
    ),
    "addfilter": "*🚫 /addfilter*\n\nДобавить стоп-слово.",
    "delfilter": "*✅ /delfilter*\n\nУдалить стоп-слово.",
    "setrules": "*📜 /setrules*\n\nЗадать правила чата.",
    "rules": "*📖 /rules*\n\nПоказать правила.",
    "schedule": "*⏰ /schedule*\n\n`/schedule 09:00 текст`",
    "delschedule": "*🗑 /delschedule*\n\nУдалить расписание.",
    "stats": "*📊 /stats*\n\nСтатистика бота.",
    "demote": (
        "*🧹 /demote*\n\n"
        "Снимает админку с пользователя.\n\n"
        "*Как:*\n"
        "• `/demote` (ответом)\n"
        "• `/demote @username`\n"
        "• `/demote 123456789`"
    ),
    "business": "*💼 Business*\n\nКоманды для личных чатов.",
    "bmute": (
        "*🔇 .mute*\n\n"
        "`.mute` \u2014 навсегда\n"
        "`.mute 5m` \u2014 5 минут\n"
        "`.mute 2h` \u2014 2 часа"
    ),
    "bunmute": "*🔊 .unmute*\n\nСнять мут в личке.",
    "blist": "*📜 .businesslist*\n\nСписок чатов с мутом.",
    "bautoreply": (
        "*💬 .autoreply*\n\n"
        "`.autoreply привет = Привет!`\n"
        "`.autoreply list`\n"
        "`.autoreply del привет`"
    ),
    "bantiflood": (
        "*🌊 .antiflood*\n\n"
        "`.antiflood on` \u2014 вкл\n"
        "`.antiflood 20 15 5m` \u2014 20 сообщ. за 15 сек, мут на 5 мин"
    ),
    "spam": (
        "*📨 .spam*\n\n"
        "*Только для личных чатов (Business).*\n\n"
        "*Формат:*\n"
        "`.spam <кол-во> <текст>`\n"
        "`.spam 50 привет`\n\n"
        f"*Максимум:* {SPAM_LIMIT} за раз.\n"
        "Сообщения уходят *от твоего имени* собеседнику."
    ),
}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        MENU_GREETING, parse_mode="Markdown",
        reply_markup=main_menu_keyboard())


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""

    if q.message and q.message.chat.type in ("group", "supergroup"):
        if not await is_admin(update, context):
            await q.answer()
            return

    await q.answer()

    if data == "menu:main":
        await q.edit_message_text(
            MENU_GREETING, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return
    if data == "menu:commands":
        await q.edit_message_text(
            MENU_COMMANDS_HEADER, parse_mode="Markdown",
            reply_markup=commands_category_keyboard())
        return
    if data == "menu:cmd_group":
        await q.edit_message_text(
            "*👥 Команды для групп*\n\nНажми на команду:",
            parse_mode="Markdown",
            reply_markup=group_commands_keyboard())
        return
    if data == "menu:cmd_business":
        await q.edit_message_text(
            "*💬 Команды для личных чатов*\n\nНажми на команду:",
            parse_mode="Markdown",
            reply_markup=business_commands_keyboard())
        return
    if data.startswith("cmd:"):
        key = data.split(":", 1)[1]
        text = COMMAND_DETAILS.get(key, "Информация недоступна.")
        back_to = "menu:cmd_business" if key.startswith("b") or key == "spam" else "menu:cmd_group"
        back = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ К списку", callback_data=back_to)],
            [InlineKeyboardButton("🏠 В главное меню", callback_data="menu:main")],
        ])
        try:
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=back)
        except Exception:
            await q.edit_message_text(text, reply_markup=back)
        return
    if data == "menu:rules":
        chat_id = q.message.chat.id
        text = rules_text.get(chat_id)
        if not text:
            text = "Правила не заданы. `/setrules текст`"
        else:
            text = f"*Правила чата*\n\n{text}"
        await q.edit_message_text(
            text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
        return
    if data == "menu:help":
        await q.edit_message_text(
            MENU_HELP, parse_mode="Markdown", reply_markup=main_menu_keyboard())
        return
    if data == "menu:stats":
        text = (
            "*📊 Статистика:*\n"
            f"\u2022 Мутов: {stats['mutes']}\n"
            f"\u2022 Банов: {stats['bans']}\n"
            f"\u2022 Киков: {stats['kicks']}\n"
            f"\u2022 Варнов: {stats['warns']}\n"
            f"\u2022 Удалено (группы): {stats['deleted']}\n"
            f"\u2022 Удалено (business): {stats['business_deleted']}\n"
            f"\u2022 Анти-флуд: {stats['antiflood_triggers']}"
        )
        await q.edit_message_text(
            text, parse_mode="Markdown", reply_markup=main_menu_keyboard())
        return
    if data == "menu:business":
        await q.edit_message_text(
            MENU_BUSINESS, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return


# ==================== ГРУППОВЫЕ КОМАНДЫ ====================

async def demote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    args = context.args or []
    target_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif args:
        target_id = resolve_target(update.effective_chat.id, args[0])

    if not target_id:
        await msg.reply_text(
            "Использование:\n"
            "/demote (ответом)\n"
            "/demote @username\n"
            "/demote 123456789")
        return

    try:
        await context.bot.promote_chat_member(
            chat_id=update.effective_chat.id,
            user_id=target_id,
            can_manage_chat=False,
            can_delete_messages=False,
            can_manage_video_chats=False,
            can_restrict_members=False,
            can_promote_members=False,
            can_change_info=False,
            can_invite_users=False,
            can_pin_messages=False,
        )
        try:
            tm = await update.effective_chat.get_member(target_id)
            name = tm.user.full_name if tm.user else str(target_id)
        except Exception:
            name = str(target_id)

        await msg.reply_text(f"🧹 {name} снят с администраторов.")
        member_cache[(update.effective_chat.id, target_id)] = "member"
        await log_action(context,
            f"🧹 {name} снят с админов в {update.effective_chat.title} "
            f"админом {msg.from_user.full_name}")
    except Exception as e:
        await msg.reply_text(
            f"⚠️ Не удалось снять админку: {e}\n\n"
            f"Бот должен быть админом с правом «Добавлять администраторов».")


async def tmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return

    args = context.args or []
    if len(args) < 1:
        await msg.reply_text(
            "Использование:\n"
            "/tmute @user 10m причина\n"
            "/tmute 123456789 30m спам\n"
            "/tmute @user — навсегда")
        return

    target_id = resolve_target(update.effective_chat.id, args[0])
    if target_id is None:
        await msg.reply_text(
            "❌ Пользователь не найден. Убедись, что он писал в чат, "
            "или укажи числовой ID.")
        return

    remaining = args[1:]
    seconds = None
    reason = ""
    if remaining:
        seconds = parse_duration(remaining[0])
        if seconds is not None:
            reason = " ".join(remaining[1:])
        else:
            reason = " ".join(remaining)

    until_date = (datetime.now(timezone.utc) + timedelta(seconds=seconds)) if seconds else None
    duration_text = format_duration(seconds) if seconds else "навсегда"

    try:
        tm = await update.effective_chat.get_member(target_id)
        if tm.status in ("administrator", "creator"):
            await msg.reply_text("❌ Нельзя замутить администратора.")
            return
        name = tm.user.full_name if tm.user else str(target_id)
    except Exception:
        name = str(target_id)

    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            permissions=mute_permissions(), until_date=until_date)
        muted_groups[(update.effective_chat.id, target_id)] = until_date
        stats["mutes"] += 1
        save_state()

        if until_date:
            schedule_group_unmute(context, update.effective_chat.id,
                                  target_id, until_date)

        text = f"🔇 {name} замучен на {duration_text}"
        if reason:
            text += f"\nПричина: {reason}"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("Размутить",
                callback_data=f"unmute:{update.effective_chat.id}:{target_id}"),
            InlineKeyboardButton("Забанить",
                callback_data=f"ban:{update.effective_chat.id}:{target_id}"),
        ]])
        await msg.reply_text(text, reply_markup=kb)
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text(
            "Использование: /setwelcome текст\n\n"
            "Переменные:\n"
            "• {name} — имя\n"
            "• {chat} — название чата\n"
            "• {id} — ID\n\n"
            "Пример: /setwelcome Привет, {name}! Добро пожаловать в {chat}."
        )
        return
    text = " ".join(context.args)
    welcome_texts[update.effective_chat.id] = text
    save_state()
    await update.message.reply_text("✅ Приветствие сохранено. Включи: /welcome on")


async def resetwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    welcome_texts.pop(update.effective_chat.id, None)
    save_state()
    await update.message.reply_text("✅ Приветствие сброшено на стандартное.")


async def group_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение того, кого замутить.")
        return
    target = msg.reply_to_message.from_user
    try:
        tm = await update.effective_chat.get_member(target.id)
        if tm.status in ("administrator", "creator"):
            await msg.reply_text("Нельзя замутить администратора.")
            return
    except Exception:
        pass

    args = context.args or []
    seconds = parse_duration(args[0]) if args else None
    reason = " ".join(args[1:]) if seconds is not None else " ".join(args)
    until_date = (datetime.now(timezone.utc) + timedelta(seconds=seconds)) if seconds else None
    duration_text = format_duration(seconds) if seconds else "навсегда"

    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id,
            permissions=mute_permissions(), until_date=until_date)
        muted_groups[(update.effective_chat.id, target.id)] = until_date
        stats["mutes"] += 1
        save_state()

        if until_date:
            schedule_group_unmute(context, update.effective_chat.id,
                                  target.id, until_date)

        text = f"🔇 {target.full_name} замучен на {duration_text}"
        if reason:
            text += f"\nПричина: {reason}"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("Размутить",
                callback_data=f"unmute:{update.effective_chat.id}:{target.id}"),
            InlineKeyboardButton("Забанить",
                callback_data=f"ban:{update.effective_chat.id}:{target.id}"),
        ]])
        await msg.reply_text(text, reply_markup=kb)
        await log_action(context,
            f"Мут в {update.effective_chat.title}: {target.full_name} "
            f"({duration_text}) админом {msg.from_user.full_name}")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение того, кого размутить.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id,
            permissions=full_permissions())
        muted_groups.pop((update.effective_chat.id, target.id), None)
        save_state()
        await msg.reply_text(
            f"🔊 Мут снят с {target.full_name}.\n"
            f"⚠️ Пожалуйста, больше не нарушай правила чата!")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение того, кого забанить.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id)
        stats["bans"] += 1
        save_state()
        await msg.reply_text(f"🔨 {target.full_name} забанен.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение того, кого кикнуть.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id)
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id)
        stats["kicks"] += 1
        save_state()
        await msg.reply_text(f"👢 {target.full_name} кикнут.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    target_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif context.args and context.args[0].isdigit():
        target_id = int(context.args[0])
    if not target_id:
        await msg.reply_text("Ответь на сообщение или укажи ID.")
        return
    try:
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id)
        await msg.reply_text(f"♻️ Пользователь {target_id} разбанен.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение того, кому выдать варн.")
        return
    target = msg.reply_to_message.from_user
    reason = " ".join(context.args or [])
    key = (update.effective_chat.id, target.id)
    warns[key] = warns.get(key, 0) + 1
    stats["warns"] += 1
    count = warns[key]
    save_state()
    text = f"⚠️ {target.full_name} получил предупреждение ({count}/3)."
    if reason:
        text += f"\nПричина: {reason}"
    if count >= 3:
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        try:
            await context.bot.restrict_chat_member(
                chat_id=update.effective_chat.id, user_id=target.id,
                permissions=mute_permissions(), until_date=until)
            muted_groups[(update.effective_chat.id, target.id)] = until
            warns[key] = 0
            save_state()
            schedule_group_unmute(context, update.effective_chat.id,
                                  target.id, until)
            text += "\n🔇 Автомут на 1 час за 3 предупреждения."
        except Exception:
            pass
    await msg.reply_text(text)


async def group_unwarn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    warns.pop((update.effective_chat.id, target.id), None)
    save_state()
    await msg.reply_text(f"🧹 Предупреждения {target.full_name} сброшены.")


async def group_warns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    count = warns.get((update.effective_chat.id, target.id), 0)
    await msg.reply_text(f"📋 У {target.full_name}: {count}/3 предупреждений.")


async def mutelist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    items = [(uid, until) for (cid, uid), until in muted_groups.items() if cid == chat_id]
    if not items:
        await update.message.reply_text("📜 Список мута пуст.")
        return
    lines = ["*📜 Замученные:*"]
    for uid, until in items:
        try:
            m = await update.effective_chat.get_member(uid)
            name = m.user.full_name
        except Exception:
            name = str(uid)
        when = format_duration(int((until - datetime.now(timezone.utc)).total_seconds())) if until else "навсегда"
        lines.append(f"\u2022 {name} \u2014 {when}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def unmuteall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    count = 0
    for (cid, uid), _ in list(muted_groups.items()):
        if cid != chat_id:
            continue
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat_id, user_id=uid, permissions=full_permissions())
            del muted_groups[(cid, uid)]
            count += 1
        except Exception:
            pass
    save_state()
    await update.message.reply_text(
        f"🔊 Снят мут со всех: {count}.\n"
        f"⚠️ Пожалуйста, больше не нарушайте правила чата!")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    await update.message.reply_text(
        "*📊 Статистика:*\n"
        f"\u2022 Мутов: {stats['mutes']}\n"
        f"\u2022 Банов: {stats['bans']}\n"
        f"\u2022 Киков: {stats['kicks']}\n"
        f"\u2022 Варнов: {stats['warns']}\n"
        f"\u2022 Удалено (группы): {stats['deleted']}\n"
        f"\u2022 Удалено (business): {stats['business_deleted']}\n"
        f"\u2022 Анти-флуд: {stats['antiflood_triggers']}",
        parse_mode="Markdown")


async def addfilter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Укажи слово: /addfilter слово")
        return
    word = context.args[0].lower()
    filter_words.add(word)
    save_state()
    await update.message.reply_text(f"🚫 Слово «{word}» добавлено.")


async def delfilter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    if not context.args:
        return
    word = context.args[0].lower()
    filter_words.discard(word)
    save_state()
    await update.message.reply_text(f"✅ Слово «{word}» удалено.")


async def filters_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    if not filter_words:
        await update.message.reply_text("Стоп-слов нет.")
        return
    await update.message.reply_text("Стоп-слова:\n" + "\n".join(sorted(filter_words)))


async def welcome_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    arg = (context.args[0] if context.args else "").lower()
    if arg == "on":
        welcome_chats.add(chat_id)
        await update.message.reply_text("👋 Приветствие включено.")
    elif arg == "off":
        welcome_chats.discard(chat_id)
        await update.message.reply_text("Приветствие выключено.")
    else:
        await update.message.reply_text("Использование: /welcome on|off")
    save_state()


async def antiflood_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    args = context.args or []

    if not args:
        await update.message.reply_text(
            "Использование:\n"
            "/antiflood on \u2014 вкл (5 сообщ./10 сек, мут на 1 ч)\n"
            "/antiflood off \u2014 выкл\n"
            "/antiflood 20 15 5m \u2014 20 сообщ. за 15 сек, мут на 5 мин\n"
            "/antiflood show \u2014 показать")
        return

    sub = args[0].lower()
    if sub == "on":
        antiflood_settings[chat_id] = dict(ANTIFLOOD_DEFAULT)
        save_state()
        d = ANTIFLOOD_DEFAULT
        await update.message.reply_text(
            f"🌊 Анти-флуд включён.\n"
            f"Лимит: {d['limit']} сообщ. / {d['window']} сек, "
            f"мут на {format_duration(d['mute_seconds'])}")
        return

    if sub == "off":
        antiflood_settings.pop(chat_id, None)
        save_state()
        await update.message.reply_text("Анти-флуд выключен.")
        return

    if sub == "show":
        s = antiflood_settings.get(chat_id)
        if not s:
            await update.message.reply_text("Анти-флуд выключен.")
            return
        await update.message.reply_text(
            f"Анти-флуд:\n"
            f"\u2022 Лимит: {s['limit']} сообщ.\n"
            f"\u2022 Окно: {s['window']} сек.\n"
            f"\u2022 Мут на: {format_duration(s['mute_seconds'])}")
        return

    if len(args) < 3:
        await update.message.reply_text(
            "Нужно три значения: лимит, окно, длительность.\n"
            "Пример: /antiflood 20 15 5m")
        return

    if not args[0].isdigit() or not args[1].isdigit():
        await update.message.reply_text("Первое и второе значение \u2014 числа.")
        return

    limit = int(args[0])
    window = int(args[1])
    mute_seconds = parse_duration(args[2])
    if mute_seconds is None:
        await update.message.reply_text("Длительность: 30s, 5m, 2h, 1d.")
        return
    if limit < 2 or window < 1:
        await update.message.reply_text("Лимит \u2265 2, окно \u2265 1.")
        return

    antiflood_settings[chat_id] = {
        "limit": limit, "window": window, "mute_seconds": mute_seconds,
    }
    save_state()
    await update.message.reply_text(
        f"🌊 Анти-флуд настроен:\n"
        f"\u2022 {limit} сообщ. за {window} сек.\n"
        f"\u2022 Мут на: {format_duration(mute_seconds)}")


async def setrules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Использование: /setrules текст")
        return
    text = " ".join(context.args)
    rules_text[update.effective_chat.id] = text
    save_state()
    await update.message.reply_text("📜 Правила сохранены.")


async def rules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    text = rules_text.get(update.effective_chat.id)
    if not text:
        await update.message.reply_text("Правила не заданы.")
        return
    await update.message.reply_text(f"*📖 Правила:*\n\n{text}", parse_mode="Markdown")


async def schedule_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    msg = update.message
    args = context.args or []
    if len(args) < 2:
        await msg.reply_text("Использование: /schedule HH:MM текст")
        return
    try:
        hh, mm = args[0].split(":")
        hh_i, mm_i = int(hh), int(mm)
        if not (0 <= hh_i < 24 and 0 <= mm_i < 60):
            raise ValueError
    except Exception:
        await msg.reply_text("Время в формате HH:MM")
        return
    text = " ".join(args[1:])
    chat_id = update.effective_chat.id
    schedules[chat_id].append({
        "time": f"{hh_i:02d}:{mm_i:02d}",
        "text": text, "last_sent": None,
    })
    save_state()
    await msg.reply_text(f"⏰ Запланировано на {hh_i:02d}:{mm_i:02d}.")


async def schedule_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    lst = schedules.get(chat_id) or []
    if not lst:
        await update.message.reply_text("Расписаний нет.")
        return
    lines = ["*⏰ Расписания:*"]
    for i, s in enumerate(lst, 1):
        lines.append(f"{i}. {s['time']} \u2014 {s['text']}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def schedule_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update, context):
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Использование: /delschedule N")
        return
    chat_id = update.effective_chat.id
    lst = schedules.get(chat_id) or []
    idx = int(args[0]) - 1
    if idx < 0 or idx >= len(lst):
        await update.message.reply_text("Нет такого номера.")
        return
    removed = lst.pop(idx)
    save_state()
    await update.message.reply_text(f"🗑 Удалено: {removed['time']}")


async def schedule_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    changed = False
    for chat_id, lst in list(schedules.items()):
        for s in lst:
            if s["time"] == hhmm and s.get("last_sent") != today:
                try:
                    await context.bot.send_message(chat_id=chat_id, text=s["text"])
                    s["last_sent"] = today
                    changed = True
                except Exception:
                    logging.exception("Расписание: %s", chat_id)
    if changed:
        save_state()


# ==================== BUSINESS ====================

async def business_antiflood_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 connection_id: str, chat_id: int) -> None:
    msg = update.business_message
    raw = (msg.text or "").strip()
    args = raw.split()[1:]

    if not args:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Использование:\n"
                 ".antiflood on \u2014 вкл\n"
                 ".antiflood off \u2014 выкл\n"
                 ".antiflood show \u2014 показать\n"
                 ".antiflood 20 15 5m \u2014 20 сообщ. за 15 сек, мут на 5 мин",
            business_connection_id=connection_id)
        return

    sub = args[0].lower()
    if sub == "on":
        antiflood_business[connection_id] = dict(ANTIFLOOD_BUSINESS_DEFAULT)
        save_state()
        d = ANTIFLOOD_BUSINESS_DEFAULT
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"🌊 Анти-флуд включён.\n"
                 f"Лимит: {d['limit']} сообщ. / {d['window']} сек, "
                 f"мут на {format_duration(d['mute_seconds'])}",
            business_connection_id=connection_id)
        return

    if sub == "off":
        antiflood_business.pop(connection_id, None)
        save_state()
        await context.bot.send_message(
            chat_id=chat_id, text="Анти-флуд выключен.",
            business_connection_id=connection_id)
        return

    if sub == "show":
        s = antiflood_business.get(connection_id)
        if not s:
            await context.bot.send_message(
                chat_id=chat_id, text="Анти-флуд выключен.",
                business_connection_id=connection_id)
            return
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"Анти-флуд:\n"
                 f"\u2022 Лимит: {s['limit']} сообщ.\n"
                 f"\u2022 Окно: {s['window']} сек.\n"
                 f"\u2022 Мут на: {format_duration(s['mute_seconds'])}",
            business_connection_id=connection_id)
        return

    if len(args) < 3:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Нужно три значения: лимит, окно, длительность.\n"
                 "Пример: .antiflood 20 15 5m",
            business_connection_id=connection_id)
        return

    if not args[0].isdigit() or not args[1].isdigit():
        await context.bot.send_message(
            chat_id=chat_id, text="Первое и второе значение \u2014 числа.",
            business_connection_id=connection_id)
        return

    limit = int(args[0])
    window = int(args[1])
    mute_seconds = parse_duration(args[2])
    if mute_seconds is None:
        await context.bot.send_message(
            chat_id=chat_id, text="Длительность: 30s, 5m, 2h, 1d.",
            business_connection_id=connection_id)
        return
    if limit < 2 or window < 1:
        await context.bot.send_message(
            chat_id=chat_id, text="Лимит \u2265 2, окно \u2265 1.",
            business_connection_id=connection_id)
        return

    antiflood_business[connection_id] = {
        "limit": limit, "window": window, "mute_seconds": mute_seconds,
    }
    save_state()
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"🌊 Анти-флуд настроен:\n"
             f"\u2022 {limit} сообщ. за {window} сек.\n"
             f"\u2022 Мут на: {format_duration(mute_seconds)}",
        business_connection_id=connection_id)


async def business_spam(update: Update, context: ContextTypes.DEFAULT_TYPE,
                        connection_id: str, chat_id: int) -> None:
    """Спам в бизнес-чате (личка с другом) от твоего имени."""
    msg = update.business_message
    if not msg:
        return
    raw = (msg.text or "").strip()
    # убираем ".spam" в начале
    rest = raw[5:].strip() if raw.lower().startswith(".spam") else raw[5:].strip()
    args = rest.split()

    if len(args) < 2 or not args[0].isdigit():
        await context.bot.send_message(
            chat_id=chat_id,
            text="Использование: .spam <кол-во> <текст>\n"
                 "Пример: .spam 50 привет\n"
                 f"Максимум за раз: {SPAM_LIMIT}",
            business_connection_id=connection_id)
        return

    count = int(args[0])
    text = " ".join(args[1:])

    if count < 1:
        return
    if count > SPAM_LIMIT:
        count = SPAM_LIMIT

    sent = 0
    for _ in range(count):
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                business_connection_id=connection_id)
            sent += 1
        except Exception as e:
            logging.exception("Business-спам: ошибка на %s-м: %s", sent + 1, e)
            break
        await asyncio.sleep(0.3)

    logging.info("Business-спам в чате %s: отправлено %s из %s, текст=%r",
                 chat_id, sent, count, text)


async def business_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await maybe_auto_unmute(context)

    conn = update.business_connection
    if conn is not None:
        if conn.is_enabled:
            owners[conn.id] = conn.user.id
        else:
            owners.pop(conn.id, None)
            for key in [k for k in muted_business if k[0] == conn.id]:
                del muted_business[key]
            antiflood_business.pop(conn.id, None)
        save_state()
        return

    msg = update.business_message or update.edited_business_message
    if msg is None or msg.from_user is None or not msg.business_connection_id:
        return

    connection_id = msg.business_connection_id
    me = await owner_id(context, connection_id)
    if me is None:
        return

    chat_id = msg.chat.id
    key = (connection_id, chat_id)
    text = (msg.text or "").strip().lower()
    from_owner = msg.from_user.id == me
    parts = text.split()
    command = parts[0] if parts else ""

    if from_owner:
        if command in {".mute", "/mute"}:
            seconds = parse_duration(parts[1]) if len(parts) > 1 else None
            until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)) if seconds else None
            muted_business[key] = until
            save_state()
            duration_text = format_duration(seconds) if seconds else "навсегда"
            if until:
                schedule_business_unmute(context, connection_id, chat_id, until)
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🔇 Мут на {duration_text}. Сообщения удаляются.",
                    business_connection_id=connection_id)
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
            except Exception:
                pass
            return

        if command in {".unmute", "/unmute"}:
            muted_business.pop(key, None)
            save_state()
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="🔊 Мут снят.\n"
                         "⚠️ Пожалуйста, больше не нарушай правила!",
                    business_connection_id=connection_id)
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
            except Exception:
                pass
            return

        if command in {".businesslist", "/businesslist"}:
            mine = [k for k in muted_business if k[0] == connection_id]
            text_out = "Список пуст." if not mine else \
                "Мут в чатах:\n" + "\n".join(str(k[1]) for k in mine)
            try:
                await context.bot.send_message(
                    chat_id=chat_id, text=text_out,
                    business_connection_id=connection_id)
            except Exception:
                pass
            return

        if command in {".spam", "/spam"}:
            await business_spam(update, context, connection_id, chat_id)
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
            except Exception:
                pass
            return

        if command in {".antiflood", "/antiflood"}:
            await business_antiflood_cmd(update, context, connection_id, chat_id)
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
            except Exception:
                pass
            return

        if command in {".autoreply", "/autoreply"}:
            raw = (msg.text or "").strip()[len(parts[0]):].strip()
            sub = parts[1].lower() if len(parts) > 1 else ""

            if sub == "list":
                lst = autoreplies.get(connection_id) or []
                text_out = "Автоответов нет." if not lst else \
                    "Автоответы:\n" + "\n".join(
                        f"\u2022 {a['trigger']} \u2192 {a['response']}" for a in lst)
                try:
                    await context.bot.send_message(
                        chat_id=chat_id, text=text_out,
                        business_connection_id=connection_id)
                except Exception:
                    pass
                return

            if sub == "del" and len(parts) > 2:
                trigger = parts[2].lower()
                lst = autoreplies.get(connection_id, [])
                before = len(lst)
                autoreplies[connection_id] = [a for a in lst if a["trigger"] != trigger]
                save_state()
                result = "удалён" if len(autoreplies[connection_id]) < before else "не найден"
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"Автоответ «{trigger}» {result}.",
                        business_connection_id=connection_id)
                except Exception:
                    pass
                return

            if "=" in raw:
                left, right = raw.split("=", 1)
                left_parts = left.strip().split(maxsplit=1)
                if len(left_parts) < 2:
                    return
                trigger = left_parts[1].strip().lower()
                response = right.strip()
                autoreplies[connection_id].append({
                    "trigger": trigger, "response": response})
                save_state()
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"Автоответ: «{trigger}» \u2192 {response}",
                        business_connection_id=connection_id)
                except Exception:
                    pass
                return

            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="Использование:\n"
                         ".autoreply привет = Привет! Я занят.\n"
                         ".autoreply list\n"
                         ".autoreply del привет",
                    business_connection_id=connection_id)
            except Exception:
                pass
            return

    if key in muted_business and not from_owner:
        until = muted_business[key]
        if until and until <= datetime.now(timezone.utc):
            del muted_business[key]
            save_state()
        else:
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
                stats["business_deleted"] += 1
                save_state()
            except Exception:
                logging.exception("Удаление business-сообщения")
            return

    if not from_owner and connection_id in antiflood_business:
        settings = antiflood_business[connection_id]
        fkey = (connection_id, chat_id)
        now = datetime.now(timezone.utc)
        dq = flood_tracker_business[fkey]
        dq.append(now)
        recent = [t for t in dq if (now - t).total_seconds() <= settings["window"]]
        if len(recent) >= settings["limit"]:
            dq.clear()
            until = now + timedelta(seconds=settings["mute_seconds"])
            muted_business[key] = until
            stats["antiflood_triggers"] += 1
            save_state()
            schedule_business_unmute(context, connection_id, chat_id, until)
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🔇 Собеседнику автоматически выдан мут на "
                         f"{format_duration(settings['mute_seconds'])}\n"
                         f"Причина: спам в чат",
                    business_connection_id=connection_id)
            except Exception:
                pass
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id])
                stats["business_deleted"] += 1
                save_state()
            except Exception:
                pass
            return

    if not from_owner and text:
        for a in autoreplies.get(connection_id, []):
            if a["trigger"] in text:
                try:
                    await context.bot.send_message(
                        chat_id=chat_id, text=a["response"],
                        business_connection_id=connection_id)
                except Exception:
                    logging.exception("Автоответ")
                break


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""

    if data.startswith("menu:") or data.startswith("cmd:"):
        await menu_callback(update, context)
        return

    await q.answer()
    try:
        action, chat_id, user_id = data.split(":")
        chat_id, user_id = int(chat_id), int(user_id)
    except Exception:
        return

    if not await is_admin(update, context):
        return

    if action == "unmute":
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat_id, user_id=user_id, permissions=full_permissions())
            muted_groups.pop((chat_id, user_id), None)
            save_state()
            await q.edit_message_text(
                "🔊 Мут снят.\n"
                "⚠️ Пожалуйста, больше не нарушай правила чата!")
        except Exception as e:
            await q.edit_message_text(f"Ошибка: {e}")
    elif action == "ban":
        try:
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            stats["bans"] += 1
            save_state()
            await q.edit_message_text("🔨 Забанен.")
        except Exception as e:
            await q.edit_message_text(f"Ошибка: {e}")


async def normal_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await maybe_auto_unmute(context)

    msg = update.message or update.edited_message
    if not msg:
        return

    if msg.from_user and msg.from_user.username:
        known_users.setdefault(msg.chat.id, {})[
            msg.from_user.username.lower()
        ] = msg.from_user.id

    if msg.new_chat_members and msg.chat.id in welcome_chats:
        for u in msg.new_chat_members:
            custom = welcome_texts.get(msg.chat.id)
            if custom:
                text = (custom
                        .replace("{name}", u.full_name)
                        .replace("{chat}", msg.chat.title or "")
                        .replace("{id}", str(u.id)))
            else:
                text = (f"👋 Добро пожаловать, {u.full_name}!\n"
                        f"Пожалуйста, ознакомься с правилами чата.")
            await msg.reply_text(text)
        return

    if not msg.text:
        return

    if msg.chat.type in ("group", "supergroup") and filter_words:
        low = msg.text.lower()
        if any(w in low for w in filter_words):
            try:
                await msg.delete()
                stats["deleted"] += 1
                save_state()
            except Exception:
                pass
            return

    if msg.chat.type in ("group", "supergroup") and msg.chat.id in antiflood_settings:
        if msg.from_user and not await is_admin(update, context):
            settings = antiflood_settings[msg.chat.id]
            key = (msg.chat.id, msg.from_user.id)
            now = datetime.now(timezone.utc)
            dq = flood_tracker[key]
            dq.append(now)
            recent = [t for t in dq if (now - t).total_seconds() <= settings["window"]]
            if len(recent) >= settings["limit"]:
                dq.clear()
                try:
                    until = now + timedelta(seconds=settings["mute_seconds"])
                    await context.bot.restrict_chat_member(
                        chat_id=msg.chat.id, user_id=msg.from_user.id,
                        permissions=mute_permissions(), until_date=until)
                    muted_groups[(msg.chat.id, msg.from_user.id)] = until
                    stats["antiflood_triggers"] += 1
                    save_state()
                    schedule_group_unmute(context, msg.chat.id,
                                          msg.from_user.id, until)
                    await msg.reply_text(
                        f"🔇 {msg.from_user.full_name} автоматически выдан мут на "
                        f"{format_duration(settings['mute_seconds'])}\n"
                        f"Причина: спам в чат")
                    return
                except Exception:
                    pass

    text = msg.text.strip()
    if not text.startswith("/"):
        return
    parts = text.split()
    command = parts[0].split("@")[0].lower()
    context.args = parts[1:]

    # В группах - только админам и создателю, иначе молчим
    if msg.chat.type in ("group", "supergroup"):
        if not await is_admin(update, context):
            logging.info(
                "Игнор команды %s от не-админа %s в чате %s",
                command, msg.from_user.id if msg.from_user else "?", msg.chat.id
            )
            return

    handlers = {
        "/start": start, "/help": start, "/menu": start,
        "/mute": group_mute, "/tmute": tmute, "/unmute": group_unmute,
        "/ban": group_ban, "/kick": group_kick, "/unban": group_unban,
        "/warn": group_warn, "/unwarn": group_unwarn, "/warns": group_warns,
        "/mutelist": mutelist, "/unmuteall": unmuteall, "/stats": stats_cmd,
        "/addfilter": addfilter, "/delfilter": delfilter, "/filters": filters_list,
        "/welcome": welcome_toggle, "/setwelcome": setwelcome,
        "/resetwelcome": resetwelcome,
        "/antiflood": antiflood_cmd,
        "/setrules": setrules, "/rules": rules_cmd,
        "/schedule": schedule_add, "/listschedules": schedule_list,
        "/delschedule": schedule_del,
        "/demote": demote,
    }
    handler = handlers.get(command)
    if handler:
        await handler(update, context)


def main() -> None:
    if not TOKEN:
        raise SystemExit("Задайте BOT_TOKEN")
    if not WEBHOOK_URL:
        raise SystemExit("Задайте WEBHOOK_URL")

    load_state()

    app = Application.builder().token(TOKEN).build()

    app.add_handler(TypeHandler(Update, business_handler), group=1)
    app.add_handler(TypeHandler(Update, normal_handler), group=2)
    app.add_handler(CallbackQueryHandler(callback_handler), group=0)
    app.add_handler(ChatMemberHandler(track_member_status,
                                      ChatMemberHandler.CHAT_MEMBER), group=0)

    if app.job_queue:
        app.job_queue.run_repeating(auto_unmute, interval=60, first=10)
        app.job_queue.run_repeating(schedule_tick, interval=60, first=20)
        logging.info("JobQueue работает.")
    else:
        logging.error("JobQueue НЕТ!")

    PORT = int(os.environ.get("PORT", 10000))
    print(f"Бот запущен через вебхук на порту {PORT}...")

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=TOKEN,
        webhook_url=f"{WEBHOOK_URL}/{TOKEN}",
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
