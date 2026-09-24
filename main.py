import os
import logging
import threading
import asyncio
from datetime import datetime, timedelta, timezone
from flask import Flask
from telegram import Update, ChatPermissions
from telegram.ext import (
    Application, CommandHandler, ChatJoinRequestHandler, 
    MessageHandler, ContextTypes, filters
)

# --- ФИКС для Python 3.14 ---
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
# ---------------------------

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

TOKEN = os.environ.get("BOT_TOKEN")

# Хранилище: чаты, где включён мут (в оперативной памяти)
muted_business_chats = set()

# --- Веб-сервер для Render ---
web_app = Flask(__name__)

@web_app.route("/")
@web_app.route("/health")
def health():
    return "OK", 200

def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)

# --- Проверка: админ ли пользователь (для групп) ---
async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    if chat.type == "private":
        return False
    user = update.effective_user
    try:
        member = await chat.get_member(user.id)
        if member.status in ("administrator", "creator"):
            return True
    except Exception:
        pass
    await update.message.reply_text("❌ Только админы могут использовать эту команду.")
    return False

# --- Команда /mute (для групп) ---
async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not update.message.reply_to_message:
        await update.message.reply_text(
            "❌ Ответь на сообщение того, кого хочешь замутить.\n"
            "Пример: `/mute 10` или просто `/mute`.",
            parse_mode="Markdown"
        )
        return
    target_user = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id
    try:
        target_member = await update.effective_chat.get_member(target_user.id)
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
            chat_id=chat_id, user_id=target_user.id,
            permissions=permissions, until_date=until_date
        )
        await update.message.reply_text(f"🔇 {target_user.full_name} замучен {duration_text}.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Не удалось замутить: {e}")

# --- Команда /unmute (для групп) ---
async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not update.message.reply_to_message:
        await update.message.reply_text("❌ Ответь на сообщение того, кого хочешь размутить.")
        return
    target_user = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id
    permissions = ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
        can_add_web_page_previews=True,
    )
    try:
        await context.bot.restrict_chat_member(
            chat_id=chat_id, user_id=target_user.id, permissions=permissions
        )
        await update.message.reply_text(f"🔊 {target_user.full_name} размучен.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Не удалось снять мут: {e}")

# --- Секретарь: одобрение заявок ---
async def join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    request = update.chat_join_request
    user = request.from_user
    chat = request.chat
    logging.info(f"📨 Заявка: {user.full_name} (@{user.username}) в «{chat.title}»")
    try:
        await request.approve()
        logging.info(f"✅ Пользователь {user.id} одобрен.")
    except Exception as e:
        logging.error(f"❌ Ошибка: {e}")

# --- BUSINESS: Обработка входящих сообщений ---
async def business_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Срабатывает на сообщения в бизнес-чатах."""
    msg = update.business_message
    if not msg:
        return
    
    chat_id = msg.chat.id
    text = msg.text or ""
    connection_id = msg.business_connection_id
    
    # Проверяем команды от тебя
    if text.lower() == "/mute":
        muted_business_chats.add(chat_id)
        await context.bot.send_message(chat_id, "🔇 Мут включён. Новые сообщения удаляются.")
        return
    
    if text.lower() == "/unmute":
        muted_business_chats.discard(chat_id)
        await context.bot.send_message(chat_id, "🔊 Мут снят.")
        return
    
    # Если чат в муте — удаляем сообщение
    if chat_id in muted_business_chats:
        try:
            await context.bot.delete_business_messages(
                business_connection_id=connection_id,
                message_ids=[msg.message_id]
            )
        except Exception as e:
            logging.error(f"Ошибка удаления: {e}")

# --- Запуск ---
def main():
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).build()
    
    # Обычные команды
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(ChatJoinRequestHandler(join_request))
    
    # Business: ловим сообщения в бизнес-чатах
    app.add_handler(MessageHandler(filters.ALL, business_message))

    print("Бот запущен...")
    app.run_polling()

if __name__ == "__main__":
    main()
