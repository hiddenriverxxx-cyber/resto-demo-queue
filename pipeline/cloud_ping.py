#!/usr/bin/env python3
"""云端联调脚本：验证 Actions 能读写私有数据仓库、调通 Gemini API、发邮件（可选）。"""
import csv, json, os, pathlib, smtplib, ssl, sys, urllib.request
from datetime import datetime, timezone, timedelta

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

def call_gemini(prompt):
    key = os.environ["GEMINI_API_KEY"].strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent?key={key}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 60},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    return data["candidates"][0]["content"]["parts"][0]["text"].strip()

def send_email(to_addr, subject, text):
    user = os.environ.get("GMAIL_ADDRESS", "").strip()
    pw = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    if not ("@" in user and pw and pw not in ("TO_BE_FILLED", "<待填写>")):
        return "skipped: GMAIL_ADDRESS / GMAIL_APP_PASSWORD 未填"
    to_addr = to_addr.strip() or user
    import email.message
    msg = email.message.EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(text, subtype="plain", charset="utf-8")
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
            s.ehlo(); s.starttls(context=ssl.create_default_context()); s.ehlo()
            s.login(user, pw)
            s.send_message(msg)
    except Exception:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20, context=ssl.create_default_context()) as s:
            s.login(user, pw)
            s.send_message(msg)
    return f"sent to {to_addr}"

def main():
    data_dir = pathlib.Path(os.environ.get("DATA_DIR", "data")).resolve()
    master = data_dir / "restaurant-leads" / "master.csv"
    with open(master, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    sites_csv = data_dir / "site-builder" / "sites.csv"
    with open(sites_csv, encoding="utf-8-sig", newline="") as f:
        sites = list(csv.DictReader(f))
    jst = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")
    reply = call_gemini("你是云端流水线自检助手。只回复一句中文：确认你已经收到云端指令。")
    pages_url = os.environ.get("PAGES_URL", "").strip()
    status = {
        "checked_at": jst,
        "model": MODEL,
        "gemini_reply": reply,
        "master_rows": len(rows),
        "demo_sites": [r["slug"] for r in sites],
        "pages_url": pages_url,
    }
    out_dir = data_dir / "pipeline-state"
    if not out_dir.exists(): out_dir.mkdir(parents=True)
    (out_dir / "cloud_ping.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"云端联调完成（{jst}）",
        f"使用模型：{MODEL}，回复：{reply}",
        f"读取主表行数：{len(rows)}，现有 demo 站点数：{len(sites)}",
        f"固定审核页网址：{pages_url}",
        "",
        "这是一次云端底座自检邮件。",
    ]
    body_text = "\n".join(lines)
    try:
        mail_res = send_email(os.environ.get("TO_EMAIL") or os.environ.get("GMAIL_ADDRESS", ""), f"【云端流水线】联调测试 {jst[:10]}", body_text)
    except Exception as e:
        mail_res = f"ERROR: {type(e).__name__}: {e}"
    status["email"] = mail_res
    (out_dir / "cloud_ping.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if mail_res.startswith("ERROR:"):
        sys.exit(1)

if __name__ == "__main__":
    main()
