import os
import json
import time
import logging
import asyncio
import html
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict, deque

from telegram import (
    Update, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes, TypeHandler,
    CallbackQueryHandler, ChatMemberHandler, BusinessMessagesDeletedHandler,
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
logging.getLogger("apscheduler").setLevel(logging.WARNING)

TOKEN = os.environ.get("BOT_TOKEN")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL")
LOG_CHANNEL = os.environ.get("LOG_CHANNEL_ID")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
STATE_FILE = Path(__file__).with_name("state.json")

SPAM_LIMIT = 50
HOWTO_PHOTO_URL = "https://i.postimg.cc/502yX07Z/IMG-20260926-142218-709.jpg"
SUPPORT_USERNAME = "Cevnty"
SUPPORT_URL = "https://t.me/Cevnty"
NEWS_CHANNEL_URL = "https://t.me/ttpchatguar"
NEWS_CHANNEL_TITLE = "TTP Chat Guar"


def btn(text, callback_data=None, url=None, style="primary"):
    kwargs = {}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    try:
        return InlineKeyboardButton(text=text, style=style, **kwargs)
    except TypeError:
        return InlineKeyboardButton(text=text, **kwargs)


owners = {}
muted_business = {}
muted_groups = {}
warns = {}
filter_words = set()
welcome_chats = set()
welcome_texts = {}
known_users = {}
member_cache = {}
business_chats = {}
pending_action = {}
business_message_cache = {}
user_activity = {}

antiflood_settings = {}
ANTIFLOOD_DEFAULT = {"limit": 5, "window": 10, "mute_seconds": 3600}
antiflood_business = {}
ANTIFLOOD_BUSINESS_DEFAULT = {"limit": 5, "window": 10, "mute_seconds": 600}

rules_text = {}
schedules = defaultdict(list)
autoreplies = defaultdict(list)

# 🎮 Крестики-нолики
ttt_games = {}
TTT_EMPTY = "⬜"
TTT_X = "❌"
TTT_O = "⭕"

stats = {
    "mutes": 0, "bans": 0, "kicks": 0, "warns": 0,
    "deleted": 0, "business_deleted": 0, "antiflood_triggers": 0,
}

flood_tracker = defaultdict(lambda: deque(maxlen=50))
flood_tracker_business = defaultdict(lambda: deque(maxlen=50))
_last_auto_unmute_ts = 0.0


def extract_media_info(msg):
    if msg.text:
        return ("text", None)
    if msg.photo:
        return ("photo", msg.photo[-1].file_id)
    if msg.video_note:
        return ("video_note", msg.video_note.file_id)
    if msg.voice:
        return ("voice", msg.voice.file_id)
    if msg.video:
        return ("video", msg.video.file_id)
    if msg.audio:
        return ("audio", msg.audio.file_id)
    if msg.animation:
        return ("animation", msg.animation.file_id)
    if msg.document:
        return ("document", msg.document.file_id)
    if msg.sticker:
        return ("sticker", msg.sticker.file_id)
    return ("other", None)


MEDIA_TYPE_NAMES_RU = {
    "photo": "фото", "video": "видео", "video_note": "кружок",
    "voice": "голосовое", "audio": "аудио", "document": "документ",
    "sticker": "стикер", "animation": "гиф", "other": "медиа",
}


def ttt_new_board():
    return [TTT_EMPTY] * 9


def ttt_winner(board):
    lines = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
    for a, b, c in lines:
        if board[a] != TTT_EMPTY and board[a] == board[b] == board[c]:
            return board[a]
    return None


def ttt_full(board):
    return all(c != TTT_EMPTY for c in board)


def ttt_board_keyboard(game_id, board, disabled=False):
    rows = []
    for r in range(3):
        row = []
        for c in range(3):
            i = r * 3 + c
            text = board[i]
            cb = "ttt:noop" if disabled or board[i] != TTT_EMPTY else f"ttt:{game_id}:{i}"
            row.append(btn(text, callback_data=cb, style="primary"))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def ttt_best_move(board, bot_mark):
    human_mark = TTT_X if bot_mark == TTT_O else TTT_O

    def minimax(b, is_bot):
        w = ttt_winner(b)
        if w == bot_mark:
            return 10
        if w == human_mark:
            return -10
        if ttt_full(b):
            return 0
        scores = []
        for i in range(9):
            if b[i] == TTT_EMPTY:
                b[i] = bot_mark if is_bot else human_mark
                scores.append(minimax(b, not is_bot))
                b[i] = TTT_EMPTY
        return max(scores) if is_bot else min(scores)

    best_score = -1000
    best_i = None
    for i in range(9):
        if board[i] == TTT_EMPTY:
            board[i] = bot_mark
            score = minimax(board, False)
            board[i] = TTT_EMPTY
            if score > best_score:
                best_score = score
                best_i = i
    return best_i


def load_state():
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
    for cid, chats in raw.get("business_chats", {}).items():
        business_chats[str(cid)] = {int(k): str(v) for k, v in chats.items()}
    for item in raw.get("antiflood_settings", []):
        antiflood_settings[int(item["chat_id"])] = {
            "limit": int(item["limit"]), "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"])}
    for item in raw.get("antiflood_business", []):
        antiflood_business[str(item["connection_id"])] = {
            "limit": int(item["limit"]), "window": int(item["window"]),
            "mute_seconds": int(item["mute_seconds"])}
    for item in raw.get("rules_text", []):
        rules_text[int(item["chat_id"])] = str(item["text"])
    for item in raw.get("schedules", []):
        schedules[int(item["chat_id"])].append({
            "time": str(item["time"]), "text": str(item["text"]),
            "last_sent": item.get("last_sent")})
    for item in raw.get("autoreplies", []):
        autoreplies[str(item["connection_id"])].append({
            "trigger": str(item["trigger"]), "response": str(item["response"])})
    for k, v in raw.get("stats", {}).items():
        stats[k] = int(v)
    for uid, data in raw.get("user_activity", {}).items():
        user_activity[int(uid)] = {
            "first_seen": int(data.get("first_seen", 0)),
            "last_seen": int(data.get("last_seen", 0)),
            "msg_count": int(data.get("msg_count", 0)),
            "username": data.get("username"),
            "first_name": data.get("first_name"),
            "last_name": data.get("last_name")}


def save_state():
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
        "warns": [{"chat_id": cid, "user_id": uid, "count": cnt}
                  for (cid, uid), cnt in warns.items()],
        "filter_words": sorted(filter_words),
        "welcome_chats": sorted(welcome_chats),
        "welcome_texts": [{"chat_id": cid, "text": txt}
                          for cid, txt in welcome_texts.items()],
        "known_users": {str(cid): users for cid, users in known_users.items()},
        "business_chats": {str(cid): {str(k): v for k, v in chats.items()}
                           for cid, chats in business_chats.items()},
        "antiflood_settings": [{"chat_id": cid, **s}
                               for cid, s in antiflood_settings.items()],
        "antiflood_business": [{"connection_id": cid, **s}
                               for cid, s in antiflood_business.items()],
        "rules_text": [{"chat_id": cid, "text": txt}
                       for cid, txt in rules_text.items()],
        "schedules": [{"chat_id": cid, "time": s["time"], "text": s["text"],
                       "last_sent": s.get("last_sent")}
                      for cid, lst in schedules.items() for s in lst],
        "autoreplies": [{"connection_id": cid, "trigger": a["trigger"],
                         "response": a["response"]}
                        for cid, lst in autoreplies.items() for a in lst],
        "stats": stats,
        "user_activity": {str(uid): data for uid, data in user_activity.items()},
    }
    STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_duration(s):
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


def format_duration(sec):
    if sec < 60:
        return f"{sec} сек."
    if sec < 3600:
        return f"{sec // 60} мин."
    if sec < 86400:
        return f"{sec // 3600} ч."
    return f"{sec // 86400} дн."


def track_activity(user):
    if not user or user.is_bot:
        return
    now = int(time.time())
    data = user_activity.get(user.id)
    if data is None:
        user_activity[user.id] = {
            "first_seen": now, "last_seen": now, "msg_count": 1,
            "username": user.username, "first_name": user.first_name,
            "last_name": user.last_name}
    else:
        data["last_seen"] = now
        data["msg_count"] += 1
        if user.username:
            data["username"] = user.username
        if user.first_name:
            data["first_name"] = user.first_name
        if user.last_name:
            data["last_name"] = user.last_name


def full_permissions():
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True,
        can_send_other_messages=True, can_add_web_page_previews=True)


def mute_permissions():
    return ChatPermissions(
        can_send_messages=False, can_send_audios=False, can_send_documents=False,
        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
        can_send_voice_notes=False, can_send_polls=False,
        can_send_other_messages=False, can_add_web_page_previews=False)


async def get_member_status(chat_id, user_id, context):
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


async def is_admin(update, context, user_id=None):
    chat = update.effective_chat
    uid = user_id or (update.effective_user.id if update.effective_user else None)
    if not uid or chat.type not in ("group", "supergroup"):
        return False
    status = await get_member_status(chat.id, uid, context)
    return status in ("administrator", "creator")


