import os
import json
import logging
import threading
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict, deque

from flask import Flask
from telegram import (
    Update, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes, TypeHandler,
    CallbackQueryHandler,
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
TOKEN = os.environ.get("BOT_TOKEN")
LOG_CHANNEL = os.environ.get("LOG_CHANNEL_ID")
STATE_FILE = Path(__file__).with_name("state.json")

# ---------- Глобальное состояние ----------
owners: dict[str, int] = {}
muted_business: dict[tuple[str, int], datetime | None] = {}
muted_groups: dict[tuple[int, int], datetime | None] = {}
warns: dict[tuple[int, int], int] = {}
filter_words: set[str] = set()
welcome_chats: set[int] = set()

# chat_id -> {"limit": int, "window": int, "mute_seconds": int}
antiflood_settings: dict[int, dict] = {}
ANTIFLOOD_DEFAULT = {"limit": 5, "window": 10, "mute_seconds": 3600}

stats: dict[str, int] = {
    "mutes": 0, "bans": 0, "kicks": 0, "warns": 0,
    "deleted": 0, "business_deleted": 0,
}

# Anti-flood: (chat_id, user_id) -> deque[datetime]
flood_tracker: dict[tuple[int, int], deque] = defaultdict(
    lambda: deque(maxlen=50)
)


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

    for item in raw.get("antiflood_settings", []):
        antiflood_settings[int(item["chat_id"])] = {
            "limit": int(item["limit"]),
            "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"]),
        }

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
        "antiflood_settings": [
            {"chat_id": cid, **s} for cid, s in antiflood_settings.items()
        ],
        "stats": stats,
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------- Веб-сервер ----------
web_app = Flask(__name__)


@web_app.route("/")
@web_app.route("/health")
def health():
    return "OK", 200


def run_web() -> None:
    web_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


# ---------- Утилиты ----------
def parse_duration(s: str) -> int | None:
    """'10s', '5m', '2h', '1d', '30' (мин.). None если не распознано."""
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


async def is_admin(update: Update, user_id: int | None = None) -> bool:
    chat = update.effective_chat
    uid = user_id or (update.effective_user.id if update.effective_user else None)
    if not uid or chat.type == "private":
        return False
    try:
        m = await chat.get_member(uid)
        return m.status in ("administrator", "creator")
    except Exception:
        return False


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


# ---------- /start и /help ----------
HELP_TEXT = (
    "🤖 *Бот-модератор*\n\n"
    "*Основные команды (в группах, где я админ):*\n"
    "• `/mute 10m спам` (ответом) — мут на 10 минут (причина)\n"
    "• `/mute` (ответом) — мут навсегда\n"
    "• `/unmute` (ответом) — снять мут\n"
    "• `/ban` (ответом) — забанить\n"
    "• `/kick` (ответом) — кикнуть\n"
    "• `/unban` — разбанить (ответом или ID)\n"
    "• `/warn причина` (ответом) — предупреждение (3 = автомут 1ч)\n"
    "• `/unwarn` (ответом) — снять предупреждение\n"
    "• `/warns` (ответом) — показать предупреждения\n"
    "• `/mutelist` — список замученных\n"
    "• `/unmuteall` — снять мут со всех\n"
    "• `/stats` — статистика\n\n"
    "*Единицы времени:* `s` (сек), `m` (мин), `h` (час), `d` (день)\n\n"
    "*Админские настройки:*\n"
    "• `/addfilter слово` — добавить в стоп-слова\n"
    "• `/delfilter слово` — удалить\n"
    "• `/filters` — список стоп-слов\n"
    "• `/welcome on|off` — приветствие новых\n"
    "• `/antiflood on` / `off` — анти-флуд\n"
    "• `/antiflood 20 15 5m` — 20 сообщ. за 15 сек → мут 5 мин\n"
    "• `/antiflood show` — текущие настройки\n\n"
    "*Telegram Business (личка с другом):*\n"
    "• `.mute 5m` — удалять новые сообщения 5 минут\n"
    "• `.mute` — навсегда\n"
    "• `.unmute` — снять\n"
    "• `.businesslist` — список чатов с мутом"
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")


# ---------- Модерация групп ----------
async def group_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение того, кого хочешь замутить.")
        return
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
        return

    target = msg.reply_to_message.from_user
    try:
        tm = await update.effective_chat.get_member(target.id)
        if tm.status in ("administrator", "creator"):
            await msg.reply_text("❌ Нельзя замутить администратора.")
            return
    except Exception:
        pass

    args = context.args or []
    seconds = parse_duration(args[0]) if args else None
    reason = " ".join(args[1:]) if seconds is not None else " ".join(args)

    until_date = (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
        if seconds else None
    )
    duration_text = format_duration(seconds) if seconds else "навсегда"

    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id,
            permissions=mute_permissions(), until_date=until_date,
        )
        muted_groups[(update.effective_chat.id, target.id)] = until_date
        stats["mutes"] += 1
        save_state()

        text = f"🔇 {target.full_name} замучен {duration_text}."
        if reason:
            text += f"\nПричина: {reason}"

        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "🔊 Размутить",
                callback_data=f"unmute:{update.effective_chat.id}:{target.id}",
            ),
            InlineKeyboardButton(
                "🔨 Забанить",
                callback_data=f"ban:{update.effective_chat.id}:{target.id}",
            ),
        ]])
        await msg.reply_text(text, reply_markup=kb)
        await log_action(
            context,
            f"🔇 Мут в {update.effective_chat.title}: {target.full_name} "
            f"({duration_text}) админом {msg.from_user.full_name}"
        )
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def group_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение того, кого размутить.")
        return
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id,
            permissions=full_permissions(),
        )
        muted_groups.pop((update.effective_chat.id, target.id), None)
        save_state()
        await msg.reply_text(f"🔊 {target.full_name} размучен.")
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def group_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение того, кого забанить.")
        return
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id
        )
        stats["bans"] += 1
        save_state()
        await msg.reply_text(f"🔨 {target.full_name} забанен.")
        await log_action(context, f"🔨 Бан: {target.full_name} в {update.effective_chat.title}")
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def group_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение того, кого кикнуть.")
        return
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id
        )
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=target.id
        )
        stats["kicks"] += 1
        save_state()
        await msg.reply_text(f"👢 {target.full_name} кикнут.")
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def group_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
        return
    target_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif context.args and context.args[0].isdigit():
        target_id = int(context.args[0])
    if not target_id:
        await msg.reply_text("❌ Ответь на сообщение или укажи ID.")
        return
    try:
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id
        )
        await msg.reply_text(f"✅ Пользователь {target_id} разбанен.")
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def group_warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение того, кому выдать варн.")
        return
    if not await is_admin(update):
        await msg.reply_text("❌ Только админы.")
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
                permissions=mute_permissions(), until_date=until,
            )
            muted_groups[(update.effective_chat.id, target.id)] = until
            warns[key] = 0
            save_state()
            text += "\n🔇 Автомут на 1 час за 3 предупреждения."
        except Exception:
            pass

    await msg.reply_text(text)


