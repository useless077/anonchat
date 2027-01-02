
import asyncio
import logging
from typing import Optional

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import OperationFailure

from config import MONGO_URI, MONGO_DB_NAME

logger = logging.getLogger(__name__)


class Database:

    def __init__(self, mongo_uri: str, db_name: str):
        self.client = AsyncIOMotorClient(mongo_uri)
        self.db = self.client[db_name]

        # Collections
        self.users = self.db["users"]
        self.groups = self.db["groups"]
        self.ai_settings = self.db["ai_settings"]
        self.autodelete_settings = self.db["autodelete_settings"]
        self.spamguard_settings = self.db["spamguard_settings"]
        self.insta_sessions = self.db["insta_sessions"]
        self.forwarder_checkpoint = self.db["forwarder_checkpoint"]
        self.cache_col = self.db["bot_cache"]
        # Restart-safe auto-delete: every scheduled deletion is remembered
        # here, so a restart no longer cancels pending 1-hour deletions.
        self.pending_deletions = self.db["pending_deletions"]

    # ================= CONNECTION =================

    async def connect(self):
        await self.client.server_info()

    async def close(self):
        self.client.close()

    # ================= USERS =================

    async def add_user(
        self,
        user_id: int,
        profile: Optional[dict] = None,
        user_type: str = "user"
    ):
        existing = await self.users.find_one({"_id": user_id})

        if existing:
            update_fields = {}

            if profile is not None:
                update_fields["profile"] = profile

            if user_type is not None:
                update_fields["user_type"] = user_type

            if update_fields:
                await self.users.update_one(
                    {"_id": user_id},
                    {"$set": update_fields}
                )
        else:
            await self.users.insert_one({
                "_id": user_id,
                "profile": profile or {},
                "status": "idle",
                "partner_id": None,
                "user_type": user_type
            })

    async def get_user(self, user_id: int):
        return await self.users.find_one({"_id": user_id})

    async def get_all_users(self):
        cursor = self.users.find({}, {"_id": 1})
        return [doc["_id"] async for doc in cursor]

    async def remove_user(self, user_id: int):
        await self.users.delete_one({"_id": user_id})

    async def get_total_users(self):
        return await self.users.count_documents({})

    # ================= STATUS =================

    async def update_status(self, user_id: int, status: str):
        await self.users.update_one(
            {"_id": user_id},
            {"$set": {"status": status}},
            upsert=True
        )

    # ================= PARTNERS =================

    async def set_partner(self, user_id: int, partner_id: int):
        await self.users.update_one(
            {"_id": user_id},
            {"$set": {"partner_id": partner_id}},
            upsert=True
        )

    async def reset_partner(self, user_id: int):
        await self.users.update_one(
            {"_id": user_id},
            {"$set": {"partner_id": None}},
            upsert=True
        )

    async def set_partners_atomic(self, user1_id: int, user2_id: int):
        """Pair two users. Transactions were removed: MongoDB Atlas free
        tier repeatedly aborted them (NoSuchTransaction /
        TransientTransactionError) which broke pairings. Two plain updates
        with a short retry achieve the same result on any cluster."""
        for attempt in range(3):
            try:
                await self.users.update_one(
                    {"_id": user1_id},
                    {"$set": {"partner_id": user2_id}},
                    upsert=True
                )
                await self.users.update_one(
                    {"_id": user2_id},
                    {"$set": {"partner_id": user1_id}},
                    upsert=True
                )
                return
            except OperationFailure as e:
                if attempt < 2 and e.has_error_label("TransientTransactionError"):
                    await asyncio.sleep(0.1)
                else:
                    raise

    async def reset_partners(self, user1: int, user2: int):
        await asyncio.gather(
            self.reset_partner(user1),
            self.reset_partner(user2)
        )

    async def get_active_chats(self):
        active_users = await self.users.count_documents(
            {"partner_id": {"$ne": None}}
        )
        return active_users // 2

    async def get_all_active_pairs(self):
        """All (user_id, partner_id) rows where partner_id is set — used to
        rebuild in-memory sessions after a restart."""
        cursor = self.users.find({"partner_id": {"$ne": None}}, {"_id": 1, "partner_id": 1})
        return [(doc["_id"], doc["partner_id"]) async for doc in cursor]

    # ================= GROUPS =================

    async def add_group(self, chat_id: int, title: str):
        await self.groups.update_one(
            {"_id": chat_id},
            {"$setOnInsert": {"title": title}},
            upsert=True
        )

    async def remove_group(self, chat_id: int):
        await self.groups.delete_one({"_id": chat_id})

    async def get_all_groups(self):
        cursor = self.groups.find({})
        return [doc async for doc in cursor]

    async def get_total_groups(self):
        return await self.groups.count_documents({})

    # ================= AI =================

    async def get_ai_status(self, chat_id: int):
        data = await self.ai_settings.find_one({"_id": chat_id})
        return bool(data and data.get("ai_enabled", False))

    async def set_ai_status(self, chat_id: int, status: bool):
        await self.ai_settings.update_one(
            {"_id": chat_id},
            {"$set": {"ai_enabled": status}},
            upsert=True
        )

    async def get_all_ai_enabled_chats(self):
        cursor = self.ai_settings.find({"ai_enabled": True})
        return [doc["_id"] async for doc in cursor]

    # ================= AUTODELETE =================

    async def get_autodelete_status(self, chat_id: int):
        data = await self.autodelete_settings.find_one({"_id": chat_id})
        return bool(data and data.get("autodelete_enabled", False))

    async def set_autodelete_status(self, chat_id: int, status: bool):
        await self.autodelete_settings.update_one(
            {"_id": chat_id},
            {"$set": {"autodelete_enabled": status}},
            upsert=True
        )

    async def get_all_autodelete_enabled_chats(self):
        cursor = self.autodelete_settings.find(
            {"autodelete_enabled": True}
        )
        return [doc["_id"] async for doc in cursor]

    # ================= SPAMGUARD =================

    async def get_spamguard_status(self, chat_id: int):
        data = await self.spamguard_settings.find_one({"_id": chat_id})
        return bool(data and data.get("spamguard_enabled", False))

    async def set_spamguard_status(self, chat_id: int, status: bool):
        await self.spamguard_settings.update_one(
            {"_id": chat_id},
            {"$set": {"spamguard_enabled": status}},
            upsert=True
        )

    async def get_all_spamguard_enabled_chats(self):
        cursor = self.spamguard_settings.find(
            {"spamguard_enabled": True}
        )
        return [doc["_id"] async for doc in cursor]

    # ================= FORWARDER CHECKPOINT =================

    async def get_forwarder_checkpoint(self, source_id):
        try:
            data = await self.forwarder_checkpoint.find_one(
                {"_id": "forwarder_checkpoint"}
            )
            return data.get(str(source_id), 0) if data else 0

        except Exception as e:
            logger.error(f"[DB] Checkpoint read error: {e}")
            return 0

    async def save_forwarder_checkpoint(self, source_id, index):
        try:
            await self.forwarder_checkpoint.update_one(
                {"_id": "forwarder_checkpoint"},
                {"$set": {str(source_id): index}},
                upsert=True
            )

        except Exception as e:
            logger.error(f"[DB] Checkpoint save error: {e}")

    # ================= PENDING DELETIONS (restart-safe auto-delete) =================
    async def add_pending_deletion(self, chat_id, message_ids, delete_at_epoch: float):
        """Remember a scheduled deletion so it survives bot restarts.
        delete_at_epoch = unix seconds (float)."""
        result = await self.pending_deletions.insert_one({
            "chat_id": chat_id,
            "message_ids": list(message_ids),
            "delete_at": delete_at_epoch,
        })
        return result.inserted_id

    async def get_pending_deletions(self):
        cursor = self.pending_deletions.find({})
        return [doc async for doc in cursor]

    async def remove_pending_deletion(self, doc_id):
        await self.pending_deletions.delete_one({"_id": doc_id})

    # ================= VIDEO CACHE / AUTO FORWARDER =================

    async def get_video_list_db(self, source_id):
        try:
            data = await self.cache_col.find_one(
                {"_id": f"video_list_{source_id}"}
            )

            if data and isinstance(data.get("ids"), list):
                return data["ids"]

            return []

        except Exception as e:
            logger.error(
                f"[DB] Get video list error for {source_id}: {e}"
            )
            return []

    async def save_video_list_db(self, source_id, video_ids):
        try:
            await self.cache_col.update_one(
                {"_id": f"video_list_{source_id}"},
                {"$set": {"ids": list(set(video_ids))}},
                upsert=True
            )

            return True

        except Exception as e:
            logger.error(f"[DB] Save video list error: {e}")
            return False

    async def append_video_id(self, source_id, msg_id):
        try:
            result = await self.cache_col.update_one(
                {"_id": f"video_list_{source_id}"},
                {"$addToSet": {"ids": msg_id}},
                upsert=True
            )

            # True = newly inserted
            # False = already exists
            return (
                result.modified_count > 0
                or result.upserted_id is not None
            )

        except Exception as e:
            logger.error(f"[DB] Append video ID error: {e}")
            return False

    # ================= MEDIA GROUP =================

    async def get_media_groups_db(self):
        try:
            data = await self.cache_col.find_one(
                {"_id": "processed_media_groups"}
            )

            if data and isinstance(data.get("ids"), list):
                return set(data["ids"])

            return set()

        except Exception as e:
            logger.error(f"[DB] Get media groups error: {e}")
            return set()

    async def add_media_group_db(self, group_id):
        try:
            await self.cache_col.update_one(
                {"_id": "processed_media_groups"},
                {"$addToSet": {"ids": group_id}},
                upsert=True
            )

            return True

        except Exception as e:
            logger.error(f"[DB] Media group error: {e}")
            return False

    # ================= GIF LIBRARY =================
    # Watermarked GIFs are stored in the GIF channel; their message ids are
    # tracked here so announcement deep links can hand them out on request.

    async def get_gif_list(self) -> list:
        """Message ids of all library GIFs, oldest first."""
        doc = await self.cache_col.find_one({"_id": "gif_list"})
        return (doc or {}).get("msgs", [])

    async def append_gif(self, msg_id: int):
        await self.cache_col.update_one(
            {"_id": "gif_list"},
            {"$push": {"msgs": msg_id}},
            upsert=True
        )

    async def get_gif_announcement(self) -> dict:
        """Current announcement message: {"msg_id": int, "gifs": [ids]}."""
        doc = await self.cache_col.find_one({"_id": "gif_announcement"})
        return doc or {"msg_id": None, "gifs": []}

    async def set_gif_announcement(self, msg_id: int, gifs: list):
        await self.cache_col.update_one(
            {"_id": "gif_announcement"},
            {"$set": {"msg_id": msg_id, "gifs": gifs}},
            upsert=True
        )


# ================= INSTANCE =================

db = Database(MONGO_URI, MONGO_DB_NAME)
