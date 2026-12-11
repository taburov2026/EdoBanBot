import asyncio
import html
import logging
import os
import time
from typing import Dict, Optional, Set
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

# --- БАЗОВЫЕ НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_VOTES_REQUIRED = 5        # Порог голосов по умолчанию
DEFAULT_VOTE_TIMEOUT = 300        # Время голосования в секундах по умолчанию (5 минут)
CLEANUP_DELAY = 60                # Через сколько секунд удалять следы работы бота (1 минута)
USER_COOLDOWN = 600               # Кулдаун на запуск голосования одним юзером (10 минут)
MAX_ACTIVE_VOTES_PER_CHAT = 3     # Максимум одновременных голосований в одном чате

# ID чата/пользователя для тихих логов (можно задать здесь числом или через переменную LOG_CHAT_ID на Bothost)
_env_log_chat = os.getenv("LOG_CHAT_ID", "").strip()
DEFAULT_LOG_CHAT_ID: Optional[int] = int(_env_log_chat) if _env_log_chat.lstrip("-").isdigit() else None

if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN!")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

BOT_USERNAME: str = ""

# Состояния в памяти
active_votes: Dict[tuple, dict] = {}
chat_settings: Dict[int, dict] = {}      # chat_id -> {"votes": int, "timeout": int, "log_chat_id": Optional[int]}
user_cooldowns: Dict[tuple, float] = {}  # (chat_id, user_id) -> timestamp последнего запуска


def get_chat_config(chat_id: int) -> dict:
    if chat_id not in chat_settings:
        chat_settings[chat_id] = {
            "votes": DEFAULT_VOTES_REQUIRED,
            "timeout": DEFAULT_VOTE_TIMEOUT,
            "log_chat_id": DEFAULT_LOG_CHAT_ID,
        }
    return chat_settings[chat_id]


async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramBadRequest:
        return False


async def delete_later(chat_id: int, message_ids: list[int], delay: int = CLEANUP_DELAY):
    """Удаляет список сообщений через указанное количество секунд."""
    await asyncio.sleep(delay)
    for msg_id in message_ids:
        if not msg_id:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except TelegramBadRequest:
            pass


async def send_audit_log(chat_id: int, log_text: str):
    """Отправляет тихий отчёт о завершённом голосовании в лог-чат."""
    cfg = get_chat_config(chat_id)
    log_target = cfg.get("log_chat_id")
    if not log_target:
        return
    try:
        await bot.send_message(chat_id=log_target, text=log_text, parse_mode="HTML")
    except TelegramBadRequest as e:
        logging.warning(f"Не удалось отправить лог в {log_target}: {e.message}")


def extract_message_evidence(msg: types.Message) -> str:
    """Извлекает текст или описание типа вложения для карточки суда."""
    raw_text = msg.text or msg.caption
    if raw_text:
        clean = raw_text.strip()
        if len(clean) > 250:
            clean = clean[:247] + "..."
        return f"«{html.escape(clean)}»"

    media_labels = [
        ("photo", "📷 Фотография"),
        ("video", "🎬 Видеозапись"),
        ("animation", "🎞 GIF-анимация"),
        ("sticker", "🎭 Стикер"),
        ("voice", "🎤 Голосовое сообщение"),
        ("video_note", "⏺ Видеосообщение (кружок)"),
        ("document", "📎 Документ / файл"),
        ("audio", "🎵 Аудиозапись"),
        ("poll", "📊 Опрос"),
        ("contact", "👤 Контакт"),
        ("location", "📍 Геолокация"),
    ]
    for attr, label in media_labels:
        if getattr(msg, attr, None):
            return f"<i>[{label}]</i>"

    return "<i>[Сообщение без текста]</i>"


def get_vote_keyboard(ban_count: int, mercy_count: int, required: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"🔨 Забанить ({ban_count}/{required})",
                callback_data="vote_ban"
            ),
            InlineKeyboardButton(
                text=f"🛡 Помиловать ({mercy_count}/{required})",
                callback_data="vote_mercy"
            )
        ]
    ])


# --- АДМИНСКИЕ КОМАНДЫ ---

