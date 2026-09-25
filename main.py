import os
import json
import logging
import threading
import asyncio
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

owners: dict[str, int] = {}
muted: set[tuple[str, int]] = set()

MUTE_ON = {".mute", "/mute"}
MUTE_OFF = {".unmute", "/unmute"}
SPAM_LIMIT = 50


def load_state() -> None:
    if not STATE_FILE.is_file():
        return
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Не удалось прочитать mute_state.json")
        return
    for connection_id, owner_id in raw.get("owners", {}).items():
        owners[str(connection_id)] = int(owner_id)
    for item in raw.get("muted", []):
        muted.add((str(item["connection_id"]), int(item["chat_id"])))


def save_state() -> None:
    payload = {
        "owners": owners,
        "muted": [
            {"connection_id": connection_id, "chat_id": chat_id}
            for connection_id, chat_id in sorted(muted)
        ],
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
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
        "Привет! Я бот.\n\n"
        "Обычные чаты (группа или личка с ботом):\n"
        "/spam <кол-во> <текст> — отправить текст несколько раз\n"
        "Пример: /spam 5 привет\n\n"
        "Группы (бот должен быть админом):\n"
        "/mute (ответом) — замутить\n"
        "/unmute (ответом) — снять мут\n\n"
        "Telegram Business (диалог с собеседником):\n"
        ".spam <кол-во> <текст> — спам от твоего имени\n"
        ".mute — удалять новые сообщения собеседника\n"
        ".unmute — снова пропускать сообщения"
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


# --- Команда /spam (обычные чаты) ---
async def spam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "❌ Использование: /spam <кол-во> <текст>\nПример: /spam 5 привет"
        )
        return

    if not args[0].isdigit():
        await update.message.reply_text("❌ Первое значение должно быть числом.")
        return

    count = int(args[0])
    text = " ".join(args[1:])

    if count < 1:
        await update.message.reply_text("❌ Число должно быть больше нуля.")
        return

    if count > SPAM_LIMIT:
        await update.message.reply_text(f"⚠️ Максимум {SPAM_LIMIT}. Поставил {SPAM_LIMIT}.")
        count = SPAM_LIMIT

    for _ in range(count):
        try:
            await update.message.reply_text(text)
        except Exception as e:
            logging.exception("Ошибка спама: %s", e)
            break
        await asyncio.sleep(0.3)

    logging.info("Спам: %s раз, текст=%r", count, text)


# --- Команда /mute (группы) ---
async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

    permissions = ChatPermissions(
        can_send_messages=False, can_send_audios=False, can_send_documents=False,
        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False,
        can_add_web_page_previews=False,
    )

    try:
        await context.bot.restrict_chat_member(
            chat_id=chat.id, user_id=target.id, permissions=permissions
        )
        await update.message.reply_text(f"🔇 {target.full_name} замучен.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Ошибка: {e}")


# --- Команда /unmute (группы) ---
async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        await update.message.reply_text(f"🔊 {target.full_name} размучен.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Ошибка: {e}")


# --- Команда .spam (бизнес-чаты) ---
async def business_spam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if not msg or not msg.business_connection_id:
        return

    connection_id = msg.business_connection_id
    chat_id = msg.chat.id

    me = await owner_id(context, connection_id)
    if me is None or msg.from_user.id != me:
        return

    text = (msg.text or "").strip()
    if not text.lower().startswith(".spam"):
        return

    args = text[5:].strip().split(maxsplit=1)
    if len(args) < 2 or not args[0].isdigit():
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Использование: .spam <кол-во> <текст>\nПример: .spam 5 привет",
            business_connection_id=connection_id
        )
        return

    count = int(args[0])
    spam_text = args[1]

    if count < 1:
        return
    if count > SPAM_LIMIT:
        count = SPAM_LIMIT

    for _ in range(count):
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=spam_text,
                business_connection_id=connection_id
            )
        except Exception as e:
            logging.exception("Ошибка бизнес-спама: %s", e)
            break
        await asyncio.sleep(0.3)


# --- Обработка ВСЕХ обновлений ---
async def on_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # --- 1. Business connection ---
    connection = update.business_connection
    if connection is not None:
        if connection.is_enabled:
            owners[connection.id] = connection.user.id
        else:
            owners.pop(connection.id, None)
            stale = {key for key in muted if key[0] == connection.id}
            muted.difference_update(stale)
        save_state()
        return

    # --- 2. Business message ---
    msg = update.business_message or update.edited_business_message
    if msg is not None and msg.business_connection_id:
        connection_id = msg.business_connection_id
        me = await owner_id(context, connection_id)
        if me is None:
            return

        key = (connection_id, msg.chat.id)
        text = (msg.text or "").strip().lower()
        from_owner = msg.from_user.id == me

        if from_owner and text.startswith(".spam"):
            await business_spam(update, context)
            return

        if from_owner and text in MUTE_ON | MUTE_OFF:
            if text in MUTE_ON:
                muted.add(key)
                logging.info("Мут включён: chat=%s", msg.chat.id)
            else:
                muted.discard(key)
                logging.info("Мут снят: chat=%s", msg.chat.id)
            save_state()
            try:
                await context.bot.delete_business_messages(
                    business_connection_id=connection_id,
                    message_ids=[msg.message_id],
                )
            except Exception:
                logging.exception("Не удалось удалить команду")
            return

        if key not in muted or from_owner:
            return

        try:
            await context.bot.delete_business_messages(
                business_connection_id=connection_id,
                message_ids=[msg.message_id],
            )
            logging.info("Удалено %s в чате %s", msg.message_id, msg.chat.id)
        except Exception:
            logging.exception("Не удалось удалить сообщение %s", msg.message_id)
        return

    # --- 3. Обычное сообщение (команды) ---
    message = update.message or update.edited_message
    if message is None or not message.text:
        return

    text = message.text.strip()
    if not text.startswith("/"):
        return

    # Извлекаем команду (без @username)
    parts = text.split()
    command = parts[0].split("@")[0].lower()

    if command == "/start":
        await start(update, context)
    elif command == "/spam":
        # Симулируем context.args для spam
        context.args = parts[1:]
        await spam(update, context)
    elif command == "/mute":
        context.args = parts[1:]
        await mute(update, context)
    elif command == "/unmute":
        context.args = parts[1:]
        await unmute(update, context)


def main() -> None:
    if not TOKEN:
        raise SystemExit("Задайте BOT_TOKEN")

    load_state()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()

    # Один обработчик на всё
    app.add_handler(TypeHandler(Update, on_update))

    print("Бот запущен...")
    app.run_polling(
        allowed_updates=[
            "message",
            "edited_message",
            "business_connection",
            "business_message",
            "edited_business_message",
        ]
    )


if __name__ == "__main__":
    main()
