# tests/test_restart_fixes.py — restart-safe auto-delete, cpic permissions,
# group /start cleanup, link retention.
# Run: python -I tests/test_restart_fixes.py  (from the anonchat repo root)
import os
import sys
import asyncio
import time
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


print("\n=== 1. DB-BACKED SCHEDULE_DELETION (restart-safe) ===")
import utils
import database.users as dbmod

# --- fake the DB layer so no Mongo is needed ---
stored = {}          # doc_id -> doc
next_id = [0]

async def fake_add(chat_id, message_ids, delete_at_epoch):
    next_id[0] += 1
    stored[next_id[0]] = {"_id": next_id[0], "chat_id": chat_id,
                          "message_ids": list(message_ids), "delete_at": delete_at_epoch}
    return next_id[0]

async def fake_get():
    return list(stored.values())

async def fake_remove(doc_id):
    stored.pop(doc_id, None)

utils.db.add_pending_deletion = fake_add
utils.db.get_pending_deletions = fake_get
utils.db.remove_pending_deletion = fake_remove


def make_client():
    client = MagicMock()
    client.delete_messages = AsyncMock(return_value=True)
    loop = MagicMock()
    loop.create_task = lambda coro: asyncio.ensure_future(coro)
    client.loop = loop
    return client


async def schedule_tests():
    client = make_client()

    # 1. scheduling writes the job to the DB immediately
    task = asyncio.ensure_future(utils.schedule_deletion(client, 111, [55], delay=3600))
    await asyncio.sleep(0.05)
    check("deletion persisted to DB on schedule", len(stored) == 1)
    doc = list(stored.values())[0]
    check("DB doc has chat + message ids", doc["chat_id"] == 111 and doc["message_ids"] == [55])
    check("DB delete_at is ~1 hour in the future", 3500 < doc["delete_at"] - time.time() <= 3600)

    # 2. short deletion runs and cleans up its DB entry
    task2 = asyncio.ensure_future(utils.schedule_deletion(client, 222, [66], delay=0.05))
    await asyncio.sleep(0.3)
    check("short deletion executed", client.delete_messages.await_count == 1)
    check("DB entry removed after deletion", len(stored) == 1)  # only the 1-hour one remains
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    task2.cancel()

asyncio.run(schedule_tests())


print("\n=== 2. RESTART SWEEPER (resume_pending_deletions) ===")
async def sweeper_tests():
    client = make_client()
    now = time.time()

    # simulate entries left over from before a restart:
    stored.clear()
    stored[1] = {"_id": 1, "chat_id": -100111, "message_ids": [10], "delete_at": now - 300}      # overdue 5 min
    stored[2] = {"_id": 2, "chat_id": -100222, "message_ids": [20], "delete_at": now + 1800}                          # 30 min left
    stored[3] = {"_id": 3, "chat_id": -100333, "message_ids": [], "delete_at": now}                                   # corrupt
    stored[4] = {"_id": 4, "chat_id": -100444, "message_ids": [40], "delete_at": now - 99999}                         # very old

    await utils.resume_pending_deletions(client)
    await asyncio.sleep(1.5)

    # overdue jobs (1 and 4) deleted immediately; corrupt (3) dropped;
    # future job (2) still pending and not yet deleted
    deleted_calls = [c.args for c in client.delete_messages.await_args_list]
    check("overdue deletion executed immediately", (-100111, [10]) in deleted_calls)
    check("very old overdue deletion executed", (-100444, [40]) in deleted_calls)
    check("corrupt entry dropped from DB", 3 not in stored)
    check("future job still pending (not deleted yet)", 2 in stored and (-100222, [20]) not in deleted_calls)
    check("completed jobs removed from DB", 1 not in stored and 4 not in stored)

asyncio.run(sweeper_tests())


