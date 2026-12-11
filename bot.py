import asyncio
import logging
import os
from typing import Dict, Set
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
VOTES_REQUIRED = 5  # Сколько голосов нужно для бана или помилования
VOTE_TIMEOUT = 300  # Время жизни голосования в секундах (300 сек = 5 минут)

if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN!")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

active_votes: Dict[tuple, dict] = {}


def get_vote_keyboard(ban_count: int, mercy_count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"🔨 Забанить ({ban_count}/{VOTES_REQUIRED})",
                callback_data="vote_ban"
            ),
            InlineKeyboardButton(
                text=f"🛡 Помиловать ({mercy_count}/{VOTES_REQUIRED})",
                callback_data="vote_mercy"
            )
        ]
    ])


@dp.message(Command("ban"), F.chat.type.in_({"group", "supergroup"}))
async def start_ban_vote(message: types.Message):
    reply = message.reply_to_message

    # Если reply нет или это системное сообщение создания темы (forum_topic_created)
    if not reply or getattr(reply, "forum_topic_created", None):
        await message.reply(
            "⚠️ Чтобы начать голосование, отправь <code>/ban</code> <b>ответом</b> на сообщение пользователя.",
            parse_mode="HTML"
        )
        return

    target_user = reply.from_user
    if not target_user:
        await message.reply("⚠️ Не удалось определить пользователя (возможно, сообщение отправлено от имени канала).")
        return

    initiator = message.from_user

    if target_user.id == bot.id:
        await message.reply("🤖 Я не могу забанить сам себя.")
        return
    if target_user.id == initiator.id:
        await message.reply("🤔 Нельзя запустить голосование против самого себя.")
        return

    try:
        member = await bot.get_chat_member(message.chat.id, target_user.id)
        if member.status in ("administrator", "creator"):
            await message.reply("👑 Нельзя забанить администратора чата.")
            return
    except TelegramBadRequest:
        pass

    target_name = target_user.mention_html()
    initiator_name = initiator.mention_html()

    text = (
        f"⚖️ <b>Народный суд!</b>\n\n"
        f"Инициатор: {initiator_name}\n"
        f"Обвиняемый: {target_name}\n\n"
        f"Нужно <b>{VOTES_REQUIRED}</b> голосов для вынесения приговора.\n"
        f"⏳ Время на голосование: {VOTE_TIMEOUT // 60} мин."
    )

    ban_voters: Set[int] = {initiator.id}
    mercy_voters: Set[int] = set()

    poll_msg = await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=get_vote_keyboard(len(ban_voters), len(mercy_voters))
    )

    vote_key = (message.chat.id, poll_msg.message_id)
    active_votes[vote_key] = {
        "target_id": target_user.id,
        "target_name": target_name,
        "ban": ban_voters,
        "mercy": mercy_voters
    }

    asyncio.create_task(vote_timeout_task(vote_key, poll_msg))


@dp.callback_query(F.data.in_({"vote_ban", "vote_mercy"}))
async def handle_vote(callback: types.CallbackQuery):
    vote_key = (callback.message.chat.id, callback.message.message_id)
    vote_data = active_votes.get(vote_key)

    if not vote_data:
        await callback.answer("Это голосование уже завершено.", show_alert=True)
        return

    voter_id = callback.from_user.id

    if voter_id == vote_data["target_id"]:
        await callback.answer("🚫 Вы не можете голосовать в собственном суде!", show_alert=True)
        return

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
    target_name = vote_data["target_name"]

    if ban_count >= VOTES_REQUIRED:
        del active_votes[vote_key]
        try:
            await bot.ban_chat_member(
                chat_id=callback.message.chat.id,
                user_id=vote_data["target_id"]
            )
            await callback.message.edit_text(
                f"🔨 <b>Приговор приведён в исполнение!</b>\n\n"
                f"Пользователь {target_name} был заблокирован и удалён из чата "
                f"({ban_count} голосов против {mercy_count}).",
                parse_mode="HTML"
            )
        except TelegramBadRequest as e:
            await callback.message.edit_text(
                f"❌ Голосование за бан {target_name} прошло, но у меня не хватило прав для блокировки.\n"
                f"Ошибка: <code>{e.message}</code>",
                parse_mode="HTML"
            )
        return

    if mercy_count >= VOTES_REQUIRED:
        del active_votes[vote_key]
        await callback.message.edit_text(
            f"🕊 <b>Пользователь оправдан!</b>\n\n"
            f"{target_name} остаётся в чате ({mercy_count} голосов за помилование).",
            parse_mode="HTML"
        )
        return

    try:
        await callback.message.edit_reply_markup(
            reply_markup=get_vote_keyboard(ban_count, mercy_count)
        )
    except TelegramBadRequest:
        pass


async def vote_timeout_task(vote_key: tuple, poll_msg: types.Message):
    await asyncio.sleep(VOTE_TIMEOUT)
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


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
