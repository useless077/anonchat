import random
import asyncio
import hashlib  # Required for duplicate check logic
import re
import time
from pyrogram import Client, filters, enums
from pyrogram.errors import FloodWait
from pyrogram.types import Message
from datetime import datetime, timedelta
import config
from config import ADMIN_IDS
from database.users import db

# ----------------- Active Users / Sessions -----------------
active_users = set()  # user_id
sessions = {}         # user_id -> set(partner_ids)  (multi-partner, symmetric)
profile_timers = {}   # user_id -> asyncio.Task
chat_timers = {}      # user_id -> datetime of last message
waiting_users = set() # Move waiting_users here to avoid circular import

# Constants
IDLE_CHAT_LIMIT = 30 * 60  # 30 min
PROFILE_TIMEOUT = 5 * 60   # 5 min
AUTO_DELETE_DELAY = 3600   # 1 hour
SEARCH_TIMEOUT = 120       # 2 minutes

# ----------------- UI Stickers -----------------
SEARCH_STICKER_ID = "CAACAgUAAxkBAAESb0prNzmbtUJRcbUkutXg4rnTes91bAACOSgAAp2euVXqTauC9FiHfT0E"
NO_PARTNER_STICKER_ID = "CAACAgUAAxkBAAESb0xrNzogAszNBiHKXQwGKaTcqudKDwACSyMAAsB7uVUwS0-qKXW1bz0E"
POLICY_STICKER_ID = "CAACAgUAAxkBAAESb05rNzpm3t7vGgxCxVl8sDdwxGMx7AACxzIAAqXwsVfuZlVs-buPOD0E"

# ----------------- Spam Filter Configuration -----------------
# Keywords found in your logs that are repetitive/spam
SPAM_KEYWORDS = [
    "16 and 17 years", 
    "Fremdysuckeckbot", 
    "unsatisfied high society", 
    "meet then payment", 
    "female massage therapist", 
    "Any girl Or couple",
    "Housewife here to answer",
    "Ayurvedic Massage",
    "t.me/Fremdysuckeckbot"
]

# Keep track of recently logged messages to prevent duplicates (flood control)
recent_logs_cache = set()

# Message IDs of the "searching" sticker sent to each user; deleted when the
# user gets paired OR when the search times out (shared with plugins.partner).
search_stickers = {}

# Message IDs of the "searching..." text message per user; deleted the moment
# the user is paired (otherwise the countdown text stays in their chat).
search_messages = {}

# ----------------- User Management -----------------
def add_user(user_id: int):
    active_users.add(user_id)

def remove_user(user_id: int):
    active_users.discard(user_id)
    clear_partners(user_id)
    if user_id in profile_timers:
        profile_timers[user_id].cancel()
        profile_timers.pop(user_id, None)
    if user_id in chat_timers:
        chat_timers.pop(user_id, None)

# ----------------- Partner Matching (multi-partner) -----------------
def get_partners(user_id: int) -> set:
    """Return the set of partner ids a user is currently connected with.
    Returns a COPY — callers may iterate it while the live set changes
    (iterating the live set while disconnecting caused 'Set changed size
    during iteration', which killed the idle checker)."""
    return set(sessions.get(user_id, ()))

def set_partner(user1: int, user2: int):
    """Connect two users as partners (adds an edge; existing partners stay)."""
    sessions.setdefault(user1, set()).add(user2)
    sessions.setdefault(user2, set()).add(user1)
    chat_timers[user1] = datetime.utcnow()
    chat_timers[user2] = datetime.utcnow()

def remove_partner(user1: int, user2: int):
    """Remove a single partner edge (all other partners stay connected)."""
    for a, b in ((user1, user2), (user2, user1)):
        s = sessions.get(a)
        if s is not None:
            s.discard(b)
            if not s:
                sessions.pop(a, None)
                chat_timers.pop(a, None)

def clear_partners(user_id: int) -> set:
    """Disconnect a user from ALL partners; return the former partners."""
    partners = sessions.pop(user_id, set())
    for p in partners:
        remove_partner(user_id, p)
    return partners