print("\n=== 3. LINK RETENTION (text with links deleted in PM) ===")
check("https link detected", utils.text_has_link("check https://example.com/x"))
check("bare domain detected", utils.text_has_link("go google.com now"))
check("t.me link detected", utils.text_has_link("join t.me/xyz"))
check("plain text NOT a link", not utils.text_has_link("hi machan eppdi irukke"))
check("tamil text NOT a link", not utils.text_has_link("நான் நேற்று படம் பார்த்தேன்"))
check("empty text NOT a link", not utils.text_has_link(""))

# relay retention decision mirrors the new policy
def retention_needed(text):
    return (not text) or utils.text_has_link(text or "")

check("media (no text) → retained+deleted", retention_needed(None) is True)
check("link text → retained+deleted", retention_needed("see https://x.com") is True)
check("plain chat text → stays", retention_needed("just chatting normally") is False)


print("\n=== 4. /cpic PERMISSIONS (fixed) ===")
import plugins.partner as partner
import config
DG, CH, OT, GG = -100111, -100222, -100333, -100444

def cpic_msg(chat_id, from_user=True, sender_chat=None):
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="Chat", username=None),
        from_user=(SimpleNamespace(id=777, first_name="Admin", username=None, is_bot=False, is_self=False) if from_user else None),
        sender_chat=sender_chat,
    )
    return msg

def make_cpic_client(status_fn):
    client = MagicMock()
    client.get_chat_member = AsyncMock(side_effect=status_fn)
    return client

async def cpic_tests():
    ADMIN = enums.ChatMemberStatus.ADMINISTRATOR
    MEMBER = enums.ChatMemberStatus.MEMBER

    # 1. Anonymous admin in the DISCUSSION GROUP (sender = group itself),
    #    target = the linked channel → ALLOWED (was wrongly denied before)
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=MEMBER))
    msg = cpic_msg(DG, from_user=False, sender_chat=SimpleNamespace(id=DG, title="Discussion"))
    ok = await partner._sender_can_manage_chat(client, msg, CH, is_linked=True)
    check("anonymous admin in discussion group → allowed", ok is True)

    # 2. Group admin (personal account) in the linked discussion group → ALLOWED
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN))
    msg = cpic_msg(DG, from_user=True)
    ok = await partner._sender_can_manage_chat(client, msg, CH, is_linked=True)
    check("discussion-group admin (personal) → allowed", ok is True)

    # 3. Post sent AS the channel itself → ALLOWED
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=MEMBER))
    msg = cpic_msg(CH, from_user=False, sender_chat=SimpleNamespace(id=CH, title="Chan"))
    ok = await partner._sender_can_manage_chat(client, msg, CH)
    check("post as the channel → allowed", ok is True)

    # 4. Regular admin of the TARGET channel → ALLOWED
    async def status(cid, uid):
        return SimpleNamespace(status=ADMIN if cid == CH else SimpleNamespace(status=MEMBER))
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN if cid == CH else MEMBER))
    msg = cpic_msg(DG, from_user=True)  # typing in discussion group
    ok = await partner._sender_can_manage_chat(client, msg, CH, is_linked=True)
    check("channel admin commenting in discussion → allowed", ok is True)

    # 5. Random non-admin in an unrelated group (no link to target) → DENIED
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=MEMBER))
    msg = cpic_msg(OT, from_user=True)
    ok = await partner._sender_can_manage_chat(client, msg, CH, is_linked=False)
    check("non-admin in unrelated chat → denied", ok is False)

    # 6. Group admin of an UNRELATED group (not linked to target) → DENIED
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=ADMIN if cid == OT else MEMBER))
    msg = cpic_msg(OT, from_user=True)
    ok = await partner._sender_can_manage_chat(client, msg, CH, is_linked=False)
    check("admin of unrelated group → denied (security kept)", ok is False)

    # 7. Global bot admin → ALLOWED
    client = make_cpic_client(lambda cid, uid: SimpleNamespace(status=MEMBER))
    msg = cpic_msg(OT, from_user=True)
    msg.from_user = SimpleNamespace(id=config.ADMIN_IDS[0], first_name="Owner", is_bot=False, is_self=False)
    ok = await partner._sender_can_manage_chat(client, msg, CH)
    check("global bot admin → allowed", ok is True)

