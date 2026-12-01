"""YouTube Data API v3 integration: OAuth 2.0, comment reading, and video upload."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from typing import Optional

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

logger = logging.getLogger(__name__)

# youtube.force-ssl is required for both uploading videos and reading comments
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
RETRIABLE_STATUS_CODES = {500, 502, 503, 504}
LIMIT_EXCEEDED_REASONS = {"uploadLimitExceeded", "quotaExceeded"}
MAX_UPLOAD_RETRIES = 5
MAX_COMMENT_LENGTH = 120

_URL_PATTERN = re.compile(r"(https?://|www\.)", re.IGNORECASE)
_MENTION_PATTERN = re.compile(r"@\w+")
_SAFE_CHARS_PATTERN = re.compile(r"[^A-Za-zА-Яа-яЁё0-9\s\.\-,/:_]")
_PROFANITY_WORDS = (
    "fuck", "shit", "bitch", "asshole", "cunt",
    "бля", "сука", "хуй", "пизд", "еба", "нах", "мудак",
)


class UploadLimitExceededError(Exception):
    """Raised when YouTube rejects an upload due to daily upload or API quota limits."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def sanitize_comment(raw_text: Optional[str]) -> Optional[str]:
    """Filter unsafe comments (URLs, mentions, profanity) and keep safe ASCII/Cyrillic/Morse chars."""
    if not raw_text:
        return None

    text = raw_text.strip()
    if not text:
        return None

    if _URL_PATTERN.search(text):
        logger.warning("Ignoring comment containing URL.")
        return None

    if _MENTION_PATTERN.search(text):
        logger.warning("Ignoring comment containing user mention.")
        return None

    lowered = text.lower()
    if any(bad in lowered for bad in _PROFANITY_WORDS):
        logger.warning("Ignoring comment failing profanity filter.")
        return None

    cleaned = _SAFE_CHARS_PATTERN.sub("", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None

    return cleaned[:MAX_COMMENT_LENGTH]


def _extract_http_error_reason(exc: HttpError) -> Optional[str]:
    """Extract the API error reason (e.g. uploadLimitExceeded, quotaExceeded) from HttpError."""
    raw = exc.content.decode("utf-8", errors="ignore") if exc.content else ""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        errors = data.get("error", {}).get("errors", [])
        for err in errors:
            reason = err.get("reason")
            if reason:
                return str(reason)
    except (ValueError, TypeError):
        pass

    for reason in LIMIT_EXCEEDED_REASONS:
        if reason in raw:
            return reason
    return None


def get_authenticated_service(
    client_secrets_path: str,
    token_path: str,
) -> Resource:
    """Authenticate via OAuth 2.0 and return a YouTube Data API v3 service."""
    creds: Optional[Credentials] = None

    if os.path.exists(token_path):
        try:
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        except (ValueError, OSError) as exc:
            logger.warning("Failed to load existing token from %s: %s", token_path, exc)
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                logger.info("Refreshing expired OAuth 2.0 token...")
                creds.refresh(Request())
            except RefreshError as exc:
                logger.warning("Token refresh failed (%s); re-authentication required.", exc)
                creds = None

        if not creds:
            if not os.path.exists(client_secrets_path):
                raise FileNotFoundError(
                    f"OAuth client secrets file not found: {client_secrets_path}. "
                    "See README.md for Google Cloud Console setup instructions."
                )
            logger.info("Starting OAuth 2.0 browser authorization flow...")
            flow = InstalledAppFlow.from_client_secrets_file(client_secrets_path, SCOPES)
            creds = flow.run_local_server(port=0)

        with open(token_path, "w", encoding="utf-8") as token_file:
            token_file.write(creds.to_json())
        logger.info("OAuth 2.0 token saved to %s", token_path)

    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def get_latest_channel_video_id(youtube: Resource) -> Optional[str]:
    """Fetch the most recently uploaded video ID on the authenticated channel."""
    try:
        ch_resp = youtube.channels().list(part="contentDetails", mine=True).execute()
        items = ch_resp.get("items", [])
        if not items:
            return None
        uploads_id = (
            items[0]
            .get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads")
        )
        if not uploads_id:
            return None

        pl_resp = (
            youtube.playlistItems()
            .list(part="contentDetails", playlistId=uploads_id, maxResults=1)
            .execute()
        )
        pl_items = pl_resp.get("items", [])
        if not pl_items:
            return None
        return pl_items[0].get("contentDetails", {}).get("videoId")
    except (HttpError, OSError, TimeoutError) as exc:
        logger.warning("Could not fetch latest channel video ID: %s", exc)
        return None


def get_latest_comment(youtube: Resource, video_id: Optional[str]) -> Optional[str]:
    """Fetch the most recent top-level comment text for the given video ID.

    Returns None if video_id is missing, comments are disabled, there are no comments,
    or a network/API error occurs.
    """
    if not video_id:
        logger.info("No previous video_id in state; skipping comment check.")
        return None

    try:
        response = (
            youtube.commentThreads()
            .list(
                part="snippet",
                videoId=video_id,
                order="time",
                maxResults=1,
                textFormat="plainText",
            )
            .execute()
        )
        items = response.get("items", [])
        if not items:
            logger.info("No comments found on video %s.", video_id)
            return None

        raw_comment = items[0]["snippet"]["topLevelComment"]["snippet"]["textDisplay"]
        sanitized = sanitize_comment(raw_comment)
        if sanitized is None:
            logger.info("Latest comment on %s filtered out by safety rules.", video_id)
            return None

        logger.info("Latest sanitized comment on %s: %r", video_id, sanitized)
        return sanitized

    except HttpError as exc:
        status = exc.resp.status if exc.resp is not None else None
        content = exc.content.decode("utf-8", errors="ignore") if exc.content else ""
        if status == 403 and "commentsDisabled" in content:
            logger.warning("Comments are disabled on video %s.", video_id)
        elif status == 404:
            logger.warning("Previous video %s was not found (deleted or private).", video_id)
        else:
            logger.error("YouTube API error while reading comments for %s: %s", video_id, exc)
        return None
    except (OSError, TimeoutError) as exc:
        logger.error("Network error while reading comments for %s: %s", video_id, exc)
        return None


def upload_video(
    youtube: Resource,
    file_path: str,
    video_name: str,
    coordinates: str,
    keyword: Optional[str] = None,
    external_input: Optional[str] = None,
    privacy_status: str = "public",
) -> str:
    """Upload an MP4 file to YouTube with resumable upload and return the new video ID."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Video file not found: {file_path}")

    title = f"{video_name} // SIGNAL_CHECK"
    timestamp_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    directive_line = f"DIRECTIVE_OVERRIDE: {keyword}" if keyword else "DIRECTIVE_OVERRIDE: NONE"
    reaction_lines = ""
    if external_input:
        reaction_lines = (
            f'EXTERNAL_INPUT_DETECTED: "{external_input}"\n'
            f"SIGNAL_RESPONSE: ACKNOWLEDGED\n"
        )

    description = (
        f"[SYSTEM TELEMETRY LOG // {title}]\n"
        f"TIMESTAMP: {timestamp_utc}\n"
        f"PACKET_ID: {video_name}\n"
        f"SECTOR_COORD: {coordinates}\n"
        f"{directive_line}\n"
        f"{reaction_lines}"
        f"STATUS: AUTOMATED_BROADCAST_ACTIVE\n"
        f"--\n"
        f"TRANSMISSION INTEGRITY MONITORED."
    )

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": ["ARG", "signal", "log", "morse", "transmission", "webdriver torso"],
            "categoryId": "22",  # People & Blogs (standard for ARG/automated logs)
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(
        file_path,
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    logger.info("Uploading %s as '%s'...", file_path, title)
    response = None
    retry = 0

    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                logger.info("Upload progress: %d%%", int(status.progress() * 100))
        except HttpError as exc:
            reason = _extract_http_error_reason(exc)
            if reason in LIMIT_EXCEEDED_REASONS:
                raise UploadLimitExceededError(
                    reason=reason,
                    message=f"YouTube upload rejected ({reason}): {exc}",
                ) from exc

            code = exc.resp.status if exc.resp is not None else None
            if code in RETRIABLE_STATUS_CODES and retry < MAX_UPLOAD_RETRIES:
                retry += 1
                sleep_sec = (2 ** retry) + random.uniform(0, 1)
                logger.warning("Retriable HTTP %s during upload; retrying in %.1fs...", code, sleep_sec)
                time.sleep(sleep_sec)
            else:
                raise
        except (OSError, TimeoutError) as exc:
            if retry < MAX_UPLOAD_RETRIES:
                retry += 1
                sleep_sec = (2 ** retry) + random.uniform(0, 1)
                logger.warning("Network error during upload (%s); retrying in %.1fs...", exc, sleep_sec)
                time.sleep(sleep_sec)
            else:
                raise

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError(f"Upload completed without returning a video ID: {response}")

    logger.info("Upload successful! Video ID: %s", video_id)
    return video_id


def remove_local_video(file_path: str) -> None:
    """Delete the local MP4 file after upload to conserve disk space."""
    if os.path.exists(file_path):
        os.remove(file_path)
        logger.info("Removed local video file: %s", file_path)
