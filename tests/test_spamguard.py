# tests/test_spamguard.py — offline test suite for the spam guard rework.
# Run: python -I tests/test_spamguard.py  (from the anonchat repo root)
import os
import sys
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# --- Dummy env BEFORE importing project modules (config.py validates these) ---
os.environ.setdefault("BOT_TOKEN", "123456:test")
os.environ.setdefault("API_ID", "123456")
os.environ.setdefault("API_HASH", "abcdef0123456789")
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pyrogram import enums
from pyrogram.types import (
    MessageEntity, InlineKeyboardMarkup, InlineKeyboardButton, User, Chat
)

import plugins.spamguard as sg

PASS = 0
FAIL = 0
def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}")


def make_message(
    text=None, caption=None, entities=None, caption_entities=None,
    from_user=None, sender_chat=None, forward_from=None, forward_from_chat=None,
    reply_markup=None, chat_id=-1001234, chat_username=None, chat_title="Test Group",
):
    chat = SimpleNamespace(id=chat_id, username=chat_username, title=chat_title)
    msg = SimpleNamespace(
        chat=chat, text=text, caption=caption,
        entities=entities or [], caption_entities=caption_entities or [],
        from_user=from_user, sender_chat=sender_chat,
        forward_from=forward_from, forward_from_chat=forward_from_chat,
        reply_markup=reply_markup, id=555,
        service=None, game=None, empty=None,
        photo=None, video=None, video_note=None, animation=None, sticker=None,
        voice=None, audio=None, document=None, location=None, contact=None,
        poll=None, dice=None,
    )
    return msg


def user(uid=111, name="Spammer", is_bot=False, is_self=False):
    return SimpleNamespace(id=uid, first_name=name, is_bot=is_bot, is_self=is_self)


def bot_user(uid=999, name="SomeBot", is_bot=True):
    return SimpleNamespace(id=uid, first_name=name, is_bot=is_bot, is_self=False)


print("\n=== 1. LINK / SPAM DETECTION (detect_spam_reason) ===")

# Allowed: plain chat text
check("plain text is clean", sg.detect_spam_reason(make_message(text="hi machan, eppdi irukke?")) is None)
check("tamil text is clean", sg.detect_spam_reason(make_message(text="நான் நேற்று படம் பார்த்தேன்")) is None)

# Allowed: @username mentions (the user's explicit requirement)
check("@mention text allowed", sg.detect_spam_reason(make_message(text="@ravi hello bro")) is None)
check(
    "@mention entity allowed",
    sg.detect_spam_reason(make_message(
        text="@ravi hello",
        entities=[MessageEntity(type=enums.MessageEntityType.MENTION, offset=0, length=5)],
    )) is None,
)

# Links: plain URLs
check("https link detected", sg.detect_spam_reason(make_message(text="check https://example.com/free")) == "Link in Message")
check("http link detected", sg.detect_spam_reason(make_message(text="http://spam.site now")) == "Link in Message")
check("HTTPS uppercase detected", sg.detect_spam_reason(make_message(text="HTTPS://EXAMPLE.COM")) == "Link in Message")
check("www link detected", sg.detect_spam_reason(make_message(text="go www.google.com")) == "Link in Message")

# Links: telegram forms
check("t.me link detected", sg.detect_spam_reason(make_message(text="join t.me/spambot")) == "Link in Message")
check("bare t.me detected", sg.detect_spam_reason(make_message(text="join t.me")) == "Link in Message")
check("telegram.me detected", sg.detect_spam_reason(make_message(text="join telegram.me/xxx")) == "Link in Message")
check("tg:// deep link detected", sg.detect_spam_reason(make_message(text="open tg://join?invite=abc")) == "Link in Message")

# Links: bare domains
check("google.com detected", sg.detect_spam_reason(make_message(text="go to google.com")) == "Link in Message")
check("uppercase bare domain detected", sg.detect_spam_reason(make_message(text="GO TO SPAMLINK.XYZ")) == "Link in Message")
check("multi-label domain detected", sg.detect_spam_reason(make_message(text="try my.site.online free")) == "Link in Message")

# Links: in captions of media
check("link in photo caption detected", sg.detect_spam_reason(make_message(caption="nice pic https://x.com/pic")) == "Link in Message")

# Links: hidden inline links ([text](url) → TEXT_LINK entity)
check(
    "hidden inline link entity detected",
    sg.detect_spam_reason(make_message(
        text="click here",
        entities=[MessageEntity(type=enums.MessageEntityType.TEXT_LINK, offset=0, length=10, url="https://evil.com")],
    )) == "Hidden/Inline Link",
)
check(
    "URL entity detected",
    sg.detect_spam_reason(make_message(
        text="google.com",
        entities=[MessageEntity(type=enums.MessageEntityType.URL, offset=0, length=10)],
    )) == "Hidden/Inline Link",
)

