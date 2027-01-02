# tests/test_clearall.py — /clearall admin cleanup command tests.
# Run: python -I tests/test_clearall.py  (from the anonchat repo root)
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
import utils


def msg(id, date, text=None, caption=None, photo=False, sticker=False, service=False):
    return SimpleNamespace(
        id=id, date=date, text=text, caption=caption,
        photo=(SimpleNamespace(file_id="p") if photo else None),
        sticker=(SimpleNamespace(file_id="s") if sticker else None),
        service=service,
        video=None, video_note=None, animation=None, voice=None,
        audio=None, document=None,
    )


def make_client(chats_history):
    """chats_history: {chat_id: [messages newest-first]}"""
    client = MagicMock()
    client.delete_messages = AsyncMock(return_value=True)
    client.search_messages = MagicMock()

    def history_for(chat_id, limit=0):
        async def gen(*a, **k):
            for m in chats_history.get(chat_id, []):
                yield m
        return gen

    client.get_chat_history = MagicMock(side_effect=lambda chat_id, limit=0: history_for(chat_id, limit)())
    return client


def fake_db_users(uids):
    async def get_all_users():
        return list(uids)
    return SimpleNamespace(get_all_users=get_all_users)


def make_command_msg(text="/clearall", uid=1):
    m = SimpleNamespace(
        chat=SimpleNamespace(id=uid),
        from_user=SimpleNamespace(id=uid, first_name="Admin"),
        text=text, command=text.split(),
    )
    m.reply = AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock()))
    return m


NOW = datetime.utcnow()


async def command_tests():
    # fake DB with 3 users (admin=1 excluded from scanning)
    cleanup.db = fake_db_users([1, 2, 3, 4])

    history = {
        2: [  # normal user: media + link + plain text + old media
            msg(101, NOW, text="hello"),                       # plain text → keep
            msg(102, NOW, text="see https://x.com"),           # link → delete
            msg(103, NOW, photo=True, caption="pic"),          # media → delete
            msg(104, NOW - timedelta(hours=50), photo=True),   # too old → skip
            msg(105, NOW, text="tamil chat正常"),              # plain → keep
        ],
        3: [  # user with only clean text
            msg(201, NOW, text="just talking"),
        ],
        4: [  # sticker user
            msg(301, NOW, sticker=True),                       # sticker media → delete
        ],
    }
    client = make_client(history)
    m = make_command_msg("/clearall")

    await cleanup.clear_all_chats(client, m)

    # deleted: chat 2 → [102, 103]; chat 4 → [301]; chat 3 → nothing
    calls = {c.args[0]: c.args[1] for c in client.delete_messages.await_args_list}
    check("chat 2: link text + photo deleted", calls.get(2) == [102, 103])
    check("chat 4: sticker deleted", calls.get(4) == [301])
    check("chat 3: clean chat untouched", 3 not in calls)
    check("admin chat never scanned", 1 not in calls)

    summary = m.reply.return_value.edit_text.await_args.args[-1]
    check("summary shows chats scanned", "Chats scanned: `3`" in summary)
    check("summary shows cleaned chats", "Chats cleaned: `2`" in summary)
    check("summary shows deleted count", "Messages deleted: `3`" in summary)
    check("summary shows no failures", "Failed chats: `0`" in summary)

asyncio.run(command_tests())


print("\n=== 2. HOURS ARGUMENT VALIDATION ===")
async def arg_tests():
    client = make_client({})
    cleanup.db = fake_db_users([9])

    # invalid text arg
    m = make_command_msg("/clearall abc")
    await cleanup.clear_all_chats(client, m)
    r = str(m.reply.await_args.args)
    check("invalid arg → usage help", "Usage" in r and "1–47" in r)

    # too many hours
    m = make_command_msg("/clearall 100")
    await cleanup.clear_all_chats(client, m)
    r = str(m.reply.await_args.args)
    check("hours > 47 rejected (48h Telegram limit)", "48 hours" in r)

    # no users
    cleanup.db = fake_db_users([])
    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client, m)
    r = str(m.reply.await_args.args)
    check("empty DB → friendly message", "No users" in r)

asyncio.run(arg_tests())


print("\n=== 3. FAILED CHAT HANDLING (blocked users) ===")
async def failure_tests():
    cleanup.db = fake_db_users([1, 5, 6])

    client = make_client({})  # chat 5 history raises, chat 6 works clean
    def failing_history(chat_id, limit=0):
        if chat_id == 5:
            async def boom(*a, **k):
                raise Exception("USER_IS_BLOCKED")
                yield  # pragma: no cover
            return boom()
        async def gen(*a, **k):
            if False:
                yield
        return gen()
    client.get_chat_history = MagicMock(side_effect=failing_history)
    # search fallback also fails for 5
    def failing_search(chat_id, query="", limit=0):
        async def boom(*a, **k):
            if chat_id == 5:
                raise Exception("USER_IS_BLOCKED")
            if False:
                yield
        return boom()
    client.search_messages = MagicMock(side_effect=failing_search)

    m = make_command_msg("/clearall 10")
    await cleanup.clear_all_chats(client, m)
    summary = m.reply.return_value.edit_text.await_args.args[-1]
    check("blocked user counted as failed, not crashed", "Failed chats: `1`" in summary and "5" in summary)

asyncio.run(failure_tests())


print("\n=== 4. LARGE CHAT — CHUNKED DELETION (100 limit) ===")
async def chunk_tests():
    cleanup.db = fake_db_users([1, 7])
    # 250 deletable photo messages
    history = {7: [msg(i, NOW, photo=True) for i in range(1, 251)]}
    client = make_client(history)
    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client, m)

    calls = client.delete_messages.await_args_list
    sizes = [len(c.args[1]) for c in calls]
    check("deletion split into 100-id chunks", sizes == [100, 100, 50])
    summary = m.reply.return_value.edit_text.await_args.args[-1]
    check("all 250 counted as deleted", "Messages deleted: `250`" in summary)

asyncio.run(chunk_tests())


print("\n=== 5. SEARCH FALLBACK USED WHEN HISTORY REFUSED ===")
async def fallback_tests():
    cleanup.db = fake_db_users([1, 8])
    client = make_client({})

    # history raises; search yields a link message
    async def refused(chat_id, limit=0):
        async def gen(*a, **k):
            raise Exception("CHAT_ADMIN_REQUIRED")
            yield
        return gen()
    client.get_chat_history = MagicMock(side_effect=refused)
    async def search_gen(chat_id, query="", limit=0):
        yield msg(801, NOW, text="t.me/spam")
    client.search_messages = MagicMock(side_effect=search_gen)

    m = make_command_msg("/clearall")
    await cleanup.clear_all_chats(client, m)
    check("fallback search actually used", client.search_messages.called)
    calls = {c.args[0]: c.args[1] for c in client.delete_messages.await_args_list}
    check("link found via fallback and deleted", calls.get(8) == [801])

asyncio.run(fallback_tests())


print("\n=== 6. MEDIA / LINK DETECTION HELPERS ===")
check("photo is media", cleanup._is_media(msg(1, NOW, photo=True)))
check("sticker is media", cleanup._is_media(msg(1, NOW, sticker=True)))
check("plain text not media", not cleanup._is_media(msg(1, NOW, text="hi")))
check("link text flagged", utils.text_has_link("go t.me/abc"))
check("plain tamil text not flagged", not utils.text_has_link("வணக்கம் நண்பா"))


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
