#!/usr/bin/env python3
"""تبيان — Telegram bot front end.

A student sends a voice note, an audio file or a video; the bot answers with the note
(summary, ordered explanation, glossary, questions with answers) and sends the full file.

Run:
    export TELEGRAM_BOT_TOKEN=...      # from BotFather, kept in the vault
    export GROQ_API_KEY=...            # from the vault
    python3 bot.py

One worker, one queue on purpose: a single Groq free account has one rate limit, so two
lectures at once would just fight each other. The queue is the honest version of "busy".
"""
import hashlib
import json
import os
import queue
import http.server
import socketserver
import subprocess
import sys
import threading
import time

import requests

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{TOKEN}"
HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("TIBYAN_WORK", "/tmp/tibyan")
MAX_SECONDS = int(os.environ.get("TIBYAN_MAX_SECONDS", "5400"))      # 90 minutes of audio
PER_USER_DAILY = int(os.environ.get("TIBYAN_PER_USER_DAILY", "2"))   # protects the free quota; resets with each scheduled job
HELLO = (
    "أهلاً بيك في تبيان.\n"
    "ابعتلي تسجيل محاضرة أو درس (صوت أو فيديو) وهجيبلك ملخص مرتب، شرح، مصطلحات، وأسئلة تجرب بيها نفسك.\n"
    "أطول حاجة أقدر أستقبلها 90 دقيقة."
)
BUSY = "استلمت التسجيل. هجهزه وأبعتلك المذكرة هنا أول ما تخلص، خد وقتك."
TOO_LONG = "التسجيل أطول من 90 دقيقة. قسّمه جزئين وابعتهم واحد ورا التاني."
FAILED = "حصلت مشكلة وأنا بجهز المحاضرة دي. جرّب تبعت التسجيل تاني، ولو اتكررت قوللي."

HELP = (
    "إزاي تستخدم تبيان:\n"
    "1. ابعت تسجيل المحاضرة هنا (voice note، أو ملف صوت، أو فيديو صغير).\n"
    "2. استنى شوية — المذكرة بتاخد من دقيقة لعشر دقايق حسب طول المحاضرة.\n"
    "3. هيوصلك الملخص والأسئلة في رسايل، وفي الآخر ملف تقدر تحفظه.\n\n"
    "أطول محاضرة أقدر أستقبلها 90 دقيقة، ولحد 20 ميجا للملف."
)
NEW = "تمام. ابعت المحاضرة الجديدة (voice note أو ملف صوت) وأنا أجهزها."

jobs = queue.Queue()


def tg(method, **kwargs):
    files = kwargs.pop("files", None)
    r = requests.post(f"{API}/{method}", data=kwargs, files=files, timeout=120)
    return r.json()


def send_text(chat_id, text):
    tg("sendMessage", chat_id=chat_id, text=text)


def daily_guard(user_id):
    path = os.path.join(WORK, "usage.json")
    today = time.strftime("%Y-%m-%d")
    data = {}
    if os.path.exists(path):
        try:
            data = json.load(open(path))
        except Exception:
            data = {}
    row = data.get(str(user_id)) or {}
    if row.get("date") != today:
        row = {"date": today, "count": 0}
    row["count"] += 1
    data[str(user_id)] = row
    os.makedirs(WORK, exist_ok=True)
    json.dump(data, open(path, "w"))
    return row["count"] <= PER_USER_DAILY


def grab_file(file_id, dest):
    info = tg("getFile", file_id=file_id)["result"]
    url = f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}"
    with requests.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
    return dest


