# plugins/partner.py
import asyncio
import random
import re
from datetime import datetime
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from pyrogram.errors import FloodWait, UserIsBlocked, UserIsBot
import config
from utils import (
    add_user,
    remove_user,
    set_partner,
    remove_partner,
    clear_partners,
    get_partners,
    update_activity,
    sessions,
    start_profile_timer,
    log_message,
    check_partner_wait,
    send_search_progress,
    cancel_search,
    waiting_users,
    schedule_deletion,
    AUTO_DELETE_DELAY,
    profile_timers,
    SEARCH_STICKER_ID,
    POLICY_STICKER_ID,
    search_stickers,
)
from database.users import db

# --- GLOBAL STATE FOR ANONYMOUS CHAT ---
profile_states = {}
profile_data = {}
profile_timeouts = {}
connection_messages = {} # NEW: Stores Message IDs of connection text
connection_stickers = {} # Message IDs of the connection sticker (deleted when the chat ends)
# search_stickers lives in utils (also used by check_partner_wait to clean
# up on timeout)
waiting_lock = asyncio.Lock()
search_flood = {} 

REACTION_EMOJIS = ["👍", "👌", "❤️", "🥰", "😊", "✅", "👏", "😍"]
CONNECTION_STICKER_ID = "CAACAgUAAyEFAASH239qAAPmaNu1X46I2IKBOBtfNH3ot9jO0MsAAmIaAAKEFOBWbLL49T60Z7QeBA"

# ----------------- Personal Information Policy -----------------
# Patterns that indicate a user is trying to share personal details
# with their anonymous partner: mobile numbers, Telegram user IDs,
# links and @mentions. Such messages are blocked with a warning.
PERSONAL_INFO_PATTERNS = [
    # Indian mobile numbers (with or without +91/0 prefix, with separators)
    re.compile(r'(?<![+\d])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)'),
    # Generic international numbers: +<countrycode> followed by 9-13 digits/separators
    re.compile(r'(?<![+\d])\+\d{1,3}[\d\s-]{8,14}\d(?![\d])'),
    # Links (http/https/www and telegram links)
    re.compile(r'(?i)\b(?:https?://|www\.)\S+|\bt\.me/\S+|\btelegram\.me/\S+'),
    # @mentions (Telegram usernames)
    re.compile(r'@[A-Za-z0-9_]{4,}'),
    # Bare 9-10 digit numbers (Telegram user IDs / phone numbers)
    re.compile(r'(?<!\d)\d{9,10}(?!\d)'),
    # "user id" / "my id" / "telegram id" phrases
    re.compile(r'(?i)\b(?:user\s*id|my\s*id|telegram\s*id|uid)\b'),
]

PERSONAL_INFO_WARNING = (
    "⚠️ **Dear user, as per my guideline I will not forward this to your partner, "
    "so don't share your personal information. If you want to chat in a public "
    "group, please use @XtamilChat... Thanks for your understanding....**"
)

def is_personal_info(text: str) -> bool:
    """Check if a message text/caption contains personal information."""
    if not text:
        return False
    return any(p.search(text) for p in PERSONAL_INFO_PATTERNS)

async def _log_disconnect_action(client, user_id, partners, title):
    """Log skip/end actions (and every partner involved) to LOG_USERS."""
    try:
        user_objects = await client.get_users([user_id] + sorted(partners))
        user_obj = user_objects[0]
        partner_objs = user_objects[1:]

        def format_user_info(user):
            username = f"@{user.username}" if user.username else "No Username"
            return f"<a href='tg://user?id={user.id}'>{user.first_name}</a> ({username}) `[ID: {user.id}]`"

        lines = "\n".join(f"👤 {format_user_info(p)}" for p in partner_objs)
        log_text = f"{title}\n\n👤 **ᴜꜱᴇʀ:** {format_user_info(user_obj)}\n{lines}"

        async def send_log():
            try:
                await client.send_message(config.LOG_USERS, log_text, parse_mode=enums.ParseMode.HTML)
            except Exception as e:
                print(f"[LOG] Failed to send disconnect log: {e}")

        client.loop.create_task(send_log())
    except Exception as e:
        print(f"[LOG] Could not fetch user info for disconnect log: {e}")

async def _safe_send_text(send_func, **kwargs):
    """send_message with FloodWait handling — waits and retries instead of
    crashing the handler (the bot was hitting 420 FLOOD_WAIT_X bursts)."""
    for attempt in range(3):
        try:
            return await send_func(**kwargs)
        except FloodWait as e:
            wait = int(getattr(e, "value", 3)) + 1
            print(f"[FLOOD] {wait}s on text send, waiting...")
            await asyncio.sleep(wait)
        except Exception:
            raise
    return None

async def _reply_or_send(client, user_id, text, message=None):
    """Flood-safe text delivery: reply when a message object exists,
    otherwise send directly to the chat."""
    if message is not None:
        return await _safe_send_text(message.reply_text, text=text)
    return await _safe_send_text(client.send_message, chat_id=user_id, text=text)

