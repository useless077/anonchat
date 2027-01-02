import asyncio
from datetime import datetime
from pyrogram import Client, filters, enums, raw
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, Sticker
import config
from database.users import db
from utils import schedule_deletion

# Import necessary components
from plugins.partner import (
    search_command, 
    profile_states, 
    profile_data, 
    start_profile_timer
)
from plugins.ai import ai_enabled_groups

# ----------------- ADMIN WORKFLOW STATES -----------------
# Dictionaries to track admin actions
broadcast_states = {}   # {user_id: True}
ai_manage_states = {}   # {user_id: True}

# ----------------- Group Start Command -----------------

@Client.on_message(filters.group & filters.command("start"))
async def group_start_cmd(client, message):
    """Handle /start command in groups.

    Non-admin users spamming /start no longer flood the group: their
    /start command and the bot's notice are removed automatically
    (the notice lives just long enough to read the PM button)."""
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Start in PM", url=f"https://t.me/{config.BOT_USERNAME}?start=WelcomeMessage")]
    ])
    sent = await message.reply_text(
        "ʏᴏᴜ ᴄᴀɴɴᴏᴛ ꜱᴛᴀʀᴛ ᴍᴇ ɪɴ ᴀ ɢʀᴏᴜᴘ. ᴄʟɪᴄᴋ ʙᴇʟᴏᴡ ᴛᴏ ᴜꜱᴇ ᴍᴇ ɪɴ ᴘʀɪᴠᴀᴛᴇ ᴄʜᴀᴛ.",
        reply_markup=buttons
    )

    # Admins (incl. anonymous admins and global bot admins) keep the notice;
    # everyone else's /start cleans itself up.
    from utils import is_group_admin
    if not await is_group_admin(client, message):
        # Best effort: remove the user's /start command itself
        # (needs Delete Messages permission; silently skipped otherwise)
        try:
            await message.delete()
        except Exception:
            pass
        # The bot's own notice always deletes — 30 seconds is enough to
        # read it and tap the PM button.
        try:
            client.loop.create_task(schedule_deletion(client, message.chat.id, [sent.id], delay=30))
        except Exception:
            pass

# ----------------- Private Start Command -----------------

GIF_REQUEST_CAPTION = (
    "🎬 **Your GIF is here!**\n\n"
    "⚠️ Dear user, due to privacy policy this GIF will auto-delete in 10 min, "
    "so please store it somewhere in your **Saved Messages** 😊"
)


CHAT_GROUP_BUTTON = InlineKeyboardMarkup([
    [InlineKeyboardButton("💬 Join our chat group", url="https://t.me/Tamil_CouplesVc")]
])

async def _send_requested_gif(client, message, arg):
    """Deep link t.me/<bot>?start=gif_<id>: hand the requested library GIF
    to the user with the privacy caption; auto-deletes in 10 minutes."""
    try:
        gif_id = int(arg.split("gif_", 1)[1])
        gif_msg = await client.get_messages(config.LOG_CHANNEL, gif_id)
        if gif_msg and (gif_msg.animation or gif_msg.video):
            sent = await gif_msg.copy(
                chat_id=message.chat.id,
                caption=GIF_REQUEST_CAPTION,
                reply_markup=CHAT_GROUP_BUTTON
            )
            asyncio.create_task(
                schedule_deletion(
                    client, message.chat.id, [sent.id],
                    delay=config.GIF_USER_TTL
                )
            )
        else:
            await message.reply_text("⚠️ **This GIF is no longer available.** 😢")
    except ValueError:
        await message.reply_text("⚠️ **Invalid GIF link.**")
    except Exception as e:
        print(f"[GIF] delivery failed: {e}")
        await message.reply_text("⚠️ **This GIF is no longer available.** 😢")


