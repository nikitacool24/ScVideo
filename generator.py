"""Video generator for Webdriver Torso-style ARG transmissions."""

from __future__ import annotations

import logging
import os
import random
import re
import tempfile
import textwrap
import wave
import zlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
    from moviepy.editor import AudioFileClip, VideoClip
    _MOVIEPY_V2 = False
except ImportError:
    from moviepy import AudioFileClip, VideoClip
    _MOVIEPY_V2 = True

logger = logging.getLogger(__name__)

WIDTH = 1280
HEIGHT = 720
FPS = 24
SLIDE_DURATION = 0.5  # seconds per slide (12 frames at 24 FPS)
TONE_FREQ = 1000  # Hz
SAMPLE_RATE = 44100
MORSE_UNIT = 0.08  # seconds per dot
MIN_VIDEO_DURATION = 10.0  # seconds

MORSE_CODE: Dict[str, str] = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".",
    "F": "..-.", "G": "--.", "H": "....", "I": "..", "J": ".---",
    "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---",
    "P": ".--.", "Q": "--.-", "R": ".-.", "S": "...", "T": "-",
    "U": "..-", "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--",
    "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
    ".": ".-.-.-", ",": "--..--", "?": "..--..", "-": "-....-", "/": "-..-.",
}

ALL_STYLES = (
    "RED",
    "GREEN",
    "DARK",
    "GLITCH",
    "CRT",
    "INVERT",
    "BW",
    "SEPIA",
    "BLUE_SCREEN",
)
VALID_KEYWORDS = ALL_STYLES

# System commands from viewer comments mapped to (style, force_glitch)
SYSTEM_COMMANDS: Dict[str, Tuple[Optional[str], bool]] = {
    "GLITCH": ("GLITCH", True),
    "ERROR": ("BLUE_SCREEN", True),
    "OVERRIDE": ("INVERT", True),
    "SCAN": ("CRT", False),
    "SIGNAL": ("GREEN", False),
    "DECODE": ("DARK", False),
}

LORE_STATUS_MESSAGES = (
    "ERR_SYNC // OBSERVER_DETECTED",
    "SIGNAL_ANOMALY // TRACE_ACTIVE",
)

_COORD_PATTERN = re.compile(
    r"\b(\d{1,2}\.\d{2,6}\s*[NS]\s*,\s*\d{1,3}\.\d{2,6}\s*[EW])\b",
    re.IGNORECASE,
)


def parse_comment_directive(comment_text: Optional[str]) -> Dict[str, Any]:
    """Parse viewer comment for style keywords, system commands, and coordinates."""
    result: Dict[str, Any] = {
        "style": None,
        "force_glitch": False,
        "coordinates": None,
        "command": None,
        "matched": False,
    }
    if not comment_text:
        return result

    upper = comment_text.upper()

    coord_match = _COORD_PATTERN.search(upper)
    if coord_match:
        result["coordinates"] = re.sub(r"\s+", " ", coord_match.group(1)).upper()
        result["matched"] = True

    for style in ALL_STYLES:
        if re.search(rf"\b{re.escape(style)}\b", upper):
            result["style"] = style
            result["command"] = style
            if style == "GLITCH":
                result["force_glitch"] = True
            result["matched"] = True
            break

    for cmd, (cmd_style, cmd_glitch) in SYSTEM_COMMANDS.items():
        if re.search(rf"\b{re.escape(cmd)}\b", upper):
            result["command"] = result["command"] or cmd
            if result["style"] is None and cmd_style is not None:
                result["style"] = cmd_style
            if cmd_glitch:
                result["force_glitch"] = True
            result["matched"] = True
            break

    return result