# ----------------- Multi-Partner Disconnect -----------------
async def disconnect_partner(client, user_id, partner_id, partner_note=None):
    """Disconnect ONE partner edge cleanly: DB reset, partner notification,
    connection-banner cleanup. Other partners of both users stay connected."""
    remove_partner(user_id, partner_id)
    waiting_users.discard(user_id)

    try:
        await db.reset_partners(user_id, partner_id)
    except Exception as e:
        print(f"[DISCONNECT] DB reset failed for {user_id}/{partner_id}: {e}")

    if not get_partners(partner_id):
        try:
            await db.update_status(partner_id, "idle")
        except Exception as e:
            print(f"[DISCONNECT] Status update failed for {partner_id}: {e}")

    # Banner + connection sticker only go away when the partner is left
    # with no chats at all (they may still have other partners).
    if not get_partners(partner_id):
        if partner_id in connection_messages:
            try:
                await client.delete_messages(partner_id, [connection_messages[partner_id]])
                connection_messages.pop(partner_id, None)
            except Exception:
                pass
        if partner_id in connection_stickers:
            try:
                await client.delete_messages(partner_id, [connection_stickers[partner_id]])
                connection_stickers.pop(partner_id, None)
            except Exception:
                pass

    if partner_note:
        try:
            await client.send_message(partner_id, partner_note)
        except UserIsBlocked:
            print(f"[DISCONNECT] {partner_id} has blocked the bot.")
        except Exception as e:
            print(f"[DISCONNECT] Could not notify {partner_id}: {e}")

async def end_all_chats(client, user_id, partner_note=None):
    """Disconnect the user from ALL their partners (multi-partner safe)."""
    partners = clear_partners(user_id)
    waiting_users.discard(user_id)

    if user_id in connection_messages:
        try:
            await client.delete_messages(user_id, [connection_messages[user_id]])
            connection_messages.pop(user_id, None)
        except Exception:
            pass
    if user_id in connection_stickers:
        try:
            await client.delete_messages(user_id, [connection_stickers[user_id]])
            connection_stickers.pop(user_id, None)
        except Exception:
            pass

    for pid in partners:
        # A partner that still has other partners keeps those chats
        remove_partner(user_id, pid)
        try:
            await db.reset_partners(user_id, pid)
        except Exception as e:
            print(f"[END_ALL] DB reset failed for {user_id}/{pid}: {e}")
        if not get_partners(pid):
            try:
                await db.update_status(pid, "idle")
            except Exception as e:
                print(f"[END_ALL] Status update failed for {pid}: {e}")
        if not get_partners(pid):
            if pid in connection_messages:
                try:
                    await client.delete_messages(pid, [connection_messages[pid]])
                    connection_messages.pop(pid, None)
                except Exception:
                    pass
            if pid in connection_stickers:
                try:
                    await client.delete_messages(pid, [connection_stickers[pid]])
                    connection_stickers.pop(pid, None)
                except Exception:
                    pass
        if partner_note:
            try:
                await client.send_message(pid, partner_note)
            except UserIsBlocked:
                print(f"[END_ALL] {pid} has blocked the bot.")
            except Exception as e:
                print(f"[END_ALL] Could not notify {pid}: {e}")

    try:
        await db.update_status(user_id, "idle")
    except Exception as e:
        print(f"[END_ALL] Status update failed for {user_id}: {e}")

    return partners

# ----------------- Profile -----------------
@Client.on_message(filters.private & filters.command("profile"))
async def profile_cmd(client, message):
    user_id = message.from_user.id
    
    # --- CHECK IF PROFILE EXISTS ---
    user = await db.get_user(user_id)
    if user and user.get("profile", {}).get("name"):
        await message.reply_text(
            "✅ **You have already set the profile.**\n\n"
            "Use **bot settings** to update the details."
        )
        return
    # -------------------------

    profile_states[user_id] = "name"
    profile_data[user_id] = {}

    async def send_timeout(msg):
        await client.send_message(user_id, msg)

    await start_profile_timer(user_id, send_timeout)
    await message.reply_text("✏️ **sᴇɴᴅ ʏᴏᴜʀ ꜰᴜʟʟ ɴᴀᴍᴇ:**")
    
@Client.on_callback_query(filters.regex("^gender_"))
async def gender_cb(client, query):
    user_id = query.from_user.id
    gender = query.data.split("_", 1)[1]

    # Ignore stale buttons from an expired or restarted profile setup.
    if user_id not in profile_states or user_id not in profile_data:
        await query.answer("Profile setup expired. Please use /profile again.", show_alert=True)
        return

    if profile_states[user_id] != "gender" or gender not in {"male", "female", "shemale"}:
        await query.answer("This profile selection is no longer valid. Use /profile again.", show_alert=True)
        return

    profile_data[user_id]["gender"] = gender
    profile_states[user_id] = "age"
    await query.answer(f"✅ Gender '{gender}' selected")
    await query.message.reply_text("**ɴᴏᴡ ꜱᴇɴᴅ ʏᴏᴜʀ ᴀɢᴇ (10-99):**")

