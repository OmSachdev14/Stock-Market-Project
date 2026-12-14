import datetime
import email
import imaplib
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from email.header import decode_header
from pathlib import Path

import pyotp
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
PROFILE_DIR = BASE_DIR / "chrome_profile"

if DEFAULT_ENV_PATH.exists():
    load_dotenv(DEFAULT_ENV_PATH, override=True)


def _find_chromium_executable() -> str | None:
    """Finds system Chromium on Streamlit Cloud / Linux, or installs Playwright Chromium if missing."""
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(candidate)
        if found:
            return found

    for hardcoded in ("/usr/bin/chromium", "/usr/bin/chromium-browser"):
        if os.path.exists(hardcoded):
            return hardcoded

    return None


def decode_mime_words(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for part, enc in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(enc or "utf-8", errors="ignore"))
        else:
            decoded.append(part)
    return "".join(decoded)


def _extract_raw_email_bytes(msg_data) -> bytes:
    if not msg_data:
        raise RuntimeError("Empty IMAP fetch response.")
    for item in msg_data:
        if (
            isinstance(item, tuple)
            and len(item) >= 2
            and isinstance(item[1], (bytes, bytearray))
        ):
            return bytes(item[1])
    raise RuntimeError("Could not extract raw email bytes from IMAP response.")


def _extract_otp_from_subject(subject: str) -> str | None:
    match = re.search(r"\b(\d{6})\b", subject)
    return match.group(1) if match else None


def fetch_email_otp_from_subject(
    email_host: str,
    email_user: str,
    email_app_password: str,
    min_timestamp: float,
    timeout: int = 90,
) -> str:
    if not email_user or not email_app_password:
        raise ValueError("Missing EMAIL_USER or EMAIL_APP_PASSWORD")

    deadline = time.time() + timeout
    today_str = datetime.date.today().strftime("%d-%b-%Y")

    while time.time() < deadline:
        try:
            with imaplib.IMAP4_SSL(email_host) as mail:
                mail.login(email_user, email_app_password)
                mail.select("INBOX")

                status, data = mail.uid("search", None, f'(SINCE "{today_str}")')
                if status == "OK" and data and data[0]:
                    uids = data[0].split()
                    for uid in reversed(uids[-10:]):
                        status, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
                        if status != "OK":
                            continue

                        raw_bytes = _extract_raw_email_bytes(msg_data)
                        msg = email.message_from_bytes(raw_bytes)

                        date_hdr = msg.get("Date")
                        if date_hdr:
                            msg_dt = email.utils.parsedate_to_datetime(date_hdr)
                            if msg_dt.timestamp() < (min_timestamp - 15):
                                continue

                        subject = decode_mime_words(msg.get("Subject") or "")
                        otp = _extract_otp_from_subject(subject)
                        if otp:
                            return otp
        except Exception:
            pass

        time.sleep(2)

    raise TimeoutError("Timed out waiting for OTP in email subject.")


def _fill_otp_inputs(page, otp: str):
    otp_boxes = page.locator(
        "input[type='text']:visible, input[type='number']:visible, input[type='tel']:visible, input[type='password']:visible"
    )
    count = otp_boxes.count()
    if count >= 6:
        start_idx = count - 6
        for i, digit in enumerate(otp):
            box = otp_boxes.nth(start_idx + i)
            box.click()
            box.press_sequentially(digit, delay=50)
    elif count > 0:
        target_box = otp_boxes.last
        target_box.click()
        target_box.press_sequentially(otp, delay=50)
    else:
        raise RuntimeError("Could not locate OTP input box(es) on page.")


def _click_submit_button(page):
    submit_btn = page.locator(
        "button:visible, input[type='button']:visible, input[type='submit']:visible, a:has-text('Submit'), a:has-text('Verify'), a:has-text('Proceed'), a:has-text('Login')"
    ).last
    if submit_btn.count() > 0 and submit_btn.is_visible():
        submit_btn.click()


def refresh_breeze_session() -> str:
    """Logs into ICICI Breeze via Playwright + TOTP + Email OTP and returns the session token."""
    api_key = (os.getenv("BREEZE_API_KEY") or "").strip()
    user_id = (os.getenv("ICICI_USER_ID") or "").strip()
    password = (os.getenv("ICICI_PASSWORD") or "").strip()
    totp_secret = (os.getenv("ICICI_TOTP_SECRET") or "").strip()

    email_host = (os.getenv("EMAIL_HOST") or "imap.gmail.com").strip()
    email_user = (os.getenv("EMAIL_USER") or "").strip()
    email_app_password = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()

    if not all([api_key, user_id, password, totp_secret]):
        raise ValueError(
            "Missing BREEZE_API_KEY, ICICI_USER_ID, ICICI_PASSWORD, or ICICI_TOTP_SECRET"
        )

    login_url = (
        "https://api.icicidirect.com/apiuser/login?api_key="
        + urllib.parse.quote_plus(api_key)
    )
    captured_token = None
    chromium_path = _find_chromium_executable()

    # Fallback: if no system chromium exists (e.g. packages.txt not applied yet), install Playwright's chromium
    if not chromium_path:
        try:
            subprocess.run(
                [sys.executable, "-m", "playwright", "install", "chromium"],
                check=False,
                timeout=180,
            )
        except Exception:
            pass

    launch_options = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ],
        "ignore_default_args": ["--enable-automation"],
    }
    if chromium_path:
        launch_options["executable_path"] = chromium_path

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(**launch_options)
        page = context.pages[0] if context.pages else context.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        def handle_request(request):
            nonlocal captured_token
            if "apisession=" in request.url:
                parsed = urllib.parse.urlparse(request.url)
                token = urllib.parse.parse_qs(parsed.query).get("apisession", [None])[0]
                if token:
                    captured_token = token

        page.on("request", handle_request)
        page.goto(login_url, wait_until="networkidle")

        # STEP 1: Enter User ID and Password / PIN
        page.locator("input[type='text']:visible, input:not([type]):visible").first.fill(user_id)
        page.locator("input[type='password']:visible").first.fill(password)

        checkboxes = page.locator("input[type='checkbox']:visible")
        for i in range(checkboxes.count()):
            cb = checkboxes.nth(i)
            if not cb.is_checked():
                cb.check(force=True)

        login_btn = page.locator(
            "button:visible, input[type='button']:visible, input[type='submit']:visible, a:has-text('Login'), a:has-text('Submit')"
        ).first
        login_btn.click()

        # STEP 2: Enter Authenticator TOTP and submit
        page.wait_for_timeout(2500)
        totp_code = pyotp.TOTP(totp_secret).now()
        _fill_otp_inputs(page, totp_code)
        page.wait_for_timeout(800)

        email_otp_requested_at = time.time()
        _click_submit_button(page)

        # STEP 3: Fetch email OTP if not already redirected
        page.wait_for_timeout(2000)
        if not captured_token:
            email_otp = fetch_email_otp_from_subject(
                email_host=email_host,
                email_user=email_user,
                email_app_password=email_app_password,
                min_timestamp=email_otp_requested_at,
                timeout=90,
            )
            _fill_otp_inputs(page, email_otp)
            page.wait_for_timeout(800)
            _click_submit_button(page)

        # STEP 4: Wait up to 45 seconds for 'apisession' redirect
        for _ in range(90):
            if captured_token:
                break
            page.wait_for_timeout(500)

        context.close()

        if not captured_token:
            raise RuntimeError("Timed out waiting for 'apisession' redirect.")

        os.environ["BREEZE_SESSION_TOKEN"] = captured_token
        return captured_token


if __name__ == "__main__":
    print("Generated token:", refresh_breeze_session())