import asyncio
from datetime import datetime
from pyrogram import Client, filters, enums
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from config import ADMIN_IDS
from database.users import db
from utils import (
    get_online_users_count,
    schedule_deletion,
    autodelete_enabled_chats,
    is_group_admin,
    AUTO_DELETE_DELAY
)

# ==========================================================
# 🆕 GROUP TRACKER (LOW PRIORITY - DOES NOT BLOCK COMMANDS)
# ==========================================================

# FIXED: Changed to group=10 so it runs LAST, after commands and AI
@Client.on_message(filters.group, group=10)
async def track_groups(client: Client, message: Message):
    """Automatically store groups where bot is active."""
    try:
        await db.add_group(message.chat.id, message.chat.title)
    except Exception as e:
        print(f"[GROUP TRACK ERROR] {e}")


# ==========================================================
# 📢 BROADCAST COMMAND
# ==========================================================

@Client.on_message(filters.private & filters.command("broadcast") & filters.user(ADMIN_IDS))
async def broadcast_cmd(client: Client, message: Message):
    print(f"[Broadcast] Command received from {message.from_user.id}")

    if len(message.command) < 2:
        return await message.reply(
            "**Usage:** `/broadcast Your message here`",
            parse_mode=enums.ParseMode.MARKDOWN
        )

    broadcast_text = message.text.split(None, 1)[1]
    user_ids = await db.get_all_users()
    total_users = len(user_ids)

    if total_users == 0:
        return await message.reply("**No users found in the database.**")

    success_count = 0
    failed_count = 0
    blocked_users = []

    status_msg = await message.reply(f"📢 Broadcasting to {total_users} users...")

    for user_id in user_ids:
        try:
            await client.send_message(user_id, broadcast_text)
            success_count += 1
            await asyncio.sleep(0.1)

        except Exception as e:
            failed_count += 1
            error_text = str(e).upper()
            print(f"[BROADCAST] Failed: {user_id} -> {error_text}")

            if any(bad in error_text for bad in ["FORBIDDEN", "PEER_ID_INVALID", "USER_IS_DEACTIVATED"]):
                blocked_users.append(user_id)
                await db.remove_user(user_id)
                print(f"[BROADCAST] Removed invalid user {user_id}")

    await status_msg.edit_text(
        f"✅ **Broadcast Complete!**\n\n"
        f"👥 Total: `{total_users}`\n"
        f"✅ Success: `{success_count}`\n"
        f"❌ Failed: `{failed_count}`\n"
        f"🚫 Removed: `{len(blocked_users)}`",
        parse_mode=enums.ParseMode.MARKDOWN
    )


# ==========================================================
# 📊 STATUS COMMAND
# ==========================================================

@Client.on_message(filters.command("status") & filters.user(ADMIN_IDS))
async def status_cmd(client: Client, message: Message):
    """Live-verified stats: unreachable pairs (user blocked/deleted the bot)
    are detected via send_chat_action, cleaned from the DB, and excluded."""
    total_users = await db.get_total_users()
    total_groups = await db.get_total_groups()
    online_users = get_online_users_count(minutes=5)

    live_pairs, stale_ids = await _count_live_pairs(client)

    # Clean up pairs that are no longer reachable so future stats stay honest
    for uid, pid in stale_ids:
        try:
            await db.reset_partners(uid, pid)
            await db.update_status(uid, "idle")
            await db.update_status(pid, "idle")
        except Exception as e:
            print(f"[STATUS] cleanup failed for {uid}/{pid}: {e}")
    if stale_ids:
        print(f"[STATUS] Cleaned {len(stale_ids)} unreachable pair(s)")

    status_text = (
        f"🤖 **Bot Statistics**\n\n"
        f"👥 **Total Users:** `{total_users}`\n"
        f"💬 **Active Chats (live):** `{live_pairs * 2}`\n"
        f"🟢 **Online (5 min):** `{online_users}`\n"
        f"🌐 **Total Groups Tracked:** `{total_groups}`\n\n"
        f"⏰ **Checked at:** `{datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC`"
    )

    msg = await message.reply(
        status_text,
        parse_mode=enums.ParseMode.MARKDOWN,
        reply_markup=_status_buttons()
    )
    # Status output is bot-sent: keep the 1-hour media policy
    asyncio.create_task(schedule_deletion(client, msg.chat.id, [msg.id], delay=AUTO_DELETE_DELAY))


