
import asyncio
import re
import tempfile
import subprocess

import imageio_ffmpeg
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence
from pyrogram import Client, filters, enums
from pyrogram.errors import FloodWait
from pyrogram.types import InputMediaPhoto

from config import (
    WATERMARK_SOURCE_IDS,
    GIF_CHANNEL,
    LOG_CHANNEL,
    GIF_LINKS_PER_MESSAGE,
    BOT_USERNAME,
)
from database.users import db


# ---------------- CONFIG ----------------

WATERMARK_TEXT = "@XtamilChat"

# Stylish promo caption appended to every watermarked photo/album
WATERMARK_CAPTION = (
    "🔥 ᴍᴏʀᴇ ᴠɪᴅᴇᴏꜱ & ᴅᴀɪʟʏ ᴜᴘᴅᴀᴛᴇꜱ 🔥\n\n"
    "👉 ᴊᴏɪɴ ɴᴏᴡ ➜ https://t.me/addlist/DQ_udbUPZrs2NjI1\n\n"
    "💌 ᴄʜᴀᴛ ᴡɪᴛʜ ᴜꜱ ➜ @XtamilChat"
)


def format_watermark_caption(original_caption):
    """Keep the source caption readable and separate the promo block clearly."""
    original_caption = (original_caption or "").strip()
    return f"{original_caption}\n\n\n{WATERMARK_CAPTION}" if original_caption else WATERMARK_CAPTION

WATERMARK_OPACITY = 128  # 50%
WATERMARK_MARGIN = 18
# Badge sits a bit higher so it never covers the bottom edge of photos
WATERMARK_BOTTOM_OFFSET = 150
WATERMARK_FONT_SIZE = 28

# Separate watermark sizes for portrait and landscape media.
# Landscape gets a little more scale so the badge stays readable on wide frames.
PHOTO_PORTRAIT_SCALE = 1.25
PHOTO_LANDSCAPE_SCALE = 1.5
GIF_WATERMARK_SCALE = 0.7

GIF_MAX_FRAMES = 500
ALBUM_WAIT = 2.0

album_messages = {}
album_tasks = {}

# ---------------- GIF LIBRARY ----------------
# Watermarked GIFs live in LOG_CHANNEL; GIF_CHANNEL contains numbered deep links
# (t.me/<bot>?start=gif_<id>) in an announcement message — 10 links per
# message, then the next message (like the sticker pack announcements).

ANNOUNCE_HEADER = (
    "🔥🎬 <b>Hy friends! Try our NEW GIFs!</b> 🎬🔥\n\n"
    "✨ புதிய GIF-கள் இங்கே! ✨\n\n"
    "⚡ <b>Tap a GIF link — the bot sends it to you INSTANTLY!</b>\n"
    "⚡ GIF-ஐ தட்டினால் — bot உடனே அனுப்பும்!\n\n"
    "⏳ <b>Note:</b> GIFs auto-delete in 10 minutes (privacy policy)\n"
    "💾 Save your favourites to <b>Saved Messages</b>! 😍\n\n"
    "💬 More fun? Find an anonymous partner — /search"
)


def _gif_announcement_text(gif_ids, start_index):
    """Build one compact text post containing up to ten clickable GIF links."""
    links = [
        f'<a href="https://t.me/{BOT_USERNAME}?start=gif_{gid}">🎬 GIF {start_index + i + 1:02d}</a>'
        for i, gid in enumerate(gif_ids)
    ]
    rows = ["  |  ".join(links[i:i + 3]) for i in range(0, len(links), 3)]
    return ANNOUNCE_HEADER + "\n\n" + "\n".join(rows)