@Client.on_message(filters.private, group=1) 
async def profile_steps(client, message):
    user_id = message.from_user.id
    
    if user_id not in profile_states: 
        return
    
    if message.text and message.text.startswith('/'):
        return
    
    print(f"[DEBUG] profile_steps handler called for user {message.from_user.id}")
    
    profile_timeouts[user_id] = datetime.utcnow()
    step = profile_states[user_id]
    
    if not message.text and step in ["name", "age", "location"]:
        await message.reply_text("❌ **ᴘʟᴇᴀꜱᴇ ꜱᴇɴᴅ ᴏɴʟʏ ᴛᴇxᴛ ɪɴᴍᴜᴜᴛ ꜰᴏʀ ʏᴏᴜʀ ᴘʀᴏꜰɪʟᴇ ᴅᴇᴛᴀɪʟꜱ (ɴᴀᴍᴇ, ᴀɢᴇ, ʟᴏᴄᴀᴛɪᴏɴ).**")
        return

    text = message.text.strip()
    
    if step == "name":
        profile_data[user_id]["name"] = text
        profile_states[user_id] = "gender"
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("Male", callback_data="gender_male")],
            [InlineKeyboardButton("Female", callback_data="gender_female")],
            [InlineKeyboardButton("Shemale", callback_data="gender_shemale")]
        ])
        await message.reply_text("✅ **ɴᴀᴍᴇ ꜱᴀᴠᴇᴅ. ᴄʜᴏᴏꜱᴇ ɢᴇɴᴅᴇʀ:**", reply_markup=buttons)
    
    elif step == "age":
        if not text.isdigit() or not (10 <= int(text) <= 99):
            await message.reply_text("❌ **ᴇɴɴᴛᴇʀ ᴠᴀʟɪᴅ ᴀɢᴇ (10-99)**")
            return
        profile_data[user_id]["age"] = int(text)
        profile_states[user_id] = "location"
        await message.reply_text("✅ **ᴀɢᴇ ꜱᴀᴠᴇᴅ. ɴᴏᴡ ꜱᴇɴᴅ ʏᴏᴜʀ ʟᴏᴄᴀᴛɪᴏɴ (ᴄɪᴛʏ/ᴄᴏᴜɴᴛʀʏ):**")
    
    elif step == "location":
        profile_data[user_id]["location"] = text
        user = await db.get_user(user_id)
        profile = user.get("profile", {}) if user else {}
        profile.update(profile_data[user_id])
        
        await db.add_user(user_id, profile, user_type="user")
        
        # Cancel the profile timer — otherwise it fires later and tells a
        # user who is already chatting that their "profile expired".
        timer_task = profile_timers.pop(user_id, None)
        if timer_task:
            timer_task.cancel()

        profile_states.pop(user_id, None)
        profile_data.pop(user_id, None)
        profile_timeouts.pop(user_id, None)
        
        await message.reply_text("🎉 **ᴘʀᴏꜰɪʟᴇ ᴜᴘᴅᴀᴛᴇᴅ ꜱᴜᴄᴄᴇꜱꜰꜟʟʏ!**")
    
    return

@Client.on_message(filters.private & filters.command("myprofile"))
async def myprofile_cmd(client, message):
    user_id = message.from_user.id
    user = await db.get_user(user_id)
    profile = user.get("profile", {}) if user else {}
    if not profile or not profile.get("gender"):
        await message.reply_text("⚠️ **ʏᴏᴜ ʜᴀᴠᴇ ɴᴏᴛ ꜱᴇᴛ ᴘʀᴏꜰɪʟᴇ ʏᴇᴛ.**\\nUse /profile to create it")
        return
    caption = "👤 **ʏᴏᴜʀ ᴘʀᴏꜰɪʟᴇ**\n\n"
    caption += f"• **ɴᴀᴍᴇ:** {profile.get('name','')}\n"
    caption += f"• **ɢᴇɴᴅᴇʀ:** {profile.get('gender','')}\n"
    caption += f"• **ᴀɢᴇ:** {profile.get('age','')}\n"
    caption += f"• **ʟᴏᴄᴀᴛɪᴏɴ:** {profile.get('location','')}\n"
    await message.reply_text(caption, parse_mode=enums.ParseMode.HTML)

# ----------------- Cancel Search -----------------
@Client.on_message(filters.private & filters.command("cancel"))
async def cancel_search_cmd(client, message):
    """Allow users to cancel their partner search."""
    user_id = message.from_user.id
    
    if await cancel_search(user_id):
        await message.reply_text("❌ **ꜱᴇᴀʀᴄʜ ᴄᴀɴᴄᴇʟʟᴇᴅ!**\n\nதேடல் ரத்து செய்யப்பட்டது 🚫")
    else:
        await message.reply_text("⚠️ **ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ꜱᴇᴀʀᴄʜɪɴɢ ʀɪɢʜᴛ ɴᴏᴡ!**\n\nஇப்போது எந்த தேடலும் இல்லை 🤷\n\nஜோடியை தேட /search")

# ----------------- Search Partner -----------------
async def _search_reply(client, user_id, message, text):
    """Reply in the search flow: via the triggering message when available,
    otherwise directly to the user's chat (button-triggered searches).
    Returns the sent Message so the search animation can edit it."""
    return await _reply_or_send(client, user_id, text, message)