def resolve_target(chat_id, target):
    if target.startswith("@"):
        return known_users.get(chat_id, {}).get(target[1:].lower())
    if target.lstrip("-").isdigit():
        return int(target)
    return None


async def owner_id(context, connection_id):
    cached = owners.get(connection_id)
    if cached is not None:
        return cached
    conn = await context.bot.get_business_connection(connection_id)
    if not conn.is_enabled:
        return None
    owners[conn.id] = conn.user.id
    save_state()
    return conn.user.id


def find_connection_for_owner(user_id):
    for cid, oid in owners.items():
        if oid == user_id:
            return cid
    return None


def find_connection_by_short(user_id, short):
    for cid, oid in owners.items():
        if oid == user_id and cid.startswith(short):
            return cid
    return None


def schedule_group_unmute(context, chat_id, user_id, when):
    if not context.job_queue:
        return
    name = f"unmute_g_{chat_id}_{user_id}"
    for j in context.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    context.job_queue.run_once(scheduled_group_unmute, when=when,
        data={"chat_id": chat_id, "user_id": user_id}, name=name)


def schedule_business_unmute(context, connection_id, chat_id, when):
    if not context.job_queue:
        return
    name = f"unmute_b_{connection_id}_{chat_id}"
    for j in context.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    context.job_queue.run_once(scheduled_business_unmute, when=when,
        data={"connection_id": connection_id, "chat_id": chat_id}, name=name)


async def scheduled_group_unmute(context):
    data = context.job.data
    cid, uid = data["chat_id"], data["user_id"]
    if (cid, uid) not in muted_groups:
        return
    try:
        await context.bot.restrict_chat_member(
            chat_id=cid, user_id=uid, permissions=full_permissions())
    except Exception:
        pass
    muted_groups.pop((cid, uid), None)
    save_state()
    try:
        await context.bot.send_message(chat_id=cid,
            text="🔊 Время мута истекло, мут снят автоматически.")
    except Exception:
        pass


async def scheduled_business_unmute(context):
    data = context.job.data
    connection_id, chat_id = data["connection_id"], data["chat_id"]
    key = (connection_id, chat_id)
    if key not in muted_business:
        return
    muted_business.pop(key, None)
    save_state()
    try:
        await context.bot.send_message(chat_id=chat_id,
            text="🔊 Время мута истекло, мут снят автоматически.",
            business_connection_id=connection_id)
    except Exception:
        pass


async def auto_unmute(context):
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
    for (connection_id, chat_id), until in list(muted_business.items()):
        if until and until <= now:
            del muted_business[(connection_id, chat_id)]
            changed = True
    if changed:
        save_state()


async def maybe_auto_unmute(context):
    global _last_auto_unmute_ts
    now_ts = time.time()
    if now_ts - _last_auto_unmute_ts < 30:
        return
    _last_auto_unmute_ts = now_ts
    try:
        await auto_unmute(context)
    except Exception:
        logging.exception("auto_unmute с ошибкой")


async def track_member_status(update, context):
    cmu = update.chat_member or update.my_chat_member
    if not cmu:
        return
    member_cache[(cmu.chat.id, cmu.new_chat_member.user.id)] = cmu.new_chat_member.status


# ─── 🎮 Крестики-нолики ───
async def ttt_start_bot(context, msg):
    board = ttt_new_board()
    game_id = f"{int(time.time() * 1000)}"
    game = {
        "board": board, "turn": "X", "mode": "bot",
        "p1": msg.from_user.id, "p2": 0,
        "p1_name": msg.from_user.full_name or str(msg.from_user.id),
        "p2_name": "Бот",
        "finished": False, "chat_id": msg.chat.id,
    }
    ttt_games[(msg.chat.id, game_id)] = game

    await msg.reply_text(
        f"🎮 *Крестики-нолики*\n\n"
        f"❌ {html.escape(game['p1_name'])}\n"
        f"⭕ Бот\n\n"
        f"Ход: ❌ {html.escape(game['p1_name'])}",
        parse_mode="Markdown",
        reply_markup=ttt_board_keyboard(game_id, board),
    )


async def ttt_start_duo(context, msg, p1_id, p1_name, p2_id, p2_name):
    board = ttt_new_board()
    game_id = f"{int(time.time() * 1000)}"
    game = {
        "board": board, "turn": "X", "mode": "duo",
        "p1": p1_id, "p2": p2_id,
        "p1_name": p1_name, "p2_name": p2_name,
        "finished": False, "chat_id": msg.chat.id,
    }
    ttt_games[(msg.chat.id, game_id)] = game

    await msg.reply_text(
        f"🎮 *Крестики-нолики*\n\n"
        f"❌ {html.escape(p1_name)} (Игрок 1)\n"
        f"⭕ {html.escape(p2_name)} (Игрок 2)\n\n"
        f"Ход: ❌ {html.escape(p1_name)}",
        parse_mode="Markdown",
        reply_markup=ttt_board_keyboard(game_id, board),
    )


async def ttt_callback(update, context):
    q = update.callback_query
    data = q.data or ""
    parts = data.split(":")
    if len(parts) < 2:
        await q.answer()
        return
    if parts[1] == "noop":
        await q.answer("Занято или игра окончена.", show_alert=False)
        return
    if len(parts) != 3:
        await q.answer()
        return

    game_id = parts[1]
    try:
        idx = int(parts[2])
    except ValueError:
        await q.answer()
        return

    chat_id = q.message.chat.id
    key = (chat_id, game_id)
    game = ttt_games.get(key)

    if not game:
        await q.answer("Игра не найдена или устарела.", show_alert=True)
        return
    if game["finished"]:
        await q.answer("Игра уже окончена.", show_alert=True)
        return

    board = game["board"]
    if board[idx] != TTT_EMPTY:
        await q.answer("Клетка занята.", show_alert=False)
        return

    user_id = q.from_user.id
    mark_now = game["turn"]

    if mark_now == "X" and user_id != game["p1"]:
        await q.answer(f"Сейчас ход ❌ ({game['p1_name']}).", show_alert=True)
        return
    if mark_now == "O":
        if game.get("mode") == "bot":
            await q.answer("Сейчас ход бота, подожди.", show_alert=True)
            return
        if user_id != game["p2"]:
            await q.answer(f"Сейчас ход ⭕ ({game['p2_name']}).", show_alert=True)
            return

    board[idx] = TTT_X if mark_now == "X" else TTT_O

    winner = ttt_winner(board)
    if winner:
        game["finished"] = True
        name = game['p1_name'] if winner == TTT_X else game['p2_name']
        await q.answer()
        await q.edit_message_text(
            f"🎮 *Крестики-нолики*\n\n🏆 Победили {winner}! ({html.escape(name)})",
            parse_mode="Markdown",
            reply_markup=ttt_board_keyboard(game_id, board, disabled=True))
        return

    if ttt_full(board):
        game["finished"] = True
        await q.answer()
        await q.edit_message_text(
            "🎮 *Крестики-нолики*\n\n🤝 Ничья!",
            parse_mode="Markdown",
            reply_markup=ttt_board_keyboard(game_id, board, disabled=True))
        return

    game["turn"] = "O" if mark_now == "X" else "X"

    if game.get("mode") == "bot" and game["turn"] == "O":
        await q.answer()
        await q.edit_message_text(
            "🎮 *Крестики-нолики*\n\n🤖 Бот думает...",
            parse_mode="Markdown",
            reply_markup=ttt_board_keyboard(game_id, board, disabled=True))
        await asyncio.sleep(0.6)
        best = ttt_best_move(board, TTT_O)
        if best is not None:
            board[best] = TTT_O

        winner = ttt_winner(board)
        if winner:
            game["finished"] = True
            await q.edit_message_text(
                f"🎮 *Крестики-нолики*\n\n🏆 Победили {winner}! (Бот)",
                parse_mode="Markdown",
                reply_markup=ttt_board_keyboard(game_id, board, disabled=True))
            return

        if ttt_full(board):
            game["finished"] = True
            await q.edit_message_text(
                "🎮 *Крестики-нолики*\n\n🤝 Ничья!",
                parse_mode="Markdown",
                reply_markup=ttt_board_keyboard(game_id, board, disabled=True))
            return

        game["turn"] = "X"
        await q.edit_message_text(
            f"🎮 *Крестики-нолики*\n\n"
            f"❌ {html.escape(game['p1_name'])}\n"
            f"⭕ Бот\n\n"
            f"Ход: ❌ {html.escape(game['p1_name'])}",
            parse_mode="Markdown",
            reply_markup=ttt_board_keyboard(game_id, board))
        return

    next_name = game["p2_name"] if game["turn"] == "O" else game["p1_name"]
    next_mark = "⭕" if game["turn"] == "O" else "❌"
    await q.answer()
    await q.edit_message_text(
        f"🎮 *Крестики-нолики*\n\n"
        f"❌ {html.escape(game['p1_name'])}\n"
        f"⭕ {html.escape(game['p2_name'])}\n\n"
        f"Ход: {next_mark} {html.escape(next_name)}",
        parse_mode="Markdown",
        reply_markup=ttt_board_keyboard(game_id, board))