async def _send_requested_sticker_pack(client, message, arg):
    """Send the user a clean sticker-pack link instead of flooding the DM."""
    pack_name = arg.split("sticker_", 1)[1] if "sticker_" in arg else ""
    if not pack_name:
        await message.reply_text("⚠️ Invalid sticker link.")
        return

    try:
        # Verify that the Telegram sticker pack still exists before sharing it.
        await client.get_sticker_set(pack_name)
        sticker_url = f"https://t.me/addstickers/{pack_name}"
        text = (
            "🎁 <b>Your sticker pack is ready!</b>\n\n"
            "Dear user, here is your personal sticker-pack link. ✨\n\n"
            f"🔗 <b><a href=\"{sticker_url}\">OPEN YOUR STICKER PACK</a></b>\n\n"
            "📌 <b>Keep this link safe</b> or add the stickers to your Telegram collection now.\n"
            "⏳ This message will be automatically removed in <b>10 minutes</b>, "
            "so save the link before it disappears.\n\n"
            "💬 Thanks for being with us!"
        )
        sent = await message.reply_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=CHAT_GROUP_BUTTON
        )
        asyncio.create_task(
            schedule_deletion(
                client, message.chat.id, [sent.id],
                delay=config.GIF_USER_TTL
            )
        )
        print(f"[STICKER] Sent pack link {pack_name} to {message.from_user.id}")
    except Exception as e:
        print(f"[STICKER] link delivery failed for {pack_name}: {type(e).__name__}: {e}")
        await message.reply_text("⚠️ This sticker pack is no longer available.")


