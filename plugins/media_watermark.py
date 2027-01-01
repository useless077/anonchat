
import asyncio
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import InputMediaPhoto

from config import WATERMARK_SOURCE_IDS


# ---------------- CONFIG ----------------

WATERMARK_TEXT = "@XtamilChat"

WATERMARK_OPACITY = 128  # 50%
WATERMARK_MARGIN = 18
WATERMARK_BOTTOM_OFFSET = 80
WATERMARK_FONT_SIZE = 28

# GIFs are usually small, so the watermark box shrinks for them
GIF_WATERMARK_SCALE = 0.62

GIF_MAX_FRAMES = 500
ALBUM_WAIT = 2.0

album_messages = {}
album_tasks = {}

print("[WATERMARK] Plugin loaded successfully")


# ---------------- FLOODWAIT ----------------

async def safe_send(func, **kwargs):
    while True:
        try:
            return await func(**kwargs)

        except FloodWait as e:
            wait_time = e.value + 1

            print(
                f"[WATERMARK] FloodWait: "
                f"waiting {wait_time} seconds"
            )

            await asyncio.sleep(wait_time)


# ---------------- FONT ----------------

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


# ---------------- WATERMARK ----------------

def _watermark(image, scale=1.0):
    base = image.convert("RGBA")

    width, height = base.size
    draw = ImageDraw.Draw(base, "RGBA")

    font = _font(
        max(12, int(min(WATERMARK_FONT_SIZE, width // 18) * scale))
    )

    box = draw.textbbox(
        (0, 0),
        WATERMARK_TEXT,
        font=font,
        stroke_width=1
    )

    text_w = box[2] - box[0]
    text_h = box[3] - box[1]

    icon = int(max(24, min(48, height // 12, width // 12)) * scale)
    gap = max(4, int(icon * 0.22))
    pad = max(5, int(icon * 0.28))

    total_w = pad * 2 + icon + gap + text_w
    total_h = max(icon, text_h) + pad * 2

    if total_w > width - WATERMARK_MARGIN * 2:

        scale = (
            width - WATERMARK_MARGIN * 2
        ) / total_w

        font = _font(
            max(10, int(font.size * scale))
        )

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
        height - WATERMARK_BOTTOM_OFFSET - total_h
    )

    # Background
    draw.rounded_rectangle(
        (x, y, x + total_w, y + total_h),
        radius=max(7, pad),
        fill=(0, 0, 0, 150)
    )

    # Telegram-style icon
    cx = x + pad + icon / 2
    cy = y + pad + icon / 2
    r = icon / 2

    draw.ellipse(
        (cx-r, cy-r, cx+r, cy+r),
        fill=(34, 158, 221, 235)
    )

    draw.polygon(
        [
            (cx - 0.42 * r, cy - 0.08 * r),
            (cx + 0.46 * r, cy - 0.30 * r),
            (cx + 0.05 * r, cy + 0.38 * r),
        ],
        fill=(255, 255, 255, 255)
    )

    # Text
    text_x = x + pad + icon + gap
    text_y = (
        y + (total_h - text_h) // 2 - box[1]
    )

    draw.text(
        (text_x, text_y),
        WATERMARK_TEXT,
        font=font,
        fill=(255, 255, 255, WATERMARK_OPACITY),
        stroke_width=1,
        stroke_fill=(0, 0, 0, WATERMARK_OPACITY)
    )

    return base


# ---------------- PHOTO ----------------

def watermark_photo(src, dst):
    with Image.open(src) as im:

        result = _watermark(im.convert("RGB"))

        result.convert("RGB").save(
            dst,
            "JPEG",
            quality=94,
            optimize=True
        )


# ---------------- GIF ----------------

def watermark_gif(src, dst):
    with Image.open(src) as im:

        if not getattr(im, "is_animated", False):
            raise ValueError("Not an animated GIF")

        frames = []
        durations = []

        loop = im.info.get("loop", 0)

        for index, frame in enumerate(
            ImageSequence.Iterator(im)
        ):

            if index >= GIF_MAX_FRAMES:
                raise ValueError(
                    "GIF frame limit exceeded"
                )

            frames.append(
                _watermark(
                    frame.convert("RGBA"),
                    scale=GIF_WATERMARK_SCALE
                ).convert("RGB")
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


# ---------------- SINGLE PHOTO ----------------

async def process_single_photo(client, message):

    destination = message.chat.id

    try:
        print(
            f"[WATERMARK] Processing photo "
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

            await safe_send(
                client.send_photo,
                chat_id=destination,
                photo=str(output),
                caption=message.caption or "",
                has_spoiler=True
            )

            # The watermarked version replaced it: remove the original
            try:
                await message.delete()
            except Exception as exc:
                print(f"[WATERMARK] Could not delete original photo: {exc}")

            print(
                f"[WATERMARK] Photo sent to "
                f"source channel {destination}"
            )

    except Exception as exc:
        print(f"[PHOTO PROCESS ERROR] {exc}")


# ---------------- PHOTO ALBUM ----------------

async def process_photo_album(client, messages):

    messages = sorted(
        messages,
        key=lambda m: m.id
    )

    if not messages:
        return

    destination = messages[0].chat.id

    try:
        print(
            f"[WATERMARK] Processing album "
            f"with {len(messages)} messages"
        )

        with tempfile.TemporaryDirectory(
            prefix="anonchat_album_"
        ) as folder:

            media = []

            for index, message in enumerate(messages):

                if not message.photo:
                    continue

                source = (
                    Path(folder) /
                    f"input_{index}.jpg"
                )

                output = (
                    Path(folder) /
                    f"output_{index}.jpg"
                )

                downloaded = await message.download(
                    file_name=str(source)
                )

                if not downloaded:
                    print(
                        f"[WATERMARK] Album download failed: "
                        f"{message.id}"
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
                return

            if len(media) == 1:

                await safe_send(
                    client.send_photo,
                    chat_id=destination,
                    photo=media[0].media,
                    caption=media[0].caption,
                    has_spoiler=True
                )

            else:

                await safe_send(
                    client.send_media_group,
                    chat_id=destination,
                    media=media
                )

            # The watermarked album replaced it: remove the originals
            try:
                await client.delete_messages(
                    destination,
                    [m.id for m in messages if m.photo]
                )
            except Exception as exc:
                print(f"[WATERMARK] Could not delete original album: {exc}")

            print(
                f"[WATERMARK] Album sent to "
                f"source channel {destination}"
            )

    except Exception as exc:
        print(f"[ALBUM PROCESS ERROR] {exc}")


# ---------------- ALBUM COLLECTOR ----------------

async def collect_album(client, message):

    group_id = message.media_group_id

    if not group_id:
        await process_single_photo(client, message)
        return

    key = (
        message.chat.id,
        group_id
    )

    album_messages.setdefault(
        key,
        []
    ).append(message)

    old_task = album_tasks.get(key)

    if old_task:
        old_task.cancel()

    async def delayed_process():

        try:
            await asyncio.sleep(ALBUM_WAIT)

            messages = album_messages.pop(
                key,
                []
            )

            album_tasks.pop(key, None)

            if messages:
                await process_photo_album(
                    client,
                    messages
                )

        except asyncio.CancelledError:
            pass

    album_tasks[key] = asyncio.create_task(
        delayed_process()
    )


# ---------------- GIF PROCESSOR ----------------

async def process_gif(client, message):

    destination = message.chat.id

    try:
        print(
            f"[WATERMARK] Processing GIF "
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

            await safe_send(
                client.send_animation,
                chat_id=destination,
                animation=str(output),
                caption=message.caption or ""
            )

            # The watermarked GIF replaced it: remove the original
            try:
                await message.delete()
            except Exception as exc:
                print(f"[WATERMARK] Could not delete original GIF: {exc}")

            print(
                f"[WATERMARK] GIF sent to "
                f"source channel {destination}"
            )

    except Exception as exc:
        print(f"[GIF PROCESS ERROR] {exc}")


# ---------------- PHOTO HANDLER ----------------

@Client.on_message(
    filters.channel & filters.photo,
    group=20
)
async def watermark_photos(client, message):

    print(
        f"[WATERMARK] Photo received "
        f"from {message.chat.id}"
    )

    if message.chat.id not in WATERMARK_SOURCE_IDS:
        print("[WATERMARK] Source ID mismatch")
        return

    await collect_album(
        client,
        message
    )


# ---------------- GIF DOCUMENT HANDLER ----------------

@Client.on_message(
    filters.channel & filters.document,
    group=20
)
async def watermark_gif_documents(client, message):

    if message.chat.id not in WATERMARK_SOURCE_IDS:
        return

    mime_type = (
        message.document.mime_type or ""
    ).lower()

    # Ignore ordinary videos and other documents.
    if mime_type != "image/gif":
        return

    print(
        f"[WATERMARK] GIF received "
        f"from {message.chat.id}"
    )

    await process_gif(
        client,
        message
    )