# ----------------- Timers -----------------
async def start_profile_timer(user_id: int, send_message):
    """Start profile timer and cancel after timeout."""
    if user_id in profile_timers:
        profile_timers[user_id].cancel()

    async def timeout():
        await asyncio.sleep(PROFILE_TIMEOUT)
        await send_message("⏳ Profile time expired! Please start again.")
        profile_timers.pop(user_id, None)

    task = asyncio.create_task(timeout())
    profile_timers[user_id] = task

# ----------------- IDLE CHAT CHECKER -----------------
async def _sweep_idle_chats_once(client: Client):
    """One pass of the idle check. Kept separate from the loop so it can
    be tested directly and so no exception can ever kill the checker."""
    now = datetime.utcnow()
    to_remove = []

    for user_id, last_active in list(chat_timers.items()):
        if (now - last_active).total_seconds() > IDLE_CHAT_LIMIT:
            try:
                partners = get_partners(user_id)

                if partners:
                    print(f"[IDLE CHECKER] Closing idle chats of {user_id} with {partners}")

                    # 0. Remove the edges FIRST (get_partners returned a copy,
                    #    so mutating the live set while iterating is safe).
                    for p in partners:
                        remove_partner(user_id, p)

                    # 1. Notify the idle user
                    try:
                        await client.send_message(user_id, "⚠️ **Chat closed due to 30 minutes of inactivity.**")
                    except Exception as e:
                        print(f"[IDLE CHECKER] Failed to notify user: {e}")

                    # 2. Notify every partner and clean up each connection
                    for p in partners:
                        try:
                            await client.send_message(p, "⚠️ **Chat closed due to 30 minutes of inactivity.**")
                        except Exception as e:
                            print(f"[IDLE CHECKER] Failed to notify partner: {e}")

                        try:
                            await db.reset_partners(user_id, p)
                        except Exception as e:
                            print(f"[IDLE CHECKER] Failed to update DB: {e}")

                        # A partner that still has other partners stays in those chats
                        if not get_partners(p):
                            try:
                                await db.update_status(p, "idle")
                            except Exception as e:
                                print(f"[IDLE CHECKER] Failed to update partner status: {e}")

                    try:
                        await db.update_status(user_id, "idle")
                    except Exception as e:
                        print(f"[IDLE CHECKER] Failed to update DB: {e}")

                    # 3. Mark for removal from utils state
                    to_remove.append(user_id)
            except Exception as e:
                # One broken user must NEVER kill the checker for everyone
                print(f"[IDLE CHECKER] Error processing {user_id}: {e}")

    # 4. Cleanup Utils State
    for u in set(to_remove):
        remove_user(u)

    # 5. Drop stale timer entries: a user with no partners and not
    #    searching has no live chat — keeping the entry would leak memory
    #    and keep 'online' counts wrong.
    for uid in list(chat_timers.keys()):
        if not get_partners(uid) and uid not in waiting_users:
            chat_timers.pop(uid, None)


async def check_idle_chats(client: Client):
    """
    Loop to disconnect users after 30 minutes of inactivity.
    Supports multi-partner sessions: an idle user is disconnected from ALL
    of their partners; a partner who still has other partners keeps them.
    The loop body never raises: any per-user error is logged and skipped,
    so the checker survives (a crash here silently disabled idle
    disconnects for the whole bot until the next restart).
    """
    print("[IDLE CHECKER] Started 30-minute idle chat checker...")
    while True:
        try:
            await _sweep_idle_chats_once(client)
        except Exception as e:
            print(f"[IDLE CHECKER] Sweep error (continuing): {e}")
        await asyncio.sleep(60) # Check every minute

