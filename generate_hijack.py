"""Standalone local generator for unscheduled 'hijacked broadcast' ARG video (HIJACKED_LOG.mp4)."""

from __future__ import annotations

import argparse
import os
import random
import tempfile
import wave
from typing import List, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
    from moviepy.editor import AudioFileClip, VideoClip
    _MOVIEPY_V2 = False
except ImportError:
    from moviepy import AudioFileClip, VideoClip
    _MOVIEPY_V2 = True

DURATION = 10.0
FPS = 30
SAMPLE_RATE = 44100
SLIDE_DURATION = 0.5  # 20 slides over 10s
TOTAL_SLIDES = int(round(DURATION / SLIDE_DURATION))

# Subliminal single frames during the 4.5-8.2s hijacked segment (frames 135..246)
SUBLIMINAL_FRAMES = {158, 195, 232}


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["consolab.ttf", "courbd.ttf", "DejaVuSansMono-Bold.ttf", "arialbd.ttf"]
        if bold
        else ["consola.ttf", "lucon.ttf", "cour.ttf", "DejaVuSansMono.ttf", "arial.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _apply_fade(arr: np.ndarray, fade_len: int = 220) -> np.ndarray:
    f = min(fade_len, len(arr) // 4)
    if f > 0:
        ramp = np.linspace(0.0, 1.0, f, dtype=np.float32)
        arr[:f] *= ramp
        arr[-f:] *= ramp[::-1]
    return arr


def _build_hijack_audio() -> Tuple[np.ndarray, List[Tuple[float, float]]]:
    """Synthesize the 10-second multi-stage hijack soundtrack and beep intervals."""
    num_samples = int(round(DURATION * SAMPLE_RATE))
    audio = np.zeros(num_samples, dtype=np.float32)
    rng = np.random.default_rng(2026)

    # 1) 0.0-3.8s: Standard clean 1000 Hz beeps (non-SOS telemetry pattern)
    clean_beeps: List[Tuple[float, float]] = [
        (0.20, 0.45), (0.60, 0.85), (1.10, 1.40),
        (1.65, 1.90), (2.20, 2.55), (2.80, 3.05), (3.30, 3.65),
    ]
    for s0, s1 in clean_beeps:
        i0, i1 = int(s0 * SAMPLE_RATE), int(s1 * SAMPLE_RATE)
        t_arr = np.arange(i1 - i0, dtype=np.float32) / SAMPLE_RATE
        tone = 0.40 * np.sin(2.0 * np.pi * 1000.0 * t_arr)
        audio[i0:i1] += _apply_fade(tone)

    # 2) 3.8-4.5s: Breach static noise + low-frequency click/thump
    b0, b1 = int(3.8 * SAMPLE_RATE), int(4.5 * SAMPLE_RATE)
    t_breach = np.arange(b1 - b0, dtype=np.float32) / SAMPLE_RATE
    click = 0.65 * np.sin(2.0 * np.pi * 65.0 * t_breach) * np.exp(-t_breach * 14.0)
    noise = 0.45 * rng.normal(0.0, 1.0, size=b1 - b0).astype(np.float32)
    audio[b0:b1] += _apply_fade(click + noise, fade_len=120)

    # 3) 4.5-8.2s: Deep 90 Hz drone + rhythmic high-freq data bursts (non-SOS)
    h0, h1 = int(4.5 * SAMPLE_RATE), int(8.2 * SAMPLE_RATE)
    t_hijack = np.arange(h1 - h0, dtype=np.float32) / SAMPLE_RATE
    drone = (
        0.30 * np.sin(2.0 * np.pi * 90.0 * t_hijack)
        + 0.14 * np.sin(2.0 * np.pi * 112.0 * t_hijack)
        + 0.06 * rng.normal(0.0, 1.0, size=h1 - h0).astype(np.float32)
    )
    audio[h0:h1] += _apply_fade(drone, fade_len=400)

    # Rhythmic high-frequency data tones (distinct 1-2-1-3-2-1 telemetry pulses)
    pulse_times = [
        4.75, 4.95, 5.10, 5.40, 5.55, 5.85,
        6.15, 6.30, 6.45, 6.80, 7.00, 7.35, 7.55, 7.85,
    ]
    for idx, pt in enumerate(pulse_times):
        p0 = int(pt * SAMPLE_RATE)
        p1 = min(h1, p0 + int(0.065 * SAMPLE_RATE))
        if p1 <= p0:
            continue
        freq = 1860.0 if idx % 2 == 0 else 2240.0
        tp = np.arange(p1 - p0, dtype=np.float32) / SAMPLE_RATE
        pulse = 0.28 * np.sin(2.0 * np.pi * freq * tp)
        audio[p0:p1] += _apply_fade(pulse, fade_len=120)

    # 4) 8.2-10.0s: Sharp cut click + quarantined clean beep
    c0, c1 = int(8.2 * SAMPLE_RATE), int(8.32 * SAMPLE_RATE)
    tc = np.arange(c1 - c0, dtype=np.float32) / SAMPLE_RATE
    cut_click = 0.70 * np.sin(2.0 * np.pi * 55.0 * tc) * np.exp(-tc * 30.0)
    audio[c0:c1] += cut_click

    q_beeps = [(8.55, 8.95), (9.25, 9.65)]
    for s0, s1 in q_beeps:
        i0, i1 = int(s0 * SAMPLE_RATE), int(s1 * SAMPLE_RATE)
        t_arr = np.arange(i1 - i0, dtype=np.float32) / SAMPLE_RATE
        tone = 0.35 * np.sin(2.0 * np.pi * 1000.0 * t_arr)
        audio[i0:i1] += _apply_fade(tone)
        clean_beeps.append((s0, s1))

    return np.clip(audio, -1.0, 1.0), clean_beeps


def _write_wav(wav_path: str, audio: np.ndarray) -> None:
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def _is_beep_active(t: float, intervals: List[Tuple[float, float]]) -> bool:
    frame_end = t + (1.0 / FPS)
    return any(s1 >= t and s0 <= frame_end for s0, s1 in intervals)


def _generate_slides(width: int, height: int, seed: int = 9091) -> List[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]]]:
    rng = random.Random(seed)
    slides = []
    mx = int(width * 0.05)
    mt = int(height * 0.06)
    mb = int(height * 0.11)
    for _ in range(TOTAL_SLIDES):
        rects = []
        for _ in range(2):
            rw = rng.randint(int(width * 0.14), int(width * 0.45))
            rh = rng.randint(int(height * 0.12), int(height * 0.38))
            x0 = rng.randint(mx, max(mx + 1, width - mx - rw))
            y0 = rng.randint(mt, max(mt + 1, height - mb - rh))
            rects.append((x0, y0, x0 + rw, y0 + rh))
        slides.append((rects[0], rects[1]))
    return slides


