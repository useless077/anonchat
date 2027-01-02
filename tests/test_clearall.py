# tests/test_clearall.py — /clearall admin cleanup command tests (v2:
# pending-flush + anchor brute-force; bots cannot read history).
# Run: python -I tests/test_clearall.py  (from the anonchat repo root)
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


import plugins.admin_cleanup as cleanup


# ---------------- fake DB (pending_deletions) ----------------
stored = {}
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

cleanup.db = SimpleNamespace(
    add_pending_deletion=fake_add,
    get_pending_deletions=fake_get,
    remove_pending_deletion=fake_remove,
)


def make_client():
    client = MagicMock()
    client.delete_messages = AsyncMock(return_value=True)
    return client


def make_command_msg(text="/clearall", uid=1):
    m = SimpleNamespace(
        chat=SimpleNamespace(id=uid),
        from_user=SimpleNamespace(id=uid, first_name="Admin"),
        text=text, command=text.split(),
    )
    m.reply = AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock()))
    return m


print("\n=== 1. FLUSH MODE (/clearall) — delete all scheduled NOW ===")
async def flush_tests():
    stored.clear()
    stored[1] = {"_id": 1, "chat_id": 100, "message_ids": [11, 12], "delete_at": time.time() + 3000}
    stored[2] = {"_id": 2, "chat_id": 200, "message_ids": [21], "delete_at": time.time() + 2000}
    stored[3] = {"_id": 3, "chat_id": 300, "message_ids": [], "delete_at": time.time()}  # corrupt

    client = make_client()
    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client, m)

    calls = {c.args[0]: c.args[1] for c in client.delete_messages.await_args_list}
    check("chat 100 scheduled ids deleted now", calls.get(100) == [11, 12])
    check("chat 200 scheduled ids deleted now", calls.get(200) == [21])
    check("corrupt entry dropped silently", 300 not in calls)
    check("pending queue fully emptied", len(stored) == 0)

    summary = m.reply.return_value.edit_text.await_args.args[0]
    check("summary reports 2 chats cleaned", "Chats cleaned: `2`" in summary)
    check("summary reports 3 messages deleted", "Messages deleted: `3`" in summary)
    check("summary mentions deep clean hint", "/clearall all" in summary)

asyncio.run(flush_tests())


print("\n=== 2. DEEP MODE (/clearall all) — anchor brute-force sweep ===")
async def deep_tests():
    stored.clear()
    # chat 100 has recent tracked media at id 1050; chat 200 at id 500
    stored[1] = {"_id": 1, "chat_id": 100, "message_ids": [1040, 1050], "delete_at": time.time() + 3000}
    stored[2] = {"_id": 2, "chat_id": 200, "message_ids": [500], "delete_at": time.time() + 3000}

    client = make_client()
    m = make_command_msg("/clearall all", uid=1)
    await cleanup.clear_all_chats(client, m)

    calls = client.delete_messages.await_args_list
    by_chat = {}
    for c in calls:
        by_chat.setdefault(c.args[0], []).extend(c.args[1])

    check("chat 100 flushed ids deleted", set([1040, 1050]).issubset(set(by_chat.get(100, []))))
    check("chat 100 swept up to 1000 ids below anchor", len(by_chat.get(100, [])) >= cleanup.BRUTE_RANGE)
    check("chat 100 sweep starts at anchor-1000", min(by_chat.get(100, [])) == 50)
    check("chat 200 swept around its anchor", 500 in by_chat.get(200, []))
    check("deletions chunked to Telegram's 100 limit",
          all(len(c.args[1]) <= 100 for c in calls))
    check("pending queue emptied after deep clean", len(stored) == 0)

    summary = m.reply.return_value.edit_text.await_args.args[0]
    check("deep summary shows swept chats", "Chats deep-swept: `2`" in summary)
    check("48h Telegram limit explained", "48" in summary)

asyncio.run(deep_tests())


print("\n=== 3. DEEP MODE — admin chat never swept ===")
async def admin_skip_tests():
    stored.clear()
    stored[1] = {"_id": 1, "chat_id": 1, "message_ids": [900], "delete_at": time.time() + 3000}  # admin's chat

    client = make_client()
    m = make_command_msg("/clearall all", uid=1)
    await cleanup.clear_all_chats(client, m)

    calls = client.delete_messages.await_args_list
    admin_swept = [c for c in calls if c.args[0] == 1 and len(c.args[1]) > 10]
    check("admin chat flushed but never brute-swept", not admin_swept)

asyncio.run(admin_skip_tests())


print("\n=== 4. USAGE / EDGE CASES ===")
async def edge_tests():
    client = make_client()

    # unknown subcommand → usage help
    m = make_command_msg("/clearall bogus")
    await cleanup.clear_all_chats(client, m)
    r = str(m.reply.await_args.args)
    check("unknown arg → usage help", "Usage" in r)

    # empty pending → zero counts, no crash
    stored.clear()
    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client, m)
    summary = m.reply.return_value.edit_text.await_args.args[0]
    check("empty queue → zero counts", "Chats cleaned: `0`" in summary)

    # delete failure (blocked user) → counted as failed, entry still removed
    stored.clear()
    stored[1] = {"_id": 1, "chat_id": 700, "message_ids": [7], "delete_at": time.time() + 3000}
    client2 = make_client()
    client2.delete_messages = AsyncMock(side_effect=Exception("USER_IS_BLOCKED"))
    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client2, m)
    summary = m.reply.return_value.edit_text.await_args.args[0]
    check("blocked user counted as failed, not crashed", "Failed chats: `1`" in summary)

asyncio.run(edge_tests())


print("\n=== 5. FLOODWAIT HANDLING ===")
async def flood_tests():
    stored.clear()
    stored[1] = {"_id": 1, "chat_id": 800, "message_ids": [1, 2, 3], "delete_at": time.time() + 3000}

    calls = {"n": 0}
    async def flood_then_ok(chat_id, ids):
        calls["n"] += 1
        if calls["n"] == 1:
            err = __import__("pyrogram.errors", fromlist=["FloodWait"]).FloodWait("420 FLOOD_WAIT_X")
            err.value = 0
            raise err
        return True
    client = MagicMock()
    client.delete_messages = flood_then_ok

    ok = await cleanup._delete_ids_now(client, 800, [1, 2, 3])
    check("FloodWait retried, not crashed", ok is True and calls["n"] == 2)

asyncio.run(flood_tests())


print("\n=== 6. NO HISTORY ACCESS ATTEMPTED (bot-safe) ===")
import inspect
src = inspect.getsource(cleanup)
check("get_chat_history never used", "get_chat_history" not in src)
check("search_messages never used", "search_messages" not in src)


print("\n=== 7. IMPORTS (plugin loads with the bot) ===")
import importlib
for mod in ["plugins.admin_cleanup", "plugins.partner", "plugins.start", "utils", "database.users", "bot"]:
    try:
        importlib.import_module(mod)
        check(f"import {mod}", True)
    except Exception as e:
        check(f"import {mod} — {e}", False)

print(f"\n{'='*50}\nRESULT: {PASS} passed, {FAIL} failed\n{'='*50}")
sys.exit(1 if FAIL else 0)