# ----------------- Search Functions -----------------
async def send_search_progress(client, user_id: int, message_obj: Message):
    """
    Updates the search message with a countdown timer instead of sending new messages.
    """
    start_time = datetime.utcnow()
    dots_count = 0
    
    try:
        # Keep running while user is in waiting list
        while user_id in waiting_users:
            # Calculate elapsed time
            elapsed = int((datetime.utcnow() - start_time).total_seconds())
            
            # Check if we exceeded timeout (safety break)
            if elapsed >= SEARCH_TIMEOUT:
                break
            
            remaining = SEARCH_TIMEOUT - elapsed
            minutes = remaining // 60
            seconds = remaining % 60
            
            # Animate dots (1, 2, 3)
            dots_count = (dots_count % 3) + 1 
            
            text = (
                f"🔍 **ꜱᴇᴀʀᴄʜɪɴɢ ꜰᴏʀ ᴀ ᴘᴀʀᴛɴᴇʀ{'.' * dots_count}**\n\n"
                f"ஜோடியை தேடுகிறோம்... 🔎\n\n"
                f"⏱️ **ᴛɪᴍᴇ ʀᴇᴍᴀɪɴɪɴɢ:** {minutes:02d}:{seconds:02d}\n"
                f"⚠️ Use /cancel — நிறுத்த /cancel"
            )
            
            try:
                # CHANGED: Edit the message instead of sending a new one
                await message_obj.edit_text(text)
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception:
                # If edit fails (e.g. message deleted by user), stop loop
                break
            
            await asyncio.sleep(1) # Update every 1 second for accurate timer
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[SEARCH_PROGRESS] Error: {e}")

async def check_partner_wait(client, user_id: int, message_obj=None, wait_time: int = SEARCH_TIMEOUT):
    try:
        print(f"[DEBUG] check_partner_wait STARTED for {user_id} ({wait_time}s)")
        await asyncio.sleep(wait_time)

        if user_id in waiting_users:
            waiting_users.discard(user_id)

            # The "searching..." text is replaced by the timeout text below
            # (or deleted if the edit fails) — drop our reference either way.
            mid = search_messages.pop(user_id, None)

            # Remove the "searching" sticker — the timeout text and the
            # no-partner sticker replace it, so no leftovers pile up.
            sid = search_stickers.pop(user_id, None)
            if sid:
                try:
                    await client.delete_messages(user_id, [sid])
                except Exception:
                    pass

            # No partner found: bilingual message + sticker
            try:
                stick = await client.send_sticker(user_id, NO_PARTNER_STICKER_ID)
                client.loop.create_task(schedule_deletion(client, user_id, [stick.id], delay=AUTO_DELETE_DELAY))
            except Exception:
                pass

            timeout_text = (
                "⏰ **ᴛɪᴍᴇᴏᴜᴛ.**\n\n"
                "❌ **ɴᴏ ᴘᴀʀᴛɴᴇʀ ꜰᴏᴜɴᴅ. ᴛʀʏ ᴀɢᴀɪɴ ʟᴀᴛᴇʀ.**\n\n"
                "ஜோடி கிடக்கவில்லை, மீண்டும் முயற்சிக்கவும்"
            )

            if message_obj:
                try:
                    await message_obj.edit_text(timeout_text)
                except Exception as e:
                    print(f"[DEBUG] Error editing timeout message: {e}")
                    # Edit failed (e.g. message already deleted) — remove the
                    # leftover "searching" text so nothing stale remains.
                    if mid:
                        try:
                            await client.delete_messages(user_id, [mid])
                        except Exception:
                            pass
            else:
                # Fallback if message_obj wasn't passed (backward compatibility)
                await client.send_message(user_id, timeout_text)
            print(f"[DEBUG] Timeout message sent to {user_id}")
        else:
            print(f"[DEBUG] {user_id} NOT in waiting_users after timeout (maybe matched/cancelled)")
    except asyncio.CancelledError:
        print(f"[DEBUG] check_partner_wait CANCELLED for {user_id}")
    except Exception as e:
        print(f"[DEBUG] ERROR in check_partner_wait for {user_id}: {e}")
async def cancel_search(user_id: int):
    """Cancel search for a user (could be used by multiple modules)"""
    if user_id in waiting_users:
        waiting_users.discard(user_id)
        return True
    return False

def update_activity(user_id: int):
    chat_timers[user_id] = datetime.utcnow()
    for p in get_partners(user_id):
        chat_timers[p] = datetime.utcnow()

# ----------------- Session Recovery (restart-safe idle chats) -----------------
async def restore_sessions_from_db():
    """After a bot restart the in-memory sessions are gone, which used to
    silently 'lose' every active chat (no relay, no idle disconnect).
    Rebuild mutual 1:1 pairs from the DB partner_id fields so chats keep
    working and the idle checker manages them right away."""
    try:
        pairs = await db.get_all_active_pairs()
        pair_map = dict(pairs)
        restored = 0
        for user_id, partner_id in pairs:
            if user_id in sessions or partner_id in sessions:
                continue
            # restore only MUTUAL pointers — a stale one-sided value must
            # never route messages to the wrong person
            if pair_map.get(partner_id) == user_id:
                set_partner(user_id, partner_id)
                restored += 1
        if restored:
            print(f"[RESTORE] Rebuilt {restored} active chat(s) from database.")
        return restored
    except Exception as e:
        print(f"[RESTORE] Failed to restore sessions: {e}")
        return 0

