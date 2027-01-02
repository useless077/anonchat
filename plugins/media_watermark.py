
import asyncio
import re
import tempfile
import subprocess

import imageio_ffmpeg
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import InputMediaPhoto

from config import (
    WATERMARK_SOURCE_IDS,
    GIF_CHANNEL,
    GIF_LINKS_PER_MESSAGE,
    BOT_USERNAME,
)
from database.users import db
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton


# ---------------- CONFIG ----------------

WATERMARK_TEXT = "@XtamilChat"

WATERMARK_OPACITY = 128  # 50%
WATERMARK_MARGIN = 18
# Badge sits a bit higher so it never covers the bottom edge of photos
WATERMARK_BOTTOM_OFFSET = 96
WATERMARK_FONT_SIZE = 28

# Sizing: photos get a compact badge; animations/GIFs are small in
# Telegram previews, so their badge shrinks further to stay subtle.
PHOTO_WATERMARK_SCALE = 1.0
GIF_WATERMARK_SCALE = 0.3

GIF_MAX_FRAMES = 500
ALBUM_WAIT = 2.0

album_messages = {}
album_tasks = {}

# ---------------- GIF LIBRARY ----------------
# Watermarked GIFs live in GIF_CHANNEL; each one gets a numbered deep link
# (t.me/<bot>?start=gif_<id>) in an announcement message — 10 links per
# message, then the next message (like the sticker pack announcements).

ANNOUNCE_HEADER = (
    "🔥🎬 **Hy friends! Try our NEW GIFs!** 🎬🔥\n\n"
    "✨ புதிய GIF-கள் இங்கே! ✨\n\n"
    "⚡ **Tap a GIF button — the bot sends it to you INSTANTLY!**\n"
    "⚡ GIF-ஐ தட்டினால் — bot உடனே அனுப்பும்!\n\n"
    "⏳ **Note:** GIFs auto-delete in 10 minutes (privacy policy)\n"
    "💾 Save your favourites to **Saved Messages**! 😍\n\n"
    "💬 More fun? Find an anonymous partner — /search"
)