@Client.on_message(filters.private & filters.command("start"))
async def start_cmd(client, message):
    """UNIFIED START COMMAND with Profile Check."""
    user_id = message.from_user.id
    first_name = message.from_user.first_name or "Unknown"
    
    # 1. Check if user exists in DB
    user = await db.get_user(user_id)
    is_new_user = False

    if not user:  
        await db.add_user(user_id, {
            "name": "",
            "gender": "",
            "age": None,
            "location": "",
            "dp": None
        }, user_type="user")
        is_new_user = True
        user = await db.get_user(user_id) 

        # Log new user
        try:
            username = f"@{message.from_user.username}" if message.from_user.username else "No Username"
            log_text = (
                f"🆕 **New User Joined**\n\n"
                f"👤 **User:** <a href='tg://user?id={user_id}'>{first_name}</a>\n"
                f"🆔 **User ID:** `{user_id}`\n"
                f"📝 **Username:** {username}"
            )
            await client.send_message(
                config.LOG_CHANNEL,
                log_text,
                parse_mode=enums.ParseMode.HTML
            )
        except Exception as e:
            print(f"[LOG ERROR] Could not send to log channel: {e}")

    # 2. Check profile
    profile = user.get("profile", {})
    has_profile = bool(profile and profile.get("name"))

    # 3. Handle Start Arguments
    if len(message.command) > 1:
        arg = message.command[1]

        # Media deep links are handled before the profile welcome flow.
        if arg.startswith("gif_"):
            await _send_requested_gif(client, message, arg)
            return
        if arg.startswith("sticker_"):
            await _send_requested_sticker_pack(client, message, arg)
            return

        if arg == "WelcomeMessage":
            welcome_extra = "ᴛʜᴀɴᴋꜱ ꜰᴏʀ ꜱᴛᴀʀᴛɪɴɢ ʜᴇʀᴇ!\n"
        else:
            welcome_extra = ""
    else:
        welcome_extra = ""

    # 4. Build Response
    if not has_profile:
        text = (
            f"👋 **ʜᴇʟʟᴏ {first_name}!**\n\n"
            f"{welcome_extra}"
            "ᴛᴏ ꜱᴛᴀʀᴛ ᴜꜱɪɴɢ ᴛʜᴇ ʙᴏᴛ, ʏᴏᴜ ɴᴇᴇᴅ ᴛᴏ ꜱᴇᴛᴜᴘ ʏᴏᴜʀ ᴘʀᴏꜰɪʟᴇ ꜰɪʀꜱᴛ.\n"
            "ᴛʜɪꜱ ʜᴇʟᴘꜱ ᴜꜱ ꜰɪɴᴅ ʏᴏᴜ ᴀ ᴍᴀᴛᴄʜ ʙᴀꜱᴇᴅ ᴏɴ ʏᴏᴜʀ ᴅᴇᴛᴀɪʟꜱ."
        )
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ ᴄʀᴇᴀᴛᴇ ᴘʀᴏꜰɪʟᴇ", callback_data="create_profile_flow")]
        ])
        await message.reply_photo(
            photo="https://graph.org/file/c3be33fb5c2a81a835292-2c39b4021db14d2a69.jpg",
            caption=text,
            reply_markup=buttons,
            parse_mode=enums.ParseMode.HTML
        )
    else:
        name = profile.get('name', 'User')
        text = (
            f"ʜᴇʏ **{name}**! 🧚‍♀️\n\n"
            f"{welcome_extra}"
            "🔥 **ᴀɴᴏɴʏᴍᴏᴜꜱ ᴄʜᴀᴛ + ᴀɪ ʙᴏᴛ**\n\n"
            "எதைச் செய்யலாம்?\n"
            "• 🔍 புதிய பங்காளியைத் தேடு\n"
            "• 👤 உங்கள் பிரொஃபைலைப் பார்\n"
            "• 🤖 AI உடன் பேசு\n\n"
            "ᴡʜᴀᴛ ᴡᴏᴜʟᴅ ʏᴏᴜ ʟɪᴋᴇ ᴛᴏ ᴅᴏ ᴛᴏᴅᴀʏ? 🤗"
        )
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 ꜱᴇᴀʀᴄʜ ᴘᴀʀᴛɴᴇʀ", callback_data="menu_search"),
             InlineKeyboardButton("👤 ᴍʏ ᴘʀᴏꜰɪʟᴇ", callback_data="menu_profile")],
            [InlineKeyboardButton("📢 ᴄʜᴀɴɴᴇʟ", url="https://t.me/venuma"),
             InlineKeyboardButton("💬 XTamil Chat", url="https://t.me/xtamilchat")],
            [InlineKeyboardButton("➕ ᴀᴅᴅ ᴛᴏ ɢʀᴏᴜᴘ", url=f"https://t.me/{config.BOT_USERNAME}?startgroup=true")],
            [InlineKeyboardButton("📜 ʜᴇʟᴘ", callback_data="menu_help")]
        ])
        await message.reply_photo(
            photo="https://graph.org/file/c3be33fb5c2a81a835292-2c39b4021db14d2a69.jpg",
            caption=text,
            reply_markup=buttons,
            parse_mode=enums.ParseMode.HTML
        )

# ----------------- Callback Handlers -----------------

@Client.on_callback_query(filters.regex("^create_profile_flow$"))
async def create_profile_cb(client, query):
    user_id = query.from_user.id
    await query.message.delete()
    
    profile_states[user_id] = "name"
    profile_data[user_id] = {}

    async def send_timeout(msg):
        await client.send_message(user_id, msg)

    await start_profile_timer(user_id, send_timeout)
    await client.send_message(user_id, "✏️ **sᴇɴᴅ ʏᴏᴜʀ ꜰᴜʟʟ ɴᴀᴍᴇ:**")

@Client.on_callback_query(filters.regex("^menu_search$"))
async def menu_search_cb(client, query):
    # query.message can be None (inaccessible/old message) — deleting it
    # then crashed with 'NoneType' object has no attribute 'id'
    if query.message is not None:
        try:
            await query.message.delete()
        except Exception:
            pass
    await client.send_message(
        query.from_user.id,
        "🔍 **To find your partner use /search command**\n"
        "ஜோடியை தேட /search"
    )

