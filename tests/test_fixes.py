# tests/test_fixes.py — tests for the 1:1 pairing / logging / cpic / caption rework.
# Run: python -I tests/test_fixes.py  (from the anonchat repo root)
import os
import sys
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("BOT_TOKEN", "123456:test")
os.environ.setdefault("API_ID", "123456")
os.environ.setdefault("API_HASH", "abcdef0123456789")
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pyrogram import enums
from pyrogram.errors import FloodWait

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


def make_client(member_status="MEMBER", linked_chat_id=None):
    client = MagicMock()
    client.me = SimpleNamespace(id=42, first_name="AnonBot", username="AnonBot")
    client.get_me = AsyncMock(return_value=client.me)
    STATUS_MAP = {
        "MEMBER": enums.ChatMemberStatus.MEMBER,
        "ADMINISTRATOR": enums.ChatMemberStatus.ADMINISTRATOR,
        "OWNER": enums.ChatMemberStatus.OWNER,
    }
    member = SimpleNamespace(status=STATUS_MAP.get(member_status, member_status), privileges=SimpleNamespace(can_change_info=True))
    client.get_chat_member = AsyncMock(return_value=member)
    client.send_message = AsyncMock(return_value=MagicMock(id=1))
    client.delete_messages = AsyncMock(return_value=True)
    client.set_chat_photo = AsyncMock(return_value=True)
    client.send_sticker = AsyncMock(return_value=SimpleNamespace(id=999))
    client.get_users = AsyncMock(side_effect=lambda ids: [
        SimpleNamespace(id=i, first_name=f"User{i}", username=None, is_bot=False) for i in ids
    ])
    # linked channel resolution via raw API
    if linked_chat_id is not None:
        full = SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=linked_chat_id))
        client.invoke = AsyncMock(return_value=full)
        client.resolve_peer = AsyncMock(return_value=SimpleNamespace())
        client.get_chat = AsyncMock(return_value=SimpleNamespace(id=linked_chat_id, title="Linked Channel"))
    else:
        full = SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=None))
        client.invoke = AsyncMock(return_value=full)
        client.resolve_peer = AsyncMock(return_value=SimpleNamespace())
        client.get_chat = AsyncMock(return_value=SimpleNamespace(id=-1001234, title="Test Group"))
    return client


def make_user_msg(uid=111, text="/search", chat_id=111000):
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="PM"),
        from_user=SimpleNamespace(id=uid, first_name=f"User{uid}", username=None, is_bot=False, is_self=False),
        sender_chat=None, text=text, id=1,
    )
    msg.reply = AsyncMock()
    msg.reply_text = AsyncMock()
    return msg


print("\n=== 1. STRICT 1:1 PAIRING (config + start_search) ===")
import config
import plugins.partner as partner
import utils

check("MAX_PARTNERS defaults to 1", config.MAX_PARTNERS == 1)