@dp.message(Command("setvotes"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_set_votes(message: types.Message):
    if not await is_chat_admin(message.chat.id, message.from_user.id):
        warn = await message.reply("👑 Команда доступна только администраторам чата.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].isdigit() or not (2 <= int(parts[1]) <= 50):
        warn = await message.reply("ℹ️ Использование: <code>/setvotes 5</code> (число от 2 до 50).", parse_mode="HTML")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    new_val = int(parts[1])
    get_chat_config(message.chat.id)["votes"] = new_val
    reply = await message.reply(f"✅ Порог голосов для этого чата изменён на <b>{new_val}</b>.", parse_mode="HTML")
    asyncio.create_task(delete_later(message.chat.id, [message.message_id, reply.message_id]))


@dp.message(Command("settime"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_set_time(message: types.Message):
    if not await is_chat_admin(message.chat.id, message.from_user.id):
        warn = await message.reply("👑 Команда доступна только администраторам чата.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].isdigit() or not (30 <= int(parts[1]) <= 3600):
        warn = await message.reply("ℹ️ Использование: <code>/settime 300</code> (секунды от 30 до 3600).", parse_mode="HTML")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    new_val = int(parts[1])
    get_chat_config(message.chat.id)["timeout"] = new_val
    reply = await message.reply(f"✅ Время голосования изменено на <b>{new_val} сек.</b>", parse_mode="HTML")
    asyncio.create_task(delete_later(message.chat.id, [message.message_id, reply.message_id]))


@dp.message(Command("setlog"))
async def cmd_set_log(message: types.Message):
    if message.chat.type in ("group", "supergroup"):
        if not await is_chat_admin(message.chat.id, message.from_user.id):
            warn = await message.reply("👑 Команда доступна только администраторам.")
            asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
            return

    chat_id = message.chat.id
    get_chat_config(chat_id)["log_chat_id"] = chat_id
    reply = await message.reply(
        f"📋 <b>Логирование включено для этого чата!</b>\n"
        f"ID чата: <code>{chat_id}</code>\n\n"
        f"<i>Совет: чтобы настройка не сбрасывалась после перезагрузки сервера, "
        f"добавь переменную <code>LOG_CHAT_ID = {chat_id}</code> в настройках Bothost.</i>",
        parse_mode="HTML"
    )
    if message.chat.type in ("group", "supergroup"):
        asyncio.create_task(delete_later(chat_id, [message.message_id, reply.message_id]))


@dp.message(Command("cancel"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_cancel_vote(message: types.Message):
    if not await is_chat_admin(message.chat.id, message.from_user.id):
        warn = await message.reply("👑 Отменить голосование может только администратор.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    reply = message.reply_to_message
    if not reply:
        warn = await message.reply("ℹ️ Отправь <code>/cancel</code> ответом на карточку активного голосования.", parse_mode="HTML")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    vote_key = (message.chat.id, reply.message_id)
    vote_data = active_votes.pop(vote_key, None)
    if not vote_data:
        warn = await message.reply("⚠️ Это голосование уже завершено или не найдено.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    admin_name = message.from_user.mention_html()
    try:
        await reply.edit_text(
            f"🛑 <b>Голосование отменено администратором</b> ({admin_name}).\n"
            f"Обвиняемый {vote_data['target_name']} остаётся в чате.",
            parse_mode="HTML"
        )
    except TelegramBadRequest:
        pass

    asyncio.create_task(
        delete_later(message.chat.id, [reply.message_id, vote_data["command_msg_id"], message.message_id])
    )


# --- ЗАПУСК ГОЛОСОВАНИЯ (/ban ИЛИ УПОМИНАНИЕ @EdoBanBot) ---

def parse_ban_trigger(message: types.Message) -> tuple[bool, str]:
    """Проверяет, является ли сообщение вызовом бота (/ban или @username), и возвращает (triggered, reason)."""
    text = (message.text or message.caption or "").strip()
    if not text:
        return False, ""

    parts = text.split(maxsplit=1)
    first_word = parts[0].lower()
    reason = parts[1].strip() if len(parts) > 1 else ""

    bot_tag = f"@{BOT_USERNAME.lower()}" if BOT_USERNAME else ""

    if first_word == "/ban" or (bot_tag and first_word == f"/ban{bot_tag}"):
        return True, reason

    if bot_tag and first_word == bot_tag:
        return True, reason

    return False, ""


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text | F.caption)
async def handle_potential_ban_call(message: types.Message):
    triggered, reason = parse_ban_trigger(message)
    if not triggered:
        return

    chat_id = message.chat.id
    initiator = message.from_user
    reply = message.reply_to_message

    if not reply or getattr(reply, "forum_topic_created", None):
        warn = await message.reply(
            f"⚠️ Чтобы начать голосование, отправь <code>/ban</code> или <code>@{BOT_USERNAME}</code> "
            f"<b>ответом</b> на сообщение пользователя.",
            parse_mode="HTML"
        )
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    target_user = reply.from_user
    if not target_user:
        warn = await message.reply("⚠️ Не удалось определить пользователя (сообщение от имени канала).")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    if target_user.id == bot.id:
        warn = await message.reply("🤖 Я не могу забанить сам себя.")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    if target_user.id == initiator.id:
        warn = await message.reply("🤔 Нельзя запустить голосование против самого себя.")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    if await is_chat_admin(chat_id, target_user.id):
        warn = await message.reply("👑 Нельзя забанить администратора чата.")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    # Проверка активных голосований в чате
    chat_active = [v for (c_id, _), v in active_votes.items() if c_id == chat_id]
    if any(v["target_id"] == target_user.id for v in chat_active):
        warn = await message.reply("⏳ Голосование по этому пользователю уже идёт.")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    if len(chat_active) >= MAX_ACTIVE_VOTES_PER_CHAT:
        warn = await message.reply("⚠️ В чате уже запущено слишком много голосований. Дождитесь окончания текущих.")
        asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
        return

    # Проверка кулдауна (для обычных участников)
    initiator_is_admin = await is_chat_admin(chat_id, initiator.id)
    now = time.monotonic()
    cd_key = (chat_id, initiator.id)
    if not initiator_is_admin and cd_key in user_cooldowns:
        elapsed = now - user_cooldowns[cd_key]
        if elapsed < USER_COOLDOWN:
            wait_sec = int(USER_COOLDOWN - elapsed)
            mins, secs = divmod(wait_sec, 60)
            warn = await message.reply(
                f"⏱ Подождите <b>{mins} мин. {secs} сек.</b> перед запуском следующего голосования.",
                parse_mode="HTML"
            )
            asyncio.create_task(delete_later(chat_id, [message.message_id, warn.message_id]))
            return

    user_cooldowns[cd_key] = now

    cfg = get_chat_config(chat_id)
    votes_req = cfg["votes"]
    vote_time = cfg["timeout"]

    target_name = target_user.mention_html()
    initiator_name = initiator.mention_html()
    evidence = extract_message_evidence(reply)
    reason_line = f"📌 Причина: <b>{html.escape(reason[:120])}</b>\n" if reason else ""

    text = (
        f"⚖️ <b>Народный суд!</b>\n\n"
        f"Инициатор: {initiator_name}\n"
        f"Обвиняемый: {target_name}\n"
        f"{reason_line}"
        f"💬 Сообщение: {evidence}\n\n"
        f"Нужно <b>{votes_req}</b> голосов для вынесения приговора.\n"
        f"⏳ Время на голосование: {vote_time // 60} мин. {vote_time % 60} сек."
        if vote_time % 60 else
        f"⚖️ <b>Народный суд!</b>\n\n"
        f"Инициатор: {initiator_name}\n"
        f"Обвиняемый: {target_name}\n"
        f"{reason_line}"
        f"💬 Сообщение: {evidence}\n\n"
        f"Нужно <b>{votes_req}</b> голосов для вынесения приговора.\n"
        f"⏳ Время на голосование: {vote_time // 60} мин."
    )

    ban_voters: Set[int] = {initiator.id}
    mercy_voters: Set[int] = set()

    poll_msg = await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=get_vote_keyboard(len(ban_voters), len(mercy_voters), votes_req)
    )

    vote_key = (chat_id, poll_msg.message_id)
    active_votes[vote_key] = {
        "chat_title": html.escape(message.chat.title or str(chat_id)),
        "target_id": target_user.id,
        "target_name": target_name,
        "initiator_name": initiator_name,
        "reason": html.escape(reason[:120]) if reason else "не указана",
        "evidence": evidence,
        "target_msg_id": reply.message_id,
        "command_msg_id": message.message_id,
        "votes_req": votes_req,
        "ban": ban_voters,
        "mercy": mercy_voters,
        "voter_names": {initiator.id: initiator_name}
    }

    asyncio.create_task(vote_timeout_task(vote_key, poll_msg, vote_time))


# --- ОБРАБОТКА ГОЛОСОВАНИЯ ---

@dp.callback_query(F.data.in_({"vote_ban", "vote_mercy"}))
async def handle_vote(callback: types.CallbackQuery):
    chat_id = callback.message.chat.id
    poll_msg_id = callback.message.message_id
    vote_key = (chat_id, poll_msg_id)
    vote_data = active_votes.get(vote_key)

    if not vote_data:
        await callback.answer("Это голосование уже завершено.", show_alert=True)
        return

    voter = callback.from_user
    voter_id = voter.id

    if voter_id == vote_data["target_id"]:
        await callback.answer("🚫 Вы не можете голосовать в собственном суде!", show_alert=True)
        return

    # Проверяем, что голосующий состоит в этом чате
    try:
        member = await bot.get_chat_member(chat_id, voter_id)
        if member.status not in ("member", "administrator", "creator", "restricted"):
            await callback.answer("🚫 Голосовать могут только участники чата.", show_alert=True)
            return
    except TelegramBadRequest:
        pass

    vote_data["voter_names"][voter_id] = voter.mention_html()

    if callback.data == "vote_ban":
        if voter_id in vote_data["ban"]:
            await callback.answer("Вы уже проголосовали за бан.")
            return
        vote_data["mercy"].discard(voter_id)
        vote_data["ban"].add(voter_id)
        await callback.answer("Ваш голос за БАН учтён 🔨")
    else:
        if voter_id in vote_data["mercy"]:
            await callback.answer("Вы уже проголосовали за помилование.")
            return
        vote_data["ban"].discard(voter_id)
        vote_data["mercy"].add(voter_id)
        await callback.answer("Ваш голос за ПОМИЛОВАНИЕ учтён 🛡")

    ban_count = len(vote_data["ban"])
    mercy_count = len(vote_data["mercy"])
    votes_req = vote_data["votes_req"]
    target_name = vote_data["target_name"]

    # --- ПРИГОВОР: БАН ---
    if ban_count >= votes_req:
        del active_votes[vote_key]
        try:
            await bot.ban_chat_member(
                chat_id=chat_id,
                user_id=vote_data["target_id"],
                revoke_messages=True
            )
            for msg_id in (vote_data["target_msg_id"], vote_data["command_msg_id"]):
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=msg_id)
                except TelegramBadRequest:
                    pass

            await callback.message.edit_text(
                f"🔨 <b>Приговор приведён в исполнение!</b>\n\n"
                f"Пользователь {target_name} заблокирован, его сообщения удалены "
                f"({ban_count} голосов против {mercy_count}).\n"
                f"<i>Это сообщение исчезнет через 1 минуту.</i>",
                parse_mode="HTML"
            )
            asyncio.create_task(delete_later(chat_id, [poll_msg_id]))

            # Отправляем тихий отчёт в лог-чат
            ban_list = ", ".join(vote_data["voter_names"].get(uid, str(uid)) for uid in vote_data["ban"])
            log_msg = (
                f"🔨 <b>Аудит бана</b> | Чат: <b>{vote_data['chat_title']}</b>\n"
                f"• Забанен: {target_name} (<code>{vote_data['target_id']}</code>)\n"
                f"• Инициатор: {vote_data['initiator_name']}\n"
                f"• Причина: {vote_data['reason']}\n"
                f"• Сообщение: {vote_data['evidence']}\n"
                f"• Голосовали ЗА ({ban_count}): {ban_list}"
            )
            asyncio.create_task(send_audit_log(chat_id, log_msg))

        except TelegramBadRequest as e:
            await callback.message.edit_text(
                f"❌ Голосование за бан {target_name} прошло, но не хватило прав.\n"
                f"Ошибка: <code>{e.message}</code>",
                parse_mode="HTML"
            )
            asyncio.create_task(delete_later(chat_id, [poll_msg_id, vote_data["command_msg_id"]]))
        return

    # --- ПРИГОВОР: ПОМИЛОВАНИЕ ---
    if mercy_count >= votes_req:
        del active_votes[vote_key]
        await callback.message.edit_text(
            f"🕊 <b>Пользователь оправдан!</b>\n\n"
            f"{target_name} остаётся в чате ({mercy_count} голосов за помилование).",
            parse_mode="HTML"
        )
        asyncio.create_task(delete_later(chat_id, [poll_msg_id, vote_data["command_msg_id"]]))
        return

    try:
        await callback.message.edit_reply_markup(
            reply_markup=get_vote_keyboard(ban_count, mercy_count, votes_req)
        )
    except TelegramBadRequest:
        pass


@dp.message(F.left_chat_member)
async def delete_kick_service_message(message: types.Message):
    """Удаляет системное уведомление Telegram о том, что бот кого-то исключил."""
    if message.from_user and message.from_user.id == bot.id:
        try:
            await message.delete()
        except TelegramBadRequest:
            pass


async def vote_timeout_task(vote_key: tuple, poll_msg: types.Message, timeout: int):
    await asyncio.sleep(timeout)
    vote_data = active_votes.pop(vote_key, None)
    if vote_data:
        try:
            await poll_msg.edit_text(
                f"⌛ <b>Время голосования истекло!</b>\n\n"
                f"Не набралось достаточно голосов для блокировки {vote_data['target_name']}.",
                parse_mode="HTML"
            )
        except TelegramBadRequest:
            pass
        asyncio.create_task(
            delete_later(poll_msg.chat.id, [poll_msg.message_id, vote_data["command_msg_id"]])
        )


async def main():
    global BOT_USERNAME
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    logging.info(f"Бот @{BOT_USERNAME} успешно запущен!")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