@Client.on_callback_query(filters.regex("^menu_profile$"))
async def menu_profile_cb(client, query):
    user_id = query.from_user.id
    user = await db.get_user(user_id)
    profile = user.get("profile", {}) if user else {}
    
    if not profile or not profile.get("name"):
        await query.answer("⚠️ Profile not found. Please create one.")
        return

    caption = (
        "✅ **You are already setted the profile**\n\n"
        f"**Name:** {profile.get('name','')}\n"
        f"**Age:** {profile.get('age','')}\n"
        f"**Location:** {profile.get('location','')}\n\n"
        "If you want to update your profile, click below."
    )
    
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm", callback_data="back_to_start")],
        [InlineKeyboardButton("✏️ Update Profile", callback_data="create_profile_flow")]
    ])
    
    try:
        await query.message.edit_caption(caption, reply_markup=buttons)
        await query.answer()
    except Exception as e:
        # MESSAGE_NOT_MODIFIED just means the content is unchanged — not an error
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            print(f"[START] Error editing profile: {e}")

@Client.on_callback_query(filters.regex("^menu_help$"))
async def menu_help_cb(client, query):
    help_text = (
        "📚 **BOT GUIDE & COMMANDS**\n\n"
        "👤 **PROFILE**\n"
        "• /profile — Create or update your profile\n"
        "• /myprofile — View your saved profile\n\n"
        "🛡️ **GROUP ADMIN COMMANDS**\n"
        "• /ai on | /ai off — Enable or disable AI (bot owner only)\n"
        "• /spam on | /spam off — Toggle Spam Guard\n"
        "• /autodelete on | /autodelete off — Toggle media cleanup\n"
        "• /gpic — Reply to a photo to set the group photo\n"
        "• /ban — Reply to a user to ban them\n"
        "• /unban USER_ID — Unban a user from this group\n\n"
        "ℹ️ Bot-owner commands are available only to configured bot admins.\n"
        "⚙️ Use the buttons below for Bot Status, Admin Commands and Admin Panel."
    )

    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Bot Status", callback_data="bot_status")],
        [InlineKeyboardButton("🔐 Admin Commands", callback_data="admin_commands")],
        [InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")],
        [InlineKeyboardButton("🔙 Back", callback_data="back_to_start")]
    ])

    try:
        await query.message.edit_caption(help_text, reply_markup=buttons, parse_mode=enums.ParseMode.MARKDOWN)
        await query.answer()
    except Exception as e:
        print(f"[START] Error editing help: {e}")

@Client.on_callback_query(filters.regex("^admin_commands$"))
async def admin_commands_cb(client, query):
    if query.from_user.id not in config.ADMIN_IDS:
        await query.answer("❌ Bot admins only!", show_alert=True)
        return

    commands_text = (
        "🔐 **BOT ADMIN COMMANDS**\n\n"
        "• /broadcast Your message — Send a broadcast\n"
        "• /status — View bot statistics\n"
        "• /index https://t.me/channel/123 — Index channel media\n"
        "• /stop — Stop the current indexing task\n"
        "• /fstatus — View forwarder progress\n"
        "• /insta_login — Generate Instagram login link\n"
        "• /import_session <sessionid> — Import Instagram session\n"
        "• /insta_post — Publish replied photo/video\n"
        "• /insta_reel — Publish replied video as a Reel\n"
        "• /insta_photo — Publish replied image(s)\n"
        "• /repack new_pack_name New Title — Clone a sticker pack\n"
        "• /gban USER_ID — Bot-admin global ban in tracked groups/channels\n"
        "• /ungban USER_ID — Remove global ban from tracked groups/channels\n\n"
        "🔒 This section is visible to configured bot admins only."
    )
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 Back to Help", callback_data="menu_help")]
    ])
    await query.message.edit_caption(commands_text, reply_markup=buttons, parse_mode=enums.ParseMode.MARKDOWN)
    await query.answer()