async def start_search(client: Client, user_id: int, message: Message = None):
    """Core partner search. Also used by /next and the connection buttons —
    so no dummy message object is ever needed. Multi-partner aware: a user
    with fewer than MAX_PARTNERS partners can search for an EXTRA partner
    without losing their current chats."""
    if user_id in search_flood and (datetime.utcnow() - search_flood[user_id]).total_seconds() < 3:
        print(f"[SEARCH] User {user_id} is spamming /search command. Ignoring.")
        return

    search_flood[user_id] = datetime.utcnow()

    async with waiting_lock:
        current_partners = get_partners(user_id)
        if len(current_partners) >= config.MAX_PARTNERS:
            await _search_reply(client, user_id, message,
                f"⚠️ **ʏᴏᴜ ᴀʀᴇ ᴀʟʀᴇᴀᴅʏ ᴄʜᴀᴛᴛɪɴɢ ᴡɪᴛʜ ᴛʜᴇ ᴍᴀxɪᴍᴜᴍ ᴏꜰ {config.MAX_PARTNERS} ᴘᴀʀᴛɴᴇʀꜱ!**\n\n"
                f"அதிகபட்ச {config.MAX_PARTNERS} ஜோடிகளுடன் ஏற்கனவே அரட்டையில் இருக்கிறீர்கள் 😅\n\n"
                "Use /end to leave first")
            return
        if user_id in waiting_users:
            await _search_reply(client, user_id, message,
                "⏳ **ʏᴏᴜ ᴀʀᴇ ᴀʟʀᴇᴀᴅʏ ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ᴀ ᴘᴀʀᴛɴᴇʀ...**\n\n"
                "ஏற்கனவே ஜோடியை தேடிக்கொண்டிருக்கிறோம்...\nகாத்திருங்கள் ⏳")
            return

        waiting_users.add(user_id)
        # Searching sticker (silently auto-deleted after 1 hour; removed
        # immediately when the user gets paired)
        try:
            stick = await client.send_sticker(user_id, SEARCH_STICKER_ID)
            search_stickers[user_id] = stick.id
            client.loop.create_task(schedule_deletion(client, user_id, [stick.id], delay=AUTO_DELETE_DELAY))
        except Exception:
            pass
        # Store the message object to edit it later
        if current_partners:
            search_msg = await _search_reply(client, user_id, message, "🔍 **ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ᴀɴ ᴇxᴛʀᴀ ᴘᴀʀᴛɴᴇʀ...**\n\nஅடுத்த பயனரை தேடுகிறோம்... 🔎")
        else:
            search_msg = await _search_reply(client, user_id, message, "🔍 **ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ᴀ ᴘᴀʀᴛɴᴇʀ...**\nஜோடியை தேடுகிறோம்... 🔎")

        # Start the timeout task
        asyncio.create_task(check_partner_wait(client, user_id, search_msg))
        asyncio.create_task(send_search_progress(client, user_id, search_msg))

        if len(waiting_users) > 1:
            user1_id = waiting_users.pop()
            user2_id = waiting_users.pop()

            try:
                # Delete the searching message
                try:
                    await search_msg.delete()
                except Exception:
                    pass

                set_partner(user1_id, user2_id)
                # The DB partner_id field only mirrors single-partner chats
                # (used for restart recovery). Multi-partner connections live
                # in memory only — stale DB values are cleared instead.
                if len(get_partners(user1_id)) == 1 and len(get_partners(user2_id)) == 1:
                    await db.set_partners_atomic(user1_id, user2_id)
                else:
                    await db.reset_partner(user1_id)
                    await db.reset_partner(user2_id)
                await db.update_status(user1_id, "chatting")
                await db.update_status(user2_id, "chatting")

                user_objects = await client.get_users([user1_id, user2_id])
                user1_obj, user2_obj = user_objects[0], user_objects[1]

                # Remove the "searching" stickers now that both users are paired
                for uid in (user1_id, user2_id):
                    sid = search_stickers.pop(uid, None)
                    if sid:
                        try:
                            await client.delete_messages(uid, [sid])
                        except Exception:
                            pass

                # Connection sticker: removed the moment the chat ends
                # (see disconnect_partner / end_all_chats) + 1-hour fallback.
                sticker1 = await client.send_sticker(user1_id, CONNECTION_STICKER_ID)
                sticker2 = await client.send_sticker(user2_id, CONNECTION_STICKER_ID)
                connection_stickers[user1_id] = sticker1.id
                connection_stickers[user2_id] = sticker2.id
                client.loop.create_task(schedule_deletion(client, user1_id, [sticker1.id], delay=AUTO_DELETE_DELAY))
                client.loop.create_task(schedule_deletion(client, user2_id, [sticker2.id], delay=AUTO_DELETE_DELAY))
                await asyncio.sleep(0.5)

                emojis = random.sample(REACTION_EMOJIS, 3)
                emoji_string = " ".join(emojis)

                user1_db = await db.get_user(user1_id)
                user2_db = await db.get_user(user2_id)
                profile1 = user1_db.get("profile", {})
                profile2 = user2_db.get("profile", {})

                partner2_name = profile2.get("name", "Not found")
                partner2_age = profile2.get("age", "Not found")
                partner2_gender = profile2.get("gender", "Not found")
                
                # --- CONNECTION BUTTONS ---
                buttons_user1 = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏭️ ɴᴇxᴛ", callback_data="menu_next"),
                     InlineKeyboardButton("🔌 ᴇɴᴅ", callback_data="menu_end")]
                ])

                text_for_user1 = (
                    f"{emoji_string}\n\n"
                    "🎉 **ᴄᴏɴɴɢʀᴀᴛᴜʟᴀᴛɪᴏɴꜱ! ʏᴏᴜ ᴀʀᴇ ᴄᴏɴɴᴇᴄᴛᴇᴅ ᴡɪᴛʜ ᴀ ᴘᴀʀᴛɴᴇʀ!**\n"
                    "🎊 **வாழ்த்துகள்! நீங்கள் இணைக்கப்பட்டுள்ளீர்கள்**\n\n"
                    "👤 **ᴘᴀʀᴛɴᴇʀ'ꜱ ᴅᴇᴛᴀɪʟꜱ:**\n"
                    f"• **ɴᴀᴍᴇ:** {partner2_name}\n"
                    f"• **ᴀɢᴇ:** {partner2_age}\n"
                    f"• **ɢᴇɴᴅᴇʀ:** {partner2_gender}\n\n"
                    "**ꜱᴀʏ ʜɪ ᴛᴏ ꜱᴛᴀʀᴛ ᴛʜᴇ ᴄᴏɴᴠᴇʀꜱᴀᴛɪᴏɴ!**\n💬 **அரட்டையை தொடங்க ஒரு வணக்கம் சொல்லுங்கள்!**"
                )
                
                partner1_name = profile1.get("name", "Not found")
                partner1_age = profile1.get("age", "Not found")
                partner1_gender = profile1.get("gender", "Not found")
                
                buttons_user2 = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏭️ ɴᴇxᴛ", callback_data="menu_next"),
                     InlineKeyboardButton("🔌 ᴇɴᴅ", callback_data="menu_end")]
                ])

                text_for_user2 = (
                    f"{emoji_string}\n\n"
                    "🎉 **ᴄᴏɴɢʀᴀᴛᴜʟᴀᴛɪᴏɴꜱ! ʏᴏᴜ ᴀʀᴇ ᴄᴏɴɴᴇᴄᴛᴇᴅ ᴡɪᴛʜ ᴀ ᴘᴀʀᴛɴᴇʀ!**\n"
                    "🎊 **வாழ்த்துகள்! நீங்கள் இணைக்கப்பட்டுள்ளீர்கள்**\n\n"
                    "👤 **ᴘᴀʀᴛɴᴇʀ'ꜱ ᴅᴇᴛᴀɪʟꜱ:**\n"
                    f"• **ɴᴀᴍᴇ:** {partner1_name}\n"
                    f"• **ᴀɢᴇ:** {partner1_age}\n"
                    f"• **ɢᴇɴᴅᴇʀ:** {partner1_gender}\n\n"
                    "**ꜱᴀʏ ʜɪ ᴛᴏ ꜱᴛᴀʀᴛ ᴛʜᴇ ᴄᴏɴɴᴠᴇʀꜱᴀᴛɪᴏɴ!**"
                )

                # Send messages and SAVE message IDs
                msg1 = await client.send_message(user1_id, text_for_user1, reply_markup=buttons_user1, parse_mode=enums.ParseMode.HTML)
                msg2 = await client.send_message(user2_id, text_for_user2, reply_markup=buttons_user2, parse_mode=enums.ParseMode.HTML)

                # --- SAVE CONNECTION MESSAGE IDs ---
                connection_messages[user1_id] = msg1.id
                connection_messages[user2_id] = msg2.id

                print(f"[SEARCH] Successfully paired {user1_id} with {user2_id}")

                def format_user_info(user):
                    username = f"@{user.username}" if user.username else "No Username"
                    return f"<a href='tg://user?id={user.id}'>{user.first_name}</a> ({username}) `[ID: {user.id}]`"

                log_text = (
                    f"🤝 **New Pairing**\n\n"
                    f"👤 **User 1:** {format_user_info(user1_obj)}\n"
                    f"👤 **User 2:** {format_user_info(user2_obj)}"
                )

                async def log_pairing():
                    try:
                        await client.send_message(config.LOG_USERS, log_text, parse_mode=enums.ParseMode.HTML)
                    except Exception as e:
                        print(f"[SEARCH] Failed to log pairing: {e}")
                
                client.loop.create_task(log_pairing())

            except UserIsBlocked:
                print(f"[SEARCH] User {user1_id} or {user2_id} has blocked the bot.")
                remove_partner(user1_id, user2_id)
                waiting_users.discard(user1_id)
                waiting_users.discard(user2_id)
                await db.reset_partners(user1_id, user2_id)
                await db.update_status(user1_id, "idle")
                await db.update_status(user2_id, "idle")

            except UserIsBot:
                print(f"[SEARCH] Tried to pair with a bot.")
                remove_partner(user1_id, user2_id)
                waiting_users.discard(user1_id)
                waiting_users.discard(user2_id)
                await db.reset_partners(user1_id, user2_id)

            except FloodWait as e:
                print(f"[SEARCH] FloodWait: {e.value}s. Waiting...")
                await asyncio.sleep(e.value)

            except Exception as e:
                print(f"[SEARCH] Error during pairing {user1_id} and {user2_id}: {e}")
                remove_partner(user1_id, user2_id)
                waiting_users.discard(user1_id)
                waiting_users.discard(user2_id)
                await db.reset_partners(user1_id, user2_id)
                try:
                    await client.send_message(user1_id, "❌ **ᴀɴ ᴇʀʀᴏʀ ᴏᴄᴄᴜᴍʀᴇᴅ. ᴘʟᴇᴀꜱᴇ ᴛʀʏ ꜱᴇᴀʀᴄʜɪɴɢ ᴀɢᴀɪɴ.**")
                except Exception: pass
                try:
                    await client.send_message(user2_id, "❌ **ᴀɴ ᴇʀʀᴏʀ ᴏᴄᴄᴜᴍʀᴇᴅ. ᴘʟᴇᴀꜱᴇ ᴛʀʏ ꜱᴇᴀʀᴄʜɪɴɢ ᴀɢᴇɴ.**")
                except Exception: pass

