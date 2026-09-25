import os
import json
import logging
import threading
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask
from telegram import Update, ChatPermissions
from telegram.ext import Application, CommandHandler, ContextTypes, TypeHandler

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
STATE_FILE = Path(__file__).with_name("mute_state.json")

# Business: connection_id -> id владельца бизнес-аккаунта
owners: dict[str, int] = {}
# Business: (connection_id, chat_id) -> datetime окончания мута (None = навсегда)
muted_business: dict[tuple[str, int], datetime | None] = {}

# Группы: (chat_id, user_id) -> datetime окончания (None = навсегда)
muted_groups: dict[tuple[int, int], datetime | None] = {}

SPAM_LIMIT = 50


def load_state() -> None:
    if not STATE_FILE.is_file():
        return
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Не удалось прочитать mute_state.json")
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


def save_state() -> None:
    payload = {
        "owners": owners,
        "muted_business": [
            {"connection_id": cid, "chat_id": chat_id,
             "until": until.isoformat() if until else None}
            for (cid, chat_id), until in muted_business.items()
        ],
        "muted_groups": [
            {"chat_id": chat_id, "user_id": user_id,
             "until": until.isoformat() if until else None}
            for (chat_id, user_id), until in muted_groups.items()
        ],
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# --- Веб-сервер для Render ---
web_app = Flask(__name__)

@web_app.route("/")
@web_app.route("/health")
def health():
    return "OK", 200

def run_web() -> None:
    web_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Привет! Я бот-модератор.\n\n"
        "🔹 *В группах (я должен быть админом):*\n"
        "/mute (ответом) — мут навсегда\n"
        "/mute 10 (ответом) — мут на 10 минут\n"
        "/unmute (ответом) — снять мут\n\n"
        "🔹 *В личных чатах (Telegram Business):*\n"
        ".mute — удалять новые сообщения собеседника\n"
        ".mute 5 — на 5 минут\n"
        ".unmute — снять мут",
        parse_mode="Markdown"
    )


async def owner_id(context: ContextTypes.DEFAULT_TYPE, connection_id: str) -> int | None:
    cached = owners.get(connection_id)
    if cached is not None:
        return cached
    connection = await context.bot.get_business_connection(connection_id)
    if not connection.is_enabled:
        return None
    owners[connection.id] = connection.user.id
    save_state()
    return connection.user.id


# --- ГРУППЫ: /mute ---
async def group_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.reply_to_message:
        await update.message.reply_text("❌ Ответь на сообщение того, кого хочешь замутить.")
        return

    chat = update.effective_chat
    user = update.effective_user

    try:
        member = await chat.get_member(user.id)
        if member.status not in ("administrator", "creator"):
            await update.message.reply_text("❌ Только админы могут использовать эту команду.")
            return
    except Exception:
        await update.message.reply_text("❌ Не удалось проверить права.")
        return

    target = update.message.reply_to_message.from_user
    if not target:
        return

    try:
        target_member = await chat.get_member(target.id)
        if target_member.status in ("administrator", "creator"):
            await update.message.reply_text("❌ Нельзя замутить администратора.")
            return
    except Exception:
        pass

    args = context.args
    until_date = None
    duration_text = "навсегда"
    if args and args[0].isdigit():
        minutes = int(args[0])
        until_date = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        duration_text = f"на {minutes} мин."

    permissions = ChatPermissions(
        can_send_messages=False, can_send_audios=False, can_send_documents=False,
        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False,
        can_add_web_page_previews=False,
    )

    try:
        await context.bot.restrict_chat_member(
            chat_id=chat.id, user_id=target.id,
            permissions=permissions, until_date=until_date
        )
        muted_groups[(chat.id, target.id)] = until_date
        save_state()
        await update.message.reply_text(f"🔇 {target.full_name} замучен {duration_text}.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Ошибка: {e}")


# --- ГРУППЫ: /unmute ---
async def group_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.reply_to_message:
        await update.message.reply_text("❌ Ответь на сообщение того, кого хочешь размутить.")
        return

    chat = update.effective_chat
    user = update.effective_user

    try:
        member = await chat.get_member(user.id)
        if member.status not in ("administrator", "creator"):
            await update.message.reply_text("❌ Только админы могут использовать эту команду.")
            return
    except Exception:
        return

    target = update.message.reply_to_message.from_user
    if not target:
        return

    permissions = ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
        can_add_web_page_previews=True,
    )

    try:
        await context.bot.restrict_chat_member(
            chat_id=chat.id, user_id=target.id, permissions=permissions
        )
        muted_groups.pop((chat.id, target.id), None)
        save_state()
        await update.message.reply_text(f"🔊 {target.full_name} размучен.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Ошибка: {e}")