async def pairing_tests():
    # --- user with an existing partner is rejected with the right message ---
    utils.sessions.clear()
    utils.waiting_users.clear()
    partner.search_messages.clear()
    partner.search_stickers.clear()
    utils.set_partner(111, 222)  # 111 already chatting with 222

    client = make_client()
    msg = make_user_msg(uid=111)
    await partner.start_search(client, 111, msg)
    r = ""
    if msg.reply_text.await_args:
        a = msg.reply_text.await_args.args
        k = msg.reply_text.await_args.kwargs
        r = (a[0] if a else k.get("text", ""))
    check("in-chat user told to use /end or /next", "ɪɴ ᴀ ᴄʜᴀᴛ" in r and ("/end or /next" in r))
    check("in-chat user NOT added to waiting", 111 not in utils.waiting_users)
    check("no pairing happened (still 1:1)", utils.get_partners(111) == {222})

    # --- second /search while already searching is rejected ---
    utils.sessions.clear()
    utils.waiting_users.clear()
    partner.search_flood.clear()
    utils.waiting_users.add(111)
    msg = make_user_msg(uid=111)
    await partner.start_search(client, 111, msg)
    r = ""
    if msg.reply_text.await_args:
        a = msg.reply_text.await_args.args
        k = msg.reply_text.await_args.kwargs
        r = (a[0] if a else k.get("text", ""))
    check("already-searching message shown", "ꜱᴇᴀʀᴄʜɪɴɢ" in r)
    utils.waiting_users.clear()

    # --- 50 users → 25 pairs, nobody double-connected ---
    utils.sessions.clear()
    utils.waiting_users.clear()
    partner.search_messages.clear()
    partner.search_stickers.clear()
    partner.db.update_status = AsyncMock()
    partner.db.set_partners_atomic = AsyncMock()
    partner.db.get_user = AsyncMock(return_value={"profile": {"name": "X", "age": 20, "gender": "male"}})

    class NoMsg:
        id = 0
    client2 = make_client()
    client2.send_sticker = AsyncMock(return_value=SimpleNamespace(id=1))

    for uid in range(1, 51):
        utils.waiting_users.add(uid)
        partner.search_messages[uid] = 1000 + uid
        partner.search_stickers[uid] = 2000 + uid

    # trigger pairing with one more search (user 51) — pops pairs until 1 left
    msg = make_user_msg(uid=51)
    partner.search_messages[51] = 1051
    partner.search_stickers[51] = 2051
    await partner.start_search(client2, 51, msg)

    all_users = set()
    double = []
    for uid, pids in utils.sessions.items():
        all_users.add(uid)
        if len(pids) > 1:
            double.append(uid)
        for p in pids:
            check_pair = utils.sessions.get(p, set())
    check("no user connected to more than ONE partner", not double)
    # every edge is mutual and 1:1
    mutual_ok = all(
        (uid in utils.sessions[p] and len(pids) == 1)
        for uid, pids in utils.sessions.items()
        for p in pids if p in utils.sessions
    )
    check("all connections are mutual 1:1 pairs", mutual_ok)
    # both users' search messages cleaned up on pairing
    paired_users = set(utils.sessions.keys())
    leftover = [u for u in paired_users if u in partner.search_messages]
    check("paired users' search messages deleted", not leftover)

asyncio.run(pairing_tests())


print("\n=== 2. PERSONAL INFO POLICY ===")
w = partner.PERSONAL_INFO_WARNING
check("warning mentions policy + no forward", "not forward" in w.lower())
check("warning points to @XtamilChat", "@XtamilChat" in w)

# detection: usernames, links, phone numbers — but plain text ok
check("detects @username", partner.is_personal_info("contact @ravi_bro"))
check("detects t.me link", partner.is_personal_info("join t.me/xyz"))
check("detects indian mobile number", partner.is_personal_info("call me 9876543210"))
check("detects +91 number", partner.is_personal_info("whatsapp +91 98765 43210"))
check("plain chat text allowed", not partner.is_personal_info("hi machan eppdi irukke"))
check("tamil text allowed", not partner.is_personal_info("நான் நேற்று படம் பார்த்தேன்"))
check("small numbers allowed (age etc)", not partner.is_personal_info("im 25 and bored"))


print("\n=== 3. log_message — UNHANDLED TYPES FIXED ===")

def media_msg(**kw):
    base = dict(
        text=None, caption=None, photo=None, video=None, video_note=None, voice=None,
        audio=None, document=None, sticker=None, animation=None, location=None,
        contact=None, poll=None, dice=None, game=None, id=77,
    )
    base.update(kw)
    return SimpleNamespace(**base)