def duration_ok(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", path], capture_output=True, text=True, check=True)
        return float(out.stdout.strip()) <= MAX_SECONDS
    except Exception:
        return True


def worker():
    while True:
        chat_id, user_id, path, title = jobs.get()
        out = os.path.join(WORK, f"job_{user_id}_{int(time.time())}")
        stop = threading.Event()
        threading.Thread(target=heartbeat, args=(stop,), daemon=True).start()
        try:
            env = dict(os.environ)
            proc = subprocess.run([sys.executable, os.path.join(HERE, "lecture2notes.py"), path,
                                   "--out", out, "--title", title],
                                  capture_output=True, text=True, env=env, timeout=3600)
            notes_path = os.path.join(out, "notes.md")
            if proc.returncode != 0 or not os.path.exists(notes_path):
                print(proc.stdout[-2000:], proc.stderr[-2000:], flush=True)
                send_text(chat_id, FAILED)
                continue
            notes = open(notes_path, encoding="utf-8").read()
            head = notes.split("---")[0][:3500]
            send_text(chat_id, head)
            with open(notes_path, "rb") as fh:
                tg("sendDocument", chat_id=chat_id, files={"document": ("تبيان - المذكرة.md", fh)},
                   caption="المذكرة كاملة: الملخص، الشرح، المصطلحات، والأسئلة.")
        except Exception as exc:
            print(f"job failed: {exc}", flush=True)
            send_text(chat_id, FAILED)
        finally:
            stop.set()
            jobs.task_done()


def webhook_secret():
    return hashlib.sha256(TOKEN.encode()).hexdigest()[:32]


def serve_http():
    """One port answers health checks and, when a webhook is configured, Telegram's POSTs.

    A free host sleeps without inbound traffic, so a webhook is what wakes it: Telegram's own
    delivery is the traffic. A keep-alive ping is the fallback while polling.
    """
    port = int(os.environ.get("PORT", "8080"))
    path = "/tg/" + webhook_secret()

    class H(http.server.BaseHTTPRequestHandler):
        def _ok(self, body=b"tibyan ok"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._ok()

        def do_POST(self):
            if self.path != path:
                self.send_response(404)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                data = {}
            self._ok()
            # Answer Telegram at once; the download and the queue happen off the request thread.
            threading.Thread(target=handle_update, args=(data,), daemon=True).start()

        def log_message(self, *a):
            pass

    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), H)
    httpd.serve_forever()


def heartbeat(stop_event):
    """While a job runs, touch our own public URL so a free host does not idle us out mid-lecture."""
    base = (os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not base:
        return
    while not stop_event.wait(240):
        try:
            requests.get(base + "/health", timeout=30)
        except Exception:
            pass


def handle_update(u):
    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    if not chat_id:
        return
    text = (msg.get("text") or "").strip()
    if text.startswith("/help"):
        send_text(chat_id, HELP)
        return
    if text.startswith("/new"):
        send_text(chat_id, NEW)
        return
    media = msg.get("voice") or msg.get("audio") or msg.get("video") or msg.get("video_note")
    if not media and msg.get("document") and str(msg["document"].get("mime_type", "")).startswith(("audio/", "video/")):
        media = msg["document"]
    if not media:
        send_text(chat_id, HELLO)
        return
    if not daily_guard(user_id):
        send_text(chat_id, "وصلت الحد اليومي المسموح على الحساب المجاني. جرّب تاني بكرة.")
        return
    send_text(chat_id, BUSY)
    dest = os.path.join(WORK, f"in_{user_id}_{int(time.time())}{os.path.splitext(media.get('file_name') or '.oga')[1]}")
    try:
        grab_file(media["file_id"], dest)
    except Exception as exc:
        print(f"download failed: {exc}", flush=True)
        send_text(chat_id, FAILED)
        return
    if not duration_ok(dest):
        send_text(chat_id, TOO_LONG)
        return
    title = (msg.get("caption") or "").strip() or "مذكرة تبيان"
    jobs.put((chat_id, user_id, dest, title))


def main():
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN is not set")
    os.makedirs(WORK, exist_ok=True)
    threading.Thread(target=serve_http, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()

    public = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("TIBYAN_PUBLIC_URL") or "").rstrip("/")
    if public:
        url = f"{public}/tg/{webhook_secret()}"
        r = tg("setWebhook", url=url, allowed_updates=json.dumps(["message"]),
               drop_pending_updates=False)
        print(f"تبيان bot: webhook {url} -> {r.get('ok')} {r.get('description', '')}", flush=True)
        while True:
            time.sleep(3600)

    print("تبيان bot: polling", flush=True)
    offset = 0
    while True:
        try:
            upd = tg("getUpdates", offset=offset, timeout=50).get("result", [])
        except Exception as exc:
            print(f"poll error: {exc}", flush=True)
            time.sleep(3)
            continue
        for u in upd:
            offset = u["update_id"] + 1
            handle_update(u)


if __name__ == "__main__":
    main()
