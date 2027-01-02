# tests/test_production_fixes.py — fixes for the production log errors:
# 1. "Set changed size during iteration" (idle checker crash)
# 2. cpic "Only admins" on channel posts (from_user=None, sender_chat=None)
# Run: python -I tests/test_production_fixes.py  (from the anonchat repo root)
import os
import sys
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("BOT_TOKEN", "123456:test")
os.environ.setdefault("API_ID", "123456")
os.environ.setdefault("API_HASH", "abcdef0123456789")
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pyrogram import enums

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


import utils
import plugins.partner as partner
import config


print("\n=== 1. IDLE CHECKER — 'Set changed size during iteration' FIX ===")

async def idle_tests():
    # fake DB
    utils.db.reset_partners = AsyncMock()
    utils.db.update_status = AsyncMock()

    client = MagicMock()
    client.send_message = AsyncMock()

    # 1. get_partners returns a COPY — mutating it must not touch sessions
    utils.sessions.clear()
    utils.chat_timers.clear()
    utils.set_partner(10, 20)
    p = utils.get_partners(10)
    p.discard(20)
    check("get_partners returns a copy", utils.get_partners(10) == {20})

    # 2. The exact production crash: idle user with partner → sweep must
    #    disconnect without RuntimeError and survive
    utils.sessions.clear()
    utils.chat_timers.clear()
    utils.set_partner(30, 40)
    utils.chat_timers[30] = datetime.utcnow() - timedelta(minutes=31)
    try:
        await utils._sweep_idle_chats_once(client)
        check("idle sweep runs without RuntimeError", True)
    except RuntimeError as e:
        check(f"idle sweep runs without RuntimeError — {e}", False)

    check("idle user disconnected from partner", utils.get_partners(30) == set() and utils.get_partners(40) == set())
    check("both users notified of closure", client.send_message.await_count == 2)

    # 3. Multi-partner idle: user 50 chatting with 60 and 70, all idle
    utils.sessions.clear()
    utils.chat_timers.clear()
    utils.set_partner(50, 60)
    utils.set_partner(50, 70)
    utils.chat_timers[50] = datetime.utcnow() - timedelta(minutes=35)
    await utils._sweep_idle_chats_once(client)
    check("idle multi-partner user fully disconnected",
          utils.get_partners(50) == set() and utils.get_partners(60) == set() and utils.get_partners(70) == set())

    # 4. Active chat NOT disconnected
    utils.sessions.clear()
    utils.chat_timers.clear()
    utils.set_partner(80, 90)
    utils.chat_timers[80] = datetime.utcnow()  # just now
    await utils._sweep_idle_chats_once(client)
    check("active chat stays connected", utils.get_partners(80) == {90})

    # 5. A crashing user (send fails hard / db raises) never kills the sweep
    utils.sessions.clear()
    utils.chat_timers.clear()
    utils.set_partner(100, 110)
    utils.chat_timers[100] = datetime.utcnow() - timedelta(minutes=40)

    async def exploding_send(*a, **k):
        raise RuntimeError("boom")
    bad_client = MagicMock()
    bad_client.send_message = exploding_send

    async def exploding_reset(*a, **k):
        raise RuntimeError("db down")
    utils.db.reset_partners = exploding_reset

    try:
        await utils._sweep_idle_chats_once(bad_client)
        check("sweep survives crashing sends/db", True)
    except Exception as e:
        check(f"sweep survives crashing sends/db — {e}", False)
    # connections still removed despite notify failures
    check("connections removed even when notify fails", utils.get_partners(100) == set())

asyncio.run(idle_tests())


print("\n=== 2. CPIC — CHANNEL POST AUTHORIZATION (from_user=None) ===")

ADMIN = enums.ChatMemberStatus.ADMINISTRATOR
MEMBER = enums.ChatMemberStatus.MEMBER

def cpic_msg(chat_type, chat_id, from_user=True, sender_chat=None):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="Chat", type=chat_type),
        from_user=(SimpleNamespace(id=777, first_name="ChanAdmin", username=None, is_bot=False, is_self=False) if from_user else None),
        sender_chat=sender_chat,
    )

def make_cpic_client(status_fn):
    client = MagicMock()
    client.get_chat_member = AsyncMock(side_effect=status_fn)
    client.get_me = AsyncMock(return_value=SimpleNamespace(id=42))
    return client