# ----------------- Auto-Delete Functions -----------------
autodelete_enabled_chats = set()

async def load_autodelete_state(db_client):
    """Loads all autodelete-enabled groups from the database into the global set."""
    global autodelete_enabled_chats
    try:
        all_enabled = await db_client.get_all_autodelete_enabled_chats()
        if all_enabled:
            autodelete_enabled_chats = set(all_enabled)
        print(f"[AUTODELETE] Loaded {len(autodelete_enabled_chats)} autodelete-enabled groups from DB.")
    except Exception as e:
        print(f"[AUTODELETE] Error loading state: {e}")

async def schedule_deletion(client: Client, chat_id: int, message_ids: list[int], delay: int = AUTO_DELETE_DELAY):
    """Schedules a list of messages to be deleted after a delay.

    RESTART-SAFE: the job is written to MongoDB first, so a bot restart no
    longer cancels pending deletions — resume_pending_deletions() picks them
    up on boot (overdue ones are deleted immediately, future ones keep the
    remaining time)."""
    doc_id = None
    try:
        doc_id = await db.add_pending_deletion(chat_id, message_ids, time.time() + delay)
    except Exception as e:
        print(f"[AUTODELETE] DB schedule failed: {e}")

    await asyncio.sleep(delay)

    try:
        await client.delete_messages(chat_id, message_ids)
        print(f"[AUTODELETE] Deleted messages {message_ids} in chat {chat_id}")
    except Exception as e:
        print(f"[AUTODELETE] Could not delete messages {message_ids}: {e}")
    finally:
        if doc_id is not None:
            try:
                await db.remove_pending_deletion(doc_id)
            except Exception:
                pass


async def resume_pending_deletions(client: Client):
    """Runs once on startup: finish every deletion that was scheduled before
    a restart. Overdue jobs are deleted right away (with a small stagger to
    avoid flood limits); future jobs keep their remaining time."""
    try:
        pending = await db.get_pending_deletions()
    except Exception as e:
        print(f"[AUTODELETE] Could not load pending deletions: {e}")
        return

    now = time.time()
    resumed = 0
    overdue = 0

    for doc in pending:
        doc_id = doc.get("_id")
        chat_id = doc.get("chat_id")
        message_ids = doc.get("message_ids") or []
        delete_at = doc.get("delete_at")

        if not chat_id or not message_ids or not delete_at:
            # corrupt entry — drop it
            try:
                await db.remove_pending_deletion(doc_id)
            except Exception:
                pass
            continue

        remaining = delete_at - now
        if remaining <= 0:
            remaining = min(overdue, 30) * 0.5  # stagger overdue cleanups
            overdue += 1

        async def _finish(doc_id=doc_id, chat_id=chat_id, message_ids=message_ids, remaining=remaining):
            await asyncio.sleep(remaining)
            try:
                await client.delete_messages(chat_id, message_ids)
                print(f"[AUTODELETE] (resumed) Deleted messages {message_ids} in chat {chat_id}")
            except Exception as e:
                print(f"[AUTODELETE] (resumed) Could not delete {message_ids} in {chat_id}: {e}")
            try:
                await db.remove_pending_deletion(doc_id)
            except Exception:
                pass

        asyncio.create_task(_finish())
        resumed += 1

    if resumed:
        print(f"[AUTODELETE] Resumed {resumed} pending deletion(s) after restart "
              f"({overdue} overdue).")

async def schedule_autodelete(message: Message, delay: int = AUTO_DELETE_DELAY):
    """
    Auto-delete any message after `delay` seconds.
    Default: 3600 seconds = 1 hour.
    """
    try:
        await asyncio.sleep(delay)
        await message.delete()
    except Exception:
        pass

async def safe_reply(message: Message, text: str, **kwargs):
    """
    Reply and schedule auto-delete if needed (non-blocking).
    """
    sent = await message.reply_text(text, **kwargs)
    asyncio.create_task(schedule_autodelete(sent))
    return sent

