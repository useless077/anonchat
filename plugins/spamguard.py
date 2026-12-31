# plugins/spamguard.py
"""
🛡️ SPAM GUARD — Production anti-spam for groups.

/spam on | /spam off  → group admins (anonymous admins supported)

When ON, deletes:
  • Any kind of link — plain URLs, t.me links, bare domains (google.com),
    hidden inline links ([text](url) entities) and inline URL buttons
  • Forwarded bot messages
  • Forwarded channel messages / posts sent as a channel
  • Overly long messages (300+ chars)

Allowed:
  • Plain @username mentions
  • Group admins (incl. anonymous admins), global bot admins,
    this bot and other admin-approved bots

Every deletion is logged to LOG_CHANNEL via a dedicated log function
that also copies the exact deleted message, so admins can always see
exactly what was posted.
"""

import re
import html
from typing import Optional

from pyrogram import Client, filters, enums
from pyrogram.types import Message, InlineKeyboardMarkup
from config import ADMIN_IDS, LOG_CHANNEL
from database.users import db
from utils import is_group_admin

# ==========================================================
# 🧠 STATE
# ==========================================================

spamguard_enabled_chats = set()

# Telegram's anonymous-admin service account id
ANON_ADMIN_ID = 1087968824


async def load_spamguard_state():
    """Loads all spam-guard-enabled groups from the database (called on startup)."""
    global spamguard_enabled_chats
    try:
        all_enabled = await db.get_all_spamguard_enabled_chats()
        if all_enabled:
            spamguard_enabled_chats = set(all_enabled)
        print(f"[SPAMGUARD] Loaded {len(spamguard_enabled_chats)} spam-guarded groups from DB.")
    except Exception as e:
        print(f"[SPAMGUARD] Error loading state: {e}")


# ==========================================================
# 🔍 LINK / SPAM DETECTION
# ==========================================================

# Explicit URLs + telegram links (protocol not required for t.me)
URL_REGEX = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|(?:t\.me|telegram\.(?:me|dog)|tx\.me)/\S*"
    r"|tg://\S+",
    re.IGNORECASE,
)

# Bare domains like google.com / spamlink.xyz / xyz.desi
# (case-insensitive, same as Telegram's own link detection)
BARE_DOMAIN_REGEX = re.compile(
    r"(?<!\w)"
    r"(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|net|org|in|xyz|link|io|me|tv|cc|co|uk|us|eu|app|dev|site|"
    r"online|store|live|top|club|info|biz|rest|shop|today|click|zone|"
    r"cyou|buzz|wiki|tech|news|video|movie|watch|moe|pw|ws|page|icu|"
    r"vip|pro|fit|art|sbs|desi|xxx|porn|sex))"
    r"(?![\w-])",
    re.IGNORECASE,
)

# Invisible characters spammers use to break link detection
INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)

MAX_TEXT_LENGTH = 300  # existing anti-spam rule, kept


def _clean_text(text: str) -> str:
    """Strip invisible/zero-width characters used to obfuscate links."""
    return text.translate(INVISIBLE_CHARS) if text else text


def _has_link_entities(message: Message) -> bool:
    """True if the message contains a visible URL or a hidden inline link entity.
    Plain @username mentions (type MENTION) are NOT links and stay allowed."""
    link_types = (enums.MessageEntityType.URL, enums.MessageEntityType.TEXT_LINK)
    for entity in (message.entities or []) + (message.caption_entities or []):
        if entity and entity.type in link_types:
            return True
    return False


def _has_url_buttons(message: Message) -> bool:
    """True if the message carries inline keyboard buttons with URLs
    (typical for inline-bot spam posts). Normal users can't send buttons."""
    markup = message.reply_markup
    if isinstance(markup, InlineKeyboardMarkup):
        for row in markup.inline_keyboard:
            for button in row:
                if button and button.url:
                    return True
    return False


