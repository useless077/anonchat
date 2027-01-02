# plugins/admin_cleanup.py
"""
🧹 /clearall — bot-admin command to clean leftover media + links in PMs.

Bots CANNOT read chat history (Telegram blocks messages.getHistory and
messages.search for bot accounts), so this works from the bot's own
records instead:

    /clearall         → force-delete everything currently scheduled in the
                        restart-safe pending_deletions queue (media + link
                        messages), right now — don't wait for their 1-hour
                        timers.

    /clearall all     → deep clean: for every chat that has recent tracked
                        activity, brute-force delete ALL message ids in a
                        range below the newest known id. Telegram silently
                        skips ids that don't exist or are older than 48h,
                        so this clears everything deletable (all message
                        types — including old leftovers).

Everything older than 48 hours cannot be deleted by anyone (Telegram
rule) — those ids are simply skipped by the server.
"""

import asyncio

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from config import ADMIN_IDS
from database.users import db

DELETE_CHUNK = 100      # Telegram deleteMessages batch limit
USER_GAP = 0.4          # pause between chats (flood safety)
BRUTE_RANGE = 1000      # how many ids back to sweep in "all" mode


async def _delete_ids_now(client: Client, chat_id: int, ids: list) -> bool:
    """Delete ids immediately in Telegram-sized chunks, FloodWait-aware.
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


async def _flush_pending(client: Client):
    """Delete every scheduled (pending) deletion right now.
    Returns (chats_cleaned, messages_deleted, failed_chats)."""
    try:
        pending = await db.get_pending_deletions()
    except Exception as e:
        print(f"[CLEANUP] Could not load pending deletions: {e}")
        return 0, 0, []

    cleaned = deleted = 0
    failed = []
    for doc in pending:
        doc_id = doc.get("_id")
        chat_id = doc.get("chat_id")
        message_ids = doc.get("message_ids") or []
        if not chat_id or not message_ids:
            try:
                await db.remove_pending_deletion(doc_id)
            except Exception:
                pass
            continue
        if await _delete_ids_now(client, chat_id, message_ids):
            cleaned += 1
            deleted += len(message_ids)
        else:
            failed.append(chat_id)
        try:
            await db.remove_pending_deletion(doc_id)
        except Exception:
            pass
    return cleaned, deleted, failed


@Client.on_message(filters.private & filters.command("clearall") & filters.user(ADMIN_IDS))
async def clear_all_chats(client: Client, message: Message):
    deep = len(message.command) > 1 and message.command[1].lower() == "all"

    if len(message.command) > 1 and not deep:
        return await message.reply(
            "**Usage:**\n`/clearall` — delete all scheduled media/links now\n"
            "`/clearall all` — deep clean (deletes EVERYTHING deletable in active chats)"
        )

    if deep:
        status = await message.reply("🧹 **Deep clean starting** — flushing schedules + sweeping chats…")
    else:
        status = await message.reply("🧹 **Flushing all scheduled deletions** (media + links)…")

    # --- Anchors FIRST (deep mode): read the pending queue before the
    # flush below empties it — the newest tracked id per chat is the
    # anchor around which the brute-force sweep runs. ---
    anchors = {}
    if deep:
        try:
            for doc in await db.get_pending_deletions():
                chat_id = doc.get("chat_id")
                ids = doc.get("message_ids") or []
                if chat_id and ids:
                    anchors[chat_id] = max(anchors.get(chat_id, 0), max(ids))
        except Exception as e:
            print(f"[CLEANUP] Could not read pending queue for anchors: {e}")

    # --- Step 1: flush every scheduled deletion ---
    cleaned, deleted, failed = await _flush_pending(client)

    if not deep:
        summary = (
            f"✅ **Cleanup Complete**\n\n"
            f"🧹 Chats cleaned: `{cleaned}`\n"
            f"🗑 Messages deleted: `{deleted}`\n"
            f"⚠️ Failed chats: `{len(failed)}`\n\n"
            f"💡 Use `/clearall all` for a deep clean (also removes old leftovers)"
        )
        try:
            await status.edit_text(summary)
        except Exception:
            await message.reply(summary)
        return

    # --- Step 2 (deep): brute-force sweep around known anchors ---
    # Chats with recent tracked media have a valid anchor id; Telegram
    # skips non-existent / >48h-old ids on its own, so a wide range is safe.
    swept = 0
    for chat_id, anchor in anchors.items():
        if chat_id == message.chat.id:
            continue  # never sweep the admin's own command chat
        ids = list(range(max(1, anchor - BRUTE_RANGE), anchor + 1))
        await _delete_ids_now(client, chat_id, ids)
        swept += 1
        try:
            await status.edit_text(
                f"🧹 Deep clean: `{swept}/{len(anchors)}` chats swept…"
            )
        except Exception:
            pass
        await asyncio.sleep(USER_GAP)

    summary = (
        f"✅ **Deep Clean Complete**\n\n"
        f"🧹 Scheduled chats cleaned: `{cleaned}`\n"
        f"🗑 Scheduled messages deleted: `{deleted}`\n"
        f"🔥 Chats deep-swept: `{swept}` (up to {BRUTE_RANGE} recent messages each)\n"
        f"⚠️ Failed chats: `{len(failed)}`\n\n"
        f"ℹ️ Older-than-48h messages cannot be deleted by anyone (Telegram rule)."
    )
    try:
        await status.edit_text(summary)
    except Exception:
        await message.reply(summary)