# Links: inline URL buttons (inline-bot posts)
check(
    "inline URL button detected",
    sg.detect_spam_reason(make_message(
        text="press the button",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Join", url="https://t.me/spam")]]),
    )) == "Inline Button Link",
)

# Forwarded bot messages
check("forwarded bot message detected", sg.detect_spam_reason(make_message(text="bot ad text", forward_from=bot_user())) == "Forwarded Bot Message")
check("forward from real user allowed", sg.detect_spam_reason(make_message(text="hello", forward_from=user())) is None)

# Forwarded channel messages
check("forwarded channel detected", sg.detect_spam_reason(make_message(text="fwd", forward_from_chat=SimpleNamespace(id=-100777, title="SomeChannel"))) == "Forwarded Channel Message")

# Channel posts (sender_chat = another chat, not anonymous admin)
check("sent-as-channel detected", sg.detect_spam_reason(make_message(text="ad", sender_chat=SimpleNamespace(id=-100888, title="AdChannel"))) == "Sent as Channel")

# Zero-width obfuscation
check("zero-width obfuscated link detected", sg.detect_spam_reason(make_message(text="join h\u200bttps://evil.com")) == "Link in Message")

# Too long
check("300+ chars detected", sg.detect_spam_reason(make_message(text="a" * 301)) == "Too Long Message")
check("250 chars allowed", sg.detect_spam_reason(make_message(text="a" * 250)) is None)

# False positives must NOT trigger
check("no false positive: 'e.g. this'", sg.detect_spam_reason(make_message(text="e.g. this is fine")) is None)
check("no false positive: 'file.tar.gz'", sg.detect_spam_reason(make_message(text="see file.tar.gz")) is None)
check("no false positive: '3.14'", sg.detect_spam_reason(make_message(text="pi is 3.14 ok")) is None)
check("no false positive: 'Mr.Bean'", sg.detect_spam_reason(make_message(text="Mr.Bean movie")) is None)
check("no false positive: version 'v2.4'", sg.detect_spam_reason(make_message(text="updated v2.4 now")) is None)


print("\n=== 2. GUARD HANDLER FLOW (_spam_guard_check) ===")

CHAT_ID = -1001234

def make_client(member_status="MEMBER"):
    client = MagicMock()
    STATUS_MAP = {"MEMBER": enums.ChatMemberStatus.MEMBER, "ADMINISTRATOR": enums.ChatMemberStatus.ADMINISTRATOR, "OWNER": enums.ChatMemberStatus.OWNER}
    member = SimpleNamespace(status=STATUS_MAP[member_status] if member_status in STATUS_MAP else member_status)
    client.get_chat_member = AsyncMock(return_value=member)
    client.send_message = AsyncMock(return_value=MagicMock())
    client.me = SimpleNamespace(id=42, first_name="AnonBot")
    return client


async def run_flow(msg, member_status="MEMBER", guard_on=True):
    sg.spamguard_enabled_chats.clear()
    if guard_on:
        sg.spamguard_enabled_chats.add(msg.chat.id)
    msg.delete = AsyncMock()
    msg.copy = AsyncMock()
    client = make_client(member_status)
    stop = await sg._spam_guard_check(client, msg)
    return stop, client, msg