def detect_spam_reason(message: Message) -> Optional[str]:
    """Returns the spam reason for this message, or None if it is clean.
    NOTE: admin/bot exemptions are handled by the caller."""
    # --- Forwarded bot messages (people forward bot replies/ads) ---
    if message.forward_from and message.forward_from.is_bot:
        return "Forwarded Bot Message"

    # --- Forwarded from a channel ---
    if message.forward_from_chat:
        return "Forwarded Channel Message"

    # --- Posted on behalf of another chat/channel (anonymous admins
    #     are exempted earlier, so anything left here is a channel post) ---
    if message.sender_chat and message.sender_chat.id != message.chat.id:
        return "Sent as Channel"

    # --- Inline URL buttons (inline-bot spam) ---
    if _has_url_buttons(message):
        return "Inline Button Link"

    # --- Hidden inline links / URL entities ([text](url)) ---
    if _has_link_entities(message):
        return "Hidden/Inline Link"

    # --- Any kind of link in text/caption ---
    text = _clean_text(message.text or message.caption or "")
    if text:
        if URL_REGEX.search(text):
            return "Link in Message"
        if BARE_DOMAIN_REGEX.search(text):
            return "Link in Message"

        # --- Too long spam text ---
        if len(text) > MAX_TEXT_LENGTH:
            return "Too Long Message"

    return None


def _describe_content(message: Message) -> str:
    for attr, label in [
        ("text", "Text"), ("photo", "Photo"), ("video", "Video"),
        ("video_note", "Video Note"), ("animation", "GIF"),
        ("sticker", "Sticker"), ("voice", "Voice"), ("audio", "Audio"),
        ("document", "Document"), ("location", "Location"),
        ("contact", "Contact"), ("poll", "Poll"), ("dice", "Dice"),
        ("game", "Game"),
    ]:
        if getattr(message, attr, None):
            return label
    return "Other"


def _chat_link(chat) -> str:
    """Best-effort clickable link for a group chat (no invite-link export needed)."""
    try:
        if chat.username:
            return f"https://t.me/{chat.username}"
        cid = str(chat.id)
        if cid.startswith("-100"):
            return f"https://t.me/c/{cid[4:]}"
    except Exception:
        pass
    return f"tg://user?id={chat.id}"


# ==========================================================
# 📝 SPAM LOGGER (SEPARATE FUNCTION — full clarity in logs)
# ==========================================================

async def _log_spam_action(client: Client, message: Message, reason: str, action_status: str):
    """Dedicated logger: sends full spam details + an EXACT COPY of the
    deleted message to LOG_CHANNEL, so it's always clear what was posted."""

    try:
        user = message.from_user
        chat = message.chat

        # ---- Who sent it ----
        if user:
            name = html.escape(user.first_name or "User")
            who = f"<a href='tg://user?id={user.id}'>{name}</a>"
            uid = user.id
        elif message.sender_chat:
            who = f"📢 {html.escape(message.sender_chat.title or 'Channel')}"
            uid = message.sender_chat.id
        else:
            who, uid = "Unknown", 0

        # ---- Exact content snapshot (escaped, safe in HTML parse mode) ----
        raw_text = _clean_text(message.text or message.caption or "")
        snippet = html.escape(raw_text[:300])

        log_text = (
            f"🚫 <b>Spam Guard — Message Deleted</b>\n\n"
            f"👤 User: {who}\n"
            f"🆔 <code>{uid}</code>\n"
            f"💬 Group: {html.escape(chat.title or 'Unknown')}\n"
            f"🔗 Chat: {_chat_link(chat)}\n"
            f"🧾 Content: {_describe_content(message)}\n"
            f"⚠️ Reason: <b>{html.escape(reason)}</b>\n"
            f"⚙️ Action: {action_status}\n"
        )
        if snippet:
            log_text += f"📝 Text: <code>{snippet}</code>\n"

        await client.send_message(
            LOG_CHANNEL,
            log_text,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )

        # ---- EXACT COPY of the deleted message (media + full text) ----
        # This is what makes the logs fully clear: admins see precisely
        # what the user posted, not just a truncated snippet.
        try:
            await message.copy(LOG_CHANNEL)
        except Exception as copy_error:
            print(f"[SPAMGUARD] Could not copy message to logs: {copy_error}")

    except Exception as e:
        print(f"[SPAMGUARD LOG ERROR] {e}")


