"""Main orchestration script for stateless autonomous ARG video generation and publishing."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import secrets
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from typing import Optional

from googleapiclient.errors import HttpError

from generator import ALL_STYLES, generate_video, parse_comment_directive
from tiktok_uploader import upload_to_tiktok
from youtube_uploader import (
    UploadLimitExceededError,
    get_authenticated_service,
    get_latest_channel_video_id,
    get_latest_comment,
    remove_local_video,
    upload_video,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRETS_PATH = os.path.join(BASE_DIR, "client_secrets.json")
TOKEN_PATH = os.path.join(BASE_DIR, "token.json")
LOG_PATH = os.path.join(BASE_DIR, "arg_bot.log")

# GitHub Actions relay shift limits & upload intervals (1.0-3.5h between uploads)
MAX_SHIFT_SEC = 5 * 3600 + 15 * 60       # 5h 15m (18900s)
SLEEP_CUTOFF_SEC = 4 * 3600 + 45 * 60    # 4h 45m (17100s; leaves 30m before 5h15m limit)
MIN_INTERVAL_SEC = 3600                  # 1h 00m (3600s)
MAX_INTERVAL_SEC = 12600                 # 3h 30m (12600s)

WORKFLOW_FILES = {
    "tiktok": "tiktok_relay.yml",
    "youtube": "youtube_relay.yml",
}

SECRET_WORDS = (
    "SIGNAL",
    "OBSERVE",
    "WAKE UP",
    "SECTOR 07",
    "BROADCAST",
    "NO ESCAPE",
    "FOLLOW THE TONE",
    "CALIBRATION",
    "ANOMALY",
    "DECODE",
    "STAY QUIET",
    "NODE ACTIVE",
)

COORDINATES = (
    "55.7558 N, 37.6173 E",
    "51.5074 N, 0.1278 W",
    "35.6762 N, 139.6503 E",
    "40.7128 N, 74.0060 W",
    "52.5200 N, 13.4050 E",
    "64.1466 N, 21.9426 W",
    "37.7749 N, 122.4194 W",
    "48.8566 N, 2.3522 E",
)

GLITCH_MESSAGES = (
    "FATAL ERROR 0x000F4A: OBSERVER PROCESS DETECTED.\nSIGNAL INTEGRITY COMPROMISED. DO NOT DISCONNECT.",
    "SYSTEM_HALT: UNAUTHORIZED TELEMETRY READOUT.\nTHEY ARE ALREADY LISTENING TO CHANNEL 0.",
    "CRITICAL EXCEPTION IN MODULE TORSO_CORE.DLL\nCOORDINATES LOCKED. AWAITING EXTRACTION.",
    "MEMORY OVERFLOW AT 0x7FF8A012:\nYOU WERE NOT SUPPOSED TO DECODE THIS.",
)


def setup_logging() -> None:
    """Configure console and rotating file logging in UTF-8."""
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    file_handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def generate_signal_filename() -> str:
    """Generate a unique filename in the format Sig_<6_hex_chars>.mp4."""
    return f"Sig_{secrets.token_hex(3)}.mp4"


def build_tiktok_description(
    video_name: str,
    coordinates: str,
    style: str,
    external_input: Optional[str] = None,
) -> str:
    """Build a compact [SYSTEM TELEMETRY LOG] caption with hashtags for TikTok."""
    lines = [
        f"[SYSTEM TELEMETRY LOG // {video_name} // SIGNAL_CHECK]",
        f"PACKET_ID: {video_name} | STYLE: {style}",
        f"COORD: {coordinates}",
    ]
    if external_input:
        lines.append(f'EXTERNAL_INPUT_DETECTED: "{external_input}"')
    lines.append("#signal_check #arg #webdrivertorso")
    return "\n".join(lines)


def run_youtube_cycle(
    dry_run: bool = False,
    override_keyword: Optional[str] = None,
    privacy: str = "public",
) -> int:
    """Generate and upload one stateless video for the YouTube loop."""
    logger = logging.getLogger("main")
    video_name = generate_signal_filename()
    output_path = os.path.join(BASE_DIR, video_name)

    secret_word = random.choice(SECRET_WORDS)
    coordinates = random.choice(COORDINATES)
    glitch_message = random.choice(GLITCH_MESSAGES)

    youtube = None
    external_input: Optional[str] = None
    force_glitch = False
    keyword = override_keyword.upper() if override_keyword else None

    if not dry_run:
        try:
            youtube = get_authenticated_service(CLIENT_SECRETS_PATH, TOKEN_PATH)
        except FileNotFoundError as exc:
            logger.error("%s", exc)
            return 1
        except Exception as exc:
            logger.exception("Failed to authenticate with YouTube API: %s", exc)
            return 1

        if keyword is None:
            latest_video_id = get_latest_channel_video_id(youtube)
            last_comment = get_latest_comment(youtube, latest_video_id)
            directive = parse_comment_directive(last_comment)
            keyword = directive["style"]
            force_glitch = bool(directive["force_glitch"])
            if directive["coordinates"]:
                coordinates = str(directive["coordinates"])
            if directive["matched"] and last_comment:
                external_input = last_comment

    logger.info(
        "[YouTube] Starting %s (dry_run=%s, keyword=%s, force_glitch=%s, coord='%s')",
        video_name,
        dry_run,
        keyword,
        force_glitch,
        coordinates,
    )

    try:
        meta = generate_video(
            output_path=output_path,
            secret_word=secret_word,
            coordinates=coordinates,
            glitch_message=glitch_message,
            video_name=video_name,
            keyword=keyword,
            force_glitch=force_glitch,
        )
        logger.info("[YouTube] Video generated: %s (%s)", output_path, meta)
    except Exception as exc:
        logger.exception("[YouTube] Video generation failed: %s", exc)
        return 1

    if dry_run:
        logger.info("[YouTube] Dry-run enabled: keeping %s", output_path)
        return 0

    applied_style = str(meta.get("style_applied", keyword or "RANDOM"))
    try:
        upload_video(
            youtube=youtube,
            file_path=output_path,
            video_name=video_name,
            coordinates=coordinates,
            keyword=applied_style,
            external_input=external_input,
            privacy_status=privacy,
        )
    except UploadLimitExceededError:
        try:
            remove_local_video(output_path)
        except OSError as exc:
            logger.warning("Could not delete local video %s: %s", output_path, exc)
        raise
    except HttpError as exc:
        logger.error("YouTube API error during upload: %s", exc)
        remove_local_video(output_path)
        return 1
    except (OSError, TimeoutError) as exc:
        logger.error("Network error during upload: %s", exc)
        remove_local_video(output_path)
        return 1
    except Exception as exc:
        logger.exception("Unexpected error during YouTube upload: %s", exc)
        remove_local_video(output_path)
        return 1

    try:
        remove_local_video(output_path)
    except OSError as exc:
        logger.warning("Could not delete local video %s: %s", output_path, exc)

    return 0


def run_tiktok_cycle(
    dry_run: bool = False,
    override_keyword: Optional[str] = None,
) -> int:
    """Generate and upload one stateless video for the TikTok loop."""
    logger = logging.getLogger("main")
    video_name = generate_signal_filename()
    output_path = os.path.join(BASE_DIR, video_name)

    secret_word = random.choice(SECRET_WORDS)
    coordinates = random.choice(COORDINATES)
    glitch_message = random.choice(GLITCH_MESSAGES)
    keyword = override_keyword.upper() if override_keyword else None

    logger.info(
        "[TikTok] Starting %s (dry_run=%s, keyword=%s, coord='%s')",
        video_name,
        dry_run,
        keyword,
        coordinates,
    )

    try:
        meta = generate_video(
            output_path=output_path,
            secret_word=secret_word,
            coordinates=coordinates,
            glitch_message=glitch_message,
            video_name=video_name,
            keyword=keyword,
            force_glitch=(keyword == "GLITCH"),
        )
        logger.info("[TikTok] Video generated: %s (%s)", output_path, meta)
    except Exception as exc:
        logger.exception("[TikTok] Video generation failed: %s", exc)
        return 1

    if dry_run:
        logger.info("[TikTok] Dry-run enabled: keeping %s", output_path)
        return 0

    applied_style = str(meta.get("style_applied", keyword or "RANDOM"))
    tiktok_description = build_tiktok_description(
        video_name=video_name,
        coordinates=coordinates,
        style=applied_style,
    )

    tiktok_ok = upload_to_tiktok(output_path, tiktok_description)

    try:
        remove_local_video(output_path)
    except OSError as exc:
        logger.warning("Could not delete local video %s: %s", output_path, exc)

    return 0 if tiktok_ok else 1


def run_pipeline(
    platform: str = "both",
    dry_run: bool = False,
    override_keyword: Optional[str] = None,
    privacy: str = "public",
    skip_youtube: bool = False,
) -> int:
    """Execute one cycle for the requested platform ('tiktok', 'youtube', or 'both')."""
    if skip_youtube and platform == "both":
        platform = "tiktok"

    if platform == "tiktok":
        return run_tiktok_cycle(dry_run=dry_run, override_keyword=override_keyword)

    if platform == "youtube":
        return run_youtube_cycle(
            dry_run=dry_run,
            override_keyword=override_keyword,
            privacy=privacy,
        )

    yt_limit_error: Optional[UploadLimitExceededError] = None
    yt_rc = 0
    try:
        yt_rc = run_youtube_cycle(
            dry_run=dry_run,
            override_keyword=override_keyword,
            privacy=privacy,
        )
    except UploadLimitExceededError as exc:
        yt_limit_error = exc

    tt_rc = run_tiktok_cycle(dry_run=dry_run, override_keyword=override_keyword)

    if yt_limit_error is not None:
        raise yt_limit_error

    return 0 if (yt_rc == 0 and tt_rc == 0) else 1


def trigger_next_relay_shift(logger: logging.Logger, platform: str) -> None:
    """Dispatch the next GitHub Actions workflow shift via REST API."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return

    workflow_file = WORKFLOW_FILES.get(platform)
    if not workflow_file:
        logger.info("No single-platform workflow mapping for platform=%r; skipping dispatch.", platform)
        return

    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not repo or not token:
        logger.error(
            "Cannot dispatch next shift: GITHUB_REPOSITORY (%r) or GITHUB_TOKEN is missing.",
            repo,
        )
        return

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    payload = json.dumps({"ref": "main"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            logger.info(
                "Triggered next %s relay shift (%s) via workflow_dispatch (HTTP %d).",
                platform,
                workflow_file,
                resp.status,
            )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        logger.error("GitHub API workflow_dispatch failed (HTTP %d): %s", exc.code, body)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.error("Network error while dispatching next relay shift: %s", exc)


def run_relay_shift(
    platform: str = "both",
    override_keyword: Optional[str] = None,
    privacy: str = "public",
) -> int:
    """Run a 5h 15m relay shift: immediate first upload, 1.0-3.5h intervals, then handoff."""
    logger = logging.getLogger("main")
    shift_start = time.monotonic()
    logger.info(
        "Starting %s relay shift (max=%ds / 5h15m, interval=1.0-3.5h, sleep_cutoff=%ds / 4h45m).",
        platform,
        MAX_SHIFT_SEC,
        SLEEP_CUTOFF_SEC,
    )

    try:
        while True:
            try:
                exit_code = run_pipeline(
                    platform=platform,
                    dry_run=False,
                    override_keyword=override_keyword,
                    privacy=privacy,
                )
                if exit_code != 0:
                    logger.warning("[%s] Cycle finished with non-zero status (%d).", platform, exit_code)
            except UploadLimitExceededError as exc:
                logger.warning(
                    "[WARN] Daily upload limit reached (%s). Entering cooldown mode until next relay window...",
                    exc.reason,
                )
                elapsed = time.monotonic() - shift_start
                cooldown_sec = max(0.0, SLEEP_CUTOFF_SEC - elapsed)
                if cooldown_sec > 0:
                    wake_time = datetime.now() + timedelta(seconds=cooldown_sec)
                    logger.info(
                        "Deep sleep cooldown for %.1f minutes (until %s)...",
                        cooldown_sec / 60.0,
                        wake_time.strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    time.sleep(cooldown_sec)
                break
            except Exception as exc:
                logger.exception("Unhandled error during %s cycle: %s", platform, exc)

            elapsed = time.monotonic() - shift_start
            delay_sec = random.uniform(MIN_INTERVAL_SEC, MAX_INTERVAL_SEC)
            if elapsed >= SLEEP_CUTOFF_SEC or (elapsed + delay_sec) > SLEEP_CUTOFF_SEC:
                logger.info(
                    "Elapsed shift time %.1f min; next %.1f min sleep would exceed sleep_cutoff (%.1f min). Ending shift.",
                    elapsed / 60.0,
                    delay_sec / 60.0,
                    SLEEP_CUTOFF_SEC / 60.0,
                )
                break

            next_run = datetime.now() + timedelta(seconds=delay_sec)
            logger.info(
                "[%s] Elapsed %.1f min. Sleeping %.1f minutes (next cycle at %s)...",
                platform,
                elapsed / 60.0,
                delay_sec / 60.0,
                next_run.strftime("%Y-%m-%d %H:%M:%S"),
            )
            time.sleep(delay_sec)
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt; exiting relay shift.")
        return 0

    trigger_next_relay_shift(logger, platform)
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Autonomous Webdriver Torso-style ARG bot")
    parser.add_argument(
        "--platform",
        choices=["tiktok", "youtube", "both"],
        default="both",
        help="Target platform pipeline (default: both)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle and exit immediately",
    )
    parser.add_argument(
        "--auth-only",
        action="store_true",
        help="Verify/create OAuth 2.0 token.json and exit without generating or uploading video",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate the video locally without uploading",
    )
    parser.add_argument(
        "--keyword",
        choices=list(ALL_STYLES),
        default=None,
        help="Force a visual style (default: random or from latest comment)",
    )
    parser.add_argument(
        "--privacy",
        choices=["public", "unlisted", "private"],
        default="public",
        help="YouTube video privacy status (default: public)",
    )
    parser.add_argument(
        "--skip-youtube",
        action="store_true",
        help="Skip YouTube upload",
    )
    return parser.parse_args()


if __name__ == "__main__":
    setup_logging()
    args = parse_args()

    if args.auth_only:
        get_authenticated_service(CLIENT_SECRETS_PATH, TOKEN_PATH)
        logging.getLogger("main").info("Authorization verified. Exiting (--auth-only).")
        sys.exit(0)

    skip_youtube = args.skip_youtube or (
        os.getenv("SKIP_YOUTUBE", "").strip().lower() in ("1", "true", "yes")
    )

    if args.dry_run or args.once or skip_youtube:
        try:
            sys.exit(
                run_pipeline(
                    platform=args.platform,
                    dry_run=args.dry_run,
                    override_keyword=args.keyword,
                    privacy=args.privacy,
                    skip_youtube=skip_youtube,
                )
            )
        except UploadLimitExceededError as exc:
            logging.getLogger("main").warning(
                "[WARN] Daily upload limit reached (%s). Exiting single run.",
                exc.reason,
            )
            sys.exit(0)

    sys.exit(
        run_relay_shift(
            platform=args.platform,
            override_keyword=args.keyword,
            privacy=args.privacy,
        )
    )
