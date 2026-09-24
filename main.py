import os
import logging
import threading
from datetime import datetime, timedelta, timezone
from flask import Flask
from telegram import Update, ChatPermissions
from telegram.ext import Application, CommandHandler, ContextTypes

# Логирование
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

TOKEN = os.environ.get("BOT_TOKEN")

# --- Веб-сервер для Render ---
web_app = Flask(__name__)

@web_app.route("/")
@web_app.route("/health")
def health():
    return "OK", 200

def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)

# --- Функция проверки: админ ли пользователь ---
async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    member = await chat.get_member(user.id)
    if member.status in ("administrator", "creator"):
        return True
    await update.message.reply_text("❌ Только админы могут использовать эту команду.")
    return False

# --- Команда /mute ---
async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    # Проверяем, ответил ли админ на чьё-то сообщение
    if not update.message.reply_to_message:
        await update.message.reply_text(
            "❌ Ответь на сообщение того, кого хочешь замутить.\n"
            "Пример: `/mute 10` (мут на 10 минут) или просто `/mute` (навсегда).",
            parse_mode="Markdown"
        )
        return

    target_user = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id

    # Проверяем, не пытается ли админ замутить другого админа
    try:
        target_member = await update.effective_chat.get_member(target_user.id)
        if target_member.status in ("administrator", "creator"):
            await update.message.reply_text("❌ Нельзя замутить администратора.")
            return
    except Exception:
        pass

    # Читаем аргумент (время в минутах)
    args = context.args
    until_date = None
    duration_text = "навсегда"

    if args and args[0].isdigit():
        minutes = int(args[0])
        # Telegram требует указывать время с точностью до секунд
        until_date = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        duration_text = f"на {minutes} мин."

    # Права: запрещаем всё
    permissions = ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )

    try:
        await context.bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=target_user.id,
            permissions=permissions,
            until_date=until_date
        )
        await update.message.reply_text(
            f"🔇 {target_user.full_name} замучен {duration_text}."
        )
    except Exception as e:
        await update.message.reply_text(f"⚠️ Не удалось замутить: {e}")

# --- Команда /unmute ---
async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    if not update.message.reply_to_message:
        await update.message.reply_text("❌ Ответь на сообщение того, кого хочешь размутить.")
        return

    target_user = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id

    # Разрешаем всё обратно (стандартные права)
    permissions = ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_notes=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
    )

    try:
        await context.bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=target_user.id,
            permissions=permissions
        )
        await update.message.reply_text(f"🔊 {target_user.full_name} размучен.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Не удалось снять мут: {e}")

# --- Запуск ---
def main():
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))

    print("Бот-модератор запущен...")
    app.run_polling()

if __name__ == "__main__":
    main()