# ==========================================================
# 🛡️ /spam COMMAND (GROUP ADMINS + ANONYMOUS ADMINS)
# ==========================================================

@Client.on_message(filters.command("spam") & filters.group)
async def spam_toggle(client: Client, message: Message):

    # Admin check — supports anonymous admins and global bot admins
    if not await is_group_admin(client, message):
        return await message.reply("❌ Only group admins can use this command.")

    # Bot permission check
    try:
        bot_member = await client.get_chat_member(message.chat.id, client.me.id)
        if not bot_member.privileges or not getattr(bot_member.privileges, "can_delete_messages", False):
            return await message.reply("⚠️ Please give me **Delete Messages** permission first.")
    except Exception:
        return await message.reply("⚠️ Couldn't verify my permissions.")

    arg = message.command[1].lower() if len(message.command) > 1 else None

    if not arg:
        status = await db.get_spamguard_status(message.chat.id)
        return await message.reply(
            f"🛡️ Spam Guard is currently **{'ON ✅' if status else 'OFF ❌'}**\n\n"
            f"Usage: `/spam on` or `/spam off`"
        )

    if arg == "on":
        await db.set_spamguard_status(message.chat.id, True)
        spamguard_enabled_chats.add(message.chat.id)
        return await message.reply(
            "🛡️ **Spam Guard ON**\n\n"
            "❌ Any kind of link (inline/hidden links too)\n"
            "❌ Forwarded bot messages\n"
            "❌ Forwarded channel messages\n"
            "❌ Overly long spam texts\n\n"
            "✅ @username mentions allowed\n"
            "🧹 Media still auto-deletes after 1 hour (if /autodelete is on)"
        )

    elif arg == "off":
        await db.set_spamguard_status(message.chat.id, False)
        spamguard_enabled_chats.discard(message.chat.id)
        return await message.reply("🛡️ **Spam Guard OFF** — link & forward spam will no longer be deleted.")

    else:
        return await message.reply("Usage: `/spam on` or `/spam off`")


# ==========================================================
# 🚫 MAIN SPAM GUARD HANDLER (group=-1 → runs BEFORE AI & other handlers)
# ==========================================================

async def _spam_guard_check(client: Client, message: Message) -> bool:
    """Core guard logic. Returns True if propagation should be stopped."""

    if message.chat.id not in spamguard_enabled_chats:
        return False

    user = message.from_user

    # --- Never moderate these ---
    # 1. Anonymous group admin (message sent as the group itself)
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return False
    # 2. This bot itself
    if user and user.is_self:
        return False
    # 3. Other bots (bots can only be added by admins)
    if user and user.is_bot:
        return False
    # 4. Global bot admins
    if user and user.id in ADMIN_IDS:
        return False

    # --- Detect spam content first (no API calls for clean messages) ---
    reason = detect_spam_reason(message)
    if reason is None:
        return False

    # --- Sender is a group admin? (checked only now, saves API calls) ---
    try:
        if await is_group_admin(client, message):
            return False
    except Exception as e:
        print(f"[SPAMGUARD] Admin check error: {e}")

    # --- Delete ---
    delete_status = "✅ Deleted"
    try:
        await message.delete()
    except Exception as e:
        delete_status = f"❌ Failed ({e})"

    # --- Log (separate function, exact message copy included) ---
    await _log_spam_action(client, message, reason, delete_status)

    return True


@Client.on_message(filters.group & ~filters.service, group=-1)
async def spam_guard(client: Client, message: Message):
    try:
        stop = await _spam_guard_check(client, message)
    except Exception as e:
        print(f"[SPAMGUARD ERROR] {e}")
        stop = False
    # Stop propagation OUTSIDE try/except so deleted spam messages
    # never reach the AI responder / other handlers.
    if stop:
        message.stop_propagation()


@Client.on_edited_message(filters.group & ~filters.service, group=-1)
async def spam_guard_edited(client: Client, message: Message):
    """Catch spammers who post clean text and edit a link in afterwards."""
    try:
        stop = await _spam_guard_check(client, message)
    except Exception as e:
        print(f"[SPAMGUARD ERROR] {e}")
        stop = False
    if stop:
        message.stop_propagation()