def detect_keyword(comment_text: Optional[str]) -> Optional[str]:
    """Extract the first matching ARG style keyword or command from a comment."""
    directive = parse_comment_directive(comment_text)
    return directive["style"] or directive["command"]


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a monospace or system font on Windows/Linux, falling back to default."""
    candidates = (
        ["consolab.ttf", "courbd.ttf", "arialbd.ttf", "DejaVuSansMono-Bold.ttf"]
        if bold
        else ["consola.ttf", "lucon.ttf", "cour.ttf", "arial.ttf", "DejaVuSansMono.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _build_morse_intervals(text: str, start_offset: float = 0.5) -> Tuple[List[Tuple[float, float]], float]:
    """Convert text into (start_sec, end_sec) tone intervals and total duration."""
    intervals: List[Tuple[float, float]] = []
    t = start_offset
    clean = text.upper().strip() or "SIGNAL"

    words = clean.split()
    for w_idx, word in enumerate(words):
        for c_idx, ch in enumerate(word):
            code = MORSE_CODE.get(ch)
            if not code:
                continue
            for s_idx, symbol in enumerate(code):
                dur = MORSE_UNIT if symbol == "." else MORSE_UNIT * 3
                intervals.append((t, t + dur))
                t += dur
                if s_idx < len(code) - 1:
                    t += MORSE_UNIT  # intra-character gap
            if c_idx < len(word) - 1:
                t += MORSE_UNIT * 3  # inter-character gap
        if w_idx < len(words) - 1:
            t += MORSE_UNIT * 7  # word gap

    # Ensure at least 2.0s after the last tone so the 1.5s-before-end glitch is clean
    total_duration = max(MIN_VIDEO_DURATION, t + 2.5)
    # Align total duration to 0.5s slide boundary
    slides_count = int(np.ceil(total_duration / SLIDE_DURATION))
    total_duration = slides_count * SLIDE_DURATION
    return intervals, total_duration


def _write_morse_wav(
    wav_path: str,
    intervals: List[Tuple[float, float]],
    duration: float,
) -> None:
    """Generate a 1000 Hz Morse code WAV file matching the tone intervals."""
    num_samples = int(round(duration * SAMPLE_RATE))
    audio = np.zeros(num_samples, dtype=np.float32)

    fade_samples = int(0.005 * SAMPLE_RATE)  # 5 ms fade to avoid clicks
    for start_s, end_s in intervals:
        i0 = max(0, int(round(start_s * SAMPLE_RATE)))
        i1 = min(num_samples, int(round(end_s * SAMPLE_RATE)))
        if i1 <= i0:
            continue
        length = i1 - i0
        t_arr = np.arange(length, dtype=np.float32) / SAMPLE_RATE
        tone = 0.45 * np.sin(2.0 * np.pi * TONE_FREQ * t_arr)

        f = min(fade_samples, length // 4)
        if f > 0:
            ramp = np.linspace(0.0, 1.0, f, dtype=np.float32)
            tone[:f] *= ramp
            tone[-f:] *= ramp[::-1]

        audio[i0:i1] += tone

    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def _is_tone_active(t: float, intervals: List[Tuple[float, float]]) -> bool:
    """Check whether the current frame window overlaps an active Morse beep."""
    frame_end = t + (1.0 / FPS)
    for start_s, end_s in intervals:
        if end_s >= t and start_s <= frame_end:
            return True
    return False


def _generate_slides(num_slides: int, seed: int) -> List[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]]]:
    """Pre-generate random rectangle coordinates for each 0.5-second slide."""
    rng = random.Random(seed)
    slides = []
    margin_x = 40
    margin_top = 40
    margin_bottom = 80  # leave room for technical text

    for _ in range(num_slides):
        rects = []
        for _ in range(2):
            w = rng.randint(120, 560)
            h = rng.randint(80, 420)
            x0 = rng.randint(margin_x, WIDTH - margin_x - w)
            y0 = rng.randint(margin_top, HEIGHT - margin_bottom - h)
            rects.append((x0, y0, x0 + w, y0 + h))
        slides.append((rects[0], rects[1]))
    return slides


def _draw_windows_error(img: Image.Image, message: str, font_title: ImageFont.ImageFont, font_body: ImageFont.ImageFont) -> None:
    """Draw a classic Windows 95/98/XP style critical error dialog onto img."""
    draw = ImageDraw.Draw(img)
    box_w, box_h = 620, 230
    x0 = (WIDTH - box_w) // 2
    y0 = (HEIGHT - box_h) // 2
    x1 = x0 + box_w
    y1 = y0 + box_h

    # Drop shadow
    draw.rectangle([x0 + 6, y0 + 6, x1 + 6, y1 + 6], fill=(40, 40, 40))

    # Main grey dialog body
    draw.rectangle([x0, y0, x1, y1], fill=(192, 192, 192))

    # 3D bevel borders
    draw.line([(x0, y0), (x1, y0)], fill=(255, 255, 255), width=2)
    draw.line([(x0, y0), (x0, y1)], fill=(255, 255, 255), width=2)
    draw.line([(x0, y1), (x1, y1)], fill=(64, 64, 64), width=2)
    draw.line([(x1, y0), (x1, y1)], fill=(64, 64, 64), width=2)

    # Classic navy title bar
    tb_x0, tb_y0, tb_x1, tb_y1 = x0 + 4, y0 + 4, x1 - 4, y0 + 32
    draw.rectangle([tb_x0, tb_y0, tb_x1, tb_y1], fill=(0, 0, 128))
    draw.text((tb_x0 + 8, tb_y0 + 5), "SYSTEM_CRITICAL_ERROR.exe", fill=(255, 255, 255), font=font_title)

    # Close [X] button in title bar
    cb_x0, cb_y0, cb_x1, cb_y1 = tb_x1 - 24, tb_y0 + 3, tb_x1 - 4, tb_y1 - 3
    draw.rectangle([cb_x0, cb_y0, cb_x1, cb_y1], fill=(192, 192, 192))
    draw.line([(cb_x0, cb_y0), (cb_x1, cb_y0)], fill=(255, 255, 255), width=1)
    draw.line([(cb_x0, cb_y0), (cb_x0, cb_y1)], fill=(255, 255, 255), width=1)
    draw.line([(cb_x0, cb_y1), (cb_x1, cb_y1)], fill=(64, 64, 64), width=1)
    draw.line([(cb_x1, cb_y0), (cb_x1, cb_y1)], fill=(64, 64, 64), width=1)
    draw.text((cb_x0 + 6, cb_y0 + 1), "X", fill=(0, 0, 0), font=font_title)

    # Red error circle icon with white X
    icon_cx, icon_cy, icon_r = x0 + 46, y0 + 95, 22
    draw.ellipse(
        [icon_cx - icon_r, icon_cy - icon_r, icon_cx + icon_r, icon_cy + icon_r],
        fill=(210, 0, 0),
        outline=(128, 0, 0),
        width=2,
    )
    draw.line([(icon_cx - 10, icon_cy - 10), (icon_cx + 10, icon_cy + 10)], fill=(255, 255, 255), width=4)
    draw.line([(icon_cx - 10, icon_cy + 10), (icon_cx + 10, icon_cy - 10)], fill=(255, 255, 255), width=4)

    # Error message text
    wrapped_lines: List[str] = []
    for raw_line in message.splitlines():
        wrapped_lines.extend(textwrap.wrap(raw_line, width=48) or [""])
    draw.multiline_text((x0 + 88, y0 + 66), "\n".join(wrapped_lines[:5]), fill=(0, 0, 0), font=font_body, spacing=6)

    # OK button
    btn_w, btn_h = 100, 30
    bx0 = (x0 + x1 - btn_w) // 2
    by0 = y1 - 46
    bx1 = bx0 + btn_w
    by1 = by0 + btn_h
    draw.rectangle([bx0, by0, bx1, by1], fill=(192, 192, 192))
    draw.line([(bx0, by0), (bx1, by0)], fill=(255, 255, 255), width=2)
    draw.line([(bx0, by0), (bx0, by1)], fill=(255, 255, 255), width=2)
    draw.line([(bx0, by1), (bx1, by1)], fill=(64, 64, 64), width=2)
    draw.line([(bx1, by0), (bx1, by1)], fill=(64, 64, 64), width=2)
    draw.text((bx0 + 38, by0 + 6), "OK", fill=(0, 0, 0), font=font_title)


STYLE_PALETTES: Dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]]] = {
    # style: (bg_color, text_color, color_primary, color_secondary)
    "RED": ((255, 255, 255), (40, 0, 0), (230, 0, 0), (160, 0, 0)),
    "GREEN": ((255, 255, 255), (0, 40, 0), (0, 180, 0), (220, 0, 0)),
    "DARK": ((14, 14, 18), (190, 210, 190), (0, 120, 255), (255, 45, 45)),
    "GLITCH": ((255, 255, 255), (20, 20, 20), (0, 0, 255), (255, 0, 0)),
    "CRT": ((4, 18, 4), (51, 255, 51), (51, 255, 51), (0, 170, 0)),
    "INVERT": ((0, 0, 0), (255, 255, 255), (255, 255, 0), (0, 255, 255)),
    "BW": ((230, 230, 230), (20, 20, 20), (20, 20, 20), (90, 90, 90)),
    "SEPIA": ((240, 228, 204), (60, 35, 16), (139, 69, 19), (184, 107, 40)),
    "BLUE_SCREEN": ((0, 0, 170), (255, 255, 255), (255, 255, 255), (170, 170, 170)),
}


def generate_video(
    output_path: str,
    secret_word: str,
    coordinates: str,
    glitch_message: str,
    video_name: Optional[str] = None,
    keyword: Optional[str] = None,
    force_glitch: bool = False,
) -> Dict[str, object]:
    """Generate a Webdriver Torso-style ARG MP4 video and return metadata."""
    display_name = video_name or os.path.basename(output_path)
    seed_val = zlib.crc32(display_name.encode("utf-8"))

    intervals, duration = _build_morse_intervals(secret_word)
    num_slides = int(round(duration / SLIDE_DURATION))
    slides = _generate_slides(num_slides, seed=seed_val)

    active_style = keyword.upper() if keyword and keyword.upper() in STYLE_PALETTES else random.choice(ALL_STYLES)
    trigger_glitch = force_glitch or (active_style == "GLITCH") or (random.random() < (1.0 / 24.0))
    glitch_start = duration - 1.5
    glitch_end = duration - 1.25

    # Lore Event: ~12% chance -> anomaly on the final slide
    lore_anomaly = random.random() < 0.12
    lore_status_text = random.choice(LORE_STATUS_MESSAGES)

    bg_color, text_color, color_primary, color_secondary = STYLE_PALETTES[active_style]

    font_tech = _load_font(18, bold=False)
    font_win_title = _load_font(15, bold=True)
    font_win_body = _load_font(15, bold=False)
    glitch_rng = random.Random(seed_val ^ 0x5A5A)

    def make_frame(t: float) -> np.ndarray:
        frame_idx = int(round(t * FPS))
        slide_idx = min(num_slides - 1, int(t / SLIDE_DURATION))
        rect1, rect2 = slides[slide_idx]
        active = _is_tone_active(t, intervals)
        is_lore_frame = lore_anomaly and (slide_idx == num_slides - 1)

        if is_lore_frame:
            frame_bg = (255 - bg_color[0], 255 - bg_color[1], 255 - bg_color[2])
            frame_text_color = (255 - text_color[0], 255 - text_color[1], 255 - text_color[2])
        else:
            frame_bg = bg_color
            frame_text_color = text_color

        img = Image.new("RGB", (WIDTH, HEIGHT), frame_bg)
        draw = ImageDraw.Draw(img)

        # Geometries abruptly vanish during a final-slide lore anomaly
        if not is_lore_frame:
            if active:
                draw.rectangle(rect1, fill=color_primary)
                draw.rectangle(rect2, fill=color_secondary)
            else:
                draw.rectangle(rect1, outline=color_primary, width=4)
                draw.rectangle(rect2, outline=color_secondary, width=4)

        if is_lore_frame:
            tech_line = lore_status_text
        else:
            tech_line = (
                f"{display_name} | SLIDE {slide_idx + 1:03d}/{num_slides:03d} | "
                f"FRAME {frame_idx:04d} | STYLE: {active_style} | COORD: {coordinates}"
            )
        draw.text((24, HEIGHT - 34), tech_line, fill=frame_text_color, font=font_tech)

        if trigger_glitch and glitch_start <= t < glitch_end:
            _draw_windows_error(img, glitch_message, font_win_title, font_win_body)

        arr = np.asarray(img, dtype=np.uint8)

        # CRT horizontal scanlines
        if active_style == "CRT":
            arr = arr.copy()
            arr[::4, :, :] = (arr[::4, :, :] * 0.55).astype(np.uint8)

        # Subtle horizontal slice distortion when GLITCH style or force_glitch is active
        if (active_style == "GLITCH" or force_glitch) and glitch_rng.random() < 0.2:
            arr = arr.copy()
            y_slice = glitch_rng.randint(0, HEIGHT - 30)
            shift = glitch_rng.randint(-40, 40)
            arr[y_slice:y_slice + 20] = np.roll(arr[y_slice:y_slice + 20], shift, axis=1)

        return arr

    fd, temp_wav = tempfile.mkstemp(suffix=".wav", prefix="arg_morse_")
    os.close(fd)

    logger.info(
        "Generating video: name=%s, duration=%.2fs, secret_word='%s', style=%s, glitch=%s, lore_anomaly=%s",
        display_name,
        duration,
        secret_word,
        active_style,
        trigger_glitch,
        lore_anomaly,
    )

    video_clip = None
    audio_clip = None
    try:
        _write_morse_wav(temp_wav, intervals, duration)
        audio_clip = AudioFileClip(temp_wav)
        video_clip = VideoClip(make_frame, duration=duration)
        if _MOVIEPY_V2:
            video_clip = video_clip.with_audio(audio_clip)
            video_clip.write_videofile(
                output_path,
                fps=FPS,
                codec="libx264",
                audio_codec="aac",
                logger=None,
            )
        else:
            video_clip = video_clip.set_audio(audio_clip)
            video_clip.write_videofile(
                output_path,
                fps=FPS,
                codec="libx264",
                audio_codec="aac",
                verbose=False,
                logger=None,
            )
    finally:
        if video_clip is not None:
            video_clip.close()
        if audio_clip is not None:
            audio_clip.close()
        if os.path.exists(temp_wav):
            try:
                os.remove(temp_wav)
            except OSError as exc:
                logger.warning("Failed to remove temp WAV %s: %s", temp_wav, exc)

    return {
        "duration": duration,
        "slides": num_slides,
        "glitch_triggered": trigger_glitch,
        "style_applied": active_style,
        "lore_anomaly": lore_anomaly,
    }