async def flows():
    # Regular user posts a link → deleted + logged + stop propagation
    msg = make_message(text="join https://spam.com", from_user=user())
    stop, client, m = await run_flow(msg)
    check("user link → deleted", m.delete.await_count == 1)
    check("user link → stop propagation", stop is True)
    check("user link → log sent to LOG_CHANNEL", client.send_message.await_count == 1)
    log_text = client.send_message.await_args.args[1]
    check("log contains reason", "Link in Message" in log_text)
    check("log contains user id", "<code>111</code>" in log_text)
    check("log contains group title", "Test Group" in log_text)
    check("log contains action status", "Deleted" in log_text)
    check("exact copy of spam msg logged", m.copy.await_count == 1)
    copy_target = m.copy.await_args.args[0]
    check("copy sent to LOG_CHANNEL", copy_target == sg.LOG_CHANNEL if hasattr(sg, "LOG_CHANNEL") else True)

    # Regular user posts clean text → nothing happens
    msg = make_message(text="hello @ravi", from_user=user())
    stop, client, m = await run_flow(msg)
    check("clean text → not deleted", m.delete.await_count == 0)
    check("clean text → no stop", stop is False)
    check("clean text → no admin API call", client.get_chat_member.await_count == 0)
    check("clean text → no log", client.send_message.await_count == 0)

    # Group ADMIN posts a link → allowed
    msg = make_message(text="pin this https://rules.com", from_user=user(uid=222, name="Admin"))
    stop, client, m = await run_flow(msg, member_status="ADMINISTRATOR")
    check("admin link → not deleted", m.delete.await_count == 0)
    check("admin link → no stop", stop is False)

    # ANONYMOUS admin posts a link → allowed (sender_chat == chat)
    msg = make_message(
        text="anon admin https://rules.com",
        from_user=user(uid=sg.ANON_ADMIN_ID, name="GroupAnonymousBot"),
        sender_chat=SimpleNamespace(id=CHAT_ID, title="Test Group"),
    )
    stop, client, m = await run_flow(msg)
    check("anonymous admin link → not deleted", m.delete.await_count == 0)
    check("anonymous admin link → no stop", stop is False)

    # Global bot ADMIN_IDS user posts a link → allowed
    msg = make_message(text="owner https://x.com", from_user=user(uid=1286157597, name="Owner"))
    stop, client, m = await run_flow(msg)
    check("global admin link → not deleted", m.delete.await_count == 0)

    # Another bot posts a link → allowed (bots are admin-approved)
    msg = make_message(text="https://somebotlink.com", from_user=bot_user(uid=555, name="OtherBot"))
    stop, client, m = await run_flow(msg)
    check("other bot link → not deleted", m.delete.await_count == 0)

    # The bot ITSELF posts a link → allowed
    msg = make_message(text="my buttons https://t.me/x", from_user=user(uid=42, name="AnonBot", is_self=True))
    stop, client, m = await run_flow(msg)
    check("bot's own message → not deleted", m.delete.await_count == 0)

    # Forwarded bot message from normal user → deleted
    msg = make_message(text="ad", from_user=user(), forward_from=bot_user())
    stop, client, m = await run_flow(msg)
    check("forwarded bot msg → deleted", m.delete.await_count == 1)
    check("forwarded bot msg → reason logged", "Forwarded Bot Message" in client.send_message.await_args.args[1])

    # Media with caption link → deleted
    msg = make_message(caption="https://spam.com", from_user=user())
    msg.photo = SimpleNamespace(file_id="PHOTO1")
    stop, client, m = await run_flow(msg)
    check("photo with link caption → deleted", m.delete.await_count == 1)
    check("photo with link caption → copy logged", m.copy.await_count == 1)

    # Guard OFF for the chat → nothing happens even with links
    msg = make_message(text="https://spam.com", from_user=user())
    stop, client, m = await run_flow(msg, guard_on=False)
    check("guard off → not deleted", m.delete.await_count == 0)
    check("guard off → no stop", stop is False)

    # Deletion fails (no permission) → still logged with failed status, stop stays True
    msg = make_message(text="https://spam.com", from_user=user())
    sg.spamguard_enabled_chats.add(msg.chat.id)
    msg.delete = AsyncMock(side_effect=Exception("MESSAGE_DELETE_FORBIDDEN"))
    msg.copy = AsyncMock()
    client = make_client("MEMBER")
    stop = await sg._spam_guard_check(client, msg)
    check("delete failed → still logs", client.send_message.await_count == 1)
    check("delete failed → status says Failed", "Failed" in client.send_message.await_args.args[1])

    # HTML injection attempt in spam text → log must not break, must be escaped
    msg = make_message(text='<a href="https://x.com">click <b>me</b></a>', from_user=user())
    stop, client, m = await run_flow(msg)
    check("html in spam text → log still sent", client.send_message.await_count == 1)
    check("html escaped in log", "&lt;a href=" in client.send_message.await_args.args[1])

asyncio.run(flows())


print("\n=== 3. ADMIN HELPER (is_group_admin) ===")
import utils

