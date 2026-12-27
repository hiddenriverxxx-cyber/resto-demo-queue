#!/usr/bin/env python3
"""Gmail 发信模块（纯标准库）。优先 465 SMTP_SSL，失败回退 587 STARTTLS。"""
import os
import smtplib
import ssl
from email.message import EmailMessage


def send_email(to_addr, subject, text, html=None):
    user = os.environ.get("GMAIL_ADDRESS", "").strip()
    pw = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    if not ("@" in user and pw and pw not in ("TO_BE_FILLED", "<待填写>")):
        return "skipped: GMAIL_ADDRESS / GMAIL_APP_PASSWORD 未填"
    to_addr = (to_addr or "").strip() or user
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(text, subtype="plain", charset="utf-8")
    if html:
        msg.add_alternative(html, subtype="html", charset="utf-8")
    ctx = ssl.create_default_context()
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ctx) as s:
            s.login(user, pw)
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise
    except Exception:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            s.login(user, pw)
            s.send_message(msg)
    return f"sent to {to_addr}"
