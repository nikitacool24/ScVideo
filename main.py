"""Main orchestration script for autonomous ARG video generation and publishing."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, Optional

from googleapiclient.errors import HttpError

from generator import ALL_STYLES, generate_video, parse_comment_directive
from tiktok_uploader import upload_to_tiktok
from youtube_uploader import (
    UploadLimitExceededError,
    get_authenticated_service,
    get_latest_comment,
    remove_local_video,
    upload_video,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "state.json")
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


def load_state(path: str) -> Dict[str, Any]:
    """Load state.json from disk."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"State file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state_atomic(path: str, state: Dict[str, Any]) -> None:
    """Write state.json atomically to prevent corruption on unexpected interruption."""
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)


def get_platform_log_number(state: Dict[str, Any], platform: str) -> int:
    """Read the platform-specific log counter with backwards-compatible fallback to 'cycle'."""
    key = f"{platform}_log_number"
    return int(state.get(key, state.get("cycle", 1)))


def build_tiktok_description(
    cycle: int,
    coordinates: str,
    style: str,
    external_input: Optional[str] = None,
) -> str:
    """Build a compact [SYSTEM TELEMETRY LOG] caption with hashtags for TikTok."""
    lines = [
        f"[SYSTEM TELEMETRY LOG // LOG_{cycle:04d} // SIGNAL_CHECK]",
        f"CYCLE: {cycle:04d} | STYLE: {style}",
        f"COORD: {coordinates}",
    ]
    if external_input:
        lines.append(f'EXTERNAL_INPUT_DETECTED: "{external_input}"')
    lines.append("#signal_check #arg #webdrivertorso")
    return "\n".join(lines)


def pick_cycle_item(items: list, cycle: int, fallback: str) -> str:
    """Select an item deterministically for the given 1-based cycle index."""
    if not items:
        return fallback
    idx = (max(1, cycle) - 1) % len(items)
    return str(items[idx])