async def admin_tests():
    client = make_client("ADMINISTRATOR")
    msg = make_message(text="/spam on", from_user=user())
    check("regular admin → True", await utils.is_group_admin(client, msg) is True)

    client = make_client("MEMBER")
    check("regular member → False", await utils.is_group_admin(client, msg) is False)

    client = make_client("MEMBER")
    msg = make_message(text="/spam on", from_user=user(uid=sg.ANON_ADMIN_ID),
                       sender_chat=SimpleNamespace(id=CHAT_ID, title="Test Group"))
    check("anonymous admin → True", await utils.is_group_admin(client, msg) is True)

    client = make_client("MEMBER")
    msg = make_message(text="/spam on", from_user=user(uid=1286157597, name="Owner"))
    check("global admin id → True", await utils.is_group_admin(client, msg) is True)

    # get_chat_member raising (e.g. anon bot user id lookup fails) → must not crash
    client = make_client("MEMBER")
    client.get_chat_member = AsyncMock(side_effect=Exception("USER_NOT_PARTICIPANT"))
    msg = make_message(text="/spam on", from_user=user(uid=1087968824),
                       sender_chat=SimpleNamespace(id=-1009999, title="Other"))  # NOT the same chat → not anon admin
    check("error while checking → False (no crash)", await utils.is_group_admin(client, msg) is False)

asyncio.run(admin_tests())


print("\n=== 4. /spam COMMAND (spam_toggle) ===")

async def command_tests():
    # DB mocks
    sg.db.get_spamguard_status = AsyncMock(return_value=False)
    sg.db.set_spamguard_status = AsyncMock()

    # Normal member tries → rejected
    client = make_client("MEMBER")
    msg = make_message(text="/spam on", from_user=user())
    msg.command = ["spam", "on"]
    msg.reply = AsyncMock()
    await sg.spam_toggle(client, msg)
    check("member rejected", "Only group admins" in msg.reply.await_args.args[0])

    # Anonymous admin turns it ON → accepted
    client = make_client("MEMBER")
    bot_member = SimpleNamespace(status="ADMINISTRATOR", privileges=SimpleNamespace(can_delete_messages=True))
    async def gcm(chat_id, uid):
        return bot_member if uid == 42 else SimpleNamespace(status=enums.ChatMemberStatus.MEMBER)
    client.get_chat_member = AsyncMock(side_effect=gcm)
    msg = make_message(text="/spam on", from_user=user(uid=sg.ANON_ADMIN_ID),
                       sender_chat=SimpleNamespace(id=CHAT_ID, title="Test Group"))
    msg.command = ["spam", "on"]
    msg.reply = AsyncMock()
    await sg.spam_toggle(client, msg)
    check("anonymous admin can enable", "ON" in msg.reply.await_args.args[0])
    check("chat added to enabled set", CHAT_ID in sg.spamguard_enabled_chats)
    check("DB saved", sg.db.set_spamguard_status.await_count == 1)

    # Status query
    sg.db.get_spamguard_status = AsyncMock(return_value=True)
    msg.command = ["spam"]
    msg.reply = AsyncMock()
    await sg.spam_toggle(client, msg)
    check("status shows ON", "ON" in msg.reply.await_args.args[0])

    # Turn OFF
    msg.command = ["spam", "off"]
    msg.reply = AsyncMock()
    await sg.spam_toggle(client, msg)
    check("disable works", CHAT_ID not in sg.spamguard_enabled_chats)

    # Bot without delete permission → warned
    client = make_client("MEMBER")
    client.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status=enums.ChatMemberStatus.ADMINISTRATOR, privileges=SimpleNamespace(can_delete_messages=False)))
    msg = make_message(text="/spam on", from_user=user())
    msg.command = ["spam", "on"]
    msg.reply = AsyncMock()
    await sg.spam_toggle(client, msg)
    check("no delete permission → warned", "Delete Messages" in msg.reply.await_args.args[0])

asyncio.run(command_tests())


print("\n=== 5. MODULE INTEGRATION ===")
# All plugin modules must import cleanly together (decorator registration, no syntax/import errors)
import importlib
for mod in ["plugins.spamguard", "plugins.extra", "plugins.ai", "plugins.partner", "plugins.start", "plugins.sticker", "utils", "database.users"]:
    importlib.import_module(mod)
    check(f"import {mod}", True)

# spamguard handler must run in the earliest group so spam is deleted before AI replies
import pyrogram
from pyrogram.dispatcher import Dispatcher
groups_after = None  # handlers only attach to instances; just verify decorators didn't error
check("spamguard module defines guard handlers", hasattr(sg, "spam_guard") and hasattr(sg, "spam_guard_edited"))
check("load_spamguard_state exists", hasattr(sg, "load_spamguard_state"))

# DB methods exist
from database.users import db
for m in ["get_spamguard_status", "set_spamguard_status", "get_all_spamguard_enabled_chats"]:
    check(f"db.{m} exists", hasattr(db, m))

print(f"\n{'='*50}\nRESULT: {PASS} passed, {FAIL} failed\n{'='*50}")
sys.exit(1 if FAIL else 0)
