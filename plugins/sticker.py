import asyncio
import os
import re
from html import escape
import shutil
import tempfile
import json
import aiohttp
from pyrogram import Client, filters, enums
from pyrogram.types import Message
from pyrogram.errors import FloodWait
from pyrogram import raw
from pyrogram.types import Sticker
from config import ADMIN_IDS, BOT_TOKEN, BOT_USERNAME
from database.users import db

async def retry_floodwait(action, status=None, label="Telegram request"):
    """Retry a Pyrogram request after FloodWait and show a live countdown."""
    while True:
        try:
            return await action()
        except FloodWait as e:
            wait_time = max(1, int(getattr(e, "value", 1)) + 1)
            print(f"[REPACK] FloodWait during {label}: waiting {wait_time}s")
            remaining = wait_time
            while remaining > 0:
                if status is not None:
                    try:
                        await status.edit(
                            f"⏳ Telegram rate limit — {label} will resume automatically.\n"
                            f"Please wait: <b>{remaining}s</b>"
                        )
                    except FloodWait as edit_wait:
                        remaining = max(remaining, int(getattr(edit_wait, "value", 1)))
                    except Exception:
                        pass
                step = min(5, remaining)
                await asyncio.sleep(step)
                remaining -= step
            print(f"[REPACK] FloodWait finished for {label}; retrying")

def make_pack_short_name(requested_name: str, bot_username: str, attempt: int = 1) -> str:
    """Telegram short name like `<base>[_<n>]_by_<bot>`; on a name clash the
    caller retries with attempt=2,3,... so packs auto-number themselves."""
    base = re.sub(r"[^a-zA-Z0-9_]+", "_", requested_name).strip("_")
    base = re.sub(r"_+", "_", base)
    if not base or not base[0].isalpha():
        base = "pack_" + base
    if attempt > 1:
        base = f"{base}_{attempt}"
    suffix = f"_by_{bot_username.lower()}"
    base = base[:max(1, 64 - len(suffix))].rstrip("_")
    return f"{base}{suffix}"[:64]


STICKER_INDEX_CHANNEL_ID = -1005759395606
STICKER_INDEX_STATE_ID = "sticker_pack_channel_index"


def build_sticker_index_text(packs):
    """Build a compact, three-links-per-row channel index."""
    rows = []
    for offset in range(0, len(packs), 3):
        row = packs[offset:offset + 3]
        rows.append("  |  ".join(
            f'<a href="{escape(item["url"], quote=True)}">Sticker {int(item["number"]):02d}</a>'
            for item in row
        ))

    return (
        "🎬 <b>StickersTamil · Sticker Packs ♥️👇</b>\n\n"
        "Hello folks! 🎊 😋 🙌 ✌️\n"
        "Your new sticker packs are here!\n\n"
        + "\n".join(rows)
        + "\n\n🔗 <b>Click a pack link to open it.</b>\n"
        "Don't forget to share and support us ❤️"
    )


async def publish_sticker_pack_link(client, pack_name, pack_number):
    """Append a numbered pack link to a 30-pack channel index."""
    state = await db.cache_col.find_one({"_id": STICKER_INDEX_STATE_ID}) or {}
    packs = list(state.get("packs") or [])
    message_id = state.get("message_id")
    entry = {
        "number": int(pack_number),
        "url": f"https://t.me/{BOT_USERNAME}?start=sticker_{pack_name}"
    }

    # Migrate previously stored addstickers URLs to bot-delivery deep links.
    for item in packs:
        old_url = str(item.get("url") or "")
        if "t.me/addstickers/" in old_url:
            old_name = old_url.rsplit("/", 1)[-1].split("?", 1)[0]
            item["url"] = f"https://t.me/{BOT_USERNAME}?start=sticker_{old_name}"

    # Avoid duplicate entries if the publish step is retried.
    if not any(int(item.get("number", -1)) == int(pack_number) for item in packs):
        packs.append(entry)
    packs = sorted(packs, key=lambda item: int(item["number"]))

    if not message_id or len(packs) > 30:
        packs = [entry]
        sent = await client.send_message(
            chat_id=STICKER_INDEX_CHANNEL_ID,
            text=build_sticker_index_text(packs),
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True
        )
        message_id = sent.id
        print(f"[REPACK] Sticker index post created for Pack {pack_number}")
    else:
        try:
            await client.edit_message_text(
                chat_id=STICKER_INDEX_CHANNEL_ID,
                message_id=message_id,
                text=build_sticker_index_text(packs),
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True
            )
            print(f"[REPACK] Sticker index updated for Pack {pack_number}")
        except Exception as edit_error:
            # A stale/deleted message ID should not block future pack links.
            print(f"[REPACK] Index edit failed ({type(edit_error).__name__}: {edit_error}); creating a fresh post")
            packs = [entry]
            sent = await client.send_message(
                chat_id=STICKER_INDEX_CHANNEL_ID,
                text=build_sticker_index_text(packs),
                parse_mode=enums.ParseMode.HTML,
                disable_web_page_preview=True
            )
            message_id = sent.id

    await db.cache_col.update_one(
        {"_id": STICKER_INDEX_STATE_ID},
        {"$set": {"message_id": message_id, "packs": packs}},
        upsert=True
    )