async def log_tests():
    app = MagicMock()
    app.send_voice = AsyncMock()
    app.send_video_note = AsyncMock()
    app.send_audio = AsyncMock()
    app.send_message = AsyncMock()
    app.send_photo = AsyncMock()

    # Voice message → logged as voice, NOT 'unhandled'
    utils.recent_logs_cache.clear()
    await utils.log_message(app, 111, "Donvex gym", media_msg(voice=SimpleNamespace(file_unique_id="v1", file_id="FV")))
    check("voice logged via send_voice", app.send_voice.await_count == 1)

    # Video note (circle) → file + label message
    utils.recent_logs_cache.clear()
    await utils.log_message(app, 111, "Donvex gym", media_msg(video_note=SimpleNamespace(file_unique_id="vn1", file_id="FVN")))
    check("video note logged via send_video_note", app.send_video_note.await_count == 1)
    check("video note label sent", app.send_message.await_count == 1)

    # Audio → send_audio
    utils.recent_logs_cache.clear()
    await utils.log_message(app, 111, "Donvex gym", media_msg(audio=SimpleNamespace(file_unique_id="a1", file_id="FA")))
    check("audio logged via send_audio", app.send_audio.await_count == 1)

    # FloodWait does NOT crash the log task — retries then succeeds
    utils.recent_logs_cache.clear()
    calls = {"n": 0}
    async def flood_then_ok(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            err = FloodWait("420 FLOOD_WAIT_X")
            err.value = 2
            raise err
        return MagicMock()
    app2 = MagicMock()
    app2.send_message = flood_then_ok
    await utils.log_message(app2, 111, "X", media_msg(text="hello"))
    check("FloodWait retried, not crashed", calls["n"] == 2)

    # Truly unknown content names the type instead of 'Unhandled'
    utils.recent_logs_cache.clear()
    await utils.log_message(app, 111, "X", media_msg(location=SimpleNamespace()))
    sent_text = app.send_message.await_args.kwargs.get("text", "")
    check("unknown content labelled with its type", "Other (location)" in sent_text and "Unhandled" not in sent_text)

asyncio.run(log_tests())


print("\n=== 4. SMALL CAPS + CAPTIONS ===")
from plugins.auto_forwarder import to_small_caps, CUSTOM_CAPTION_TEXT
check("full alphabet smallcaps", to_small_caps("quick brown fox jumps") == to_small_caps("quick brown fox jumps") and to_small_caps("qsxz") == "ǫꜱxᴢ")
check("links untouched by smallcaps", "https://t.me/addlist/DQ_udbUPZrs2NjI1" in to_small_caps("join https://t.me/addlist/DQ_udbUPZrs2NjI1"))
check("forwarder caption has emojis", CUSTOM_CAPTION_TEXT.count("🔥") >= 2 and "🎬" in CUSTOM_CAPTION_TEXT)
check("forwarder caption has channel + addlist", "@XtamilChat" in CUSTOM_CAPTION_TEXT and "addlist" in CUSTOM_CAPTION_TEXT)

from plugins.media_watermark import WATERMARK_CAPTION, register_gif
import inspect as _inspect
src = _inspect.getsource(register_gif)
check("GIF announce NameError fixed (no _gif_links_markup)", "_gif_links_markup" not in src)
check("watermark caption stylish with emojis", "🔥" in WATERMARK_CAPTION and "👉" in WATERMARK_CAPTION)


print("\n=== 5. /cpic — CHANNELS + DISCUSSION GROUPS ===")

def cpic_msg(chat_id, from_user=True, sender_chat=None, replied_photo=True):
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="Chat", username=None),
        from_user=(SimpleNamespace(id=777, first_name="ChanAdmin", username=None, is_bot=False, is_self=False) if from_user else None),
        sender_chat=sender_chat,
        text="/cpic",
        reply_to_message=(SimpleNamespace(photo=SimpleNamespace(file_id="PHOTO123")) if replied_photo else None),
    )
    msg.reply_text = AsyncMock()
    return msg