def _draw_hijack_reticle_and_wave(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    t: float,
    audio_slice: np.ndarray,
) -> None:
    """Draw geometric targeting grid, pulsing reticle, and live audio oscilloscope."""
    cx, cy = width // 2, height // 2
    grid_color = (65, 12, 16)
    step = 80
    for x in range(0, width, step):
        draw.line([(x, 0), (x, height)], fill=grid_color, width=1)
    for y in range(0, height, step):
        draw.line([(0, y), (width, y)], fill=grid_color, width=1)

    pulse = 1.0 + 0.14 * np.sin(2.0 * np.pi * 3.0 * t)
    base_r = int(min(width, height) * 0.24 * pulse)
    inner_r = int(base_r * 0.55)
    reticle_color = (230, 35, 45)
    accent_color = (255, 190, 190)

    draw.ellipse([cx - base_r, cy - base_r, cx + base_r, cy + base_r], outline=reticle_color, width=3)
    draw.ellipse([cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r], outline=accent_color, width=2)

    gap = 28
    arm = base_r + 45
    draw.line([(cx - arm, cy), (cx - gap, cy)], fill=reticle_color, width=2)
    draw.line([(cx + gap, cy), (cx + arm, cy)], fill=reticle_color, width=2)
    draw.line([(cx, cy - arm), (cx, cy - gap)], fill=reticle_color, width=2)
    draw.line([(cx, cy + gap), (cx, cy + arm)], fill=reticle_color, width=2)

    # Oscilloscope waveform across center
    if len(audio_slice) > 0:
        wave_w = int(width * 0.72)
        x_start = (width - wave_w) // 2
        amp_scale = int(height * 0.16)
        indices = np.linspace(0, len(audio_slice) - 1, num=120, dtype=int)
        pts = []
        for idx_i, sample_idx in enumerate(indices):
            px = x_start + int((idx_i / (len(indices) - 1)) * wave_w)
            py = cy + int(audio_slice[sample_idx] * amp_scale)
            pts.append((px, py))
        draw.line(pts, fill=(255, 70, 70), width=3)


