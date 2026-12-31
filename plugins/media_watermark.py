
import asyncio
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence
from pyrogram import Client, filters
from pyrogram.types import InputMediaPhoto, Message

from config import FORWARDER_DEST_IDS, WATERMARK_SOURCE_IDS


WATERMARK_TEXT = "@xTamilGroup"
WATERMARK_OPACITY = 230
WATERMARK_MARGIN = 18
WATERMARK_FONT_SIZE = 28
GIF_MAX_FRAMES = 500

album_messages = {}
album_tasks = {}

print("[WATERMARK] Plugin loaded successfully")


def _font(size):
    candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    )

    for name in candidates:
        if Path(name).exists():
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass

    return ImageFont.load_default()


def _watermark(image):
    base = image.convert("RGBA")
    width, height = base.size
    draw = ImageDraw.Draw(base, "RGBA")

    font = _font(max(12, min(WATERMARK_FONT_SIZE, width // 18)))

    box = draw.textbbox(
        (0, 0),
        WATERMARK_TEXT,
        font=font,
        stroke_width=1
    )

    text_w = box[2] - box[0]
    text_h = box[3] - box[1]

    icon = max(24, min(48, height // 12, width // 12))
    gap = max(5, icon // 5)
    pad = max(6, icon // 4)

    total_w = pad * 2 + icon + gap + text_w
    total_h = max(icon, text_h) + pad * 2

    if total_w > width - WATERMARK_MARGIN * 2:
        scale = (width - WATERMARK_MARGIN * 2) / total_w
        font = _font(max(10, int(font.size * scale)))

        box = draw.textbbox(
            (0, 0),
            WATERMARK_TEXT,
            font=font,
            stroke_width=1
        )

        text_w = box[2] - box[0]
        text_h = box[3] - box[1]

        icon = max(20, int(icon * scale))
        gap = max(4, int(gap * scale))
        pad = max(4, int(pad * scale))

        total_w = pad * 2 + icon + gap + text_w
        total_h = max(icon, text_h) + pad * 2

    x = max(
        WATERMARK_MARGIN,
        width - WATERMARK_MARGIN - total_w
    )

    y = max(
        WATERMARK_MARGIN,
        height - WATERMARK_MARGIN - total_h
    )

    draw.rounded_rectangle(
        (x, y, x + total_w, y + total_h),
        radius=max(7, pad),
        fill=(0, 0, 0, int(WATERMARK_OPACITY * 0.55))
    )

    cx = x + pad + icon / 2
    cy = y + pad + icon / 2
    r = icon / 2

    draw.ellipse(
        (cx-r, cy-r, cx+r, cy+r),
        fill=(34, 158, 221, WATERMARK_OPACITY)
    )

    draw.polygon(
        [
            (cx-icon*0.30, cy-icon*0.02),
            (cx+icon*0.31, cy-icon*0.27),
            (cx+icon*0.10, cy+icon*0.31),
            (cx-icon*0.02, cy+icon*0.08),
        ],
        fill=(255, 255, 255, WATERMARK_OPACITY)
    )

    text_x = x + pad + icon + gap
    text_y = y + (total_h - text_h) // 2 - box[1]

    draw.text(
        (text_x, text_y),
        WATERMARK_TEXT,
        font=font,
        fill=(255, 255, 255, WATERMARK_OPACITY),
        stroke_width=1,
        stroke_fill=(0, 0, 0, WATERMARK_OPACITY)
    )

    return base


def watermark_photo(src, dst):
    with Image.open(src) as im:
        result = _watermark(im.convert("RGB"))
        result.convert("RGB").save(
            dst,
            "JPEG",
            quality=94,
            optimize=True
        )


def watermark_gif(src, dst):
    with Image.open(src) as im:

        if not getattr(im, "is_animated", False):
            raise ValueError("Not an animated GIF")

        frames = []
        durations = []
        loop = im.info.get("loop", 0)

        for index, frame in enumerate(ImageSequence.Iterator(im)):
            if index >= GIF_MAX_FRAMES:
                raise ValueError("GIF frame limit exceeded")

            frames.append(
                _watermark(frame.convert("RGBA")).convert("RGB")
            )

            durations.append(
                frame.info.get(
                    "duration",
                    im.info.get("duration", 100)
                )
            )

        if not frames:
            raise ValueError("No GIF frames")

        frames[0].save(
            dst,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=loop,
            disposal=2,
            optimize=False
        )


async def process_photo_album(client, messages):
    messages = sorted(messages, key=lambda m: m.id)

    print(
        f"[WATERMARK] Processing album with "
        f"{len(messages)} messages"
    )

    try:
        with tempfile.TemporaryDirectory(
            prefix="anonchat_album_"
        ) as folder:

            media = []

            for index, message in enumerate(messages):
                if not message.photo:
                    continue

                source = Path(folder) / f"input_{index}.jpg"
                output = Path(folder) / f"output_{index}.jpg"

                downloaded = await message.download(
                    file_name=str(source)
                )

                if not downloaded:
                    print(
                        f"[WATERMARK] Album photo "
                        f"{message.id} download failed"
                    )
                    continue

                await asyncio.to_thread(
                    watermark_photo,
                    downloaded,
                    str(output)
                )

                caption = (
                    message.caption or ""
                    if not media
                    else ""
                )

                media.append(
                    InputMediaPhoto(
                        media=str(output),
                        caption=caption,
                        has_spoiler=True
                    )
                )

            if not media:
                print("[WATERMARK] Album has no processable photos")
                return

            for destination in FORWARDER_DEST_IDS:
                try:
                    if len(media) == 1:
                        await client.send_photo(
                            chat_id=destination,
                            photo=media[0].media,
                            caption=media[0].caption,
                            has_spoiler=True
                        )
                    else:
                        await client.send_media_group(
                            chat_id=destination,
                            media=media
                        )

                    print(
                        f"[WATERMARK] Album sent to {destination}"
                    )

                except Exception as exc:
                    print(
                        f"[ALBUM FORWARD ERROR] "
                        f"{destination}: {exc}"
                    )

    except Exception as exc:
        print(f"[ALBUM PROCESS ERROR] {exc}")


async def collect_album(client, message):
    group_id = message.media_group_id

    if not group_id:
        await process_single_photo(client, message)
        return

    key = (message.chat.id, group_id)

    album_messages.setdefault(key, []).append(message)

    old_task = album_tasks.get(key)

    if old_task:
        old_task.cancel()

    async def delayed_process():
        try:
            await asyncio.sleep(1.5)

            messages = album_messages.pop(key, [])
            album_tasks.pop(key, None)

            if messages:
                await process_photo_album(client, messages)

        except asyncio.CancelledError:
            pass

    album_tasks[key] = asyncio.create_task(delayed_process())


async def process_single_photo(client, message):
    try:
        print(
            f"[WATERMARK] Processing single photo "
            f"{message.id}"
        )

        with tempfile.TemporaryDirectory(
            prefix="anonchat_photo_"
        ) as folder:

            source = Path(folder) / "input.jpg"
            output = Path(folder) / "output.jpg"

            downloaded = await message.download(
                file_name=str(source)
            )

            if not downloaded:
                print("[WATERMARK] Photo download failed")
                return

            await asyncio.to_thread(
                watermark_photo,
                downloaded,
                str(output)
            )

            for destination in FORWARDER_DEST_IDS:
                try:
                    await client.send_photo(
                        chat_id=destination,
                        photo=str(output),
                        caption=message.caption or "",
                        has_spoiler=True
                    )

                    print(
                        f"[WATERMARK] Photo sent to {destination}"
                    )

                except Exception as exc:
                    print(
                        f"[PHOTO FORWARD ERROR] "
                        f"{destination}: {exc}"
                    )

    except Exception as exc:
        print(f"[PHOTO PROCESS ERROR] {exc}")


async def process_gif(client, message):
    try:
        print(
            f"[WATERMARK] Processing GIF document "
            f"{message.id}"
        )

        with tempfile.TemporaryDirectory(
            prefix="anonchat_gif_"
        ) as folder:

            source = Path(folder) / "input.gif"
            output = Path(folder) / "output.gif"

            downloaded = await message.download(
                file_name=str(source)
            )

            if not downloaded:
                print("[WATERMARK] GIF download failed")
                return

            await asyncio.to_thread(
                watermark_gif,
                downloaded,
                str(output)
            )

            for destination in FORWARDER_DEST_IDS:
                try:
                    await client.send_animation(
                        chat_id=destination,
                        animation=str(output),
                        caption=message.caption or ""
                    )

                    print(
                        f"[WATERMARK] GIF sent to {destination}"
                    )

                except Exception as exc:
                    print(
                        f"[GIF FORWARD ERROR] "
                        f"{destination}: {exc}"
                    )

    except Exception as exc:
        print(f"[GIF PROCESS ERROR] {exc}")


@Client.on_message(
    filters.channel & filters.photo,
    group=20
)
async def watermark_photos(client, message):
    print(
        f"[WATERMARK] Photo received. "
        f"Source ID: {message.chat.id}"
    )

    if message.chat.id not in WATERMARK_SOURCE_IDS:
        print(
            f"[WATERMARK] Source ID mismatch: "
            f"{message.chat.id}"
        )
        return

    print("[WATERMARK] Processing photo...")
    await collect_album(client, message)


@Client.on_message(
    filters.channel & filters.document,
    group=20
)
async def watermark_gif_documents(client, message):
    print(
        f"[WATERMARK] Document received. "
        f"Source ID: {message.chat.id}, "
        f"MIME: {message.document.mime_type}"
    )

    if message.chat.id not in WATERMARK_SOURCE_IDS:
        return

    if (message.document.mime_type or "").lower() != "image/gif":
        return

    print("[WATERMARK] Processing GIF...")
    await process_gif(client, message)