async def ttt_start_cmd(update, context):
    msg = update.message
    if not msg or not msg.from_user:
        return

    if msg.chat.type == "private":
        await ttt_start_bot(context, msg)
        return

    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text(
            "🎮 Чтобы сыграть с другом в группе, ответь (реплаем) "
            "на его сообщение и напиши `.крестики 2`.",
            parse_mode="Markdown")
        return

    p1 = msg.from_user
    p2 = msg.reply_to_message.from_user

    if p2.id == p1.id:
        await msg.reply_text("❌ Нельзя играть с самим собой.")
        return
    if p2.is_bot:
        await msg.reply_text("❌ Нельзя играть с ботом.")
        return

    await ttt_start_duo(context, msg,
        p1.id, p1.full_name or str(p1.id),
        p2.id, p2.full_name or str(p2.id))


# ─── Меню ───
def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [btn("🔌 Как подключить", callback_data="howto:start")],
        [btn("📋 Команды", callback_data="menu:commands"),
         btn("📖 Правила", callback_data="menu:rules")],
        [btn("❓ Помощь", callback_data="menu:help"),
         btn("📊 Статистика", callback_data="menu:stats")],
        [btn("💬 Авторизация чата", callback_data="menu:business"),
         btn("🎛 Управление", callback_data="biz:list", style="danger")],
        [btn(f"🆘 Поддержка @{SUPPORT_USERNAME}", url=SUPPORT_URL, style="success"),
         btn("📢 Новости", url=NEWS_CHANNEL_URL)],
    ])


def commands_category_keyboard():
    return InlineKeyboardMarkup([
        [btn("👥 Для групп", callback_data="menu:cmd_group")],
        [btn("💬 Для личных чатов", callback_data="menu:cmd_business")],
        [btn("🎮 Игры", callback_data="menu:games", style="success")],
        [btn("⬅️ Назад", callback_data="menu:main")],
    ])


def group_commands_keyboard():
    return InlineKeyboardMarkup([
        [btn("🔇 /mute", callback_data="cmd:mute"),
         btn("🔇 /tmute", callback_data="cmd:tmute")],
        [btn("🔊 /unmute", callback_data="cmd:unmute"),
         btn("🔨 /ban", callback_data="cmd:ban")],
        [btn("👢 /kick", callback_data="cmd:kick"),
         btn("♻️ /unban", callback_data="cmd:unban")],
        [btn("⚠️ /warn", callback_data="cmd:warn"),
         btn("📋 /warns", callback_data="cmd:warns")],
        [btn("🧹 /unwarn", callback_data="cmd:unwarn"),
         btn("📜 /mutelist", callback_data="cmd:mutelist")],
        [btn("🔓 /unmuteall", callback_data="cmd:unmuteall"),
         btn("🌊 /antiflood", callback_data="cmd:antiflood")],
        [btn("👋 /setwelcome", callback_data="cmd:setwelcome"),
         btn("👋 /welcome", callback_data="cmd:welcome")],
        [btn("🚫 /addfilter", callback_data="cmd:addfilter"),
         btn("✅ /delfilter", callback_data="cmd:delfilter")],
        [btn("📜 /setrules", callback_data="cmd:setrules"),
         btn("📖 /rules", callback_data="cmd:rules")],
        [btn("⏰ /schedule", callback_data="cmd:schedule"),
         btn("🗑 /delschedule", callback_data="cmd:delschedule")],
        [btn("🧹 /demote", callback_data="cmd:demote"),
         btn("📊 /stats", callback_data="cmd:stats")],
        [btn("🎮 /крестики 2", callback_data="cmd:ttt", style="success")],
        [btn("⬅️ Назад", callback_data="menu:commands")],
    ])


def business_commands_keyboard():
    return InlineKeyboardMarkup([
        [btn("🔇 .mute", callback_data="cmd:bmute"),
         btn("🔊 .unmute", callback_data="cmd:bunmute")],
        [btn("📜 .businesslist", callback_data="cmd:blist")],
        [btn("💬 .autoreply", callback_data="cmd:bautoreply"),
         btn("🌊 .antiflood", callback_data="cmd:bantiflood")],
        [btn("📨 .spam", callback_data="cmd:spam")],
        [btn("⬅️ Назад", callback_data="menu:commands")],
    ])


def games_keyboard():
    return InlineKeyboardMarkup([
        [btn("🎮 Крестики-нолики", callback_data="cmd:ttt", style="success")],
        [btn("⬅️ Назад", callback_data="menu:commands")],
    ])


MENU_GREETING = (
    "🤖 *Привет! Я бот-модератор.*\n\n"
    "Я умею:\n"
    "• Мутить, банить, кикать нарушителей\n"
    "• Автоматически удалять спам и флуд\n"
    "• Вести варны, стоп-слова, приветствия\n"
    "• Работать через *Авторизацию чата*\n"
    "• Запускать игру «Крестики-нолики»\n\n"
    "🆘 *Поддержка:* @Cevnty\n"
    "📢 *Новости:* TTP Chat Guar\n\n"
    "Команды в группах — только для админов."
)

MENU_COMMANDS_HEADER = (
    "*📋 Команды*\n\n"
    "• *Для групп* — команды с `/`.\n"
    "• *Для личных чатов* — команды с `.`.\n"
    "• *Игры* — развлечения."
)

MENU_HELP = (
    "*Как пользоваться:*\n\n"
    "1. Добавь меня в группу и сделай админом.\n"
    "2. Отключи Privacy Mode в @BotFather.\n"
    "3. Для управления личкой — подключи через *Авторизацию чата*.\n\n"
    "*Игра:*\n"
    "• В личке с ботом: `.крестики 2` — против бота\n"
    "• В группе: реплай на друга + `.крестики 2`\n\n"
    f"🆘 *Поддержка:* @{SUPPORT_USERNAME}\n"
    f"📢 *Новости:* {NEWS_CHANNEL_TITLE}"
)

MENU_BUSINESS = (
    "*Авторизация чата*\n\n"
    "Команды в личке с другом:\n"
    "• `.mute 5m` — мут\n"
    "• `.unmute` — снять\n"
    "• `.spam 50 привет` — спам\n"
    "• `.autoreply привет = Привет!`\n"
    "• `снос` — снос аккаунта\n\n"
    "Или кнопка *🎛 Управление*."
)

COMMAND_DETAILS = {
    "mute": "*🔇 /mute*\n\nМут (ответом). `/mute 30m спам`",
    "tmute": "*🔇 /tmute*\n\n`/tmute @user 10m причина`",
    "unmute": "*🔊 /unmute*\n\nСнять мут (ответом).",
    "ban": "*🔨 /ban*\n\nБан (ответом).",
    "kick": "*👢 /kick*\n\nКик (ответом).",
    "unban": "*♻️ /unban*\n\nСнять бан.",
    "warn": "*⚠️ /warn*\n\nВарн (3 = автомут).",
    "warns": "*📋 /warns*\n\nПоказать варны.",
    "unwarn": "*🧹 /unwarn*\n\nСбросить варны.",
    "mutelist": "*📜 /mutelist*\n\nСписок замученных.",
    "unmuteall": "*🔓 /unmuteall*\n\nСнять мут со всех.",
    "antiflood": "*🌊 /antiflood*\n\n`on|off|show|20 15 5m`",
    "welcome": "*👋 /welcome*\n\n`on|off`",
    "setwelcome": "*👋 /setwelcome*\n\n`{name}`, `{chat}`",
    "addfilter": "*🚫 /addfilter*\n\nСтоп-слово.",
    "delfilter": "*✅ /delfilter*\n\nУдалить.",
    "setrules": "*📜 /setrules*\n\nПравила.",
    "rules": "*📖 /rules*\n\nПоказать.",
    "schedule": "*⏰ /schedule*\n\n`/schedule 09:00 текст`",
    "delschedule": "*🗑 /delschedule*\n\nУдалить.",
    "stats": "*📊 /stats*\n\nСтатистика.",
    "demote": "*🧹 /demote*\n\nСнять админку.",
    "business": "*💬 Авторизация чата*\n\nДля личек.",
    "bmute": "*🔇 .mute*\n\n`.mute 5m`",
    "bunmute": "*🔊 .unmute*\n\nСнять.",
    "blist": "*📜 .businesslist*\n\nСписок.",
    "bautoreply": "*💬 .autoreply*\n\n`.autoreply привет = Привет!`",
    "bantiflood": "*🌊 .antiflood*\n\n`.antiflood 20 15 5m`",
    "spam": f"*📨 .spam*\n\n`.spam <кол-во> <текст>`\nМаксимум: {SPAM_LIMIT}",
    "ttt": (
        "*🎮 Крестики-нолики*\n\n"
        "*В личке с ботом:* `.крестики 2` — против бота\n\n"
        "*В группе:* ответь (реплаем) на друга и напиши `.крестики 2` — играете вдвоём.\n\n"
        "Первый — ❌, второй — ⭕."
    ),
}