# ----------------- Utility Functions -----------------

# --- NEW: Bot Permissions Helper ---
async def is_group_admin(client: Client, message: Message) -> bool:
    """
    Checks if the sender of `message` is allowed to use admin commands.
    Returns True for:
      • Global bot admins (ADMIN_IDS)
      • Anonymous group admins (message sent as the group itself)
      • Regular group administrators / owners
    Never raises — returns False on any error.
    """
    try:
        user = message.from_user

        # Global bot admins
        if user and user.id in ADMIN_IDS:
            return True

        # Anonymous group admin (sent as the group; from_user = GroupAnonymousBot)
        if message.sender_chat and message.sender_chat.id == message.chat.id:
            return True

        if not user:
            return False

        member = await client.get_chat_member(message.chat.id, user.id)
        return member.status in (
            enums.ChatMemberStatus.ADMINISTRATOR,
            enums.ChatMemberStatus.OWNER
        )
    except Exception as e:
        print(f"[ADMIN CHECK] Error: {e}")
        return False


async def check_bot_permissions(client: Client, chat_id: int) -> bool:
    """
    Checks if the bot has 'invite_users' and 'delete_messages' permissions 
    in the specific chat.
    """
    try:
        # Get the bot's own member object
        me = await client.get_me()
        member = await client.get_chat_member(chat_id, me.id)

        # Check if bot is Admin or Owner
        if member.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
            # Access privileges
            priv = member.privileges
            # Check specifically for Invite and Delete permissions
            if priv and priv.can_invite_users and priv.can_delete_messages:
                return True
    except Exception as e:
        print(f"[PERMISSIONS] Error checking rights for {chat_id}: {e}")
    
    return False

def get_online_users_count(minutes: int = 5) -> int:
    """
    Returns the count of users active in the last 'x' minutes.
    This is used by the /status command.
    """
    time_threshold = datetime.utcnow() - timedelta(minutes=minutes)
    count = 0
    for timestamp in chat_timers.values():
        if timestamp > time_threshold:
            count += 1
    return count


# ----------------- Link Detection (shared) -----------------
# Used by the PM retention policy: text messages that contain links are
# deleted after 1 hour, exactly like media.
LINK_REGEX = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|(?:t\.me|telegram\.(?:me|dog)|tx\.me)/\S*"
    r"|tg://\S+"
    r"|(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|net|org|in|xyz|link|io|me|tv|cc|co|uk|us|eu|app|dev|site|"
    r"online|store|live|top|club|info|biz|rest|shop|today|click|zone|"
    r"cyou|buzz|wiki|tech|news|video|movie|watch|moe|pw|ws|page|icu|"
    r"vip|pro|fit|art|sbs|desi)",
    re.IGNORECASE,
)


def text_has_link(text: str) -> bool:
    """True if the text contains any kind of link (URL, t.me, bare domain)."""
    return bool(text and LINK_REGEX.search(text))

# ----------------- Logging (UPDATED WITH SPAM FILTER) -----------------
async def _flood_safe_log_send(send_func, **kwargs):
    """Send a log entry, waiting out Telegram FloodWait instead of crashing
    the log task (the bot used to die with 'Task exception was never
    retrieved' on 420 FLOOD_WAIT_X bursts)."""
    for attempt in range(3):
        try:
            return await send_func(**kwargs)
        except FloodWait as e:
            try:
                wait = int(e.value) + 1
            except (TypeError, ValueError):
                wait = 3
            print(f"[LOG] FloodWait {wait}s — waiting before retry...")
            await asyncio.sleep(wait)
        except Exception as e:
            print(f"[LOG] Send failed: {e}")
            return None
    return None