def _run_git(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a git command in BASE_DIR and capture output."""
    return subprocess.run(
        ["git", *args],
        cwd=BASE_DIR,
        text=True,
        capture_output=True,
        check=False,
    )


def update_platform_state_and_push(
    logger: logging.Logger,
    updates: Dict[str, Any],
    commit_message: str,
) -> None:
    """Safely update platform keys in state.json and push in GitHub Actions without conflicts."""
    in_gha = os.getenv("GITHUB_ACTIONS") == "true"

    if in_gha:
        _run_git(["config", "user.name", "github-actions[bot]"])
        _run_git(["config", "user.email", "github-actions[bot]@users.noreply.github.com"])
        # Pull latest remote state before patching state.json to avoid concurrent rebase conflicts
        pull_res = _run_git(["pull", "--rebase", "origin", "main"])
        if pull_res.returncode != 0:
            logger.warning("Pre-update git pull --rebase warning: %s", pull_res.stderr.strip())

    latest_state = load_state(STATE_PATH)
    latest_state.update(updates)
    save_state_atomic(STATE_PATH, latest_state)
    logger.info("State updated: %s", {k: v for k, v in updates.items()})

    if not in_gha:
        return

    # Never commit token.json or client_secrets.json; only state.json belongs in Git
    files_to_add = ["state.json"] if os.path.exists(STATE_PATH) else []
    if not files_to_add:
        return

    add_res = _run_git(["add", *files_to_add])
    if add_res.returncode != 0:
        logger.error("git add failed: %s", add_res.stderr.strip())
        return

    diff_res = _run_git(["diff", "--cached", "--quiet"])
    if diff_res.returncode == 0:
        logger.info("No changes in %s to commit.", ", ".join(files_to_add))
        return

    commit_res = _run_git(["commit", "-m", commit_message])
    if commit_res.returncode != 0:
        logger.error("git commit failed: %s %s", commit_res.stdout.strip(), commit_res.stderr.strip())
        return

    for attempt in range(1, 4):
        _run_git(["pull", "--rebase", "origin", "main"])
        push_res = _run_git(["push", "origin", "main"])
        if push_res.returncode == 0:
            logger.info("Saved %s to repository via git push.", ", ".join(files_to_add))
            return
        logger.warning("git push attempt %d failed: %s", attempt, push_res.stderr.strip())
        time.sleep(2)

    logger.error("git push failed after 3 attempts.")


def run_youtube_cycle(
    dry_run: bool = False,
    override_keyword: Optional[str] = None,
    privacy: str = "public",
) -> int:
    """Generate and upload one video exclusively for the YouTube loop."""
    logger = logging.getLogger("main")
    state = load_state(STATE_PATH)
    yt_num = get_platform_log_number(state, "youtube")
    last_video_id = state.get("last_video_id")

    secret_word = pick_cycle_item(state.get("secret_words", []), yt_num, "SIGNAL")
    coordinates = pick_cycle_item(state.get("coordinates", []), yt_num, "0.0000 N, 0.0000 E")
    glitch_message = pick_cycle_item(
        state.get("glitch_messages", []),
        yt_num // 24 + 1,
        "FATAL ERROR: SIGNAL INTEGRITY COMPROMISED.",
    )

    output_path = os.path.join(BASE_DIR, f"LOG_{yt_num:04d}_youtube.mp4")
    youtube = None
    last_comment: Optional[str] = None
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
            last_comment = get_latest_comment(youtube, last_video_id)
            directive = parse_comment_directive(last_comment)
            keyword = directive["style"]
            force_glitch = bool(directive["force_glitch"])
            if directive["coordinates"]:
                coordinates = str(directive["coordinates"])
            if directive["matched"] and last_comment:
                external_input = last_comment

    logger.info(
        "[YouTube] Starting LOG_%04d (dry_run=%s, keyword=%s, force_glitch=%s, coord='%s')",
        yt_num,
        dry_run,
        keyword,
        force_glitch,
        coordinates,
    )

    try:
        meta = generate_video(
            output_path=output_path,
            cycle=yt_num,
            secret_word=secret_word,
            coordinates=coordinates,
            glitch_message=glitch_message,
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
        new_video_id = upload_video(
            youtube=youtube,
            file_path=output_path,
            cycle=yt_num,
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

    now_utc = datetime.now(timezone.utc).isoformat()
    update_platform_state_and_push(
        logger=logger,
        updates={
            "youtube_log_number": yt_num + 1,
            "cycle": yt_num + 1,
            "last_video_id": new_video_id,
            "last_comment": last_comment,
            "youtube_last_run_utc": now_utc,
            "last_run_utc": now_utc,
        },
        commit_message=f"Update youtube_log_number to {yt_num + 1}",
    )
    return 0


def run_tiktok_cycle(
    dry_run: bool = False,
    override_keyword: Optional[str] = None,
) -> int:
    """Generate and upload one video exclusively for the TikTok loop."""
    logger = logging.getLogger("main")
    state = load_state(STATE_PATH)
    tt_num = get_platform_log_number(state, "tiktok")

    secret_word = pick_cycle_item(state.get("secret_words", []), tt_num, "SIGNAL")
    coordinates = pick_cycle_item(state.get("coordinates", []), tt_num, "0.0000 N, 0.0000 E")
    glitch_message = pick_cycle_item(
        state.get("glitch_messages", []),
        tt_num // 24 + 1,
        "FATAL ERROR: SIGNAL INTEGRITY COMPROMISED.",
    )

    output_path = os.path.join(BASE_DIR, f"LOG_{tt_num:04d}_tiktok.mp4")
    keyword = override_keyword.upper() if override_keyword else None

    logger.info(
        "[TikTok] Starting LOG_%04d (dry_run=%s, keyword=%s, coord='%s')",
        tt_num,
        dry_run,
        keyword,
        coordinates,
    )

    try:
        meta = generate_video(
            output_path=output_path,
            cycle=tt_num,
            secret_word=secret_word,
            coordinates=coordinates,
            glitch_message=glitch_message,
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
        cycle=tt_num,
        coordinates=coordinates,
        style=applied_style,
    )

    tiktok_ok = upload_to_tiktok(output_path, tiktok_description)

    try:
        remove_local_video(output_path)
    except OSError as exc:
        logger.warning("Could not delete local video %s: %s", output_path, exc)

    if not tiktok_ok:
        return 1

    now_utc = datetime.now(timezone.utc).isoformat()
    update_platform_state_and_push(
        logger=logger,
        updates={
            "tiktok_log_number": tt_num + 1,
            "tiktok_last_run_utc": now_utc,
        },
        commit_message=f"Update tiktok_log_number to {tt_num + 1}",
    )
    return 0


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

    # platform == "both": run each independently with its own log counter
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
        help="Generate the video locally without uploading or updating state.json",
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
        help="Skip YouTube upload and YouTube state update",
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