@Client.on_message(filters.command("repack") & filters.reply & filters.user(ADMIN_IDS))
async def recreate_sticker_pack_reply(client: Client, message: Message):
    replied = message.reply_to_message
    if not replied or not replied.sticker:
        return await message.reply("Reply to a sticker that belongs to a sticker pack.")
    old_pack = replied.sticker.set_name
    if not old_pack:
        return await message.reply("This sticker is not part of a sticker pack.")
    # /repack alone creates New Pack 1 @XtamilChat, then Pack 2, etc.
    # Custom names supplied after /repack keep their existing behaviour.
    default_repack = len(message.command) < 2
    pack_number = None
    if default_repack:
        counter = await db.cache_col.find_one({"_id": "sticker_pack_counter"}) or {}
        pack_number = int(counter.get("next_number", 1))
        requested_name = f"new_pack_{pack_number}"
        new_title = f"New Pack {pack_number} @XtamilChat @StickersTamil"
    else:
        requested_name = message.command[1]
        new_title = " ".join(message.command[2:]).strip().strip('"') or requested_name.replace("_", " ").title()
    if not 1 <= len(new_title) <= 64:
        return await message.reply("Pack title must be between 1 and 64 characters.")

    status = await message.reply("Fetching the original sticker pack...")
    temp_dir = tempfile.mkdtemp(prefix="repack_")
    try:
        # Pyrofork's high-level get_sticker_set() returns pack metadata only.
        # Fetch the raw Telegram result to access its actual sticker documents.
        raw_set = await retry_floodwait(
            lambda: client.invoke(
                raw.functions.messages.GetStickerSet(
                    stickerset=raw.types.InputStickerSetShortName(
                        short_name=old_pack
                    ),
                    hash=0
                )
            ),
            status=status,
            label="fetching original sticker pack"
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

        me = await retry_floodwait(
            lambda: client.get_me(), status=status, label="checking bot account"
        )
        if not me.username:
            return await status.edit("Bot username is unavailable.")
        new_name = make_pack_short_name(requested_name, me.username)  # first candidate; retried below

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
            actual_path = await retry_floodwait(
                lambda: client.download_media(sticker.file_id, file_name=file_path),
                status=status,
                label=f"downloading sticker {index}/{len(stickers)}"
            )
            if not actual_path or not os.path.exists(actual_path):
                raise RuntimeError(f"Could not download sticker #{index}")
            downloaded.append((actual_path, sticker.emoji or "✨"))

        await status.edit("Creating the new sticker pack with Telegram Bot API...")
        owner_id = message.from_user.id if message.from_user else None
        if not owner_id:
            raise RuntimeError("Could not identify the admin who requested this pack.")

        api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
        sticker_format = (
            "video" if stickers[0].is_video
            else "animated" if stickers[0].is_animated
            else "static"
        )

        async def bot_api_upload(method, file_path, emoji, create=False,
                                 name=None, title=None):
            # name/title read the CURRENT pack being created (retry loop may
            # have switched to New Pack 2, 3, ...)
            name = name or new_name
            title = title or new_title
            form = aiohttp.FormData()
            if create:
                form.add_field("user_id", str(owner_id))
                form.add_field("name", name)
                form.add_field("title", title)
                form.add_field("sticker_format", sticker_format)
            else:
                form.add_field("user_id", str(owner_id))
                form.add_field("name", name)

            sticker_spec = {
                "sticker": "attach://sticker_file",
                "format": sticker_format,
                "emoji_list": [emoji or "✨"]
            }
            # createNewStickerSet expects a JSON array named "stickers";
            # addStickerToSet expects one InputSticker object named "sticker".
            field_name = "stickers" if create else "sticker"
            field_value = [sticker_spec] if create else sticker_spec
            form.add_field(field_name, json.dumps(field_value))
            with open(file_path, "rb") as upload:
                form.add_field(
                    "sticker_file",
                    upload,
                    filename=os.path.basename(file_path),
                    content_type=(
                        "application/x-tgsticker" if sticker_format == "animated"
                        else "video/webm" if sticker_format == "video"
                        else "image/webp"
                    )
                )
                timeout = aiohttp.ClientTimeout(total=120)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(f"{api_base}/{method}", data=form) as response:
                        payload = await response.json(content_type=None)
            if not payload.get("ok"):
                parameters = payload.get("parameters") or {}
                retry_after = int(parameters.get("retry_after", 0) or 0)
                if response.status == 429 and retry_after > 0:
                    remaining = retry_after
                    print(f"[REPACK] Bot API FloodWait during {method}: {remaining}s")
                    while remaining > 0:
                        try:
                            await status.edit(
                                f"⏳ Telegram rate limit — {method} will resume automatically.\\n"
                                f"Please wait: <b>{remaining}s</b>"
                            )
                        except Exception:
                            pass
                        step = min(5, remaining)
                        await asyncio.sleep(step)
                        remaining -= step
                    return await bot_api_upload(
                        method, file_path, emoji, create=create,
                        name=name, title=title
                    )
                raise RuntimeError(
                    f"Telegram Bot API {method} failed: "
                    f"{payload.get('description', 'Unknown error')}"
                )
            return payload.get("result")

        first_file, first_emoji = downloaded[0]

        # "sticker set name is already occupied" → try New Pack 2, 3, ...
        created = False
        attempt = 0
        while attempt < 25:
            attempt += 1
            new_name = make_pack_short_name(requested_name, me.username, attempt)
            new_title_final = new_title if attempt == 1 else f"{new_title} {attempt}"
            try:
                await bot_api_upload(
                    "createNewStickerSet", first_file, first_emoji,
                    create=True, name=new_name, title=new_title_final
                )
                created = True
                break
            except Exception as create_err:
                if "already occupied" in str(create_err):
                    continue  # next number
                raise  # anything else is a real error

        if not created:
            raise RuntimeError("Could not find a free pack name after 25 attempts")

        count = 1
        for file_path, emoji in downloaded[1:]:
            await bot_api_upload("addStickerToSet", file_path, emoji)
            count += 1
            if count % 5 == 0 or count == len(downloaded):
                await status.edit(f"Adding stickers... {count}/{len(downloaded)}")
            # Small spacing between uploads reduces burst rate-limit pressure.
            await asyncio.sleep(2)

        await status.edit(
            "Sticker pack cloned successfully!\n\n"
            f"Pack: https://t.me/addstickers/{new_name}\n"
            f"Title: {new_title_final}\n"
            f"Short name: {new_name}\n"
            f"Stickers: {count}"
        )

        # Reserve the next default number only after Telegram created the pack.
        if default_repack:
            await db.cache_col.update_one(
                {"_id": "sticker_pack_counter"},
                {"$set": {"next_number": pack_number + 1}},
                upsert=True
            )

        # Publish the clickable link in the configured channel.
        try:
            await publish_sticker_pack_link(
                client, new_name, pack_number if default_repack else
                int((await db.cache_col.find_one({"_id": "sticker_pack_counter"}) or {}).get("next_number", 2)) - 1
            )
        except Exception as announce_error:
            print(
                "[REPACK] Pack created, but channel post failed: "
                f"{type(announce_error).__name__}: {announce_error}"
            )
            await status.edit(
                "Sticker pack created, but channel posting failed. "
                f"Please check bot channel permissions. Error: {announce_error}\n"
                f"https://t.me/addstickers/{new_name}"
            )
    except Exception as e:
        print(f"[REPACK ERROR] {type(e).__name__}: {e}")
        await status.edit(f"Sticker pack cloning failed: {e}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