@Client.on_message(filters.command("search"))
async def search_command(client: Client, message: Message):
    user_id = message.from_user.id

    # Allow bot to trigger for buttons
    if message.from_user.is_bot:
        if len(message.command) > 1:
            user_id = int(message.command[1])
        else:
            return

    await start_search(client, user_id, message)

# ----------------- Callbacks for Connection Buttons (FIXED) -----------------
@Client.on_callback_query(filters.regex("^menu_next$"))
async def menu_next_cb(client, query):
    """Triggered from 'Next' button. Skips ALL current partners (multi-partner
    safe) and starts a fresh search via the shared start_search helper."""
    user_id = query.from_user.id

    partners = get_partners(user_id)
    if partners:
        await _log_disconnect_action(client, user_id, partners, "⏭️ **ᴘᴀʀᴛɴᴇʀ ꜱᴋɪᴘᴘᴇᴅ**")
        await end_all_chats(
            client, user_id,
            partner_note="👋 **Your partner has left the chat!**\n\nஉங்கள் ஜோடி அரட்டையை விட்டு வெளியேறினார் 🏃‍♂️\n\nUse /search — புதிய ஜோடியை தேட /search"
        )
        await client.send_message(user_id, "🔄 **ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ɴᴇxᴛ ᴘᴀʀᴛɴᴇʀ...**\n\nஅடுத்த பயனரை தேடுகிறோம்... 🔎")
        await query.answer()
        await start_search(client, user_id)
    else:
        await query.answer("You are not chatting with anyone.")
        await start_search(client, user_id)


