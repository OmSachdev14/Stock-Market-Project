import email
import imaplib
import os
import re
from email.header import decode_header
from dotenv import load_dotenv

ENV_PATH = ".env"
load_dotenv(ENV_PATH, override=True)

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


def get_body_text(msg) -> str:
    plain_parts = []
    html_parts = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            text = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        return "\n".join(plain_parts).strip()

    raw_html = "\n".join(html_parts)
    clean_text = re.sub(
        r"<style[^>]*>.*?</style>", " ", raw_html, flags=re.DOTALL | re.IGNORECASE
    )
    clean_text = re.sub(r"<[^>]+>", " ", clean_text)
    return re.sub(r"\s+", " ", clean_text).strip()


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


def read_last_message():
    if not EMAIL_USER or not EMAIL_APP_PASSWORD:
        raise ValueError("Missing EMAIL_USER or EMAIL_APP_PASSWORD in .env")

    with imaplib.IMAP4_SSL(EMAIL_HOST) as mail:
        mail.login(EMAIL_USER, EMAIL_APP_PASSWORD)
        mail.select("INBOX")

        status, data = mail.uid("search", None, "ALL")
        if status != "OK" or not data or not data[0]:
            print("INBOX is empty.")
            return

        latest_uid = data[0].split()[-1]
        status, msg_data = mail.uid("fetch", latest_uid, "(BODY.PEEK[])")
        if status != "OK":
            raise RuntimeError("Failed to fetch the latest email.")

        raw_bytes = _extract_raw_email_bytes(msg_data)
        msg = email.message_from_bytes(raw_bytes)
        subject = decode_mime_words(msg.get("Subject")[0:6])
        print("Subject:", subject)



if __name__ == "__main__":
    read_last_message()