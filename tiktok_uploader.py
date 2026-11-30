"""TikTok Studio video uploader using Playwright and Netscape cookies."""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _normalize_same_site(raw: str) -> str:
    """Normalize cookie sameSite attribute to Playwright's Strict | Lax | None."""
    val = raw.strip().lower()
    if val == "strict":
        return "Strict"
    if val in ("none", "no_restriction", "unspecified"):
        return "None"
    return "Lax"


def parse_netscape_cookies(raw_cookies: str) -> List[Dict[str, Any]]:
    """Parse Netscape cookies.txt content into Playwright-compatible cookie dicts."""
    cookies: List[Dict[str, Any]] = []
    for raw_line in raw_cookies.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) < 7:
            continue

        domain, _include_subdomains, path, secure_str, expires_str, name, value = parts[:7]
        if not name:
            continue

        cookie: Dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path or "/",
            "secure": secure_str.strip().upper() == "TRUE",
            "httpOnly": http_only,
            "sameSite": _normalize_same_site(parts[7]) if len(parts) > 7 else "Lax",
        }

        try:
            expires_val = int(float(expires_str.strip()))
            if expires_val > 0:
                cookie["expires"] = expires_val
        except (ValueError, TypeError):
            pass

        cookies.append(cookie)

    return cookies


def dismiss_modals(page: Any) -> None:
    """Close or remove TikTok Studio modal overlays that intercept pointer events."""
    overlay_selectors = (
        "div.TUXModal-overlay",
        "div.common-modal-body",
        'div[role="dialog"]',
        "div[data-floating-ui-portal]",
    )
    close_button_selectors = (
        'button[aria-label="Close"]',
        'button:has-text("Понятно")',
        'button:has-text("Got it")',
        'button:has-text("OK")',
        'button:has-text("Закрыть")',
        'button:has-text("Продолжить")',
        'button:has-text("Continue")',
    )

    has_overlay = any(page.locator(sel).count() > 0 for sel in overlay_selectors)
    if not has_overlay:
        return

    logger.info("Detected modal/overlay in TikTok Studio; attempting to dismiss...")
    for sel in close_button_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=3000)
                page.wait_for_timeout(300)
        except Exception:
            continue

    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass

    # Fallback: remove any remaining blocking modal portals/overlays from the DOM
    if any(page.locator(sel).count() > 0 for sel in overlay_selectors):
        try:
            page.evaluate(
                """(selectors) => {
                    for (const sel of selectors) {
                        document.querySelectorAll(sel).forEach(el => el.remove());
                    }
                }""",
                list(overlay_selectors),
            )
            logger.info("Removed remaining blocking modal overlays via DOM fallback.")
        except Exception:
            pass


DEFAULT_HASHTAGS = ["signal_check", "arg", "webdrivertorso"]


def _enter_tiktok_description(page: Any, description: str) -> None:
    """Enter main caption text and type hashtags interactively for Draft.js autocomplete."""
    body_lines: List[str] = []
    tag_names: List[str] = []

    for line in description.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            tag_names.extend(t.lstrip("#") for t in re.findall(r"#\w+", stripped))
        else:
            body_lines.append(line)

    if not tag_names:
        tag_names = list(DEFAULT_HASHTAGS)

    body_text = "\n".join(body_lines).strip()
    if body_text:
        page.keyboard.type(body_text, delay=10)
        page.keyboard.press("Enter")
        page.wait_for_timeout(300)

    hashtag_btn_selectors = (
        'button:has-text("Хештеги")',
        'button:has-text("Hashtags")',
        'button:has-text("#")',
    )
    suggestion_selectors = (
        '[data-e2e="hashtag-item"]',
        'div[role="option"]',
        'div[data-floating-ui-portal] [role="option"]',
        'div[data-floating-ui-portal] li',
        'div[class*="hashtag"][role="option"]',
        'div[class*="hashtag"] li',
        'div[class*="hashtag"]',
    )

    for tag_name in tag_names:
        used_hashtag_btn = False
        for btn_sel in hashtag_btn_selectors:
            try:
                h_btn = page.locator(btn_sel).first
                if h_btn.count() > 0 and h_btn.is_visible():
                    h_btn.click(timeout=2000)
                    used_hashtag_btn = True
                    break
            except Exception:
                continue

        if not used_hashtag_btn:
            page.keyboard.type("#")

        page.wait_for_timeout(600)
        page.keyboard.type(tag_name, delay=90)
        page.wait_for_timeout(1500)

        clicked_suggestion = False
        matched_sel = None
        for sel in suggestion_selectors:
            try:
                opt = page.locator(sel).first
                if opt.count() > 0 and opt.is_visible():
                    opt.click(timeout=2000)
                    clicked_suggestion = True
                    matched_sel = sel
                    break
            except Exception:
                continue

        if clicked_suggestion:
            logger.info("Hashtag #%s: dropdown found and clicked (%s).", tag_name, matched_sel)
        else:
            logger.info("Hashtag #%s: dropdown not found within 1500ms; keeping text without Enter.", tag_name)

        page.keyboard.type(" ", delay=30)
        page.wait_for_timeout(200)


def _handle_confirm_dialog(page: Any) -> bool:
    """Click a secondary confirmation button inside a dialog if TikTok asks to confirm posting."""
    confirm_pattern = re.compile(
        r"^(Опубликовать|Опублікувати|Post|Post now|Продолжить|Continue)$",
        re.IGNORECASE,
    )
    dialog = page.locator('div[role="dialog"], div.common-modal-body').first
    if dialog.count() == 0 or not dialog.is_visible():
        return False

    confirm_btn = dialog.locator("button").filter(has_text=confirm_pattern).first
    if confirm_btn.count() > 0 and confirm_btn.is_visible():
        logger.info("Detected secondary publish confirmation dialog; clicking confirm...")
        confirm_btn.click(timeout=5000)
        return True
    return False


