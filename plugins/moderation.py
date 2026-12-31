import asyncio
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait
import config
from database.users import db
from utils import is_group_admin

async def resolve_target(client: Client, message: Message):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user
    if len(message.command) < 2:
        return None
    raw = message.command[1].strip()
    try:
        return await client.get_users(int(raw))
    except (TypeError, ValueError):
        try:
            return await client.get_users(raw)
        except Exception:
            return None

async def has_bot_permission(client: Client, chat_id: int, permission: str) -> bool:
    try:
        me = await client.get_me()
        member = await client.get_chat_member(chat_id, me.id)
        privileges = getattr(member, "privileges", None)
        return bool(privileges and getattr(privileges, permission, False))
    except Exception:
        return False

@Client.on_message(filters.channel, group=10)
async def track_channels(client: Client, message: Message):
    try:
        await db.add_group(message.chat.id, message.chat.title or "Telegram channel")
    except Exception as e:
        print(f"[CHANNEL TRACK ERROR] {e}")

@Client.on_message(filters.group & filters.command("gpic"))
async def set_group_photo(client: Client, message: Message):
    if not await is_group_admin(client, message):
        return await message.reply("Only group admins can use /gpic.")
    replied = message.reply_to_message
    if not replied or not replied.photo:
        return await message.reply("Reply to a photo with /gpic.")
    if not await has_bot_permission(client, message.chat.id, "can_change_info"):
        return await message.reply("Please give me Change Group Info permission first.")
    try:
        await client.set_chat_photo(message.chat.id, photo=replied.photo.file_id)
        await message.reply("Group photo updated successfully.")
    except Exception as e:
        print(f"[GPIC ERROR] {message.chat.id}: {e}")
        await message.reply(f"Could not update group photo: {e}")

@Client.on_message(filters.group & filters.command("ban"))
async def ban_user(client: Client, message: Message):
    if not await is_group_admin(client, message):
        return await message.reply("Only group admins can use /ban.")
    target = await resolve_target(client, message)
    if not target:
        return await message.reply("Reply to a user with /ban, or use /ban USER_ID.")
    if target.id == (await client.get_me()).id:
        return await message.reply("I cannot ban myself.")
    if not await has_bot_permission(client, message.chat.id, "can_restrict_members"):
        return await message.reply("Please give me Ban Users / Restrict Members permission first.")
    try:
        await client.ban_chat_member(message.chat.id, target.id)
        await message.reply(f"Banned {target.first_name} in this group.")
    except Exception as e:
        print(f"[BAN ERROR] {message.chat.id} / {target.id}: {e}")
        await message.reply(f"Ban failed: {e}")

@Client.on_message(filters.group & filters.command("unban"))
async def unban_user(client: Client, message: Message):
    if not await is_group_admin(client, message):
        return await message.reply("Only group admins can use /unban.")
    target = await resolve_target(client, message)
    if not target:
        return await message.reply("Use /unban USER_ID or reply to the user's message with /unban.")
    if not await has_bot_permission(client, message.chat.id, "can_restrict_members"):
        return await message.reply("Please give me Ban Users / Restrict Members permission first.")
    try:
        await client.unban_chat_member(message.chat.id, target.id)
        await message.reply(f"Unbanned {target.first_name} in this group.")
    except Exception as e:
        print(f"[UNBAN ERROR] {message.chat.id} / {target.id}: {e}")
        await message.reply(f"Unban failed: {e}")

async def global_ban_action(client: Client, message: Message, should_ban: bool):
    # Global ban is restricted to configured bot admins; anonymous admins cannot be authenticated here.
    if not message.from_user or message.from_user.id not in config.ADMIN_IDS:
        return await message.reply("This command is for configured bot admins only.")
    target = await resolve_target(client, message)
    if not target:
        command = "/gban" if should_ban else "/ungban"
        return await message.reply(f"Reply to a user with {command}, or use {command} USER_ID.")
    if target.id == (await client.get_me()).id:
        return await message.reply("I cannot apply a global ban to myself.")

    chats = await db.get_all_groups()
    if not chats:
        return await message.reply("No tracked groups or channels found yet.")

    status = await message.reply(
        f"{'Applying global ban' if should_ban else 'Removing global ban'} for {target.id} in {len(chats)} tracked chats..."
    )
    success = failed = skipped = 0
    for chat in chats:
        chat_id = chat.get("_id")
        if not chat_id:
            skipped += 1
            continue
        try:
            if not await has_bot_permission(client, chat_id, "can_restrict_members"):
                skipped += 1
                continue
            if should_ban:
                await client.ban_chat_member(chat_id, target.id)
            else:
                await client.unban_chat_member(chat_id, target.id)
            success += 1
            await asyncio.sleep(0.15)
        except FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            try:
                if should_ban:
                    await client.ban_chat_member(chat_id, target.id)
                else:
                    await client.unban_chat_member(chat_id, target.id)
                success += 1
            except Exception as retry_error:
                failed += 1
                print(f"[GLOBAL BAN RETRY ERROR] {chat_id}: {retry_error}")
        except Exception as e:
            failed += 1
            print(f"[GLOBAL BAN ERROR] {chat_id} / {target.id}: {e}")

    verb = "Banned" if should_ban else "Unbanned"
    await status.edit(
        f"{verb} user: {target.id}\n\n"
        f"Successful: {success}\n"
        f"Skipped (bot lacks ban permission): {skipped}\n"
        f"Failed: {failed}"
    )

@Client.on_message(filters.command("gban"))
async def global_ban(client: Client, message: Message):
    await global_ban_action(client, message, True)

@Client.on_message(filters.command(["ungban", "unglobalban"]))
async def global_unban(client: Client, message: Message):
    await global_ban_action(client, message, False)