async def cpic_auth_tests():
    # 1. THE PRODUCTION CASE: channel post, from_user=None, sender_chat=None
    #    → previously "Only admins can use this command"; now authorized
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=MEMBER))
    msg = cpic_msg(enums.ChatType.CHANNEL, -100999, from_user=False, sender_chat=None)
    ok = await partner._sender_can_manage_chat(client, msg, -100999)
    check("channel post (no sender) → authorized (was the bug)", ok is True)

    # 2. Channel post in a channel targeting its own id — same thing
    msg = cpic_msg(enums.ChatType.CHANNEL, -100888, from_user=False, sender_chat=None)
    ok = await partner._sender_can_manage_chat(client, msg, -100888)
    check("channel post targeting own channel → authorized", ok is True)

    # 3. A GROUP message with from_user=None must NOT be auto-authorized
    #    (groups always carry a sender; if somehow missing, stay strict)
    msg = cpic_msg(enums.ChatType.GROUP, -123, from_user=False, sender_chat=None)
    ok = await partner._sender_can_manage_chat(client, msg, -123)
    check("group message without sender → still denied", ok is False)

    # 4. Superuser (global admin) still authorized anywhere
    msg = cpic_msg(enums.ChatType.CHANNEL, -100777, from_user=False, sender_chat=None)
    msg.from_user = SimpleNamespace(id=config.ADMIN_IDS[0], first_name="Owner", is_bot=False, is_self=False)
    ok = await partner._sender_can_manage_chat(client, msg, -100777)
    check("global bot admin still authorized", ok is True)

asyncio.run(cpic_auth_tests())


print("\n=== 3. CPIC — TARGET RESOLUTION (channel vs discussion group) ===")

async def target_tests():
    from pyrogram import raw

    # 1. CHANNEL post → target is the channel itself, GetFullChannel NEVER called
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    client.invoke = AsyncMock()  # would raise if called
    msg = cpic_msg(enums.ChatType.CHANNEL, -100555, from_user=False)
    target, title, linked = await partner._resolve_photo_target(client, msg)
    check("channel post → target is the channel itself", target == -100555 and linked is False)
    check("no GetFullChannel call for channels (PEER_ID_INVALID noise gone)",
          client.invoke.await_count == 0)

    # 2. DISCUSSION GROUP (supergroup) with linked channel → targets the channel
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    full = SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=-100555))
    client.invoke = AsyncMock(return_value=full)
    async def fake_get_chat(cid):
        return SimpleNamespace(id=cid, title="The Channel")
    client.get_chat = AsyncMock(side_effect=fake_get_chat)
    client.resolve_peer = AsyncMock(return_value=SimpleNamespace())
    msg = cpic_msg(enums.ChatType.SUPERGROUP, -100444, from_user=True)
    target, title, linked = await partner._resolve_photo_target(client, msg)
    check("discussion group → target is the linked CHANNEL", target == -100555 and linked is True)

    # 3. Linked channel exists but unreachable (bot not added) → None signal
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    client.invoke = AsyncMock(return_value=full)
    async def failing_get_chat(cid):
        raise Exception("PEER_ID_INVALID")
    client.get_chat = AsyncMock(side_effect=failing_get_chat)
    client.resolve_peer = AsyncMock(return_value=SimpleNamespace())
    target, title, linked = await partner._resolve_photo_target(client, msg)
    check("unreachable linked channel → None signal", target is None)

    # 4. _set_photo_from_reply shows the clear "add me to the channel" error
    client2 = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    m2 = cpic_msg(enums.ChatType.SUPERGROUP, -100444, from_user=True)
    m2.reply_text = AsyncMock()
    m2.reply_to_message = SimpleNamespace(photo=SimpleNamespace(file_id="P"))
    async def resolve_none(c, m):
        return None, "the linked channel", False
    orig = partner._resolve_photo_target
    partner._resolve_photo_target = resolve_none
    try:
        await partner._set_photo_from_reply(client2, m2, "/cpic")
        r = m2.reply_text.await_args.kwargs.get("text", "")
        check("unreachable channel → actionable error shown",
              "Add me as an" in r and "admin" in r)
    finally:
        partner._resolve_photo_target = orig

    # 5. Normal group without linked channel → the group itself
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    full_no_link = SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=None))
    client.invoke = AsyncMock(return_value=full_no_link)
    client.resolve_peer = AsyncMock(return_value=SimpleNamespace())
    msg = cpic_msg(enums.ChatType.SUPERGROUP, -100333, from_user=True)
    target, title, linked = await partner._resolve_photo_target(client, msg)
    check("normal group (no link) → the group itself", target == -100333 and linked is False)

asyncio.run(target_tests())


print("\n=== 4. FULL CPIC FLOW — CHANNEL POST END-TO-END ===")
async def e2e_tests():
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(
        status=ADMIN, privileges=SimpleNamespace(can_change_info=True)))
    client.set_chat_photo = AsyncMock(return_value=True)
    client.invoke = AsyncMock()

    msg = cpic_msg(enums.ChatType.CHANNEL, -100222, from_user=False, sender_chat=None)
    msg.reply_text = AsyncMock()
    msg.reply_to_message = SimpleNamespace(photo=SimpleNamespace(file_id="PHOTO"))

    await partner._set_photo_from_reply(client, msg, "/cpic")
    check("channel post /cpic → photo set (production bug fixed)",
          client.set_chat_photo.await_count == 1)
    check("photo set on the CHANNEL", client.set_chat_photo.await_args.args[0] == -100222)
    check("success confirmation sent", "updated" in msg.reply_text.await_args.kwargs.get("text", ""))

asyncio.run(e2e_tests())


print(f"\n{'='*50}\nRESULT: {PASS} passed, {FAIL} failed\n{'='*50}")
sys.exit(1 if FAIL else 0)
