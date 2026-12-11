В Telegram Bot API для этого предусмотрен встроенный параметр `revoke_messages=True` в методе `ban_chat_member`.

При его передаче Telegram автоматически удалит из супергруппы все сообщения заблокированного пользователя (на глубину до 48 часов — это техническое ограничение самого Telegram для ботов).

### Что изменилось в коде

1. В вызов `bot.ban_chat_member(...)` добавлен параметр `revoke_messages=True`.
2. Обновлён текст итогового уведомления («все его сообщения удалены»).
3. Оставлено принудительное удаление целевого сообщения (`target_msg_id`) на случай, если оно было написано более 48 часов назад.

> **Важно:** убедись, что у `EdoBanBot` в настройках администраторов группы включено право **«Удаление сообщений»**.

---

### Обновлённый `bot.py`

Замени содержимое файла на GitHub и перезапусти бота на Bothost:

```python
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
VOTES_REQUIRED = 5   # Сколько голосов нужно для бана или помилования
VOTE_TIMEOUT = 300   # Время на голосование в секундах (300 сек = 5 минут)
CLEANUP_DELAY = 60   # Через сколько секунд удалять следы работы бота (60 сек = 1 минута)

if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN!")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

active_votes: Dict[tuple, dict] = {}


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

    if not reply or getattr(reply, "forum_topic_created", None):
        warn = await message.reply(
            "⚠️ Чтобы начать голосование, отправь <code>/ban</code> <b>ответом</b> на сообщение пользователя.",
            parse_mode="HTML"
        )
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    target_user = reply.from_user
    if not target_user:
        warn = await message.reply("⚠️ Не удалось определить пользователя (сообщение от имени канала).")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    initiator = message.from_user

    if target_user.id == bot.id:
        warn = await message.reply("🤖 Я не могу забанить сам себя.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    if target_user.id == initiator.id:
        warn = await message.reply("🤔 Нельзя запустить голосование против самого себя.")
        asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
        return

    for (c_id, _), v_data in active_votes.items():
        if c_id == message.chat.id and v_data["target_id"] == target_user.id:
            warn = await message.reply("⏳ Голосование по этому пользователю уже идёт.")
            asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
            return

    try:
        member = await bot.get_chat_member(message.chat.id, target_user.id)
        if member.status in ("administrator", "creator"):
            warn = await message.reply("👑 Нельзя забанить администратора чата.")
            asyncio.create_task(delete_later(message.chat.id, [message.message_id, warn.message_id]))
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
        "target_msg_id": reply.message_id,
        "command_msg_id": message.message_id,
        "ban": ban_voters,
        "mercy": mercy_voters
    }

    asyncio.create_task(vote_timeout_task(vote_key, poll_msg))


@dp.callback_query(F.data.in_({"vote_ban", "vote_mercy"}))
async def handle_vote(callback: types.CallbackQuery):
    chat_id = callback.message.chat.id
    poll_msg_id = callback.message.message_id
    vote_key = (chat_id, poll_msg_id)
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

    # --- ПРИГОВОР: БАН ---
    if ban_count >= VOTES_REQUIRED:
        del active_votes[vote_key]
        try:
            # 1. Баним пользователя и удаляем все его недавние сообщения (revoke_messages=True)
            await bot.ban_chat_member(
                chat_id=chat_id,
                user_id=vote_data["target_id"],
                revoke_messages=True
            )
            # 2. Дополнительно удаляем целевое сообщение (если оно старше 48 часов) и команду /ban
            for msg_id in (vote_data["target_msg_id"], vote_data["command_msg_id"]):
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=msg_id)
                except TelegramBadRequest:
                    pass

            # 3. Выводим итог и планируем удаление окна бота через 1 минуту
            await callback.message.edit_text(
                f"🔨 <b>Приговор приведён в исполнение!</b>\n\n"
                f"Пользователь {target_name} заблокирован, его сообщения удалены "
                f"({ban_count} голосов против {mercy_count}).\n"
                f"<i>Это сообщение исчезнет через 1 минуту.</i>",
                parse_mode="HTML"
            )
            asyncio.create_task(delete_later(chat_id, [poll_msg_id]))

        except TelegramBadRequest as e:
            await callback.message.edit_text(
                f"❌ Голосование за бан {target_name} прошло, но не хватило прав.\n"
                f"Ошибка: <code>{e.message}</code>",
                parse_mode="HTML"
            )
            asyncio.create_task(delete_later(chat_id, [poll_msg_id, vote_data["command_msg_id"]]))
        return

    # --- ПРИГОВОР: ПОМИЛОВАНИЕ ---
    if mercy_count >= VOTES_REQUIRED:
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
            reply_markup=get_vote_keyboard(ban_count, mercy_count)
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
        asyncio.create_task(
            delete_later(poll_msg.chat.id, [poll_msg.message_id, vote_data["command_msg_id"]])
        )


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

```