@Client.on_callback_query(filters.regex("^bot_status$"))
async def bot_status_cb(client, query):
    try:
        total_users = await db.get_total_users()
        active_chats = await db.get_active_chats()
        ai_groups = len(ai_enabled_groups)
        total_groups = await db.get_total_groups()
        
        status_text = (
            f"🤖 **ʙᴏᴛ ꜱᴛᴀᴛᴜꜱ**\n\n"
            f"👥 **ᴛᴏᴛᴀʟ ᴜꜱᴇʀꜱ:** `{total_users}`\n"
            f"💬 **ᴀᴄᴛɪᴠᴇ ᴄʜᴀᴛꜱ:** `{active_chats}`\n"
            f"🤖 **ᴀɪ ᴇɴᴀʙʟᴇᴅ ɢʀᴏᴜᴘꜱ:** `{ai_groups}`\n"
            f"🌐 **ᴛᴏᴛᴀʟ ɢʀᴏᴜᴘꜱ:** `{total_groups}`\n\n"
            f"⚡ **ʙᴏᴛ ꜱᴛᴀᴛᴜꜱ:** `ᴏɴʟɪɴᴇ`"
        )
        
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 ʙᴀᴄᴋ", callback_data="menu_help")]
        ])
        await query.message.edit_caption(status_text, reply_markup=buttons, parse_mode=enums.ParseMode.MARKDOWN)
        await query.answer()

    except Exception as e:
        print(f"[BOT_STATUS_CB] Error: {e}")
        await query.message.reply_text("ꜱᴏʀʀʏ, ᴄᴏᴜʟᴅɴ'ᴛ ꜰᴇᴛᴄʜ ꜱᴛᴀᴛᴜꜱ ʀɪɢʜᴛ ɴᴏᴡ.")

# ----------------- ADMIN PANEL HANDLERS -----------------

@Client.on_callback_query(filters.regex("^admin_panel$"))
async def admin_panel_cb(client, query):
    """Interactive Admin Panel."""
    user_id = query.from_user.id
    chat_id = query.message.chat.id

    # Only configured bot admins can open the bot control panel.
    if user_id not in config.ADMIN_IDS:
        await query.answer("❌ Bot admins only!", show_alert=True)
        return

    text = (
        "⚙️ **ADMIN CONTROL PANEL**\n\n"
        "Select an action below to manage the bot."
    )

    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Broadcast", callback_data="admin_broadcast")],
        [InlineKeyboardButton("🤖 Manage AI", callback_data="admin_ai")],
        [InlineKeyboardButton("📊 Bot Status", callback_data="bot_status")],
        [InlineKeyboardButton("🔙 Back to Help", callback_data="menu_help")]
    ])

    try:
        await query.message.edit_caption(text, reply_markup=buttons, parse_mode=enums.ParseMode.MARKDOWN)
        await query.answer()
    except Exception as e:
        print(f"[ADMIN_PANEL] Error: {e}")

# --- BROADCAST WORKFLOW ---
@Client.on_callback_query(filters.regex("^admin_broadcast$"))
async def admin_broadcast_cb(client, query):
    """Step 1: Ask for broadcast message."""
    user_id = query.from_user.id
    if user_id not in config.ADMIN_IDS:
        await query.answer("❌ Bot admins only!", show_alert=True)
        return
    
    text = (
        "📢 **Broadcast Mode**\n\n"
        "Please send the message (Text, Photo or Video) you want to broadcast to all users.\n"
        "Type /cancel to exit."
    )
    
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")]
    ])
    
    await query.message.edit_caption(text, reply_markup=buttons)
    broadcast_states[user_id] = True
    await query.answer()

# --- AI MANAGEMENT WORKFLOW ---
@Client.on_callback_query(filters.regex("^admin_ai$"))
async def admin_ai_cb(client, query):
    """Step 1: Ask for Group ID."""
    user_id = query.from_user.id
    if user_id not in config.ADMIN_IDS:
        await query.answer("❌ Bot admins only!", show_alert=True)
        return
    text = (
        "🤖 **Manage AI**\n\n"
        "Send the **Group ID** where you want to Toggle AI.\n\n"
        "Example: `-1001234567890`\n\n"
        "Type /cancel to exit."
    )
    
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 Cancel", callback_data="admin_panel")]
    ])
    
    await query.message.edit_caption(text, reply_markup=buttons)
    ai_manage_states[user_id] = True
    await query.answer()

