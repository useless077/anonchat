# plugins/admin_cleanup.py
"""
🧹 /clearall — bot-admin command that sweeps ALL private chats and deletes
media + link messages still sitting there (leftovers from before the
restart-safe auto-delete fix, messages posted while the bot was offline,
or anything the 1-hour policy missed).

Usage (bot admin only, in the bot's PM):
    /clearall           → clean the last 24 hours
    /clearall 47        → clean the last 47 hours

Telegram limit: messages can only be deleted if they were sent less than
48 hours ago — so the maximum window is 47 hours.

Per chat, the command deletes:
  • media — photo, video, video note, animation, sticker, voice, audio, document
  • text messages containing links
It keeps: plain text conversation, commands and service messages.
"""

import asyncio
from datetime import datetime, timedelta

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from config import ADMIN_IDS
from database.users import db
from utils import text_has_link

MAX_HOURS = 47          # Telegram: only messages < 48h old can be deleted
DEFAULT_HOURS = 24
SCAN_LIMIT = 200        # newest messages scanned per chat
DELETE_CHUNK = 100      # Telegram deleteMessages batch limit
USER_GAP = 0.4          # pause between chats (flood safety)
STATUS_EVERY = 10       # progress update frequency

MEDIA_ATTRS = (
    "photo", "video", "video_note", "animation", "sticker",
    "voice", "audio", "document",
)


def _is_media(message) -> bool:
    return any(getattr(message, attr, None) for attr in MEDIA_ATTRS)


async def _iter_history(client: Client, chat_id: int, limit: int):
    """Newest-first history iteration. Bots are normally allowed
    messages.getHistory on their private chats; fall back to
    messages.search if the direct history call is refused."""
    try:
        async for m in client.get_chat_history(chat_id, limit=limit):
            yield m
        return
    except Exception as e:
        print(f"[CLEANUP] get_chat_history failed for {chat_id} "
              f"({type(e).__name__}), falling back to search…")
    async for m in client.search_messages(chat_id, query="", limit=limit):
        yield m


async def _collect_deletable_ids(client: Client, chat_id: int, cutoff: datetime):
    """Message ids to delete in one chat: media + link texts newer than cutoff."""
    to_delete = []
    async for msg in _iter_history(client, chat_id, SCAN_LIMIT):
        if getattr(msg, "service", None):
            continue
        # History is newest-first: everything after this is out of range
        if msg.date and msg.date < cutoff:
            break
        if _is_media(msg) or text_has_link(msg.text or msg.caption or ""):
            to_delete.append(msg.id)
    return to_delete


async def _delete_ids(client: Client, chat_id: int, ids: list) -> bool:
    """Delete ids in Telegram-sized chunks, waiting out FloodWait.
    Returns True only if every chunk succeeded."""
    all_ok = True
    for i in range(0, len(ids), DELETE_CHUNK):
        chunk = ids[i:i + DELETE_CHUNK]
        try:
            await client.delete_messages(chat_id, chunk)
        except FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 2)) + 1)
            try:
                await client.delete_messages(chat_id, chunk)
            except Exception:
                all_ok = False
        except Exception:
            all_ok = False
    return all_ok


@Client.on_message(filters.private & filters.command("clearall") & filters.user(ADMIN_IDS))
async def clear_all_chats(client: Client, message: Message):
    # --- parse hours ---
    hours = DEFAULT_HOURS
    if len(message.command) > 1:
        try:
            hours = int(message.command[1])
        except ValueError:
            hours = -1
        if not 1 <= hours <= MAX_HOURS:
            return await message.reply(
                f"**Usage:** `/clearall [hours]`\n\n"
                f"Hours must be **1–{MAX_HOURS}** — Telegram only allows deleting "
                f"messages sent less than 48 hours ago."
            )

    cutoff = datetime.utcnow() - timedelta(hours=hours)
    user_ids = await db.get_all_users()
    total = len(user_ids)

    if total == 0:
        return await message.reply("No users found in the database.")

    status = await message.reply(
        f"🧹 **Clearing media + links** from `{total}` chats (last {hours}h)…"
    )

    scanned = cleaned_chats = deleted_total = 0
    failed = []

    for uid in user_ids:
        # skip the admin's own chat — the cleanup status lives there
        if uid == message.from_user.id:
            continue

        try:
            to_delete = await _collect_deletable_ids(client, uid, cutoff)
        except FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 2)) + 1)
            failed.append(uid)
            continue
        except Exception:
            failed.append(uid)
            continue

        if to_delete:
            if await _delete_ids(client, uid, to_delete):
                cleaned_chats += 1
                deleted_total += len(to_delete)
            else:
                deleted_total += max(0, len(to_delete) - DELETE_CHUNK)
                failed.append(uid)
        scanned += 1

        # progress update
        if scanned % STATUS_EVERY == 0:
            try:
                await status.edit_text(
                    f"🧹 Progress: `{scanned}/{total}` chats • "
                    f"🗑 `{deleted_total}` messages deleted…"
                )
            except Exception:
                pass

        await asyncio.sleep(USER_GAP)

    summary = (
        f"✅ **Cleanup Complete**\n\n"
        f"👥 Chats scanned: `{scanned}`\n"
        f"🧹 Chats cleaned: `{cleaned_chats}`\n"
        f"🗑 Messages deleted: `{deleted_total}`\n"
        f"⚠️ Failed chats: `{len(failed)}`"
    )
    if failed:
        shown = ", ".join(str(f) for f in failed[:10])
        more = f" (+{len(failed) - 10} more)" if len(failed) > 10 else ""
        summary += f"\n\n`{shown}{more}`"

    try:
        await status.edit_text(summary)
    except Exception:
        await message.reply(summary)