# --- BUSINESS: .mute / .unmute ---
async def business_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if not msg or not msg.business_connection_id:
        return

    connection_id = msg.business_connection_id
    chat_id = msg.chat.id
    me = await owner_id(context, connection_id)
    if me is None or msg.from_user.id != me:
        return

    text = (msg.text or "").strip().lower()
    parts = text.split()
    command = parts[0] if parts else ""

    key = (connection_id, chat_id)

    if command in {".mute", "/mute"}:
        minutes = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        until = datetime.now(timezone.utc) + timedelta(minutes=minutes) if minutes else None
        muted_business[key] = until
        save_state()
        duration_text = f"на {minutes} мин." if minutes else "навсегда"
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🔇 Мут {duration_text} установлен. Новые сообщения удаляются.",
                business_connection_id=connection_id,
            )
        except Exception:
            logging.exception("Не удалось отправить уведомление")
        try:
            await context.bot.delete_business_messages(
                business_connection_id=connection_id,
                message_ids=[msg.message_id],
            )
        except Exception:
            logging.exception("Не удалось удалить команду")
        return

    if command in {".unmute", "/unmute"}:
        muted_business.pop(key, None)
        save_state()
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="🔊 Мут снят. Сообщения больше не удаляются.",
                business_connection_id=connection_id,
            )
        except Exception:
            logging.exception("Не удалось отправить уведомление")
        try:
            await context.bot.delete_business_messages(
                business_connection_id=connection_id,
                message_ids=[msg.message_id],
            )
        except Exception:
            logging.exception("Не удалось удалить команду")
        return

    # Удаление входящих сообщений собеседника, если мут активен
    if key not in muted_business:
        return
    until = muted_business[key]
    if until and until <= datetime.now(timezone.utc):
        del muted_business[key]
        save_state()
        return
    try:
        await context.bot.delete_business_messages(
            business_connection_id=connection_id,
            message_ids=[msg.message_id],
        )
        logging.info("Удалено business-сообщение %s в чате %s", msg.message_id, chat_id)
    except Exception:
        logging.exception("Не удалось удалить сообщение %s", msg.message_id)


# --- Авто-размут по таймеру ---
async def auto_unmute(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(timezone.utc)
    changed = False
    for key, until in list(muted_groups.items()):
        if until and until <= now:
            del muted_groups[key]
            changed = True
            try:
                from telegram import ChatPermissions
                perms = ChatPermissions(
                    can_send_messages=True, can_send_audios=True, can_send_documents=True,
                    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                    can_send_voice_notes=True, can_send_polls=True,
                    can_send_other_messages=True, can_add_web_page_previews=True,
                )
                await context.bot.restrict_chat_member(
                    chat_id=key[0], user_id=key[1], permissions=perms
                )
            except Exception:
                logging.exception("Авто-размут не удался для %s", key)
    for key, until in list(muted_business.items()):
        if until and until <= now:
            del muted_business[key]
            changed = True
    if changed:
        save_state()


# --- Обработка обычных сообщений ---
async def on_normal_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message or update.edited_message
    if message is None or not message.text:
        return
    text = message.text.strip()
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    if command == "/start":
        await start(update, context)
    elif command == "/mute":
        context.args = text.split()[1:]
        await group_mute(update, context)
    elif command == "/unmute":
        context.args = text.split()[1:]
        await group_unmute(update, context)


def main() -> None:
    if not TOKEN:
        raise SystemExit("Задайте BOT_TOKEN")

    load_state()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()

    # Группа 0: обычные команды (/start, /mute, /unmute)
    app.add_handler(TypeHandler(Update, on_normal_update), group=0)
    # Группа 1: Business-события (.mute, .unmute)
    app.add_handler(TypeHandler(Update, business_mute), group=1)

    if app.job_queue:
        app.job_queue.run_repeating(auto_unmute, interval=60, first=10)

    print("Бот запущен...")
    app.run_polling(
        allowed_updates=[
            "message", "edited_message",
            "business_connection", "business_message", "edited_business_message",
        ]
    )


if __name__ == "__main__":
    main()