# ----------------- ADMIN MESSAGE HANDLERS -----------------

@Client.on_callback_query(filters.regex("^back_to_start$"))
async def back_to_start_cb(client, query):
    """Handles the 'Back' button."""
    user_id = query.from_user.id
    user = await db.get_user(user_id)
    profile = user.get("profile", {}) if user else {}
    has_profile = bool(profile and profile.get("name"))

    if not has_profile:
        text = (
            f"👋 **ʜᴇʟʟᴏ!**\n\n"
            "ᴛᴏ ꜱᴛᴀʀᴛ ᴜꜱɪɴɢ ᴛʜᴇ ʙᴏᴛ, ʏᴏᴜ ɴᴇᴇᴅ ᴛᴏ ꜱᴇᴛᴜᴘ ʏᴏᴜʀ ᴘʀᴏꜰɪʟᴇ ꜰɪʀꜱᴛ."
        )
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ ᴄʀᴇᴀᴛᴇ ᴘʀᴏꜰɪʟᴇ", callback_data="create_profile_flow")]
        ])
    else:
        name = profile.get('name', 'User')
        text = (
            f"ʜᴇʏ **{name}**! 🧚‍♀\n\n"
            "ɪ ᴀᴍ ᴀ ᴘᴏᴡᴇʀꜰᴜʟ ᴀɪ ᴀɴᴅ ᴀɴᴏɴʏᴍᴏᴜꜱ ᴄʜᴀᴛ ʙᴏᴛ."
        )
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 ꜱᴇᴀʀᴄʜ ᴘᴀʀᴛɴᴇʀ", callback_data="menu_search")],
            [InlineKeyboardButton("👤 ᴍʏ ᴘʀᴏꜰɪʟᴇ", callback_data="menu_profile")],
            [InlineKeyboardButton("StickersTamil", url="https://t.me/StickersTamil"), InlineKeyboardButton("XTamil Chat", url="https://t.me/xtamilchat")],
            [InlineKeyboardButton("➕ ᴀᴅᴅ ᴛᴏ ɢʀᴏᴜᴘ", url=f"https://t.me/{config.BOT_USERNAME}?startgroup=true")],
            [InlineKeyboardButton("📜 ʜᴇʟᴘ", callback_data="menu_help")]
        ])

    try:
        await query.message.edit_caption(text, reply_markup=buttons, parse_mode=enums.ParseMode.HTML)
        await query.answer()
    except Exception as e:
        # MESSAGE_NOT_MODIFIED just means the content is unchanged — not an error
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            print(f"[BACK_BTN] Error: {e}")

# ----------------- Group Added Handler -----------------

# ----------------- Group Added Handler -----------------

