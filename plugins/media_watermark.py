
import asyncio
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence
from pyrogram import Client, filters
from pyrogram.types import Message

from config import FORWARDER_DEST_IDS, WATERMARK_SOURCE_IDS


WATERMARK_TEXT = "@xTamilGroup"
WATERMARK_OPACITY = 230
WATERMARK_MARGIN = 18
WATERMARK_FONT_SIZE = 28
GIF_MAX_FRAMES = 500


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
        frames = []
        durations = []
        loop = im.info.get("loop", 0)

        for index, frame in enumerate(ImageSequence.Iterator(im)):
            if index >= GIF_MAX_FRAMES:
                raise ValueError(
                    f"GIF exceeds {GIF_MAX_FRAMES} frames"
                )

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
            raise ValueError("No GIF frames found")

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


@Client.on_message(
    filters.channel & (
        filters.photo |
        filters.animation |
        filters.document
    ),
    group=20
)
async def watermark_channel_media(
    client: Client,
    message: Message
):
    try:
        if message.chat.id not in WATERMARK_SOURCE_IDS:
            return

        is_photo = bool(message.photo)

        is_gif = bool(message.animation) or (
            bool(message.document)
            and (message.document.mime_type or "").lower()
            == "image/gif"
        )

        if not (is_photo or is_gif):
            return

        for destination in FORWARDER_DEST_IDS:

            try:
                # Check channel access only.
                # Actual send permission is checked by Telegram
                # during send_photo / send_animation.
                try:
                    await client.get_chat(destination)
                except Exception as exc:
                    print(
                        f"[MEDIA WATERMARK] Cannot access "
                        f"{destination}: {exc}"
                    )
                    continue

                with tempfile.TemporaryDirectory(
                    prefix="anonchat_wm_"
                ) as folder:

                    source = Path(folder) / (
                        "input.gif" if is_gif else "input.jpg"
                    )

                    output = Path(folder) / (
                        "output.gif" if is_gif else "output.jpg"
                    )

                    downloaded = await message.download(
                        file_name=str(source)
                    )

                    if not downloaded:
                        raise RuntimeError(
                            "Telegram media download failed"
                        )

                    if is_gif:

                        await asyncio.to_thread(
                            watermark_gif,
                            downloaded,
                            str(output)
                        )

                        await client.send_animation(
                            chat_id=destination,
                            animation=str(output),
                            caption=message.caption or ""
                        )

                    else:

                        await asyncio.to_thread(
                            watermark_photo,
                            downloaded,
                            str(output)
                        )

                        await client.send_photo(
                            chat_id=destination,
                            photo=str(output),
                            caption=message.caption or "",
                            has_spoiler=True
                        )

                    print(
                        f"[MEDIA WATERMARK] Success: "
                        f"{message.chat.id}/{message.id} "
                        f"-> {destination}"
                    )

            except Exception as exc:
                print(
                    f"[MEDIA WATERMARK ERROR] "
                    f"{message.chat.id}/{message.id} "
                    f"-> {destination}: {exc}"
                )

    except Exception as exc:
        print(
            f"[MEDIA WATERMARK HANDLER ERROR] {exc}"
        )
