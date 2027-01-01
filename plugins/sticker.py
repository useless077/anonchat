import asyncio
import os
import re
from html import escape
import shutil
import tempfile
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait
from pyrogram import raw
from pyrogram.types import Sticker
from config import ADMIN_IDS

async def retry_floodwait(action):
    while True:
        try:
            return await action()
        except FloodWait as e:
            wait_time = int(getattr(e, "value", 1)) + 2
            print(f"[REPACK] FloodWait: waiting {wait_time}s")
            await asyncio.sleep(wait_time)

def make_pack_short_name(requested_name: str, bot_username: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9_]+", "_", requested_name).strip("_")
    base = re.sub(r"_+", "_", base)
    if not base or not base[0].isalpha():
        base = "pack_" + base
    suffix = f"_by_{bot_username.lower()}"
    base = base[:max(1, 64 - len(suffix))].rstrip("_")
    return f"{base}{suffix}"[:64]

@Client.on_message(filters.command("repack") & filters.reply & filters.user(ADMIN_IDS))
async def recreate_sticker_pack_reply(client: Client, message: Message):
    replied = message.reply_to_message
    if not replied or not replied.sticker:
        return await message.reply("Reply to a sticker that belongs to a sticker pack.")
    old_pack = replied.sticker.set_name
    if not old_pack:
        return await message.reply("This sticker is not part of a sticker pack.")
    if len(message.command) < 2:
        return await message.reply(
            "Usage: /repack new_pack_name New Pack Title\n"
            "Reply to any sticker from the pack you want to clone."
        )

    requested_name = message.command[1]
    new_title = " ".join(message.command[2:]).strip().strip('"') or requested_name
    if not 1 <= len(new_title) <= 64:
        return await message.reply("Pack title must be between 1 and 64 characters.")

    status = await message.reply("Fetching the original sticker pack...")
    temp_dir = tempfile.mkdtemp(prefix="repack_")
    try:
        # Pyrofork's high-level get_sticker_set() returns pack metadata only.
        # Fetch the raw Telegram result to access its actual sticker documents.
        raw_set = await client.invoke(
            raw.functions.messages.GetStickerSet(
                stickerset=raw.types.InputStickerSetShortName(
                    short_name=old_pack
                ),
                hash=0
            )
        )
        # The high-level StickerSet has metadata only; the raw API response
        # contains the actual sticker documents in .documents (not .stickers).
        if not hasattr(raw_set, "documents"):
            raise RuntimeError(
                "Unexpected Telegram response "
                f"{type(raw_set).__name__}: missing documents field"
            )
        documents = list(raw_set.documents or [])
        print(
            f"[REPACK] Raw sticker response: {type(raw_set).__name__}; "
            f"documents={len(documents)}"
        )
        if not documents:
            return await status.edit(
                "The original sticker pack returned no sticker documents."
            )

        # Convert raw Telegram documents into Pyrogram Sticker objects so
        # download_media receives valid file IDs and sticker metadata.
        stickers = []
        for document in documents:
            attributes = {
                type(attribute): attribute
                for attribute in (getattr(document, "attributes", []) or [])
            }
            sticker = await Sticker._parse(
                client,
                document,
                attributes
            )
            stickers.append(sticker)

        if not stickers:
            return await status.edit("The original sticker pack is empty.")

        me = await client.get_me()
        if not me.username:
            return await status.edit("Bot username is unavailable.")
        new_name = make_pack_short_name(requested_name, me.username)

        downloaded = []
        await status.edit(f"Downloading {len(stickers)} stickers...")
        for index, sticker in enumerate(stickers, start=1):
            if getattr(sticker, "is_video", False):
                extension = ".webm"
            elif getattr(sticker, "is_animated", False):
                extension = ".tgs"
            else:
                extension = ".webp"
            file_path = os.path.join(temp_dir, f"{index:03d}_{sticker.file_unique_id}{extension}")
            actual_path = await client.download_media(sticker.file_id, file_name=file_path)
            if not actual_path or not os.path.exists(actual_path):
                raise RuntimeError(f"Could not download sticker #{index}")
            downloaded.append((actual_path, sticker.emoji or "✨"))

        first_file, first_emoji = downloaded[0]
        await status.edit("Creating the new sticker pack...")
        await retry_floodwait(lambda: client.create_sticker_set(
            title=new_title,
            short_name=new_name,
            sticker=first_file,
            user_id=me.id,
            emoji=first_emoji
        ))

        count = 1
        for file_path, emoji in downloaded[1:]:
            await retry_floodwait(lambda: client.add_sticker_to_set(
                set_short_name=new_name,
                sticker=file_path,
                user_id=me.id,
                emoji=emoji
            ))
            count += 1
            if count % 5 == 0 or count == len(downloaded):
                await status.edit(f"Adding stickers... {count}/{len(downloaded)}")
            await asyncio.sleep(1)

        await status.edit(
            "Sticker pack cloned successfully!\n\n"
            f"Pack: https://t.me/addstickers/{new_name}\n"
            f"Short name: {new_name}\n"
            f"Stickers: {count}"
        )

        # Announce the newly created pack in the configured channel.
        pack_url = f"https://t.me/addstickers/{new_name}"
        announcement = (
            "Dear all 💐 🎊 😋\n\n"
            "Use our new sticker pack!\n\n"
            f"🔗 <a href=\"{pack_url}\">{escape(new_title)}</a>\n\n"
            "Keep supporting us ❤️"
        )
        try:
            await client.send_message(
                chat_id=-1003796839011,
                text=announcement,
                parse_mode="html",
                disable_web_page_preview=True
            )
            print(f"[REPACK] Announcement sent to channel for {new_name}")
        except Exception as announce_error:
            print(
                "[REPACK] Pack created, but channel announcement failed: "
                f"{type(announce_error).__name__}: {announce_error}"
            )
    except Exception as e:
        print(f"[REPACK ERROR] {type(e).__name__}: {e}")
        await status.edit(f"Sticker pack cloning failed: {e}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