async def group_unwarn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение.")
        return
    if not await is_admin(update):
        return
    target = msg.reply_to_message.from_user
    key = (update.effective_chat.id, target.id)
    warns.pop(key, None)
    save_state()
    await msg.reply_text(f"✅ Предупреждения {target.full_name} сброшены.")


async def group_warns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    key = (update.effective_chat.id, target.id)
    count = warns.get(key, 0)
    await msg.reply_text(f"📋 У {target.full_name}: {count}/3 предупреждений.")


async def mutelist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    items = [
        (uid, until) for (cid, uid), until in muted_groups.items() if cid == chat_id
    ]
    if not items:
        await update.message.reply_text("📋 Список мута пуст.")
        return
    lines = ["📋 *Замученные:*"]
    for uid, until in items:
        try:
            m = await update.effective_chat.get_member(uid)
            name = m.user.full_name
        except Exception:
            name = str(uid)
        when = format_duration(int((until - datetime.now(timezone.utc)).total_seconds())) if until else "навсегда"
        lines.append(f"• {name} — {when}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def unmuteall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update):
        await update.message.reply_text("❌ Только админы.")
        return
    chat_id = update.effective_chat.id
    count = 0
    for (cid, uid), _ in list(muted_groups.items()):
        if cid != chat_id:
            continue
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat_id, user_id=uid, permissions=full_permissions()
            )
            del muted_groups[(cid, uid)]
            count += 1
        except Exception:
            pass
    save_state()
    await update.message.reply_text(f"🔊 Размучено: {count}.")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "📊 *Статистика:*\n"
        f"• Мутов: {stats['mutes']}\n"
        f"• Банов: {stats['bans']}\n"
        f"• Киков: {stats['kicks']}\n"
        f"• Варнов: {stats['warns']}\n"
        f"• Удалено (группы): {stats['deleted']}\n"
        f"• Удалено (business): {stats['business_deleted']}",
        parse_mode="Markdown",
    )


# ---------- Настройки группы ----------
async def addfilter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update):
        return
    if not context.args:
        await update.message.reply_text("❌ Укажи слово: `/addfilter слово`", parse_mode="Markdown")
        return
    word = context.args[0].lower()
    filter_words.add(word)
    save_state()
    await update.message.reply_text(f"✅ «{word}» добавлено в стоп-слова.")


async def delfilter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update):
        return
    if not context.args:
        return
    word = context.args[0].lower()
    filter_words.discard(word)
    save_state()
    await update.message.reply_text(f"🗑 «{word}» удалено.")


async def filters_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not filter_words:
        await update.message.reply_text("Стоп-слов нет.")
        return
    await update.message.reply_text("📋 Стоп-слова:\n" + "\n".join(sorted(filter_words)))


async def welcome_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update):
        return
    chat_id = update.effective_chat.id
    arg = (context.args[0] if context.args else "").lower()
    if arg == "on":
        welcome_chats.add(chat_id)
        await update.message.reply_text("✅ Приветствие включено.")
    elif arg == "off":
        welcome_chats.discard(chat_id)
        await update.message.reply_text("✅ Приветствие выключено.")
    else:
        await update.message.reply_text("Использование: `/welcome on|off`", parse_mode="Markdown")
    save_state()


async def antiflood_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_admin(update):
        return
    chat_id = update.effective_chat.id
    args = context.args or []

    if not args:
        await update.message.reply_text(
            "Использование:\n"
            "`/antiflood on` — включить (по умолчанию 5 сообщ. / 10 сек → 1 час)\n"
            "`/antiflood off` — выключить\n"
            "`/antiflood 20 15 5m` — 20 сообщ. за 15 с