def _gif_links_markup(gif_ids, start_index):
    """Rows of [🎬 GIF N] URL buttons — deep links into the bot."""
    buttons = [
        InlineKeyboardButton(
            f"🎬 GIF {start_index + i + 1}",
            url=f"https://t.me/{BOT_USERNAME}?start=gif_{gid}"
        )
        for i, gid in enumerate(gif_ids)
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


async def register_gif(client, sent_message):
    """Store a library GIF and announce it with a deep link."""
    try:
        await db.append_gif(sent_message.id)
        all_ids = await db.get_gif_list()

        ann = await db.get_gif_announcement()
        msg_id, gifs = ann.get("msg_id"), list(ann.get("gifs", []))

        if msg_id and len(gifs) < GIF_LINKS_PER_MESSAGE:
            gifs.append(sent_message.id)
        else:
            # previous announcement is full (10 links) — start the next one
            msg_id, gifs = None, [sent_message.id]

        start_index = len(all_ids) - len(gifs)
        markup = _gif_links_markup(gifs, start_index)

        if msg_id:
            try:
                ann_msg = await client.get_messages(GIF_CHANNEL, msg_id)
                await ann_msg.edit_text(ANNOUNCE_HEADER, reply_markup=markup)
                await db.set_gif_announcement(msg_id, gifs)
                return
            except Exception:
                pass  # fall through and create a fresh message

        new_ann = await client.send_message(
            GIF_CHANNEL, ANNOUNCE_HEADER, reply_markup=markup
        )
        await db.set_gif_announcement(new_ann.id, gifs)
    except Exception as exc:
        print(f"[GIF ANNOUNCE] failed: {exc}")

print("[WATERMARK] Plugin loaded successfully")


# ---------------- FLOODWAIT ----------------

async def safe_send(func, **kwargs):
    while True:
        try:
            return await func(**kwargs)

        except FloodWait as e:
            wait_time = e.value + 1
            print(f"[WATERMARK] FloodWait: waiting {wait_time} seconds")
            await asyncio.sleep(wait_time)


async def safe_delete(client, chat_id, message_ids):
    """Delete originals only after their watermarked replacements were sent."""
    try:
        await client.delete_messages(chat_id, message_ids)
        return True
    except Exception as exc:
        print(f"[WATERMARK] Original message deletion failed in {chat_id}: {exc}")
        return False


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

def _draw_badge(overlay, width, height, scale=1.0):
    """Draw the watermark badge (bg + Telegram plane + text) onto a
    transparent overlay of size (width, height), same style everywhere."""
    draw = ImageDraw.Draw(overlay, "RGBA")

    # Font sized to the frame width so the badge scales WITH the image:
    # big camera photos get a clearly readable badge, small GIFs a subtle
    # one. Absolute cap keeps it from ever becoming huge.
    # Min 16px floor avoids tiny badges on 250px GIFs
    font_px = max(11, int((width / 78) * scale))
    font = _font(min(36, font_px))

    box = draw.textbbox(
        (0, 0),
        WATERMARK_TEXT,
        font=font,
        stroke_width=1
    )

    text_w = box[2] - box[0]
    text_h = box[3] - box[1]

    icon = int(max(14, min(36, height // 16, width // 16)) * scale)
    gap = max(3, int(icon * 0.22))
    pad = max(3, int(icon * 0.28))

    total_w = pad * 2 + icon + gap + text_w
    total_h = max(icon, text_h) + pad * 2

    if total_w > width - WATERMARK_MARGIN * 2:
        scale = (width - WATERMARK_MARGIN * 2) / total_w
        font = _font(max(10, int(font.size * scale)))
        box = draw.textbbox((0, 0), WATERMARK_TEXT, font=font, stroke_width=1)
        text_w = box[2] - box[0]
        text_h = box[3] - box[1]
        icon = max(20, int(icon * scale))
        gap = max(4, int(gap * scale))
        pad = max(4, int(pad * scale))
        total_w = pad * 2 + icon + gap + text_w
        total_h = max(icon, text_h) + pad * 2

    x = max(WATERMARK_MARGIN, width - WATERMARK_MARGIN - total_w)
    y = max(WATERMARK_MARGIN, height - WATERMARK_BOTTOM_OFFSET - total_h)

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
    text_y = y + (total_h - text_h) // 2 - box[1]

    draw.text(
        (text_x, text_y),
        WATERMARK_TEXT,
        font=font,
        fill=(255, 255, 255, WATERMARK_OPACITY),
        stroke_width=1,
        stroke_fill=(0, 0, 0, WATERMARK_OPACITY)
    )


def _watermark(image, scale=1.0):
    """Full-image watermark: badge drawn on a transparent overlay and
    alpha-composited (proper opacity on photos and GIF files)."""
    base = image.convert("RGB")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    _draw_badge(overlay, base.size[0], base.size[1], scale=scale)
    return Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")


def badge_png(width, height, path, scale=1.0):
    """Standalone transparent badge image (for FFmpeg overlay on videos)."""
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    _draw_badge(overlay, width, height, scale=scale)
    overlay.save(path, "PNG")


# ---------------- PHOTO ----------------

def watermark_photo(src, dst):
    with Image.open(src) as im:

        result = _watermark(im.convert("RGB"), scale=PHOTO_WATERMARK_SCALE)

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
            optimize=True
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

            await safe_delete(client, destination, message.id)
            print(f"[WATERMARK] Replaced photo {message.id} in {destination}")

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

            # Do not remove any original album item if even one item failed processing.
            if len(media) != len(messages):
                print("[WATERMARK] Album incomplete; originals kept")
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

            await safe_delete(
                client,
                destination,
                [item.id for item in messages]
            )
            print(f"[WATERMARK] Replaced album ({len(messages)} items) in {destination}")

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

            sent = await safe_send(
                client.send_animation,
                chat_id=GIF_CHANNEL,
                animation=str(output),
                caption=message.caption or ""
            )

            # Register in the library + announce with a deep link
            await register_gif(client, sent)

            # The watermarked GIF lives in the library channel now:
            # remove the original from the source channel
            await safe_delete(client, message.chat.id, message.id)
            print(f"[WATERMARK] GIF stored in library channel {GIF_CHANNEL}")

    except Exception as exc:
        print(f"[GIF PROCESS ERROR] {exc}")


# ---------------- TELEGRAM ANIMATION (MP4) ----------------

def _probe_size(path):
    """Read the input video dimensions. Tries ffprobe (json, exact),
    falls back to parsing the FFmpeg banner output."""
    import json as _json
    import shutil as _shutil

    # 1) ffprobe — reliable and available in the runtime image
    ffprobe = _shutil.which("ffprobe")
    if ffprobe:
        try:
            result = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "json", str(path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, check=False, timeout=30
            )
            info = _json.loads(result.stdout or "{}")
            streams = info.get("streams") or []
            if streams:
                w = streams[0].get("width")
                h = streams[0].get("height")
                if w and h:
                    return int(w), int(h)
        except Exception:
            pass

    # 2) fallback: parse the ffmpeg banner (tokens like 1920x1080,)
    try:
        ffmpeg_binary = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_binary, "-hide_banner", "-i", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False
        )
        # e.g. Stream #0:0: Video: h264 ..., 640x480 [SAR 1:1 DAR 4:3], ...
        # regex avoids hex tags like 0x31637661 that fooled a naive split
        m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", result.stderr)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass

    return None, None


def watermark_animation_video(src, dst):
    """Telegram commonly stores GIF-style animations as MP4 documents.
    The badge (Telegram plane + @XtamilChat) is generated with the same
    PIL code used for photos and overlaid with FFmpeg — identical style."""
    # Use the FFmpeg binary bundled by imageio-ffmpeg; buildpack deployments
    # may not include OS-level apt packages.
    ffmpeg_binary = imageio_ffmpeg.get_ffmpeg_exe()

    width, height = _probe_size(src)
    if not width or not height:
        raise RuntimeError("Could not probe animation size")

    scaled_w = min(720, width)
    scaled_h = max(2, 2 * round(height * scaled_w / width / 2))

    badge_path = str(dst) + ".badge.png"
    badge_png(scaled_w, scaled_h, badge_path, scale=1.0)

    command = [
        ffmpeg_binary, "-y", "-i", str(src), "-i", badge_path,
        "-filter_complex",
        "[0:v]scale='min(720,iw)':-2:flags=lanczos[bg];"
        "[bg][1:v]overlay=0:0:format=auto",
        "-an",
        "-c:v", "libx264", "-preset", "medium", "-crf", "28",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)
    ]
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, check=False
        )
        if result.returncode != 0 or not Path(dst).exists():
            raise RuntimeError(
                f"FFmpeg animation watermark failed: {result.stderr[-1200:]}"
            )
    finally:
        try:
            Path(badge_path).unlink(missing_ok=True)
        except Exception:
            pass


async def process_animation_video(client, message):
    try:
        print(f"[WATERMARK] Processing Telegram animation {message.id}")
        with tempfile.TemporaryDirectory(prefix="anonchat_animation_") as folder:
            source = Path(folder) / "input.mp4"
            output = Path(folder) / "output.mp4"
            downloaded = await message.download(file_name=str(source))
            if not downloaded:
                print("[WATERMARK] Animation download failed")
                return

            await asyncio.to_thread(
                watermark_animation_video, downloaded, str(output)
            )
            sent = await safe_send(
                client.send_animation,
                chat_id=GIF_CHANNEL,
                animation=str(output),
                caption=message.caption or ""
            )
            await register_gif(client, sent)
            await safe_delete(client, message.chat.id, message.id)
            print(f"[WATERMARK] Animation stored in library channel {GIF_CHANNEL}")
    except Exception as exc:
        print(f"[ANIMATION PROCESS ERROR] {exc}")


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


# ---------------- GIF / TELEGRAM ANIMATION HANDLER ----------------

@Client.on_message(
    filters.channel,
    group=20
)
async def watermark_telegram_animations(client, message):
    """Handle both Telegram animation media and GIF files sent as documents."""
    if message.chat.id not in WATERMARK_SOURCE_IDS:
        return

    # Telegram-native GIF-style animation (usually delivered as MP4).
    if message.animation:
        await process_animation_video(client, message)
        return

    # Telegram may expose GIF-style media as Animation, Video, or Document.
    # Handle all common representations instead of relying on the filename
    # starting with "animation".
    if message.video:
        print(f"[WATERMARK] Video media received from {message.chat.id}")
        await process_animation_video(client, message)
        return

    if not message.document:
        return

    mime_type = (message.document.mime_type or "").lower()
    file_name = (message.document.file_name or "").lower()
    attributes = getattr(message.document, "attributes", []) or []
    attribute_names = {attribute.__class__.__name__ for attribute in attributes}
    is_animated_document = "DocumentAttributeAnimated" in attribute_names

    if mime_type == "image/gif" or file_name.endswith(".gif"):
        print(f"[WATERMARK] GIF document received from {message.chat.id}")
        await process_gif(client, message)
    elif (
        is_animated_document
        or mime_type.startswith("video/")
        or file_name.endswith((".mp4", ".m4v", ".mov", ".webm"))
    ):
        print(
            f"[WATERMARK] Video/animation document received "
            f"(mime={mime_type}, name={file_name})"
        )
        await process_animation_video(client, message)
    else:
        print(
            f"[WATERMARK] Skipped unsupported document "
            f"(mime={mime_type}, name={file_name})"
        )