@Client.on_callback_query(filters.regex("^menu_end$"))
async def menu_end_cb(client, query):
    """Triggered from 'End' button. Ends ALL chats of the user (multi-partner
    safe) and notifies every partner."""
    user_id = query.from_user.id

    partners = get_partners(user_id)
    if partners:
        await _log_disconnect_action(client, user_id, partners, "🔌 **ᴄʜᴀᴛ ᴇɴᴅᴇᴅ**")
        await end_all_chats(
            client, user_id,
            partner_note="👋 **Your partner has disconnected!**\n\nஉங்கள் ஜோடி தொடர்பை துண்டித்துக்கொண்டார் ✂️\n\nUse /search — புதிய ஜோடிக்கு /search"
        )
        await client.send_message(user_id, "✅ **You disconnected from the chat!**\n\nநீங்கள் அரட்டையை முடித்தீர்கள் 👋\n\nபுதிய ஜோடிக்கு /search")
        await query.answer()
    else:
        # FIX: 'message' is not defined in callbacks. Use client.send_message
        await query.answer("You are not connected to anyone.")
        await client.send_message(user_id, "⚠️ **You are not connected to anyone!**\nநீங்கள் இன்னும் இணைக்கப்படவில்லை 🤷‍♂️\nஜோடியை தேட /search")
        
# ----------------- Next / End -----------------
@Client.on_message(filters.private & filters.command("next"))
async def next_cmd(client, message):
    user_id = message.from_user.id
    partners = get_partners(user_id)
    if partners:
        await _log_disconnect_action(client, user_id, partners, "⏭️ **ᴘᴀʀᴛɴᴇʀ ꜱᴋɪᴘᴘᴇᴅ**")

        # Disconnect from ALL partners (multi-partner safe)
        await end_all_chats(client, user_id, partner_note="👋 **ʏᴏᴜʀ ᴘᴀʀᴛɴᴇʀ ʟᴇꜰᴛ!**\n\nஉங்கள் ஜோடி வெளியேறினார் 🏃‍♂️\n\nUse /search — புதிய ஜோடிக்கு /search")
        await client.send_message(user_id, "🔄 **ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ɴᴇxᴛ ᴍᴀʀᴛɴᴇʀ...**\nஅடுத்த பயனரை தேடுகிறோம்...")

    await start_search(client, user_id, message)

@Client.on_message(filters.private & filters.command("end"))
async def end_chat(client: Client, message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    partners = get_partners(user_id)

    if partners:
        await _log_disconnect_action(client, user_id, partners, "🔌 **ᴄʜᴀᴛ ᴇɴᴅᴇᴅ**")

        # Disconnect from ALL partners (multi-partner safe)
        await end_all_chats(client, user_id, partner_note="👋 **ʏᴏᴜʀ ᴘᴀʀᴛɴᴇʀ ᴅɪꜱᴄᴏɴɴᴇᴄᴛᴇᴅ!**\n\nஉங்கள் ஜோடி தொடர்பை துண்டித்துக்கொண்டார் ✂️\n\nUse /search — புதிய ஜோடிக்கு /search")
        await message.reply_text("✅ **ʏᴏᴜ ᴅɪꜱᴄᴏɴɴᴇᴄᴛᴇᴅ ꜰʀᴏᴍ ᴀʟʟ ᴄʜᴀᴛꜱ!**\n\nஎல்லா அரட்டைகளும் முடிந்தது 🏁\n\nபுதிய ஜோடிக்கு /search")
    else:
        waiting_users.discard(user_id)
        clear_partners(user_id)
        await db.update_status(user_id, "idle")
        await message.reply_text("⚠️ **ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴄᴏɴɴᴇᴄᴛᴇᴅ ᴛᴏ ᴀɴʏᴏɴᴇ!**\n\nநீங்கள் இன்னும் இணைக்கப்படவில்லை 🤷‍♂️\n\nஜோடியை தேட /search")

# ----------------- /cpic — Set Channel/Group Photo -----------------
# Reply "/cpic" to any photo in a channel/group → that photo becomes the
# chat's profile picture. Works for admins, bot-admins and anonymous admins
# (sender arrives as the group itself). The bot needs no admin rights of
# its own — the PHOTO change API only needs the bot to be in the chat.
@Client.on_message(filters.channel & filters.reply & filters.command("cpic"))
async def cpic_set_photo(client, message):
    # Channel posts (and anonymous-admin replies) arrive via filters.channel
    replied = message.reply_to_message
    if not replied or not replied.photo:
        await _reply_or_send(client, message.chat.id,
            "⚠️ **Reply to a photo with /cpic to set it as the chat picture.**", message)
        return

    chat_id = message.chat.id

    # Permission: admin / owner / anonymous admin / global bot admin
    allowed = False
    if message.from_user and message.from_user.id in config.ADMIN_IDS:
        allowed = True
    elif message.sender_chat and message.sender_chat.id == chat_id:
        allowed = True  # anonymous group admin
    elif message.from_user:
        try:
            member = await client.get_chat_member(chat_id, message.from_user.id)
            allowed = member.status in (
                enums.ChatMemberStatus.ADMINISTRATOR,
                enums.ChatMemberStatus.OWNER,
            )
        except Exception:
            allowed = False

    if not allowed:
        await _reply_or_send(client, chat_id,
            "❌ **Only chat admins can use /cpic.**", message)
        return

    # Bot must be able to change the photo — it needs admin rights itself,
    # so check its own privileges first and tell the user what is missing.
    try:
        me = await client.get_me()
        bot_member = await client.get_chat_member(chat_id, me.id)
        can_change = (
            bot_member.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER)
            and getattr(bot_member.privileges, "can_change_info", False)
        )
    except Exception:
        can_change = False

    if not can_change:
        await _reply_or_send(client, chat_id,
            "⚠️ **I need admin rights with 'Change Chat Info' permission to set the picture.**\n"
            "⚠️ புகைப்படம் மாற்ற — எனக்கு 'Change Chat Info' admin உரிமை வேண்டும்", message)
        return

    # Download the replied photo and set it as the chat photo
    import tempfile, os
    temp_dir = tempfile.mkdtemp(prefix="cpic_")
    try:
        file_path = await client.download_media(
            replied.photo.file_id,
            file_name=os.path.join(temp_dir, "photo.jpg")
        )
        if not file_path or not os.path.exists(file_path):
            raise RuntimeError("photo download failed")

        # raw API: set chat photo
        from pyrogram import raw
        peer = await client.resolve_peer(chat_id)
        photo = await client.save_file(file_path)
        await client.invoke(
            raw.functions.channels.EditPhoto(
                channel=peer,
                photo=raw.types.InputChatUploadedPhoto(
                    file=photo
                )
            )
        )
        await _reply_or_send(client, chat_id,
            "✅ **Chat picture updated!**\n"
            "✅ அரட்டை புகைப்படம் மாற்றப்பட்டது 📸", message)
    except Exception as e:
        print(f"[CPIC] failed: {e}")
        await _reply_or_send(client, chat_id,
            f"❌ **Could not update the picture: **`{e}`", message)
    finally:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)