asyncio.run(cpic_tests())


print("\n=== 5. GROUP /start CLEANUP (non-admin spam) ===")
import plugins.start as start_mod

async def start_tests():
    from pyrogram.types import InlineKeyboardMarkup

    async def run_start(member_status, from_id=555):
        client = MagicMock()
        client.me = SimpleNamespace(id=42)
        sent = SimpleNamespace(id=321)
        client.reply_text = AsyncMock(return_value=sent)
        client.delete_messages = AsyncMock(return_value=True)
        client.get_chat_member = AsyncMock(return_value=SimpleNamespace(
            status=member_status))
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=GG, title="G", username=None),
            from_user=SimpleNamespace(id=from_id, first_name="U", username=None, is_bot=False, is_self=False),
            sender_chat=None,
        )
        msg.delete = AsyncMock()
        msg.reply_text = AsyncMock(return_value=sent)
        loop = MagicMock()
        created = []
        loop.create_task = lambda coro: created.append(coro) and asyncio.ensure_future(coro)
        client.loop = loop
        await start_mod.group_start_cmd(client, msg)
        return client, msg, sent, created

    # Non-admin /start → command deleted + notice scheduled for 30s deletion
    client, msg, sent, created = await run_start(enums.ChatMemberStatus.MEMBER)
    check("non-admin /start command deleted", msg.delete.await_count == 1)
    check("non-admin notice scheduled to auto-delete (30s)", len(created) == 1)

    # Admin /start → notice stays (no deletion)
    client, msg, sent, created = await run_start(enums.ChatMemberStatus.ADMINISTRATOR)
    check("admin /start command kept", msg.delete.await_count == 0)
    check("admin notice kept (no auto-delete)", len(created) == 0)

    # Global bot admin → kept
    client, msg, sent, created = await run_start(enums.ChatMemberStatus.MEMBER, from_id=config.ADMIN_IDS[0])
    check("global admin /start kept", len(created) == 0)

    # Anonymous admin (sent as group) → kept
    client = MagicMock()
    client.me = SimpleNamespace(id=42)
    client.reply_text = AsyncMock(return_value=SimpleNamespace(id=321))
    loop = MagicMock()
    created = []
    loop.create_task = lambda coro: created.append(coro) and asyncio.ensure_future(coro)
    client.loop = loop
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=GG, title="G", username=None),
        from_user=None,
        sender_chat=SimpleNamespace(id=GG, title="G"),
    )
    msg.delete = AsyncMock()
    msg.reply_text = AsyncMock(return_value=SimpleNamespace(id=321))
    await start_mod.group_start_cmd(client, msg)
    check("anonymous admin /start kept", len(created) == 0)

asyncio.run(start_tests())


print("\n=== 6. FORWARDER USES SHARED RESTART-SAFE DELETION ===")
import inspect
import plugins.auto_forwarder as fwd
src = inspect.getsource(fwd)
check("old in-memory delete_after_delay removed", "async def delete_after_delay" not in src)
check("forwarder calls schedule_deletion", "schedule_deletion(client, chat_id, [sent.id]" in src)


print("\n=== 7. MODULE IMPORTS ===")
import importlib
for mod in ["plugins.partner", "plugins.start", "plugins.auto_forwarder",
            "plugins.spamguard", "plugins.extra", "utils", "database.users", "bot"]:
    try:
        importlib.import_module(mod)
        check(f"import {mod}", True)
    except Exception as e:
        check(f"import {mod} — {e}", False)

print(f"\n{'='*50}\nRESULT: {PASS} passed, {FAIL} failed\n{'='*50}")
sys.exit(1 if FAIL else 0)