def generate_hijack_video(output_path: str, tag: str = "LOG_NULL", vertical: bool = False) -> None:
    """Render the 10-second 30fps hijacked broadcast video."""
    width, height = (1080, 1920) if vertical else (1920, 1080)
    audio_arr, clean_beeps = _build_hijack_audio()
    slides = _generate_slides(width, height)

    font_size = 24 if not vertical else 22
    subliminal_size = 34 if not vertical else 28
    font_tech = _load_font(font_size, bold=False)
    font_sub = _load_font(subliminal_size, bold=True)
    glitch_rng = random.Random(404)

    def make_frame(t: float) -> np.ndarray:
        frame_idx = int(round(t * FPS))
        slide_idx = min(TOTAL_SLIDES - 1, int(t / SLIDE_DURATION))
        rect1, rect2 = slides[slide_idx]

        # Subliminal 25th-frame hijack message
        if frame_idx in SUBLIMINAL_FRAMES:
            img = Image.new("RGB", (width, height), (0, 0, 0))
            draw = ImageDraw.Draw(img)
            msg = (
                "[INTRUSION_DETECTED // SRC: UNKNOWN]\n"
                "TARGET_NODE: SIGNAL_CHECK_SYS\n"
                "CARRIER_LOCK: ACQUIRED"
            )
            draw.multiline_text(
                (int(width * 0.12), int(height * 0.42)),
                msg,
                fill=(255, 255, 255),
                font=font_sub,
                spacing=14,
            )
            return np.asarray(img, dtype=np.uint8)

        # Phase 3: 4.5-8.2s Hijacked Signal
        if 4.5 <= t < 8.2:
            img = Image.new("RGB", (width, height), (20, 4, 6))
            draw = ImageDraw.Draw(img)

            s_start = max(0, int(t * SAMPLE_RATE))
            s_end = min(len(audio_arr), s_start + SAMPLE_RATE // FPS)
            _draw_hijack_reticle_and_wave(draw, width, height, t, audio_arr[s_start:s_end])

            status = f"{tag} // CARRIER_LOCK: ACQUIRED // OVERRIDE"
            draw.text((36, height - 52), status, fill=(255, 85, 85), font=font_tech)

            arr = np.asarray(img, dtype=np.uint8).copy()
            # Scanlines + digital noise
            arr[::4, :, :] = (arr[::4, :, :] * 0.50).astype(np.uint8)
            noise_mask = glitch_rng.random() < 0.85
            if noise_mask:
                specks = np.random.randint(-18, 19, size=arr.shape, dtype=np.int16)
                arr = np.clip(arr.astype(np.int16) + specks, 0, 255).astype(np.uint8)
            return arr

        # Phase 1 (0.0-3.8s), Phase 2 (3.8-4.5s), Phase 4 (8.2-10.0s)
        img = Image.new("RGB", (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(img)

        if _is_beep_active(t, clean_beeps):
            draw.rectangle(rect1, fill=(0, 0, 255))
            draw.rectangle(rect2, fill=(255, 0, 0))
        else:
            draw.rectangle(rect1, outline=(0, 0, 255), width=5)
            draw.rectangle(rect2, outline=(255, 0, 0), width=5)

        if 3.8 <= t < 4.5:
            if frame_idx % 2 == 0:
                draw.text((36, height - 52), f"{tag} // INTRUSION_DETECTED", fill=(220, 0, 0), font=font_tech)
            arr = np.asarray(img, dtype=np.uint8).copy()
            # Color inversion + RGB channel split + horizontal slice glitch
            arr = 255 - arr
            shift_r = glitch_rng.randint(8, 26)
            shift_b = glitch_rng.randint(-26, -8)
            arr[:, :, 0] = np.roll(arr[:, :, 0], shift_r, axis=1)
            arr[:, :, 2] = np.roll(arr[:, :, 2], shift_b, axis=1)
            for _ in range(6):
                y0 = glitch_rng.randint(0, height - 45)
                h_band = glitch_rng.randint(12, 42)
                arr[y0:y0 + h_band] = np.roll(arr[y0:y0 + h_band], glitch_rng.randint(-90, 90), axis=1)
            return arr

        if t >= 8.2:
            status_line = (
                f"{tag} | STATUS: QUARANTINED (CHECKSUM MISMATCH) | COORD: 00.0000 N, 00.0000 E"
            )
        else:
            status_line = (
                f"{tag} | SLIDE {slide_idx + 1:03d}/{TOTAL_SLIDES:03d} | "
                f"STATUS: UNSCHEDULED | COORD: 55.7558 N, 37.6173 E"
            )
        draw.text((36, height - 52), status_line, fill=(20, 20, 20), font=font_tech)
        return np.asarray(img, dtype=np.uint8)

    fd, temp_wav = tempfile.mkstemp(suffix=".wav", prefix="hijack_audio_")
    os.close(fd)

    video_clip = None
    audio_clip = None
    try:
        _write_wav(temp_wav, audio_arr)
        audio_clip = AudioFileClip(temp_wav)
        video_clip = VideoClip(make_frame, duration=DURATION)
        if _MOVIEPY_V2:
            video_clip = video_clip.with_audio(audio_clip)
            video_clip.write_videofile(output_path, fps=FPS, codec="libx264", audio_codec="aac", logger=None)
        else:
            video_clip = video_clip.set_audio(audio_clip)
            video_clip.write_videofile(
                output_path, fps=FPS, codec="libx264", audio_codec="aac", verbose=False, logger=None
            )
    finally:
        if video_clip is not None:
            video_clip.close()
        if audio_clip is not None:
            audio_clip.close()
        if os.path.exists(temp_wav):
            os.remove(temp_wav)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate unscheduled hijacked ARG broadcast video.")
    parser.add_argument("--tag", default="LOG_NULL", help="Broadcast tag in telemetry overlay (default: LOG_NULL)")
    parser.add_argument("--vertical", action="store_true", help="Render 1080x1920 vertical version for YouTube Shorts")
    parser.add_argument("--output", default="HIJACKED_LOG.mp4", help="Output MP4 filename (default: HIJACKED_LOG.mp4)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    out_path = os.path.abspath(args.output)
    generate_hijack_video(output_path=out_path, tag=args.tag, vertical=args.vertical)

    post_header = f"[UNSCHEDULED PACKET // {args.tag} // INTRUSION_DETECTED]"
    print("\n=== HIJACK BROADCAST READY ===")
    print(f"File: {out_path}")
    print(f"Title/Header: {post_header}")
    print(
        f"Description:\n"
        f"{post_header}\n"
        f"TARGET_NODE: SIGNAL_CHECK_SYS\n"
        f"STATUS: QUARANTINED (CHECKSUM MISMATCH)\n"
        f"#signal_check #arg #webdrivertorso"
    )