async def register_gif(client, sent_message):
    """Store a watermarked animation in LOG_CHANNEL and publish its deep link in GIF_CHANNEL."""
    try:
        if not sent_message or not getattr(sent_message, "id", None):
            raise ValueError("Library upload returned no Telegram message")

        library_chat = getattr(getattr(sent_message, "chat", None), "id", None)
        if library_chat is not None and library_chat != LOG_CHANNEL:
            print(
                f"[GIF LIBRARY] Warning: expected LOG_CHANNEL {LOG_CHANNEL}, "
                f"received message from {library_chat}"
            )

        # Record the archive message first. The public channel only contains links.
        await db.append_gif(sent_message.id)
        all_ids = await db.get_gif_list()

        ann = await db.get_gif_announcement()
        msg_id = ann.get("msg_id")
        gifs = list(ann.get("gifs") or [])

        if msg_id and len(gifs) < GIF_LINKS_PER_MESSAGE:
            if sent_message.id not in gifs:
                gifs.append(sent_message.id)
        else:
            msg_id, gifs = None, [sent_message.id]

        start_index = max(0, len(all_ids) - len(gifs))
        announcement = _gif_announcement_text(gifs, start_index)

        # Try updating the current 10-link post. If it was deleted or is
        # inaccessible, publish a fresh post instead of losing this GIF link.
        if msg_id:
            try:
                ann_msg = await client.get_messages(GIF_CHANNEL, msg_id)
                if ann_msg and getattr(ann_msg, "id", None):
                    await safe_send(
                        ann_msg.edit_text,
                        announcement,
                        parse_mode=enums.ParseMode.HTML,
                        disable_web_page_preview=True
                    )
                    await db.set_gif_announcement(msg_id, gifs)
                    print(
                        f"[GIF ANNOUNCE] Updated channel {GIF_CHANNEL} "
                        f"post {msg_id} with {len(gifs)} links"
                    )
                    return
            except Exception as edit_error:
                print(
                    f"[GIF ANNOUNCE] Could not update post {msg_id} "
                    f"in {GIF_CHANNEL}: {edit_error}; creating a new post"
                )

        new_ann = await safe_send(
            client.send_message,
            GIF_CHANNEL,
            announcement,
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True
        )
        if not new_ann or not getattr(new_ann, "id", None):
            raise RuntimeError("Telegram did not return the announcement message")

        await db.set_gif_announcement(new_ann.id, gifs)
        print(
            f"[GIF ANNOUNCE] Published channel {GIF_CHANNEL} "
            f"post {new_ann.id} with {len(gifs)} link(s); "
            f"library message {sent_message.id} in {LOG_CHANNEL}"
        )
    except Exception as exc:
        print(f"[GIF ANNOUNCE] failed (library={LOG_CHANNEL}, public={GIF_CHANNEL}): {exc}")

print("[WATERMARK] Plugin loaded successfully")


# ---------------- FLOODWAIT ----------------

async def safe_send(func, *args, **kwargs):
    while True:
        try:
            return await func(*args, **kwargs)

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
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",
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