# ----------------- Gpic — Set GROUP Profile Photo -----------------
# Reply "gpic" to any photo in a GROUP → that photo becomes the group's
# profile picture. Works for admins, bot-admins and anonymous admins.
# (Channel pictures use /cpic; groups use gpic.)
@Client.on_message(filters.group & filters.reply)
async def gpic_set_photo(client, message):
    replied = message.reply_to_message
    if not replied or not replied.photo:
        return
    if not message.text or message.text.strip().lower() != "gpic":
        return

    chat_id = message.chat.id

    # Permission: admin / owner / anonymous admin / global bot admin
    allowed = False
    if message.from_user and message.from_user.id in config.ADMIN_IDS:
        allowed = True
    elif message.sender_chat and message.sender_chat.id == chat_id:
        allowed = True  # anonymous group admin
    elif message.from_user:
        try:
            member = await client.get_chat_member(chat_id, message.from_user.id)
            allowed = member.status in (
                enums.ChatMemberStatus.ADMINISTRATOR,
                enums.ChatMemberStatus.OWNER,
            )
        except Exception:
            allowed = False

    if not allowed:
        try:
            await _reply_or_send(client, chat_id,
                "❌ **Only group admins can use gpic.**", message)
        except Exception:
            pass
        return

    # Bot needs admin rights with 'Change Chat Info' to set the photo
    try:
        me = await client.get_me()
        bot_member = await client.get_chat_member(chat_id, me.id)
        can_change = (
            bot_member.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER)
            and getattr(bot_member.privileges, "can_change_info", False)
        )
    except Exception:
        can_change = False

    if not can_change:
        try:
            await _reply_or_send(client, chat_id,
                "⚠️ **I need admin rights with 'Change Chat Info' permission to set the picture.**\n"
                "⚠️ புகைப்படம் மாற்ற — எனக்கு 'Change Chat Info' admin உரிமை வேண்டும்", message)
        except Exception:
            pass
        return

    import tempfile, os, shutil
    temp_dir = tempfile.mkdtemp(prefix="gpic_")
    try:
        file_path = await client.download_media(
            replied.photo.file_id,
            file_name=os.path.join(temp_dir, "photo.jpg")
        )
        if not file_path or not os.path.exists(file_path):
            raise RuntimeError("photo download failed")

        # raw API: set group photo
        from pyrogram import raw
        peer = await client.resolve_peer(chat_id)
        photo = await client.save_file(file_path)
        await client.invoke(
            raw.functions.channels.EditPhoto(
                channel=peer,
                photo=raw.types.InputChatUploadedPhoto(
                    file=photo
                )
            )
        )
        try:
            await _reply_or_send(client, chat_id,
                "✅ **Group picture updated!**\n"
                "✅ குழு புகைப்படம் மாற்றப்பட்டது 📸", message)
        except Exception:
            pass
    except Exception as e:
        print(f"[GPIC] failed: {e}")
        try:
            await _reply_or_send(client, chat_id,
                f"❌ **Could not update the picture:** `{e}`", message)
        except Exception:
            pass
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

# ----------------- Relay Messages & Media -----------------