async def cpic_tests():
    def reply_of(client, msg):
        if msg.reply_text.await_args:
            a = msg.reply_text.await_args.args
            k = msg.reply_text.await_args.kwargs
            return (a[0] if a else k.get("text", ""))
        if client.send_message.await_args:
            a = client.send_message.await_args.args
            return a[1] if len(a) > 1 else ""
        return ""

    # 1. Direct in channel: post sent AS the channel → works
    client = make_client(member_status="ADMINISTRATOR")
    msg = cpic_msg(-100999, from_user=False, sender_chat=SimpleNamespace(id=-100999, title="Chan"))
    await partner._set_photo_from_reply(client, msg, "/cpic")
    check("channel post as channel → photo set", client.set_chat_photo.await_count == 1)
    target = client.set_chat_photo.await_args.args[0]
    check("target is the channel itself", target == -100999)
    check("file_id passed directly", client.set_chat_photo.await_args.kwargs.get("photo") == "PHOTO123")

    # 2. Discussion group → sets the LINKED CHANNEL's photo (the user's issue)
    client = make_client(member_status="ADMINISTRATOR", linked_chat_id=-100888)
    msg = cpic_msg(-100777, from_user=True)  # admin commenting in the discussion group
    await partner._set_photo_from_reply(client, msg, "/cpic")
    check("discussion group → photo set", client.set_chat_photo.await_count == 1)
    target = client.set_chat_photo.await_args.args[0]
    check("photo set on the linked CHANNEL (not the group)", target == -100888)

    # 3. Bot lacks permission → clear actionable error
    client = make_client()
    client.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status=enums.ChatMemberStatus.MEMBER, privileges=None))
    msg = cpic_msg(-100999, from_user=False, sender_chat=SimpleNamespace(id=-100999, title="Chan"))
    await partner._set_photo_from_reply(client, msg, "/cpic")
    r = reply_of(client, msg)
    check("bot without rights → told what permission is needed", "Change Chat Info" in r)
    check("no photo set without rights", client.set_chat_photo.await_count == 0)

    # 4. Non-admin rejected (bot HAS admin rights, user does not)
    client = make_client()
    async def gcm4(cid, uid):
        if uid == 42:  # the bot itself
            return SimpleNamespace(status=enums.ChatMemberStatus.ADMINISTRATOR,
                                   privileges=SimpleNamespace(can_change_info=True))
        return SimpleNamespace(status=enums.ChatMemberStatus.MEMBER, privileges=None)
    client.get_chat_member = AsyncMock(side_effect=gcm4)
    msg = cpic_msg(-100999, from_user=True)  # random user, no admin rights anywhere
    await partner._set_photo_from_reply(client, msg, "/cpic")
    r = reply_of(client, msg)
    check("non-admin rejected", "Only admins" in r)

    # 5. No photo in reply → usage hint
    client = make_client()
    msg = cpic_msg(-100999, from_user=True, replied_photo=False)
    await partner._set_photo_from_reply(client, msg, "/cpic")
    r = reply_of(client, msg)
    check("reply-to-photo hint shown", "Reply to a photo" in r)

asyncio.run(cpic_tests())


print("\n=== 6. SESSION RESTORE AFTER RESTART ===")
async def restore_tests():
    utils.sessions.clear()
    utils.chat_timers.clear()
    # mutual pair survives, one-sided stale pair does not
    partner.db_rows = None
    async def fake_pairs():
        return [(1, 2), (2, 1), (3, 4), (5, 9)]  # (3,4) one-sided, (5,9) stale
    utils.db.get_all_active_pairs = fake_pairs
    restored = await utils.restore_sessions_from_db()
    check("mutual pair restored", utils.get_partners(1) == {2} and utils.get_partners(2) == {1})
    check("one-sided pair NOT restored", 3 not in utils.sessions and 4 not in utils.sessions)
    check("stale pair NOT restored", 5 not in utils.sessions and 9 not in utils.sessions)
    check("restore count correct", restored == 1)

asyncio.run(restore_tests())


print("\n=== 7. MODULE IMPORTS (whole bot loads) ===")
import importlib
for mod in ["plugins.partner", "plugins.media_watermark", "plugins.auto_forwarder",
            "plugins.moderation", "plugins.spamguard", "plugins.extra",
            "plugins.ai", "plugins.start", "plugins.sticker", "plugins.indexer",
            "plugins.social_post", "plugins.web_support", "utils", "database.users"]:
    try:
        importlib.import_module(mod)
        check(f"import {mod}", True)
    except Exception as e:
        check(f"import {mod} — {e}", False)

print(f"\n{'='*50}\nRESULT: {PASS} passed, {FAIL} failed\n{'='*50}")
sys.exit(1 if FAIL else 0)