def _draw_badge(overlay, width, height, scale=1.0, min_font_size=12, font_scale=1.0, icon_scale=1.0):
    """Draw a transparent, centered Telegram watermark matching the approved reference."""
    draw = ImageDraw.Draw(overlay, "RGBA")

    # Keep the lettering modest; size scales independently for portrait/landscape.
    font_px = max(min_font_size, min(38, int((width / 72) * scale * font_scale)))
    font = _font(font_px)
    stroke = max(1, int(font_px * 0.075))

    at_text = "@"
    name_text = "XtamilChat"
    at_box = draw.textbbox((0, 0), at_text, font=font, stroke_width=stroke)
    name_box = draw.textbbox((0, 0), name_text, font=font, stroke_width=stroke)
    at_w, at_h = at_box[2] - at_box[0], at_box[3] - at_box[1]
    name_w, name_h = name_box[2] - name_box[0], name_box[3] - name_box[1]

    icon = int(max(16, min(48, height // 16, width // 16)) * scale * icon_scale)
    gap = max(4, int(icon * 0.22))
    text_gap = max(1, int(font_px * 0.04))
    text_w = at_w + text_gap + name_w
    text_h = max(at_h, name_h)
    underline_h = max(5, int(font_px * 0.20))
    content_h = max(icon, text_h + underline_h)
    pad = max(2, int(icon * 0.10))
    total_w = pad * 2 + icon + gap + text_w
    total_h = content_h + pad * 2

    if total_w > width - WATERMARK_MARGIN * 2:
        shrink = (width - WATERMARK_MARGIN * 2) / total_w
        font = _font(max(10, int(font.size * shrink)))
        stroke = max(1, int(font.size * 0.075))
        at_box = draw.textbbox((0, 0), at_text, font=font, stroke_width=stroke)
        name_box = draw.textbbox((0, 0), name_text, font=font, stroke_width=stroke)
        at_w, at_h = at_box[2] - at_box[0], at_box[3] - at_box[1]
        name_w, name_h = name_box[2] - name_box[0], name_box[3] - name_box[1]
        icon = max(16, int(icon * shrink))
        gap = max(3, int(gap * shrink))
        text_gap = max(1, int(text_gap * shrink))
        underline_h = max(4, int(font.size * 0.20))
        content_h = max(icon, max(at_h, name_h) + underline_h)
        pad = max(2, int(pad * shrink))
        text_w = at_w + text_gap + name_w
        total_w = pad * 2 + icon + gap + text_w
        total_h = content_h + pad * 2

    x = max(WATERMARK_MARGIN, (width - total_w) // 2)
    # Position is proportional to frame height, matching the lower-center reference.
    bottom_offset = max(24, int(height * 0.085))
    y = max(WATERMARK_MARGIN, height - bottom_offset - total_h)

    # Telegram icon: no enclosing black badge/background.
    cx = x + pad + icon / 2
    cy = y + pad + content_h / 2
    r = icon / 2
    draw.ellipse((cx-r, cy-r, cx+r, cy+r), fill=(34, 158, 221, 235))
    # Crisp Telegram-style paper plane: main silhouette plus folded wing cut.
    draw.polygon(
        [
            (cx - 0.62 * r, cy - 0.08 * r),
            (cx + 0.66 * r, cy - 0.52 * r),
            (cx + 0.29 * r, cy + 0.62 * r),
            (cx + 0.02 * r, cy + 0.22 * r),
            (cx - 0.22 * r, cy + 0.40 * r),
            (cx - 0.16 * r, cy + 0.10 * r),
        ],
        fill=(255, 255, 255, 255)
    )
    draw.polygon(
        [
            (cx - 0.16 * r, cy + 0.10 * r),
            (cx + 0.66 * r, cy - 0.52 * r),
            (cx + 0.02 * r, cy + 0.22 * r),
        ],
        fill=(34, 158, 221, 255)
    )
    draw.polygon(
        [
            (cx + 0.02 * r, cy + 0.22 * r),
            (cx + 0.29 * r, cy + 0.62 * r),
            (cx + 0.22 * r, cy + 0.02 * r),
        ],
        fill=(220, 245, 255, 255)
    )

    text_x = x + pad + icon + gap
    text_y = y + pad + (content_h - max(at_h, name_h) - underline_h) // 2
    outline = (0, 0, 0, WATERMARK_OPACITY)
    text_alpha = WATERMARK_OPACITY

    # Yellow @ followed by white channel name, both with a dark outline for contrast.
    draw.text(
        (text_x, text_y - at_box[1]),
        at_text,
        font=font,
        fill=(255, 220, 0, text_alpha),
        stroke_width=stroke,
        stroke_fill=outline
    )
    name_x = text_x + at_w + text_gap
    draw.text(
        (name_x, text_y - name_box[1]),
        name_text,
        font=font,
        fill=(255, 255, 255, text_alpha),
        stroke_width=stroke,
        stroke_fill=outline
    )

    # Red curved underline under the name, as in the reference image.
    underline_y = text_y + max(at_h, name_h) + max(2, int(font.size * 0.08))
    points = [
        (name_x, underline_y + underline_h * 0.45),
        (name_x + name_w * 0.28, underline_y + underline_h * 0.95),
        (name_x + name_w * 0.62, underline_y + underline_h * 0.65),
        (name_x + name_w, underline_y + underline_h * 0.30),
    ]
    draw.line(points, fill=(0, 0, 0, text_alpha), width=max(3, int(font.size * 0.20)), joint="curve")
    draw.line(points, fill=(235, 35, 55, text_alpha), width=max(2, int(font.size * 0.12)), joint="curve")


def _watermark(image, scale=1.0, icon_scale=1.0, min_font_size=12, font_scale=1.0):
    """Full-image watermark: badge drawn on a transparent overlay and
    alpha-composited (proper opacity on photos and GIF files)."""
    base = image.convert("RGB")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    _draw_badge(overlay, base.size[0], base.size[1], scale=scale, icon_scale=icon_scale, min_font_size=min_font_size, font_scale=font_scale)
    return Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")


def badge_png(width, height, path, scale=1.0, min_font_size=12, font_scale=1.0, icon_scale=1.0):
    """Standalone transparent badge image (for FFmpeg overlay on videos)."""
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    _draw_badge(overlay, width, height, scale=scale,
                min_font_size=min_font_size, font_scale=font_scale, icon_scale=icon_scale)
    overlay.save(path, "PNG")


# ---------------- PHOTO ----------------

def watermark_photo(src, dst):
    with Image.open(src) as im:

        width, height = im.size
        scale = (
            PHOTO_LANDSCAPE_SCALE
            if width >= height
            else PHOTO_PORTRAIT_SCALE
        )
        result = _watermark(im.convert("RGB"), scale=scale)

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
                    scale=GIF_WATERMARK_SCALE,
                    min_font_size=10,
                    font_scale=0.67,
                    icon_scale=0.78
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
                caption=format_watermark_caption(message.caption),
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
                    format_watermark_caption(message.caption)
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
                chat_id=LOG_CHANNEL,
                animation=str(output),
                caption=message.caption or ""
            )

            # Register in the library + announce with a deep link
            await register_gif(client, sent)

            # The watermarked GIF lives in the library channel now:
            # remove the original from the source channel
            await safe_delete(client, message.chat.id, message.id)
            print(f"[WATERMARK] GIF stored in library channel {LOG_CHANNEL}")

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
    badge_scale = (
        PHOTO_LANDSCAPE_SCALE
        if scaled_w >= scaled_h
        else PHOTO_PORTRAIT_SCALE
    )
    # Keep the icon size, but make animation lettering smaller (about 10px
    # at the usual 720px processing width). Photo sizing remains untouched.
    badge_png(
        scaled_w, scaled_h, badge_path,
        scale=badge_scale, min_font_size=10, font_scale=0.67, icon_scale=0.78
    )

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
                chat_id=LOG_CHANNEL,
                animation=str(output),
                caption=message.caption or ""
            )
            await register_gif(client, sent)
            await safe_delete(client, message.chat.id, message.id)
            print(f"[WATERMARK] Animation stored in library channel {LOG_CHANNEL}")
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