async def _count_live_pairs(client):
    """Count DB pairs where BOTH users are still reachable (send_chat_action
    succeeds). Unreachable pairs (blocked/deleted users) are returned for
    cleanup. Verifying by messaging avoids the dummy DB count."""
    live_pairs = 0
    stale_ids = []
    try:
        cursor = db.users.find({"partner_id": {"$ne": None}})
        async for doc in cursor:
            uid = doc["_id"]
            pid = doc.get("partner_id")
            if pid is None or uid >= pid:
                continue  # count each pair once
            reachable = True
            for target in (uid, pid):
                try:
                    await client.send_chat_action(target, "typing")
                except Exception:
                    reachable = False
                    break
            if reachable:
                live_pairs += 1
            else:
                stale_ids.append((uid, pid))
    except Exception as e:
        print(f"[STATUS] live count failed: {e}")
    return live_pairs, stale_ids


def _status_buttons():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data="status_refresh")]
    ])


@Client.on_callback_query(filters.regex("^status_refresh$"))
async def status_refresh_cb(client: Client, query):
    """Refresh button: recount live stats and edit the same message."""
    try:
        await query.answer("Refreshing...")
    except Exception:
        pass

    total_users = await db.get_total_users()
    total_groups = await db.get_total_groups()
    online_users = get_online_users_count(minutes=5)
    live_pairs, _ = await _count_live_pairs(client)

    status_text = (
        f"🤖 **Bot Statistics**\n\n"
        f"👥 **Total Users:** `{total_users}`\n"
        f"💬 **Active Chats (live):** `{live_pairs * 2}`\n"
        f"🟢 **Online (5 min):** `{online_users}`\n"
        f"🌐 **Total Groups Tracked:** `{total_groups}`\n\n"
        f"⏰ **Checked at:** `{datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC`"
    )

    if query.message is not None:
        try:
            await query.message.edit_text(
                status_text,
                parse_mode=enums.ParseMode.MARKDOWN,
                reply_markup=_status_buttons()
            )
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" not in str(e):
                print(f"[STATUS] edit failed: {e}")


# ==========================================================
# 🧹 AUTODELETE COMMAND (GROUP ONLY)
# ==========================================================

@Client.on_message(filters.command("autodelete") & filters.group)
async def toggle_autodelete(client: Client, message: Message):

    # Admin check — supports anonymous admins and global bot admins
    if not await is_group_admin(client, message):
        return await message.reply("❌ Only group admins can use this command.")

    try:
        bot_member = await client.get_chat_member(message.chat.id, client.me.id)
        if not bot_member.privileges or not getattr(bot_member.privileges, "can_delete_messages", False):
            return await message.reply("⚠️ Please give me **Delete Messages** permission first.")
    except Exception:
        return await message.reply("⚠️ Couldn't verify my permissions.")

    arg = message.command[1].lower() if len(message.command) > 1 else None

    if not arg:
        status = await db.get_autodelete_status(message.chat.id)
        return await message.reply(f"AutoDelete is currently **{'ON ✅' if status else 'OFF ❌'}**")

    if arg == "on":
        await db.set_autodelete_status(message.chat.id, True)
        autodelete_enabled_chats.add(message.chat.id)
        return await message.reply("🧹 AutoDelete enabled (media will be deleted after 1 hour).")

    elif arg == "off":
        await db.set_autodelete_status(message.chat.id, False)
        autodelete_enabled_chats.discard(message.chat.id)
        return await message.reply("🧹 AutoDelete disabled.")

    else:
        return await message.reply("Usage: `/autodelete on` or `/autodelete off`")


# ==========================================================
# 🗑 GLOBAL AUTO DELETE HANDLER (ALL media types, 1 hour)
# ==========================================================
# NOTE: Anti-spam / link deletion now lives in plugins/spamguard.py
# and runs at group=-1 (before this handler), so spam media is deleted
# immediately instead of being scheduled.

@Client.on_message(
    filters.group & (
        filters.photo |
        filters.video |
        filters.video_note |
        filters.audio |
        filters.document |
        filters.sticker |
        filters.animation |
        filters.voice
    ),
    group=2
)
async def auto_delete_group_media(client: Client, message: Message):
    chat_id = message.chat.id

    if chat_id not in autodelete_enabled_chats:
        return

    asyncio.create_task(
        schedule_deletion(client, chat_id, [message.id], delay=AUTO_DELETE_DELAY)
    )