def _save_debug_diagnostics(page: Any) -> None:
    """Save tiktok_debug.png and log URL, visible buttons, and notifications on failure."""
    debug_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tiktok_debug.png")
    try:
        page.screenshot(path=debug_path, full_page=True)
        logger.warning("Saved TikTok failure screenshot to %s", debug_path)
    except Exception as exc:
        logger.warning("Could not save TikTok debug screenshot: %s", exc)

    try:
        info = page.evaluate(
            """() => {
                const buttons = Array.from(document.querySelectorAll('button'))
                    .filter(b => b.offsetParent !== null)
                    .map(b => b.innerText.trim())
                    .filter(Boolean)
                    .slice(0, 15);
                const alerts = Array.from(document.querySelectorAll('[role="alert"], [role="dialog"], .TUXToast, .tiktok-toast'))
                    .map(el => el.innerText.trim())
                    .filter(Boolean)
                    .slice(0, 10);
                return { buttons, alerts };
            }"""
        )
        logger.warning("TikTok debug URL: %s", page.url)
        logger.warning("TikTok visible buttons: %s", info.get("buttons"))
        logger.warning("TikTok visible alerts/dialogs: %s", info.get("alerts"))
    except Exception as exc:
        logger.warning("Could not collect TikTok DOM diagnostics (URL=%s): %s", page.url, exc)


def upload_to_tiktok(video_path: str, description: str) -> bool:
    """Upload an MP4 video to TikTok Studio via Playwright.

    Returns True on success, False on any failure (never raises to caller).
    """
    if not os.path.exists(video_path):
        logger.warning("[WARN] TikTok upload failed: Video file not found: %s", video_path)
        return False

    raw_cookies = os.getenv("TIKTOK_COOKIES", "").strip()
    if not raw_cookies:
        logger.warning("[WARN] TikTok upload failed: TIKTOK_COOKIES environment variable is empty.")
        return False

    cookies = parse_netscape_cookies(raw_cookies)
    if not cookies:
        logger.warning("[WARN] TikTok upload failed: No valid cookies parsed from TIKTOK_COOKIES.")
        return False

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        logger.warning("[WARN] TikTok upload failed: Playwright is not installed (%s)", exc)
        return False

    browser = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1280, "height": 800},
                locale="en-US",
            )
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            context.add_cookies(cookies)
            page = context.new_page()

            logger.info("Opening TikTok Studio upload page...")
            page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)

            file_input = page.locator('input[type="file"]').first
            file_input.wait_for(state="attached", timeout=45000)
            file_input.set_input_files(os.path.abspath(video_path))
            logger.info("Uploaded file %s to TikTok Studio; waiting for editor...", video_path)

            editor = page.locator('div[contenteditable="true"]').first
            editor.wait_for(state="visible", timeout=120000)

            dismiss_modals(page)
            # Clear auto-filled filename and enter description
            try:
                editor.click(timeout=10000)
            except Exception:
                dismiss_modals(page)
                editor.focus()
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            _enter_tiktok_description(page, description)
            page.wait_for_timeout(1800)

            # Find multilingual Post button
            post_btn = page.locator('button[data-e2e="post_video_button"]').first
            if post_btn.count() == 0:
                post_btn = page.locator("button").filter(
                    has_text=re.compile(r"^(Опубликовать|Опублікувати|Post)$", re.IGNORECASE)
                ).first

            post_btn.wait_for(state="visible", timeout=60000)
            post_btn.scroll_into_view_if_needed()
            # Wait until button is enabled (upload finished processing)
            page.wait_for_function(
                """(btn) => btn && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true'""",
                arg=post_btn.element_handle(),
                timeout=120000,
            )
            dismiss_modals(page)
            try:
                post_btn.click(timeout=10000)
            except Exception:
                dismiss_modals(page)
                post_btn.click(force=True, timeout=10000)
            logger.info("Clicked TikTok Post button; verifying submission...")

            # Wait 3s, handle secondary confirmation modal, or retry click if URL hasn't changed
            page.wait_for_timeout(3000)
            _handle_confirm_dialog(page)

            if "/content" not in page.url:
                try:
                    if post_btn.is_visible():
                        logger.info("Still on upload page after 3s; retrying click via dispatch_event & JS click...")
                        post_btn.dispatch_event("click")
                        page.wait_for_timeout(500)
                        post_btn.evaluate("el => el.click()")
                        page.wait_for_timeout(1500)
                        _handle_confirm_dialog(page)
                except Exception:
                    pass

            # Wait up to 20s for redirect to /content or success banner
            success_locator = page.locator(
                "text=/Your video has been uploaded|Видео загружено|Відео завантажено|Manage your posts/i"
            ).first
            published = False
            try:
                page.wait_for_url(re.compile(r"/content"), timeout=20000)
                published = True
            except Exception:
                try:
                    success_locator.wait_for(state="visible", timeout=3000)
                    published = True
                except Exception:
                    published = False

            if not published:
                _save_debug_diagnostics(page)
                logger.warning("[WARN] TikTok upload failed: publish confirmation not detected within 20s.")
                return False

            logger.info("TikTok upload completed successfully!")
            return True

    except Exception as exc:
        logger.warning("[WARN] TikTok upload failed: %s", exc)
        return False
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
