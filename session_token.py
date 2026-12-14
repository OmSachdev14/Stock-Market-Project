import datetime
import email
import imaplib
import os
import re
import time
import urllib.parse
from email.header import decode_header
from pathlib import Path

import pyotp
from dotenv import load_dotenv, set_key
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PROFILE_DIR = BASE_DIR / "chrome_profile"

load_dotenv(ENV_PATH, override=True)

# ICICI Breeze credentials
API_KEY = (os.getenv("BREEZE_API_KEY") or "").strip()
USER_ID = (os.getenv("ICICI_USER_ID") or "").strip()
PASSWORD = (os.getenv("ICICI_PASSWORD") or "").strip()
TOTP_SECRET = (os.getenv("ICICI_TOTP_SECRET") or "").strip()

# Email IMAP credentials
EMAIL_HOST = (os.getenv("EMAIL_HOST") or "imap.gmail.com").strip()
EMAIL_USER = (os.getenv("EMAIL_USER") or "").strip()
EMAIL_APP_PASSWORD = (os.getenv("EMAIL_APP_PASSWORD") or "").strip()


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


def fetch_email_otp_from_subject(min_timestamp: float, timeout: int = 90) -> str:
    """Polls INBOX for a new message whose Subject contains a 6-digit OTP."""
    if not EMAIL_USER or not EMAIL_APP_PASSWORD:
        raise ValueError("Missing EMAIL_USER or EMAIL_APP_PASSWORD in .env")

    deadline = time.time() + timeout
    today_str = datetime.date.today().strftime("%d-%b-%Y")

    while time.time() < deadline:
        try:
            with imaplib.IMAP4_SSL(EMAIL_HOST) as mail:
                mail.login(EMAIL_USER, EMAIL_APP_PASSWORD)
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
                            print("Subject:", subject)
                            return otp
        except Exception as exc:
            print(f"IMAP check error (retrying): {exc}")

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


def refresh_breeze_session():
    if not all([API_KEY, USER_ID, PASSWORD, TOTP_SECRET]):
        raise ValueError(
            "Missing BREEZE_API_KEY, ICICI_USER_ID, ICICI_PASSWORD, or ICICI_TOTP_SECRET in .env"
        )

    login_url = (
        "https://api.icicidirect.com/apiuser/login?api_key="
        + urllib.parse.quote_plus(API_KEY)
    )
    captured_token = None

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
            ignore_default_args=["--enable-automation"],
        )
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
        page.locator("input[type='text']:visible, input:not([type]):visible").first.fill(USER_ID)
        page.locator("input[type='password']:visible").first.fill(PASSWORD)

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
        totp_code = pyotp.TOTP(TOTP_SECRET).now()
        _fill_otp_inputs(page, totp_code)
        page.wait_for_timeout(800)

        email_otp_requested_at = time.time()
        _click_submit_button(page)

        # STEP 3: If not already redirected after TOTP, fetch email OTP from Subject and submit
        page.wait_for_timeout(2000)
        if not captured_token:
            print("Waiting for email OTP in Subject...")
            email_otp = fetch_email_otp_from_subject(
                min_timestamp=email_otp_requested_at, timeout=90
            )
            print(f"Email OTP found: {email_otp}")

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

        set_key(str(ENV_PATH), "BREEZE_SESSION_TOKEN", captured_token)
        print(f"Success! Saved BREEZE_SESSION_TOKEN to .env: {captured_token}")
        return captured_token


if __name__ == "__main__":
    refresh_breeze_session()