async def log_message(app, sender_id, sender_name, msg: Message):
    """
    Logs a message/media to the LOG_USERS with anti-spam filtering.
    Handles EVERY media type — voice, video notes and audio are logged
    properly now (no more 'Unhandled message type' placeholders).
    """
    # --- ANTI-SPAM FILTER ---
    text_content = msg.text or msg.caption or ""

    # 1. Check for Spam Keywords
    if any(word.lower() in text_content.lower() for word in SPAM_KEYWORDS):
        return # Don't log spam

    # 2. Check for Duplicates (Don't log the same message 50 times)
    # Give media its own stable key; empty-caption photos previously all
    # shared the same hash and were incorrectly suppressed after the first one.
    media_id = None
    for media_name in ("photo", "video", "video_note", "voice", "audio",
                       "document", "sticker", "animation"):
        media = getattr(msg, media_name, None)
        if media:
            media_id = getattr(media, "file_unique_id", None) or getattr(media, "file_id", None)
            if media_id:
                break

    duplicate_key = media_id or text_content[:50] or f"message:{msg.id}"
    content_hash = hashlib.md5(
        f"{sender_id}:{duplicate_key}".encode("utf-8")
    ).hexdigest()
    if content_hash in recent_logs_cache:
        return
    else:
        recent_logs_cache.add(content_hash)
        # Keep cache clean (limit to 50 entries)
        if len(recent_logs_cache) > 50:
            recent_logs_cache.clear()

    # --- SEND LOG ---
    header = f"[{datetime.utcnow().isoformat()}Z]\nFrom: <a href='tg://user?id={sender_id}'>{sender_name}</a>"

    def _caption(kind, emoji):
        return f"{emoji} {kind} from <a href='tg://user?id={sender_id}'>{sender_name}</a>"

    if msg.text:
        await _flood_safe_log_send(
            app.send_message, chat_id=config.LOG_USERS,
            text=f"{header}\n💬 Text: {msg.text}",
            parse_mode=enums.ParseMode.HTML
        )
    elif msg.photo:
        await _flood_safe_log_send(
            app.send_photo, chat_id=config.LOG_USERS, photo=msg.photo.file_id,
            caption=_caption("Photo", "📸"), parse_mode=enums.ParseMode.HTML
        )
    elif msg.video:
        await _flood_safe_log_send(
            app.send_video, chat_id=config.LOG_USERS, video=msg.video.file_id,
            caption=_caption("Video", "🎥"), parse_mode=enums.ParseMode.HTML
        )
    elif msg.video_note:
        # Video notes cannot carry a caption — send the file, then the label
        await _flood_safe_log_send(
            app.send_video_note, chat_id=config.LOG_USERS, video_note=msg.video_note.file_id
        )
        await _flood_safe_log_send(
            app.send_message, chat_id=config.LOG_USERS,
            text=_caption("Video Note (circle)", "⭕"),
            parse_mode=enums.ParseMode.HTML
        )
    elif msg.voice:
        await _flood_safe_log_send(
            app.send_voice, chat_id=config.LOG_USERS, voice=msg.voice.file_id,
            caption=_caption("Voice Message", "🎤"), parse_mode=enums.ParseMode.HTML
        )
    elif msg.audio:
        await _flood_safe_log_send(
            app.send_audio, chat_id=config.LOG_USERS, audio=msg.audio.file_id,
            caption=_caption("Audio/Music", "🎵"), parse_mode=enums.ParseMode.HTML
        )
    elif msg.document:
        await _flood_safe_log_send(
            app.send_document, chat_id=config.LOG_USERS, document=msg.document.file_id,
            caption=_caption("Document", "📎"), parse_mode=enums.ParseMode.HTML
        )
    elif msg.sticker:
        await _flood_safe_log_send(
            app.send_sticker, chat_id=config.LOG_USERS, sticker=msg.sticker.file_id
        )
        await _flood_safe_log_send(
            app.send_message, chat_id=config.LOG_USERS,
            text=_caption("Sticker", "🎭"),
            parse_mode=enums.ParseMode.HTML
        )
    elif msg.animation:
        await _flood_safe_log_send(
            app.send_animation, chat_id=config.LOG_USERS, animation=msg.animation.file_id,
            caption=_caption("GIF/Animation", "🎞"), parse_mode=enums.ParseMode.HTML
        )
    else:
        # Truly unknown content — say WHAT it is so it can be added later
        kind = "message"
        for attr in ("location", "contact", "poll", "dice", "game", "venue",
                     "video_note", "story_mention", "web_page"):
            if getattr(msg, attr, None):
                kind = attr
                break
        await _flood_safe_log_send(
            app.send_message, chat_id=config.LOG_USERS,
            text=f"{header}\n📦 Other ({kind})",
            parse_mode=enums.ParseMode.HTML
        )