HOWTO_START = (
    "🔌 *Как подключить бота*\n\n"
    "👥 *В группе* — модерация\n\n"
    "💬 *Авторизация чата* — управление личкой\n\n"
    "Выбери:"
)

HOWTO_GROUP = "👥 *Подключение в группу*\n\nШаги в @BotFather и настройках группы."
HOWTO_BUSINESS = (
    "💬 *Подключение Авторизации чата*\n\n"
    "Настройки → Telegram Business → Чат-боты.\n"
    "Добавь бота и дай права."
)


async def howto_callback(update, context):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    action = data.split(":", 1)[1] if ":" in data else "start"

    if action == "group":
        back_kb = InlineKeyboardMarkup([
            [btn("📱 @BotFather", url="https://t.me/BotFather")],
            [btn("⬅️ Назад", callback_data="howto:start")],
            [btn("🏠 В главное меню", callback_data="menu:main")],
        ])
        try:
            await q.edit_message_text(HOWTO_GROUP, parse_mode="Markdown", reply_markup=back_kb)
        except Exception:
            await q.edit_message_text(HOWTO_GROUP, reply_markup=back_kb)
        return

    if action == "business":
        try:
            await q.message.delete()
        except Exception:
            pass
        kb = InlineKeyboardMarkup([
            [btn("🔗 Подключить", url="tg://settings/edit")],
            [btn("⬅️ Назад", callback_data="howto:start")],
        ])
        try:
            await context.bot.send_photo(
                chat_id=q.message.chat.id,
                photo=HOWTO_PHOTO_URL,
                caption=HOWTO_BUSINESS,
                parse_mode="Markdown",
                reply_markup=kb)
        except Exception:
            await context.bot.send_message(
                chat_id=q.message.chat.id, text=HOWTO_BUSINESS,
                parse_mode="Markdown", reply_markup=kb)
        return

    back_kb = InlineKeyboardMarkup([
        [btn("👥 В группу", callback_data="howto:group")],
        [btn("💬 В авторизацию чата", callback_data="howto:business")],
        [btn("🏠 В главное меню", callback_data="menu:main")],
    ])
    try:
        await q.edit_message_text(HOWTO_START, parse_mode="Markdown", reply_markup=back_kb)
    except Exception:
        await q.edit_message_text(HOWTO_START, reply_markup=back_kb)


async def start(update, context):
    if not update.message:
        return
    await update.message.reply_text(MENU_GREETING, parse_mode="Markdown",
        reply_markup=main_menu_keyboard())