@Client.on_message(filters.group & filters.new_chat_members)
async def new_group(client, message):
    """Handle when bot is added to a new group"""
    bot_id = (await client.get_me()).id
    
    for member in message.new_chat_members:
        if member.id == bot_id:
            
            # --- NEW: PERMISSION CHECK ---
            try:
                # Fetch the bot's current status in the group to check permissions
                bot_member = await client.get_chat_member(message.chat.id, bot_id)
                
                # Check for required permissions
                can_invite = bot_member.can_invite_users
                can_delete = bot_member.can_delete_messages
                
                # If bot is not an admin OR lacks specific permissions
                if not (can_invite and can_delete):
                    
                    error_text = (
                        "🚫 **Peeb Peeb!** 🚫\n\n"
                        "I don't have the necessary permissions to work correctly, hence I will leave this group.\n\n"
                        "**If you need to add me, please make me Admin and give me these permissions:**\n"
                        "1. ✅ **Invite Users**\n"
                        "2. ✅ **Delete Messages**"
                    )
                    
                    buttons = InlineKeyboardMarkup([
                        [InlineKeyboardButton("🆘 Contact Support", url="https://t.me/xTamilGroup")]
                    ])
                    
                    # Send the error message
                    await message.reply_text(error_text, reply_markup=buttons, parse_mode=enums.ParseMode.MARKDOWN)
                    
                    # Wait 2 seconds to ensure the message sends before leaving
                    await asyncio.sleep(2)
                    
                    # Leave the group
                    await client.leave_chat(message.chat.id)
                    return # Stop execution here

            except Exception as e:
                print(f"[PERMISSION_CHECK] Error: {e}")
                # If we can't check permissions, we'll proceed (or you can choose to leave to be safe)

            # --- EXISTING LOGIC (Runs only if permissions are OK) ---
            
            await db.add_user(message.chat.id, {"title": message.chat.title}, user_type="group")

            try:
                chat = message.chat
                log_text = (
                    f"🆕 **Bot Added to New Group**\n\n"
                    f"📝 **Group Name:** {chat.title}\n"
                    f"🆔 **Group ID:** `{chat.id}`\n"
                    f"👤 **Added by:** <a href='tg://user?id={message.from_user.id}'>{message.from_user.first_name}</a>\n"
                    f"🆔 **User ID:** `{message.from_user.id}`"
                )
                
                await client.send_message(
                    config.LOG_CHANNEL,
                    log_text,
                    parse_mode=enums.ParseMode.HTML
                )
                
                welcome_msg = (
                    "👋 **ᴛʜᴀɴᴋ ʏᴏᴜ ꜰᴏʀ ᴀᴅᴅɪɴɢ ᴍᴇ ᴛᴏ ᴛʜɪꜱ ɢʀᴏᴜᴘ!**\n\n"
                    "🤖 **ɪ'ᴍ ᴀ ᴘᴏᴡᴇʀꜰᴜʟ ᴀɪ ᴄʜᴀᴛ ʙᴏᴛ ᴛʜᴀᴛ ᴄᴀɴ ᴀɴꜱᴡᴇʀ ʏᴏᴜʀ Qᴜᴇꜱᴛɪᴏɴꜱ ᴀɴᴅ ʜᴀᴠᴇ ᴄᴏɴᴠᴇʀꜱᴀᴛɪᴏɴꜱ ᴡɪᴛʜ ʏᴏᴜ.**\n\n"
                    "📋 **ᴄᴏᴍᴍᴀɴᴅꜱ:**\n"
                    "• `/ai on` - ᴇɴᴀʙʟᴇ ᴀɪ ɪɴ ᴛʜɪꜱ ɢʀᴏᴜᴘ (ᴀᴅᴍɪɴꜱ ᴏɴʟʏ)\n"
                    "• `/ai off` - ᴅɪꜱᴀʙʟᴇ ᴀɪ ɪɴ ᴛʜɪꜱ ɢʀᴏᴜᴘ (ᴀᴅᴍɪɴꜱ ᴏɴʟʏ)\n\n"
                    "💡 **ʜᴏᴡ ᴛᴏ ᴜꜱᴇ:**\n"
                    "1. ᴇɴᴀʙʟᴇ ᴀɪ ᴡɪᴛʜ `/ai on`\n"
                    "2. ᴍᴇɴᴛɪᴏɴ ᴍᴇ ᴏʀ ʀᴇᴘʟʏ ᴛᴏ ᴍʏ ᴍᴇꜱꜱᴀɢᴇꜱ\n"
                    "3. ɪ'ʟʟ ʀᴇꜱᴘᴏɴᴅ ᴡɪᴛʜ ɪɴᴛᴇʟʟɪɢᴇɴᴛ ᴀɴꜱᴡᴇʀꜱ!"
                )
                await message.reply_text(welcome_msg, parse_mode=enums.ParseMode.HTML)
            except Exception as e:
                print(f"[GROUP_ADDED] Error: {e}")
            break