@Client.on_message(filters.private, group=2)
async def relay_all(client: Client, message: Message):
    user_id = message.from_user.id

    if message.text and message.text.startswith('/'):
        return

    if user_id in profile_states:
        return

    # --- 1-hour media retention policy ---
    # ANY media the bot receives in private chat is silently deleted after
    # 1 hour — whether the user is connected, not connected, or blocked by
    # the personal-info policy. No notification is ever sent for deletion.
    if not message.text:
        client.loop.create_task(schedule_deletion(client, message.chat.id, [message.id], delay=AUTO_DELETE_DELAY))

    partner_ids = get_partners(user_id)
    if not partner_ids:
        # DB fallback (single-partner restart recovery): restore only if
        # BOTH sides still point at each other, so a stale DB value can
        # never route a message to the wrong person.
        user_db = await db.get_user(user_id)
        db_partner = user_db.get("partner_id") if user_db else None
        if db_partner:
            partner_user = await db.get_user(db_partner)
            if partner_user and partner_user.get("partner_id") == user_id:
                set_partner(user_id, db_partner)
                partner_ids = get_partners(user_id)
                # Session restored from DB: start the idle timer immediately
                # so the 30-minute auto-disconnect applies to it too.
                update_activity(user_id)
            else:
                await db.reset_partner(user_id)

    if not partner_ids:
        await _reply_or_send(client, user_id,
            "⚠️ **ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴄᴏɴɴᴇᴄᴛᴇᴅ ᴡɪᴛʜ ᴀ ᴘᴀʀᴛɴᴇʀ!**\n\n"
            "நீங்கள் இன்னும் இணைக்கப்படவில்லை 🤷\n\n"
            "ஜோடியை தேட /search",
            message
        )
        return

    # --- Personal information policy filter ---
    # Block the relay if the message (text or media caption) contains
    # a mobile number, user ID, link or @mention, and warn the sender.
    text_content = message.text or message.caption or ""
    if is_personal_info(text_content):
        print(f"[POLICY] Blocked personal info from {user_id} to {partner_ids}")
        await _reply_or_send(client, user_id, PERSONAL_INFO_WARNING, message)
        try:
            stick = await client.send_sticker(user_id, POLICY_STICKER_ID)
            client.loop.create_task(schedule_deletion(client, user_id, [stick.id], delay=AUTO_DELETE_DELAY))
        except Exception:
            pass
        return

    # --- Multi-partner relay ---
    # The message is delivered to EVERY partner of the user — and ONLY to
    # those partners: a partner of the user never receives messages meant
    # for someone else (no cross messages). Each delivery is independent,
    # so one failing partner never affects delivery to the others.
    dead_partners = []
    delivered = False

    for pid in sorted(partner_ids):
        try:
            relayed_message = await message.copy(chat_id=pid)
            delivered = True
            # Silent 1-hour auto-delete for the relayed copy.
            if not message.text:
                client.loop.create_task(schedule_deletion(client, pid, [relayed_message.id], delay=AUTO_DELETE_DELAY))
        except FloodWait as e:
            print(f"[relay_all] FloodWait: {e.value}s. Waiting...")
            await asyncio.sleep(e.value)
            try:
                relayed_message = await message.copy(chat_id=pid)
                delivered = True
                if not message.text:
                    client.loop.create_task(schedule_deletion(client, pid, [relayed_message.id], delay=AUTO_DELETE_DELAY))
            except Exception as e2:
                print(f"[relay_all] Relay to {pid} failed after FloodWait: {e2}")
                dead_partners.append(pid)
        except (UserIsBlocked, UserIsBot) as e:
            print(f"[relay_all] Partner {pid} unreachable ({type(e).__name__}). Removing this partner only.")
            dead_partners.append(pid)
        except Exception as e:
            print(f"[relay_all] Relay to {pid} failed: {e}")
            dead_partners.append(pid)

    # Drop only the partners that failed — the others keep chatting
    for pid in dead_partners:
        await disconnect_partner(
            client, user_id, pid,
            partner_note="⚠️ **ᴄᴏɴɴᴇᴄᴛɪᴏɴ ʟᴏꜱᴛ!**\n\nதொடர்பு துண்டிக்கப்பட்டது 📵\n\nUse /search — புதிய ஜோடிக்கு /search"
        )

    if dead_partners:
        remaining = len(get_partners(user_id))
        try:
            if remaining == 0:
                await client.send_message(user_id, "❌ **ʏᴏᴜʀ ᴘᴀʀᴛɴᴇʀ ᴅɪꜱᴄᴏɴɴᴇᴄᴛᴇᴅ!**\n\nஉங்கள் ஜோடி வெளியேறினார் 👋\n\nUse /search — புதிய ஜோடிக்கு /search")
                await db.update_status(user_id, "idle")
            else:
                await client.send_message(user_id, f"⚠️ **ᴏɴᴇ ᴘᴀʀᴛɴᴇʀ ᴅɪꜱᴄᴏɴɴᴇᴄᴛᴇᴅ!**\nஒரு ஜோடி வெளியேறினார் 👋\n✅ {remaining} ழᴘᴀʀᴛɴᴇʀ(ꜱ) இன்னும் அரட்டையில் இருக்கிறார்கள்")
        except Exception as e:
            print(f"[relay_all] Could not notify user about dropped partner: {e}")

    if not delivered and not get_partners(user_id):
        return

    async def add_reaction():
        try:
            random_emoji = random.choice(REACTION_EMOJIS)
            await message.react(random_emoji)
        except Exception:
            pass
    client.loop.create_task(add_reaction())
    update_activity(user_id)

    try:
        client.loop.create_task(log_message(client, user_id, message.from_user.first_name, message))
    except Exception as e:
        print(f"[relay_all] Logging failed: {e}")