async def menu_callback(update, context):
    q = update.callback_query
    data = q.data or ""

    if data.startswith("howto:"):
        await howto_callback(update, context)
        return
    if data.startswith("biz:"):
        await biz_handle_callback(update, context)
        return

    if q.message and q.message.chat.type in ("group", "supergroup"):
        if not await is_admin(update, context):
            await q.answer()
            return
    await q.answer()

    if data == "menu:main":
        await q.edit_message_text(MENU_GREETING, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return
    if data == "menu:commands":
        await q.edit_message_text(MENU_COMMANDS_HEADER, parse_mode="Markdown",
            reply_markup=commands_category_keyboard())
        return
    if data == "menu:cmd_group":
        await q.edit_message_text("*👥 Команды для групп*",
            parse_mode="Markdown", reply_markup=group_commands_keyboard())
        return
    if data == "menu:cmd_business":
        await q.edit_message_text("*💬 Команды для личных чатов*",
            parse_mode="Markdown", reply_markup=business_commands_keyboard())
        return
    if data == "menu:games":
        await q.edit_message_text("*🎮 Игры*",
            parse_mode="Markdown", reply_markup=games_keyboard())
        return
    if data.startswith("cmd:"):
        key = data.split(":", 1)[1]
        text = COMMAND_DETAILS.get(key, "Нет информации.")
        if key == "ttt":
            back_to = "menu:games"
        elif key in ("mute","tmute","unmute","ban","kick","unban","warn","warns",
                     "unwarn","mutelist","unmuteall","antiflood","welcome",
                     "setwelcome","addfilter","delfilter","setrules","rules",
                     "schedule","delschedule","stats","demote"):
            back_to = "menu:cmd_group"
        else:
            back_to = "menu:cmd_business"
        back = InlineKeyboardMarkup([
            [btn("⬅️ К списку", callback_data=back_to)],
            [btn("🏠 В главное меню", callback_data="menu:main")],
        ])
        try:
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=back)
        except Exception:
            await q.edit_message_text(text, reply_markup=back)
        return
    if data == "menu:rules":
        chat_id = q.message.chat.id
        text = rules_text.get(chat_id) or "Правила не заданы."
        await q.edit_message_text(f"*Правила чата*\n\n{text}",
            parse_mode="Markdown", reply_markup=main_menu_keyboard())
        return
    if data == "menu:help":
        await q.edit_message_text(MENU_HELP, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return
    if data == "menu:stats":
        text = ("*📊 Статистика:*\n"
            f"• Мутов: {stats['mutes']}\n"
            f"• Банов: {stats['bans']}\n"
            f"• Киков: {stats['kicks']}\n"
            f"• Варнов: {stats['warns']}")
        await q.edit_message_text(text, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return
    if data == "menu:business":
        await q.edit_message_text(MENU_BUSINESS, parse_mode="Markdown",
            reply_markup=main_menu_keyboard())
        return


async def do_snos(update, context):
    msg = update.message
    if not msg or not msg.from_user:
        return
    author_id = msg.from_user.id
    kb = InlineKeyboardMarkup([[
        btn("✅ Подтвердить", callback_data=f"snos:yes:{author_id}", style="danger"),
        btn("❌ Отменить", callback_data=f"snos:no:{author_id}", style="danger"),
    ]])
    await msg.reply_text(
        "⚠️ *Подтвердите снос аккаунта.*\n\n"
        "Это действие нельзя отменить!",
        parse_mode="Markdown", reply_markup=kb)


async def snos_callback(update, context):
    q = update.callback_query
    data = q.data or ""
    parts = data.split(":")
    if len(parts) != 3:
        await q.answer()
        return
    action, author_id_str = parts[1], parts[2]
    try:
        author_id = int(author_id_str)
    except ValueError:
        await q.answer()
        return
    if not q.from_user or q.from_user.id != author_id:
        await q.answer("⛔️ Это не твоя кнопка.", show_alert=True)
        return
    await q.answer()

    business_connection_id = getattr(q.message, "business_connection_id", None)
    chat_id = q.message.chat.id
    message_id = q.message.message_id

    async def edit(text):
        try:
            if business_connection_id:
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text,
                    parse_mode="Markdown", business_connection_id=business_connection_id)
            else:
                await q.edit_message_text(text, parse_mode="Markdown")
        except Exception:
            pass

    if action == "no":
        await edit("❌ Снос был отменён.")
        return
    if action == "yes":
        await edit("⚙️ *Процесс сноса аккаунта запущен...*")
        for p in range(1, 101):
            try:
                if business_connection_id:
                    await context.bot.send_message(
                        chat_id=chat_id, text=f"⚙️ Снос аккаунта {p}%...",
                        business_connection_id=business_connection_id)
                else:
                    await context.bot.send_message(
                        chat_id=chat_id, text=f"⚙️ Снос аккаунта {p}%...")
            except Exception:
                pass
            await asyncio.sleep(0.15)
        final = ("✅ *Снос аккаунта прошёл успешно.*\n\n"
                 "Аккаунт будет снесён в течение 1 часа.")
        try:
            if business_connection_id:
                await context.bot.send_message(
                    chat_id=chat_id, text=final, parse_mode="Markdown",
                    business_connection_id=business_connection_id)
            else:
                await context.bot.send_message(
                    chat_id=chat_id, text=final, parse_mode="Markdown")
        except Exception:
            pass
        return


def business_menu_keyboard():
    return InlineKeyboardMarkup([
        [btn("💬 Мои авторизованные чаты", callback_data="biz:list", style="danger")],
        [btn("⬅️ В главное меню", callback_data="menu:main", style="danger")],
    ])


def biz_chat_keyboard(connection_id, chat_id):
    cid_short = connection_id[:8]
    key = (connection_id, chat_id)
    until = muted_business.get(key)
    is_muted = key in muted_business
    active_time = is_muted and until is not None
    active_forever = is_muted and until is None
    any_mute = is_muted
    time_style = "success" if active_time else "danger"
    time_5m_text = "✅ Мут 5 мин" if active_time else "🔇 Мут 5 мин"
    time_1h_text = "✅ Мут 1 час" if active_time else "🔇 Мут 1 час"
    forever_style = "success" if active_forever else "danger"
    forever_text = "✅ Мут навсегда" if active_forever else "🔇 Мут навсегда"
    unmute_style = "success" if any_mute else "danger"
    afl_on = connection_id in antiflood_business
    afl_text = "🌊 Антифлуд ✅" if afl_on else "🌊 Антифлуд"
    afl_style = "success" if afl_on else "primary"

    return InlineKeyboardMarkup([
        [btn(time_5m_text, callback_data=f"biz:mute:{cid_short}:{chat_id}:5m", style=time_style),
         btn(time_1h_text, callback_data=f"biz:mute:{cid_short}:{chat_id}:1h", style=time_style)],
        [btn(forever_text, callback_data=f"biz:mute:{cid_short}:{chat_id}:forever", style=forever_style)],
        [btn("🔊 Размут", callback_data=f"biz:unmute:{cid_short}:{chat_id}", style=unmute_style)],
        [btn("📨 Спам", callback_data=f"biz:spam:{cid_short}:{chat_id}", style="danger"),
         btn(afl_text, callback_data=f"biz:antiflood:{cid_short}:{chat_id}", style=afl_style)],
        [btn("⚙️ Снос", callback_data=f"biz:snos:{cid_short}:{chat_id}", style="danger")],
        [btn("⬅️ К списку", callback_data="biz:list", style="danger")],
    ])


async def biz_show_chats(update, context, edit=False):
    user = update.effective_user
    connection_id = find_connection_for_owner(user.id)
    if connection_id is None:
        text = ("❌ Нет подключённых авторизованных чатов.\n\n"
                "Подключи: Настройки → Telegram Business → Чат-боты.")
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(text,
                reply_markup=business_menu_keyboard())
        else:
            await update.message.reply_text(text,
                reply_markup=business_menu_keyboard())
        return
    chats = business_chats.get(connection_id, {})
    if not chats:
        text = "📭 Пока нет чатов."
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(text,
                reply_markup=business_menu_keyboard())
        else:
            await update.message.reply_text(text,
                reply_markup=business_menu_keyboard())
        return
    rows = []
    for chat_id, name in chats.items():
        short = connection_id[:8]
        is_muted = (connection_id, chat_id) in muted_business
        style = "success" if is_muted else "danger"
        prefix = "✅ " if is_muted else "💬 "
        rows.append([btn(f"{prefix}{name}",
                         callback_data=f"biz:open:{short}:{chat_id}", style=style)])
    rows.append([btn("⬅️ В главное меню", callback_data="menu:main", style="danger")])
    kb = InlineKeyboardMarkup(rows)
    text = f"*💬 Авторизованные чаты ({len(chats)}):*"
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(text,
            parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(text,
            parse_mode="Markdown", reply_markup=kb)


async def biz_handle_callback(update, context):
    q = update.callback_query
    data = q.data or ""
    user = q.from_user

    if data == "biz:list":
        await q.answer()
        await biz_show_chats(update, context, edit=True)
        return
    if data.startswith("biz:open:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 4:
            return
        _, _, short, chat_id_str = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            await q.edit_message_text("❌ Чат не найден.")
            return
        chat_id = int(chat_id_str)
        name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
        status = ""
        if (connection_id, chat_id) in muted_business:
            until = muted_business[(connection_id, chat_id)]
            if until:
                left = int((until - datetime.now(timezone.utc)).total_seconds())
                status = f"\n\n✅ *Мут:* {format_duration(max(left, 0))}"
            else:
                status = "\n\n✅ *Мут:* навсегда"
        else:
            status = "\n\n❌ *Мут не активен*"
        await q.edit_message_text(
            f"*💬 Чат с {name}*{status}",
            parse_mode="Markdown",
            reply_markup=biz_chat_keyboard(connection_id, chat_id))
        return
    if data.startswith("biz:mute:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 5:
            return
        _, _, short, chat_id_str, dur = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            return
        chat_id = int(chat_id_str)
        if dur == "forever":
            until = None
            dur_text = "навсегда"
        else:
            seconds = parse_duration(dur) or 300
            until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            dur_text = format_duration(seconds)
        muted_business[(connection_id, chat_id)] = until
        save_state()
        if until:
            schedule_business_unmute(context, connection_id, chat_id, until)
        name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
        await q.edit_message_text(
            f"✅ Мут на {dur_text} для *{name}*.",
            parse_mode="Markdown",
            reply_markup=biz_chat_keyboard(connection_id, chat_id))
        return
    if data.startswith("biz:unmute:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 4:
            return
        _, _, short, chat_id_str = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            return
        chat_id = int(chat_id_str)
        muted_business.pop((connection_id, chat_id), None)
        save_state()
        name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
        await q.edit_message_text(
            f"🔊 Мут снят с *{name}*.",
            parse_mode="Markdown",
            reply_markup=biz_chat_keyboard(connection_id, chat_id))
        return
    if data.startswith("biz:spam:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 4:
            return
        _, _, short, chat_id_str = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            return
        chat_id = int(chat_id_str)
        pending_action[user.id] = {
            "action": "spam", "connection_id": connection_id, "chat_id": chat_id}
        name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
        cancel_kb = InlineKeyboardMarkup([[
            btn("❌ Отмена", callback_data=f"biz:open:{short}:{chat_id}", style="danger")]])
        await q.edit_message_text(
            f"📨 *Спам в чат с {name}*\n\n"
            f"Напиши: `<кол-во> <текст>`\n"
            f"Максимум: {SPAM_LIMIT}",
            parse_mode="Markdown", reply_markup=cancel_kb)
        return
    if data.startswith("biz:antiflood:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 4:
            return
        _, _, short, chat_id_str = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            return
        chat_id = int(chat_id_str)
        if connection_id in antiflood_business:
            antiflood_business.pop(connection_id, None)
            save_state()
            name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
            await q.edit_message_text(
                f"🌊 Антифлуд для *{name}* выключен.",
                parse_mode="Markdown",
                reply_markup=biz_chat_keyboard(connection_id, chat_id))
        else:
            antiflood_business[connection_id] = dict(ANTIFLOOD_BUSINESS_DEFAULT)
            save_state()
            d = ANTIFLOOD_BUSINESS_DEFAULT
            name = business_chats.get(connection_id, {}).get(chat_id, str(chat_id))
            await q.edit_message_text(
                f"🌊 Антифлуд для *{name}* включён.\n"
                f"Лимит: {d['limit']} / {d['window']} сек.\n"
                f"Мут: {format_duration(d['mute_seconds'])}",
                parse_mode="Markdown",
                reply_markup=biz_chat_keyboard(connection_id, chat_id))
        return
    if data.startswith("biz:snos:"):
        await q.answer()
        parts = data.split(":")
        if len(parts) != 4:
            return
        _, _, short, chat_id_str = parts
        connection_id = find_connection_by_short(user.id, short)
        if not connection_id:
            return
        chat_id = int(chat_id_str)
        author_id = user.id
        kb = InlineKeyboardMarkup([[
            btn("✅ Подтвердить", callback_data=f"snos:yes:{author_id}", style="danger"),
            btn("❌ Отменить", callback_data=f"snos:no:{author_id}", style="danger"),
        ]])
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ *Подтвердите снос.*\n\nЭто действие нельзя отменить!",
                parse_mode="Markdown",
                business_connection_id=connection_id,
                reply_markup=kb)
        except Exception:
            pass
        return


async def biz_handle_text(update, context):
    msg = update.message
    if not msg or not msg.from_user:
        return False
    user = msg.from_user
    action = pending_action.get(user.id)
    if not action or action.get("action") != "spam":
        return False
    if msg.text and msg.text.startswith("/"):
        return False
    connection_id = action["connection_id"]
    chat_id = action["chat_id"]
    args = (msg.text or "").strip().split()
    if len(args) < 2 or not args[0].isdigit():
        await msg.reply_text("❌ Формат: `<кол-во> <текст>`", parse_mode="Markdown")
        return True
    count = int(args[0])
    text = " ".join(args[1:])
    if count < 1:
        return True
    if count > SPAM_LIMIT:
        count = SPAM_LIMIT
    pending_action.pop(user.id, None)
    await msg.reply_text(f"🚀 Отправляю {count} сообщений...")
    sent = 0
    for _ in range(count):
        try:
            await context.bot.send_message(chat_id=chat_id, text=text,
                business_connection_id=connection_id)
            sent += 1
        except Exception:
            break
        await asyncio.sleep(0.3)
    await msg.reply_text(f"✅ Отправлено: {sent} из {count}.")
    return True


# ─── Модерация ───
async def demote(update, context):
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
        await msg.reply_text("Использование: /demote (ответом)")
        return
    try:
        await context.bot.promote_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            can_manage_chat=False, can_delete_messages=False,
            can_manage_video_chats=False, can_restrict_members=False,
            can_promote_members=False, can_change_info=False,
            can_invite_users=False, can_pin_messages=False)
        await msg.reply_text("🧹 Снят с администраторов.")
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def tmute(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    args = context.args or []
    if len(args) < 1:
        await msg.reply_text("Использование: /tmute @user 10m причина")
        return
    target_id = resolve_target(update.effective_chat.id, args[0])
    if target_id is None:
        await msg.reply_text("❌ Пользователь не найден.")
        return
    remaining = args[1:]
    seconds = parse_duration(remaining[0]) if remaining else None
    reason = " ".join(remaining[1:]) if seconds else " ".join(remaining)
    until_date = (datetime.now(timezone.utc) + timedelta(seconds=seconds)) if seconds else None
    duration_text = format_duration(seconds) if seconds else "навсегда"
    try:
        tm = await update.effective_chat.get_member(target_id)
        if tm.status in ("administrator", "creator"):
            await msg.reply_text("❌ Нельзя замутить админа.")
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
            schedule_group_unmute(context, update.effective_chat.id, target_id, until_date)
        text = f"🔇 {name} замучен на {duration_text}"
        if reason:
            text += f"\nПричина: {reason}"
        kb = InlineKeyboardMarkup([[
            btn("Размутить", callback_data=f"unmute:{update.effective_chat.id}:{target_id}", style="success"),
            btn("Забанить", callback_data=f"ban:{update.effective_chat.id}:{target_id}", style="danger")]])
        await msg.reply_text(text, reply_markup=kb)
    except Exception as e:
        await msg.reply_text(f"⚠️ Ошибка: {e}")


async def setwelcome(update, context):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Использование: /setwelcome текст")
        return
    welcome_texts[update.effective_chat.id] = " ".join(context.args)
    save_state()
    await update.message.reply_text("✅ Сохранено. Включи: /welcome on")


async def resetwelcome(update, context):
    if not await is_admin(update, context):
        return
    welcome_texts.pop(update.effective_chat.id, None)
    save_state()
    await update.message.reply_text("✅ Сброшено.")


async def group_mute(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    try:
        tm = await update.effective_chat.get_member(target.id)
        if tm.status in ("administrator", "creator"):
            await msg.reply_text("Нельзя замутить админа.")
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
            schedule_group_unmute(context, update.effective_chat.id, target.id, until_date)
        text = f"🔇 {target.full_name} замучен на {duration_text}"
        if reason:
            text += f"\nПричина: {reason}"
        kb = InlineKeyboardMarkup([[
            btn("Размутить", callback_data=f"unmute:{update.effective_chat.id}:{target.id}", style="success"),
            btn("Забанить", callback_data=f"ban:{update.effective_chat.id}:{target.id}", style="danger")]])
        await msg.reply_text(text, reply_markup=kb)
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_unmute(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg:
        return
    target_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif context.args:
        target_id = resolve_target(update.effective_chat.id, context.args[0])
    if not target_id:
        await msg.reply_text("Использование: «Снять мут» (ответом) | @username | ID")
        return
    try:
        tm = await update.effective_chat.get_member(target_id)
        name = tm.user.full_name if tm.user else str(target_id)
    except Exception:
        name = str(target_id)
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            permissions=full_permissions())
        muted_groups.pop((update.effective_chat.id, target_id), None)
        save_state()
        await msg.reply_text(f"🔊 Мут снят с {name}.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_ban(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=target.id)
        stats["bans"] += 1
        save_state()
        await msg.reply_text(f"🔨 {target.full_name} забанен.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_kick(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    try:
        await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=target.id)
        await context.bot.unban_chat_member(chat_id=update.effective_chat.id, user_id=target.id)
        stats["kicks"] += 1
        save_state()
        await msg.reply_text(f"👢 {target.full_name} кикнут.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_unban(update, context):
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
        await context.bot.unban_chat_member(chat_id=update.effective_chat.id, user_id=target_id)
        await msg.reply_text(f"♻️ {target_id} разбанен.")
    except Exception as e:
        await msg.reply_text(f"Ошибка: {e}")


async def group_warn(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь на сообщение.")
        return
    target = msg.reply_to_message.from_user
    reason = " ".join(context.args or [])
    key = (update.effective_chat.id, target.id)
    warns[key] = warns.get(key, 0) + 1
    stats["warns"] += 1
    count = warns[key]
    save_state()
    text = f"⚠️ {target.full_name} ({count}/3)."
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
            schedule_group_unmute(context, update.effective_chat.id, target.id, until)
            text += "\n🔇 Автомут на 1 час."
        except Exception:
            pass
    await msg.reply_text(text)


async def group_unwarn(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        return
    target = msg.reply_to_message.from_user
    warns.pop((update.effective_chat.id, target.id), None)
    save_state()
    await msg.reply_text(f"🧹 Варны {target.full_name} сброшены.")


async def group_warns(update, context):
    msg = update.message
    if not await is_admin(update, context):
        return
    if not msg or not msg.reply_to_message:
        return
    target = msg.reply_to_message.from_user
    count = warns.get((update.effective_chat.id, target.id), 0)
    await msg.reply_text(f"📋 У {target.full_name}: {count}/3")


async def mutelist(update, context):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    items = [(uid, until) for (cid, uid), until in muted_groups.items() if cid == chat_id]
    if not items:
        await update.message.reply_text("📜 Список пуст.")
        return
    lines = ["*📜 Замученные:*"]
    for uid, until in items:
        try:
            m = await update.effective_chat.get_member(uid)
            name = m.user.full_name
        except Exception:
            name = str(uid)
        when = format_duration(int((until - datetime.now(timezone.utc)).total_seconds())) if until else "навсегда"
        lines.append(f"• {name} — {when}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def unmuteall(update, context):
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
    await update.message.reply_text(f"🔊 Снят мут со всех: {count}.")


async def stats_cmd(update, context):
    if not await is_admin(update, context):
        return
    await update.message.reply_text(
        f"*📊 Статистика:*\n"
        f"• Мутов: {stats['mutes']}\n"
        f"• Банов: {stats['bans']}\n"
        f"• Киков: {stats['kicks']}\n"
        f"• Варнов: {stats['warns']}",
        parse_mode="Markdown")


async def online_cmd(update, context):
    msg = update.message
    if not msg:
        return
    now = int(time.time())
    total = len(user_activity)
    hour_ago = now - 3600
    day_ago = now - 86400
    online_hour = sum(1 for d in user_activity.values() if d["last_seen"] >= hour_ago)
    online_day = sum(1 for d in user_activity.values() if d["last_seen"] >= day_ago)
    total_messages = sum(d["msg_count"] for d in user_activity.values())
    await msg.reply_text(
        f"📊 *Онлайн*\n\n"
        f"👥 Всего: {total}\n"
        f"🟢 Час: {online_hour}\n"
        f"📅 День: {online_day}\n"
        f"✉️ Сообщений: {total_messages}",
        parse_mode="Markdown")


async def support_cmd(update, context):
    if not update.message:
        return
    kb = InlineKeyboardMarkup([
        [btn(f"🆘 @{SUPPORT_USERNAME}", url=SUPPORT_URL, style="success")],
        [btn("📢 Наш канал", url=NEWS_CHANNEL_URL)],
        [btn("🏠 В меню", callback_data="menu:main")],
    ])
    await update.message.reply_text(
        f"🆘 *Поддержка:* @{SUPPORT_USERNAME}\n"
        f"📢 *Новости:* {NEWS_CHANNEL_TITLE}",
        parse_mode="Markdown", reply_markup=kb)


async def news_cmd(update, context):
    if not update.message:
        return
    kb = InlineKeyboardMarkup([
        [btn("📢 Открыть канал", url=NEWS_CHANNEL_URL)],
        [btn(f"🆘 @{SUPPORT_USERNAME}", url=SUPPORT_URL, style="success")],
    ])
    await update.message.reply_text(
        f"📢 *{NEWS_CHANNEL_TITLE}*\n\n👉 {NEWS_CHANNEL_URL}",
        parse_mode="Markdown", reply_markup=kb)


async def addfilter(update, context):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Укажи слово.")
        return
    filter_words.add(context.args[0].lower())
    save_state()
    await update.message.reply_text(f"🚫 «{context.args[0]}» добавлено.")


async def delfilter(update, context):
    if not await is_admin(update, context):
        return
    if not context.args:
        return
    filter_words.discard(context.args[0].lower())
    save_state()
    await update.message.reply_text("✅ Удалено.")


async def filters_list(update, context):
    if not await is_admin(update, context):
        return
    if not filter_words:
        await update.message.reply_text("Стоп-слов нет.")
        return
    await update.message.reply_text("Стоп-слова:\n" + "\n".join(sorted(filter_words)))


async def welcome_toggle(update, context):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    arg = (context.args[0] if context.args else "").lower()
    if arg == "on":
        welcome_chats.add(chat_id)
        await update.message.reply_text("👋 Включено.")
    elif arg == "off":
        welcome_chats.discard(chat_id)
        await update.message.reply_text("Выключено.")
    else:
        await update.message.reply_text("Использование: /welcome on|off")
    save_state()


async def antiflood_cmd(update, context):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    if not args:
        await update.message.reply_text("/antiflood on | off | show | 20 15 5m")
        return
    sub = args[0].lower()
    if sub == "on":
        antiflood_settings[chat_id] = dict(ANTIFLOOD_DEFAULT)
        save_state()
        await update.message.reply_text("🌊 Анти-флуд включён.")
        return
    if sub == "off":
        antiflood_settings.pop(chat_id, None)
        save_state()
        await update.message.reply_text("🌊 Выключен.")
        return
    if sub == "show":
        s = antiflood_settings.get(chat_id)
        if not s:
            await update.message.reply_text("Выключен.")
            return
        await update.message.reply_text(
            f"Лимит: {s['limit']}/{s['window']}с, мут: {format_duration(s['mute_seconds'])}")
        return
    if len(args) < 3 or not args[0].isdigit() or not args[1].isdigit():
        await update.message.reply_text("Формат: /antiflood 20 15 5m")
        return
    mute_seconds = parse_duration(args[2])
    if mute_seconds is None:
        return
    antiflood_settings[chat_id] = {
        "limit": int(args[0]), "window": int(args[1]),
        "mute_seconds": mute_seconds}
    save_state()
    await update.message.reply_text("🌊 Настроен.")


async def setrules(update, context):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Использование: /setrules текст")
        return
    rules_text[update.effective_chat.id] = " ".join(context.args)
    save_state()
    await update.message.reply_text("📜 Сохранено.")


async def rules_cmd(update, context):
    text = rules_text.get(update.effective_chat.id)
    if not text:
        await update.message.reply_text("Правила не заданы.")
        return
    await update.message.reply_text(f"*📖 Правила:*\n\n{text}", parse_mode="Markdown")


async def schedule_add(update, context):
    if not await is_admin(update, context):
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Использование: /schedule HH:MM текст")
        return
    try:
        hh, mm = args[0].split(":")
        hh_i, mm_i = int(hh), int(mm)
    except Exception:
        await update.message.reply_text("Формат: HH:MM")
        return
    schedules[update.effective_chat.id].append({
        "time": f"{hh_i:02d}:{mm_i:02d}", "text": " ".join(args[1:]), "last_sent": None})
    save_state()
    await update.message.reply_text(f"⏰ Запланировано на {hh_i:02d}:{mm_i:02d}.")


async def schedule_list(update, context):
    if not await is_admin(update, context):
        return
    lst = schedules.get(update.effective_chat.id) or []
    if not lst:
        await update.message.reply_text("Расписаний нет.")
        return
    lines = ["*⏰ Расписания:*"]
    for i, s in enumerate(lst, 1):
        lines.append(f"{i}. {s['time']} — {s['text']}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def schedule_del(update, context):
    if not await is_admin(update, context):
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Использование: /delschedule N")
        return
    lst = schedules.get(update.effective_chat.id) or []
    idx = int(args[0]) - 1
    if idx < 0 or idx >= len(lst):
        await update.message.reply_text("Нет такого.")
        return
    removed = lst.pop(idx)
    save_state()
    await update.message.reply_text(f"🗑 Удалено: {removed['time']}")


async def schedule_tick(context):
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
                    pass
    if changed:
        save_state()


async def business_antiflood_cmd(update, context, connection_id, chat_id):
    msg = update.business_message
    raw = (msg.text or "").strip()
    args = raw.split()[1:]
    if not args:
        await context.bot.send_message(chat_id=chat_id,
            text=".antiflood on|off|show|20 15 5m",
            business_connection_id=connection_id)
        return
    sub = args[0].lower()
    if sub == "on":
        antiflood_business[connection_id] = dict(ANTIFLOOD_BUSINESS_DEFAULT)
        save_state()
        await context.bot.send_message(chat_id=chat_id, text="🌊 Включён.",
            business_connection_id=connection_id)
        return
    if sub == "off":
        antiflood_business.pop(connection_id, None)
        save_state()
        await context.bot.send_message(chat_id=chat_id, text="Выключен.",
            business_connection_id=connection_id)
        return
    if sub == "show":
        s = antiflood_business.get(connection_id)
        if not s:
            await context.bot.send_message(chat_id=chat_id, text="Выключен.",
                business_connection_id=connection_id)
            return
        await context.bot.send_message(chat_id=chat_id,
            text=f"Лимит: {s['limit']}/{s['window']}с, мут: {format_duration(s['mute_seconds'])}",
            business_connection_id=connection_id)
        return
    if len(args) < 3 or not args[0].isdigit() or not args[1].isdigit():
        return
    mute_seconds = parse_duration(args[2])
    if mute_seconds is None:
        return
    antiflood_business[connection_id] = {
        "limit": int(args[0]), "window": int(args[1]),
        "mute_seconds": mute_seconds}
    save_state()
    await context.bot.send_message(chat_id=chat_id,
        text="🌊 Настроен.", business_connection_id=connection_id)


async def business_spam(update, context, connection_id, chat_id):
    msg = update.business_message
    if not msg:
        return
    raw = (msg.text or "").strip()
    rest = raw[5:].strip() if raw.lower().startswith(".spam") else raw[5:].strip()
    args = rest.split()
    if len(args) < 2 or not args[0].isdigit():
        await context.bot.send_message(chat_id=chat_id,
            text=".spam <кол-во> <текст>",
            business_connection_id=connection_id)
        return
    count = min(int(args[0]), SPAM_LIMIT)
    text = " ".join(args[1:])
    sent = 0
    for _ in range(count):
        try:
            await context.bot.send_message(chat_id=chat_id, text=text,
                business_connection_id=connection_id)
            sent += 1
        except Exception:
            break
        await asyncio.sleep(0.3)
    logging.info("Спам %s: %s/%s", chat_id, sent, count)


async def business_deleted_handler(update, context):
    deleted = update.deleted_business_messages
    if not deleted:
        return

    connection_id = deleted.business_connection_id
    chat_id = deleted.chat.id
    me = await owner_id(context, connection_id)
    if me is None:
        return

    for msg_id in deleted.message_ids:
        cached = business_message_cache.pop((connection_id, chat_id, msg_id), None)

        if (connection_id, chat_id) in muted_business:
            continue

        if not cached:
            continue

        author = cached.get("author", "?")
        author_id = cached.get("author_id")
        text = cached.get("text") or ""
        media_type = cached.get("media_type", "other")
        file_id = cached.get("file_id")

        if author_id is not None and author_id == me:
            continue

        type_name = MEDIA_TYPE_NAMES_RU.get(media_type, "медиа")
        caption = f"{html.escape(author)} удалил(а) сообщение"
        if text:
            caption += f"\n\n<blockquote>{html.escape(text)}</blockquote>"
        elif media_type != "text":
            caption += f"\n\n<i>[удалён {type_name}]</i>"

        try:
            if file_id and media_type in ("photo","video","video_note","voice",
                                          "audio","document","animation"):
                try:
                    if media_type == "photo":
                        await context.bot.send_photo(chat_id=me, photo=file_id,
                            caption=caption, parse_mode="HTML")
                    elif media_type == "video":
                        await context.bot.send_video(chat_id=me, video=file_id,
                            caption=caption, parse_mode="HTML")
                    elif media_type == "video_note":
                        await context.bot.send_video_note(chat_id=me, video_note=file_id)
                        await context.bot.send_message(chat_id=me,
                            text=f"<i>Кружок от {html.escape(author)} удалён</i>",
                            parse_mode="HTML")
                    elif media_type == "voice":
                        await context.bot.send_voice(chat_id=me, voice=file_id,
                            caption=caption, parse_mode="HTML")
                    elif media_type == "audio":
                        await context.bot.send_audio(chat_id=me, audio=file_id,
                            caption=caption, parse_mode="HTML")
                    elif media_type == "document":
                        await context.bot.send_document(chat_id=me, document=file_id,
                            caption=caption, parse_mode="HTML")
                    elif media_type == "animation":
                        await context.bot.send_animation(chat_id=me, animation=file_id,
                            caption=caption, parse_mode="HTML")
                except Exception:
                    await context.bot.send_message(chat_id=me, text=caption,
                        parse_mode="HTML")
            else:
                await context.bot.send_message(chat_id=me, text=caption,
                    parse_mode="HTML")
        except Exception:
            pass


async def business_handler(update, context):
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

    if update.edited_business_message and not from_owner:
        old = business_message_cache.get((connection_id, chat_id, msg.message_id))
        if old:
            try:
                old_display = old.get("text") or f"[{old.get('media_type', 'медиа')}]"
                new_media_type, _ = extract_media_info(msg)
                new_display = msg.text or msg.caption or f"[{new_media_type}]"
                text_out = (
                    "✏️ <b>Сообщение изменено</b>\n\n"
                    f"👤 <i>{html.escape(old['author'])}</i>\n\n"
                    f"<b>Было:</b>\n<blockquote>{html.escape(old_display)}</blockquote>\n"
                    f"<b>Стало:</b>\n<blockquote>{html.escape(new_display)}</blockquote>")
                await context.bot.send_message(chat_id=me, text=text_out,
                    parse_mode="HTML")
            except Exception:
                pass
        media_type, file_id = extract_media_info(msg)
        business_message_cache[(connection_id, chat_id, msg.message_id)] = {
            "author": msg.from_user.full_name or str(msg.from_user.id),
            "author_id": msg.from_user.id,
            "text": msg.text or msg.caption or "",
            "media_type": media_type,
            "file_id": file_id}
        return

    if not from_owner and msg.from_user:
        track_activity(msg.from_user)
        business_chats.setdefault(connection_id, {})[chat_id] = (
            msg.from_user.full_name or str(chat_id))
        save_state()
        media_type, file_id = extract_media_info(msg)
        business_message_cache[(connection_id, chat_id, msg.message_id)] = {
            "author": msg.from_user.full_name or str(msg.from_user.id),
            "author_id": msg.from_user.id,
            "text": msg.text or msg.caption or "",
            "media_type": media_type,
            "file_id": file_id}
        if len(business_message_cache) > 2000:
            for k in list(business_message_cache.keys())[:500]:
                business_message_cache.pop(k, None)

    if from_owner:
        if text in ("снос", "снос аккаунта"):
            author_id = msg.from_user.id
            kb = InlineKeyboardMarkup([[
                btn("✅ Подтвердить", callback_data=f"snos:yes:{author_id}", style="danger"),
                btn("❌ Отменить", callback_data=f"snos:no:{author_id}", style="danger")]])
            try:
                await context.bot.send_message(chat_id=chat_id,
                    text="⚠️ *Подтвердите снос.*\n\nЭто действие нельзя отменить!",
                    parse_mode="Markdown",
                    business_connection_id=connection_id,
                    reply_markup=kb)
            except Exception:
                pass
            return

        if command in {".mute", "/mute"}:
            seconds = parse_duration(parts[1]) if len(parts) > 1 else None
            until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)) if seconds else None
            muted_business[key] = until
            save_state()
            duration_text = format_duration(seconds) if seconds else "навсегда"
            if until:
                schedule_business_unmute(context, connection_id, chat_id, until)
            try:
                await context.bot.send_message(chat_id=chat_id,
                    text=f"🔇 Мут на {duration_text}.",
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
                await context.bot.send_message(chat_id=chat_id, text="🔊 Мут снят.",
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
                await context.bot.send_message(chat_id=chat_id, text=text_out,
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

        if command in {".крестики", "/крестики", ".ттт", "/ттт", ".ttt", "/ttt"}:
            await context.bot.send_message(chat_id=chat_id,
                text="🎮 *Крестики-нолики*\n\n"
                     "⚠️ В авторизованном чате inline-кнопки не работают "
                     "(ограничение Telegram).\n\n"
                     "Напиши мне в личку `.крестики 2` — сыграешь против бота.",
                parse_mode="Markdown",
                business_connection_id=connection_id)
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
                        f"• {a['trigger']} → {a['response']}" for a in lst)
                try:
                    await context.bot.send_message(chat_id=chat_id, text=text_out,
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
                    await context.bot.send_message(chat_id=chat_id,
                        text=f"«{trigger}» {result}.",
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
                    await context.bot.send_message(chat_id=chat_id,
                        text=f"Автоответ: «{trigger}» → {response}",
                        business_connection_id=connection_id)
                except Exception:
                    pass
                return
            try:
                await context.bot.send_message(chat_id=chat_id,
                    text=".autoreply привет = Привет!",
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
                pass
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
                await context.bot.send_message(chat_id=chat_id,
                    text=f"🔇 Автомут на {format_duration(settings['mute_seconds'])}",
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
                    await context.bot.send_message(chat_id=chat_id,
                        text=a["response"],
                        business_connection_id=connection_id)
                except Exception:
                    pass
                break


async def callback_handler(update, context):
    q = update.callback_query
    data = q.data or ""

    if data.startswith("snos:"):
        await snos_callback(update, context)
        return
    if data.startswith("howto:"):
        await howto_callback(update, context)
        return
    if data.startswith("biz:"):
        await biz_handle_callback(update, context)
        return
    if data.startswith("ttt:"):
        await ttt_callback(update, context)
        return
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
            await q.edit_message_text("🔊 Мут снят.")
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


async def normal_handler(update, context):
    await maybe_auto_unmute(context)
    msg = update.message or update.edited_message
    if not msg:
        return
    if msg.from_user and msg.from_user.username:
        known_users.setdefault(msg.chat.id, {})[
            msg.from_user.username.lower()] = msg.from_user.id

    track_activity(msg.from_user)

    if msg.chat.type == "private":
        handled = await biz_handle_text(update, context)
        if handled:
            return

        if msg.text:
            text_stripped = msg.text.strip().lower()
            if text_stripped in ("снос", "снос аккаунта"):
                await do_snos(update, context)
                return

    if msg.new_chat_members and msg.chat.id in welcome_chats:
        for u in msg.new_chat_members:
            custom = welcome_texts.get(msg.chat.id)
            if custom:
                text = (custom.replace("{name}", u.full_name)
                        .replace("{chat}", msg.chat.title or "")
                        .replace("{id}", str(u.id)))
            else:
                text = f"👋 Добро пожаловать, {u.full_name}!"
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
                    schedule_group_unmute(context, msg.chat.id, msg.from_user.id, until)
                    await msg.reply_text(
                        f"🔇 Автомут на {format_duration(settings['mute_seconds'])}")
                    return
                except Exception:
                    pass

    text = msg.text.strip()
    text_lower = text.lower()

    if text_lower.split()[0:1] == ["/online"] or text_lower.startswith("/online@"):
        await online_cmd(update, context)
        return
    if text_lower.split()[0:1] == ["/support"] or text_lower.startswith("/support@"):
        await support_cmd(update, context)
        return
    if text_lower.split()[0:1] == ["/news"] or text_lower.startswith("/news@"):
        await news_cmd(update, context)
        return

    if msg.chat.type in ("group", "supergroup"):
        if text_lower == "снять мут" or text_lower.startswith("снять мут "):
            if await is_admin(update, context):
                parts_text = text.split(maxsplit=2)
                context.args = [parts_text[2]] if len(parts_text) >= 3 else []
                await group_unmute(update, context)
            return

        if text_lower in ("включить антифлуд", "вкл антифлуд", "антифлуд вкл"):
            if await is_admin(update, context):
                context.args = ["on"]
                await antiflood_cmd(update, context)
            return

        if text_lower in ("убрать антифлуд", "выключить антифлуд",
                          "выкл антифлуд", "антифлуд выкл", "отключить антифлуд"):
            if await is_admin(update, context):
                context.args = ["off"]
                await antiflood_cmd(update, context)
            return

        if text_lower in ("антифлуд", "антифлуд статус", "антифлуд инфо"):
            if await is_admin(update, context):
                context.args = ["show"]
                await antiflood_cmd(update, context)
            return

    ttt_first = text_lower.split()[0] if text_lower.split() else ""
    if ttt_first in (".крестики", "/крестики", ".ттт", "/ттт", ".ttt", "/ttt"):
        await ttt_start_cmd(update, context)
        return

    if not text.startswith("/"):
        return
    parts = text.split()
    command = parts[0].split("@")[0].lower()
    context.args = parts[1:]

    if msg.chat.type in ("group", "supergroup"):
        if not await is_admin(update, context):
            return

    handlers = {
        "/start": start, "/help": start, "/menu": start,
        "/online": online_cmd, "/support": support_cmd, "/news": news_cmd,
        "/mute": group_mute, "/tmute": tmute, "/unmute": group_unmute,
        "/ban": group_ban, "/kick": group_kick, "/unban": group_unban,
        "/warn": group_warn, "/unwarn": group_unwarn, "/warns": group_warns,
        "/mutelist": mutelist, "/unmuteall": unmuteall, "/stats": stats_cmd,
        "/addfilter": addfilter, "/delfilter": delfilter, "/filters": filters_list,
        "/welcome": welcome_toggle, "/setwelcome": setwelcome,
        "/resetwelcome": resetwelcome, "/antiflood": antiflood_cmd,
        "/setrules": setrules, "/rules": rules_cmd,
        "/schedule": schedule_add, "/listschedules": schedule_list,
        "/delschedule": schedule_del, "/demote": demote,
    }
    handler = handlers.get(command)
    if handler:
        await handler(update, context)


def main():
    if not TOKEN:
        raise SystemExit("Задайте BOT_TOKEN")
    if not WEBHOOK_URL:
        raise SystemExit("Задайте WEBHOOK_URL")

    load_state()
    app = Application.builder().token(TOKEN).build()

    app.add_handler(TypeHandler(Update, business_handler), group=1)
    app.add_handler(BusinessMessagesDeletedHandler(business_deleted_handler), group=2)
    app.add_handler(TypeHandler(Update, normal_handler), group=3)
    app.add_handler(CallbackQueryHandler(callback_handler), group=0)
    app.add_handler(ChatMemberHandler(track_member_status,
                                      ChatMemberHandler.CHAT_MEMBER), group=0)

    if app.job_queue:
        app.job_queue.run_repeating(auto_unmute, interval=60, first=10)
        app.job_queue.run_repeating(schedule_tick, interval=60, first=20)

    PORT = int(os.environ.get("PORT", 10000))
    print(f"Бот запущен на порту {PORT}...")

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=TOKEN,
        webhook_url=f"{WEBHOOK_URL}/{TOKEN}",
        drop_pending_updates=True,
        allowed_updates=[
            "message", "edited_message", "callback_query",
            "business_connection", "business_message",
            "edited_business_message", "deleted_business_messages",
        ])


if __name__ == "__main__":
    main()
