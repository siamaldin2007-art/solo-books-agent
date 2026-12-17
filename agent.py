import os
import io
import re
import gc
import time
import json
import base64
import shutil
import textwrap
import urllib.parse
import threading
from datetime import datetime
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import numpy as np
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from moviepy.editor import VideoClip
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from flask import Flask, jsonify, request

app = Flask(__name__)


@app.route('/webhook', methods=['GET'])
def webhook_verify():
    mode = request.args.get('hub.mode')
    token = request.args.get('hub.verify_token')
    challenge = request.args.get('hub.challenge')
    if mode and token:
        if mode == 'subscribe' and token == os.environ.get('VERIFY_TOKEN'):
            return challenge, 200
    return 'Forbidden', 403


# ==========================================
# কম র‍্যাম ও স্টোরেজ সুরক্ষা সিস্টেম
# ==========================================
HEAVY_TASK_LOCK = threading.Semaphore(1)


def free_memory_and_files(*file_paths):
    """কাজ শেষ হওয়া মাত্র সার্ভারের স্টোরেজ ও র‍্যাম খালি করে দেয়"""
    unique_paths = set(p for p in file_paths if p)
    for path in unique_paths:
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
    gc.collect()


# ==========================================
# স্থায়ী ও দ্রুতগতির HTTP সেশন (Connection Pooling + Auto Retry)
# ==========================================
def create_resilient_session():
    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST", "PUT", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=15, pool_maxsize=15)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


HTTP = create_resilient_session()

# ==========================================
# Environment Variables (যেকোনো সার্ভারের জন্য ইউনিভার্সাল)
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
STORAGE_CHANNEL_ID = os.environ.get("STORAGE_CHANNEL_ID")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
DEFAULT_POST_TIME = os.environ.get("POST_TIME", "20:00")

# Make.com Webhook URL (Facebook অটো-পাবলিশের জন্য)
MAKE_WEBHOOK_URL = os.environ.get(
    "MAKE_WEBHOOK_URL",
    "https://hook.eu1.make.com/htu5qjl3c9ctikj2wchvmx5qe5vrbbdo"
)

# Facebook পেজ অটো-পাবলিশ ভেরিয়েবল (বসালেই Direct API সচল হবে)
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_PAGE_ACCESS_TOKEN = os.environ.get("FB_PAGE_ACCESS_TOKEN")

# YouTube চ্যানেল অটো-পাবলিশ ভেরিয়েবল (বসালেই সচল হবে)
YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN")

# মাল্টি-সার্ভার লোড ব্যালেন্সিং ভেরিয়েবল (Render / Hugging Face / Koyeb)
SERVER_NAME = os.environ.get("SERVER_NAME", "Primary-Server")
SERVER_ROLE = os.environ.get("SERVER_ROLE", "PRIMARY").upper()  # PRIMARY, BACKUP বা WORKER
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SPACE_HOST") or os.environ.get("APP_URL", "")
if SELF_URL and not SELF_URL.startswith("http"):
    SELF_URL = f"https://{SELF_URL}"

# একাধিক ওয়ার্কার সার্ভারের URL কমা (,) দিয়ে Environment Variable-এ দেবেন
WORKER_URLS = [u.strip().rstrip("/") for u in os.environ.get("WORKER_URLS", "").split(",") if u.strip()]
WORKER_SECRET = os.environ.get("WORKER_SECRET", "my_secret_key_123")

# বাংলা ফন্ট ফাইল
FONT_PATH = "NotoSansBengali-Bold.ttf"
FONT_REGULAR_PATH = "NotoSansBengali-Regular.ttf"

# ইন-মেমোরি ও স্টোরেজ স্টেট
BOT_MEMORY = {
    "instructions": [],
    "main_photo_file_id": None,
    "saved_docs": [],
    "post_time": DEFAULT_POST_TIME,
    "timezone_note": "Bangladesh Time (Asia/Dhaka)",
    "yt_default_format": "16:9"  # 16:9 (Video), 9:16 (Shorts) বা 1:1
}
PENDING_DRAFTS = {}
LAST_TRIGGERED_STAMP = None
START_TIME = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p")

DYNAMIC_MODEL_CACHE = {
    "models": [],
    "last_updated": 0
}
MODEL_CACHE_LOCK = threading.Lock()


def ensure_bangla_fonts():
    fonts = {
        FONT_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Bold.ttf",
        FONT_REGULAR_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf"
    }
    for path, url in fonts.items():
        if not os.path.exists(path):
            try:
                r = HTTP.get(url, timeout=(15, 45))
                if r.status_code == 200:
                    with open(path, "wb") as f:
                        f.write(r.content)
            except Exception as e:
                print(f"ফন্ট ডাউনলোড ত্রুটি ({path}): {e}")


ensure_bangla_fonts()


# ==========================================
# স্মার্ট মাল্টি-সার্ভার লোড ব্যালেন্সার (Hugging Face / Render / Koyeb)
# ==========================================

def get_server_metrics():
    """সার্ভারের বর্তমান ফ্রি র‍্যাম ও ব্যস্ততা পরিমাপ করে"""
    free_ram_mb = 256
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if "MemAvailable" in line:
                    free_ram_mb = int(line.split()[1]) // 1024
                    break
    except Exception:
        pass

    free_disk_mb = shutil.disk_usage("/").free // (1024 * 1024)
    is_busy = HEAVY_TASK_LOCK._value == 0

    return {
        "server": SERVER_NAME,
        "free_ram_mb": free_ram_mb,
        "free_disk_mb": free_disk_mb,
        "is_busy": is_busy,
        "score": free_ram_mb if not is_busy else -1
    }


def dispatch_heavy_task_to_best_server(task_type, chat_id, payload="", aspect_ratio="1:1"):
    """WORKER_URLS-এ থাকা সব সার্ভারের র‍্যাম চেক করে সবচেয়ে শক্তিশালী ও ফ্রি সার্ভারে কাজ পাঠায়"""
    best_url = None
    best_score = get_server_metrics()["score"]

    if WORKER_URLS:
        for w_url in WORKER_URLS:
            try:
                res = HTTP.get(f"{w_url}/health", timeout=(3, 6)).json()
                score = res.get("score", -1)
                if score > best_score and (best_score < 400 or score > best_score + 500):
                    best_score = score
                    best_url = w_url
            except Exception:
                continue

    if best_url:
        try:
            send_telegram_message(chat_id, "⚡ কাজটি দ্রুত সম্পন্ন করার জন্য সবচেয়ে শক্তিশালী ও ফ্রি সার্ভারে পাঠানো হচ্ছে...")
            HTTP.post(
                f"{best_url}/execute",
                json={
                    "secret": WORKER_SECRET,
                    "task_type": task_type,
                    "chat_id": chat_id,
                    "payload": payload,
                    "aspect_ratio": aspect_ratio
                },
                timeout=(5, 10)
            )
            return True
        except Exception as e:
            print(f"সার্ভার রাউটিং ত্রুটি ({best_url}): {e}")

    return False


# ==========================================
# Telegram ফাইলের সরাসরি ডাউনলোড লিংক বের করার হেল্পার (Make.com এর জন্য)
# ==========================================

def get_telegram_file_url(file_id):
    if not file_id or not TELEGRAM_TOKEN:
        return None
    try:
        res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}", timeout=(10, 20)).json()
        if res.get("ok"):
            file_path = res["result"]["file_path"]
            return f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
    except Exception as e:
        print(f"ফাইল URL তৈরির ত্রুটি: {e}")
    return None


# ==========================================
# Facebook (Make.com Webhook + Direct API) ও YouTube অটো-পাবলিশিং ইঞ্জিন
# ==========================================

def send_to_make_webhook(caption, photo_url=None, video_url=None):
    if not MAKE_WEBHOOK_URL:
        return False, "MAKE_WEBHOOK_URL সেট করা নেই।"
    try:
        payload = {
            "platform": "facebook",
            "caption": caption,
            "image_url": photo_url or "",
            "video_url": video_url or "",
            "timestamp": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M:%S")
        }
        res = HTTP.post(MAKE_WEBHOOK_URL, json=payload, timeout=(15, 30))
        if res.status_code in [200, 201, 202]:
            return True, "Make.com ওয়েবহুকে সফলভাবে পাঠানো হয়েছে!"
        return False, f"Make.com এরর (কোড: {res.status_code}): {res.text[:200]}"
    except Exception as e:
        return False, f"Make.com পাঠাতে ত্রুটি: {e}"


def publish_to_facebook(photo_path=None, video_path=None, caption="", photo_file_id=None, video_file_id=None):
    # যদি সরাসরি Facebook API টোকেন না থাকে, তবে Make.com ওয়েবহুক ব্যবহার করবে
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        if MAKE_WEBHOOK_URL:
            photo_url = get_telegram_file_url(photo_file_id) if photo_file_id else None
            video_url = get_telegram_file_url(video_file_id) if video_file_id else None
            return send_to_make_webhook(caption, photo_url, video_url)
        return False, "Facebook টোকেন (`FB_PAGE_ID` বা `FB_PAGE_ACCESS_TOKEN`) অথবা `MAKE_WEBHOOK_URL` এখনো সেট করা হয়নি।"

    results = []
    if photo_path and os.path.exists(photo_path):
        try:
            url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"
            with open(photo_path, "rb") as f:
                res = HTTP.post(
                    url,
                    data={"caption": caption, "access_token": FB_PAGE_ACCESS_TOKEN},
                    files={"source": f},
                    timeout=(15, 60)
                ).json()
            if "id" in res or "post_id" in res:
                results.append(f"ছবি পাবলিশ হয়েছে (ID: {res.get('post_id') or res.get('id')})")
            else:
                results.append(f"ছবি এরর: {res.get('error', {}).get('message', res)}")
        except Exception as e:
            results.append(f"ছবি আপলোড ত্রুটি: {e}")

    if video_path and os.path.exists(video_path):
        try:
            url = f"https://graph-video.facebook.com/v21.0/{FB_PAGE_ID}/videos"
            with open(video_path, "rb") as f:
                res = HTTP.post(
                    url,
                    data={"description": caption, "access_token": FB_PAGE_ACCESS_TOKEN},
                    files={"source": f},
                    timeout=(20, 120)
                ).json()
            if "id" in res:
                results.append(f"ভিডিও পাবলিশ হয়েছে (ID: {res['id']})")
            else:
                results.append(f"ভিডিও এরর: {res.get('error', {}).get('message', res)}")
        except Exception as e:
            results.append(f"ভিডিও আপলোড ত্রুটি: {e}")

    return True, " | ".join(results) if results else "কোনো মিডিয়া ফাইল পাওয়া যায়নি।"


def get_youtube_access_token():
    res = HTTP.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": YOUTUBE_CLIENT_ID,
            "client_secret": YOUTUBE_CLIENT_SECRET,
            "refresh_token": YOUTUBE_REFRESH_TOKEN,
            "grant_type": "refresh_token"
        },
        timeout=(10, 20)
    )
    res.raise_for_status()
    return res.json()["access_token"]


def publish_to_youtube(video_path, title, description, thumb_path=None):
    if not (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN):
        return False, "YouTube টোকেন (`YOUTUBE_CLIENT_ID` / `SECRET` / `REFRESH_TOKEN`) এখনো সেট করা হয়নি।"

    if not video_path or not os.path.exists(video_path):
        return False, "আপলোডের জন্য ভিডিও ফাইলটি পাওয়া যায়নি।"

    try:
        access_token = get_youtube_access_token()
        metadata = {
            "snippet": {
                "title": title[:95],
                "description": description[:4500],
                "categoryId": "22"
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False
            }
        }

        init_res = HTTP.post(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(os.path.getsize(video_path))
            },
            json=metadata,
            timeout=(15, 30)
        )
        init_res.raise_for_status()
        upload_url = init_res.headers.get("Location")

        with open(video_path, "rb") as vf:
            vid_res = HTTP.put(
                upload_url,
                headers={"Content-Type": "video/mp4"},
                data=vf,
                timeout=(20, 180)
            )
        vid_res.raise_for_status()
        video_id = vid_res.json().get("id")

        thumb_note = ""
        if video_id and thumb_path and os.path.exists(thumb_path):
            try:
                with open(thumb_path, "rb") as tf:
                    t_res = HTTP.post(
                        f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}",
                        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "image/png"},
                        data=tf,
                        timeout=(15, 45)
                    )
                if t_res.status_code == 200:
                    thumb_note = " ও থাম্বনেইল সেট হয়েছে"
            except Exception as te:
                thumb_note = f" (থাম্বনেইল এরর: {te})"

        return True, f"YouTube ভিডিও পাবলিশ হয়েছে! (https://youtu.be/{video_id}){thumb_note}"
    except Exception as e:
        return False, f"YouTube আপলোড ত্রুটি: {e}"


def publish_approved_draft(chat_id, draft_id):
    draft = PENDING_DRAFTS.get(draft_id)
    if not draft:
        send_telegram_message(chat_id, "এই ড্রাফটটির মেয়াদ শেষ হয়ে গেছে।")
        return

    pkg = draft["package"]
    fb_photo_id = draft.get("fb_photo_file_id")
    fb_video_id = draft.get("fb_video_file_id")
    yt_video_id = draft.get("yt_video_file_id") or fb_video_id
    yt_thumb_id = draft.get("yt_thumb_file_id")

    use_direct_fb = bool(FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN)
    use_yt = bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN)

    ts = int(time.time())
    local_fb_photo = f"pub_fb_photo_{ts}.png" if (use_direct_fb and fb_photo_id) else None
    local_fb_video = f"pub_fb_video_{ts}.mp4" if (use_direct_fb and fb_video_id) else None
    local_yt_video = f"pub_yt_video_{ts}.mp4" if (use_yt and yt_video_id) else None
    local_yt_thumb = f"pub_yt_thumb_{ts}.png" if (use_yt and yt_thumb_id) else None

    try:
        send_telegram_message(chat_id, "🚀 আপনার অনুমোদিত কনটেন্ট Facebook ও YouTube-এ পাবলিশ করা হচ্ছে...")

        # শুধুমাত্র যখন Direct API চালু থাকে তখনই সার্ভারে ফাইল ডাউনলোড হবে (Make.com-এ সরাসরি লিংক যাবে)
        if local_fb_photo:
            download_telegram_file(fb_photo_id, local_fb_photo)
        if local_fb_video:
            download_telegram_file(fb_video_id, local_fb_video)
        if local_yt_video:
            if yt_video_id == fb_video_id and local_fb_video:
                local_yt_video = local_fb_video
            else:
                download_telegram_file(yt_video_id, local_yt_video)
        if local_yt_thumb:
            download_telegram_file(yt_thumb_id, local_yt_thumb)

        report_lines = []
        fb_ok, fb_msg = publish_to_facebook(
            local_fb_photo, local_fb_video, pkg.get("fb_caption", ""),
            photo_file_id=fb_photo_id, video_file_id=fb_video_id
        )
        report_lines.append(f"📘 **Facebook:** {fb_msg}")

        yt_ok, yt_msg = publish_to_youtube(local_yt_video, pkg.get("yt_title", "New Video"), pkg.get("yt_description", ""), local_yt_thumb)
        report_lines.append(f"🎬 **YouTube:** {yt_msg}")

        del PENDING_DRAFTS[draft_id]
        send_telegram_message(chat_id, "✅ **পাবলিশিং রিপোর্ট:**\n\n" + "\n\n".join(report_lines))
    except Exception as e:
        send_telegram_message(chat_id, f"পাবলিশ করতে গিয়ে সমস্যা হয়েছে: {e}")
    finally:
        free_memory_and_files(local_fb_photo, local_fb_video, local_yt_video, local_yt_thumb)


# ==========================================
# ৩-স্তরের AI ইঞ্জিন (ব্যাকগ্রাউন্ড ক্যাশিংসহ অটো-ডিসকভারি + OpenRouter + No-Key Free AI)
# ==========================================

def refresh_gemini_models_cache():
    """ব্যাকগ্রাউন্ডে সচল, ফ্রি ও দ্রুততম Gemini মডেলগুলো খুঁজে ক্যাশ করে"""
    if not GEMINI_API_KEY:
        return []

    if not MODEL_CACHE_LOCK.acquire(blocking=False):
        return DYNAMIC_MODEL_CACHE["models"]

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        res = HTTP.get(url, timeout=(10, 20))
        if res.status_code != 200:
            return DYNAMIC_MODEL_CACHE["models"]

        all_models = res.json().get("models", [])
        candidates = []

        for m in all_models:
            name = m.get("name", "").replace("models/", "")
            methods = m.get("supportedGenerationMethods", [])
            if "generateContent" in methods and name.startswith("gemini-"):
                if any(skip in name for skip in ["embedding", "imagen", "veo", "tts", "audio", "robotics"]):
                    continue
                candidates.append(name)

        def extract_version(name):
            nums = re.findall(r"\d+(?:\.\d+)?", name)
            return float(nums[0]) if nums else 0.0

        candidates.sort(key=extract_version, reverse=True)

        fast_and_free = []
        for model_name in candidates[:10]:
            try:
                test_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                t_start = time.time()
                test_res = HTTP.post(
                    test_url,
                    json={"contents": [{"parts": [{"text": "1"}]}]},
                    timeout=(5, 10)
                )
                latency = time.time() - t_start
                if test_res.status_code == 200:
                    fast_and_free.append((model_name, latency, extract_version(model_name)))
            except Exception:
                continue

        fast_and_free.sort(key=lambda x: (-round(x[2]), x[1]))
        selected_names = [x[0] for x in fast_and_free]

        if selected_names:
            DYNAMIC_MODEL_CACHE["models"] = selected_names
            DYNAMIC_MODEL_CACHE["last_updated"] = time.time()
        elif candidates:
            DYNAMIC_MODEL_CACHE["models"] = candidates[:5]
            DYNAMIC_MODEL_CACHE["last_updated"] = time.time()
    except Exception as e:
        print(f"মডেল ডিসকভারি ত্রুটি: {e}")
    finally:
        MODEL_CACHE_LOCK.release()

    return DYNAMIC_MODEL_CACHE["models"]


def get_available_gemini_models():
    """ক্যাশ থেকে সাথে সাথে মডেল দেয়, যাতে ইউজারকে অপেক্ষা করতে না হয়"""
    if DYNAMIC_MODEL_CACHE["models"]:
        return DYNAMIC_MODEL_CACHE["models"]
    return refresh_gemini_models_cache()


def background_model_cache_loop():
    """সার্ভার চালু হতেই এবং প্রতি ১২ ঘণ্টা পরপর ব্যাকগ্রাউন্ডে মডেল ক্যাশ আপডেট করে"""
    while True:
        if GEMINI_API_KEY:
            try:
                refresh_gemini_models_cache()
            except Exception as e:
                print(f"ব্যাকগ্রাউন্ড মডেল ক্যাশ ত্রুটি: {e}")
        time.sleep(43200)


def call_openrouter(prompt_text, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট। সবসময় পরিচ্ছন্ন বাংলায় উত্তর দেবে।"):
    if not OPENROUTER_API_KEY:
        raise Exception("OPENROUTER_API_KEY সেট করা নেই।")

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": SELF_URL or "https://t.me",
        "X-Title": SERVER_NAME
    }

    free_models = [
        "openrouter/free",
        "meta-llama/llama-3.3-70b-instruct:free",
        "google/gemma-3-27b-it:free",
        "deepseek/deepseek-chat-v3-0324:free"
    ]

    last_err = None
    for model_name in free_models:
        try:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": prompt_text}
                ]
            }
            res = HTTP.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload, timeout=(15, 120))
            if res.status_code in [402, 404, 429]:
                continue

            res.raise_for_status()
            data = res.json()
            reply = data["choices"][0]["message"]["content"].strip()
            if reply:
                return reply
        except Exception as e:
            last_err = e
            continue

    raise Exception(f"OpenRouter-এর কোনো ফ্রি মডেল থেকে উত্তর পাওয়া যায়নি: {last_err}")


def call_free_no_key_ai(prompt_text, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট। সবসময় পরিচ্ছন্ন বাংলায় উত্তর দেবে।"):
    try:
        url = "https://text.pollinations.ai/"
        payload = {
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": prompt_text}
            ],
            "model": "openai"
        }
        res = HTTP.post(url, json=payload, timeout=(15, 120))
        if res.status_code == 200 and res.text.strip():
            return res.text.strip()
    except Exception:
        pass

    try:
        encoded = urllib.parse.quote(prompt_text[:1500])
        res = HTTP.get(f"https://text.pollinations.ai/{encoded}", timeout=(15, 90))
        if res.status_code == 200 and res.text.strip():
            return res.text.strip()
    except Exception:
        pass

    raise Exception("API Key ছাড়া ফ্রি AI সার্ভার থেকে এই মুহূর্তে উত্তর পাওয়া যায়নি।")


def call_gemini(contents, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট ও সোশ্যাল মিডিয়া ম্যানেজার। সবসময় নির্ভুল ও পরিচ্ছন্ন বাংলায় উত্তর দেবে।", fast_mode=True):
    last_err = None

    if GEMINI_API_KEY:
        candidate_models = get_available_gemini_models()
        for model_name in candidate_models:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                data = {
                    "systemInstruction": {"parts": [{"text": system_instruction}]},
                    "contents": contents
                }
                if fast_mode:
                    data["generationConfig"] = {"thinkingConfig": {"thinkingLevel": "low"}}

                res = HTTP.post(url, json=data, timeout=(15, 180))

                if res.status_code == 400 and "generationConfig" in data:
                    del data["generationConfig"]
                    res = HTTP.post(url, json=data, timeout=(15, 180))

                if res.status_code in [402, 403, 404, 429]:
                    continue

                res.raise_for_status()
                resp_json = res.json()
                candidates = resp_json.get("candidates", [])
                if not candidates:
                    continue

                parts = candidates[0].get("content", {}).get("parts", [])
                text_parts = [p["text"] for p in parts if "text" in p]
                if text_parts:
                    return "\n".join(text_parts).strip()
            except Exception as e:
                last_err = e
                continue

    extracted_text = []
    for item in contents:
        for part in item.get("parts", []):
            if "text" in part:
                extracted_text.append(part["text"])
    prompt_str = "\n".join(extracted_text).strip()

    if OPENROUTER_API_KEY and prompt_str:
        try:
            return call_openrouter(prompt_str, system_instruction)
        except Exception as or_err:
            last_err = or_err

    if prompt_str:
        try:
            return call_free_no_key_ai(prompt_str, system_instruction)
        except Exception as fallback_err:
            last_err = fallback_err

    raise Exception(f"কোনো AI মাধ্যম থেকেই উত্তর পাওয়া যায়নি। সর্বশেষ ত্রুটি: {last_err}")


# ==========================================
# ভয়েস মেসেজ ট্রান্সক্রিপশন ও স্মার্ট ইন্টেন্ট ডিটেক্টর
# ==========================================

def transcribe_telegram_voice(voice_bytes):
    b64_audio = base64.b64encode(voice_bytes).decode("utf-8")
    contents = [{
        "parts": [
            {"text": "এই ভয়েস মেসেজটি মনোযোগ দিয়ে শোনো এবং ইউজার ঠিক যা বলেছেন তা হুবহু বাংলা টেক্সটে লিখে দাও। অতিরিক্ত কোনো কথা লিখবে না।"},
            {"inline_data": {"mime_type": "audio/ogg", "data": b64_audio}}
        ]
    }]
    return call_gemini(contents, fast_mode=True).strip()


def convert_foreign_time_to_bd(tz_name, hour_24, minute):
    try:
        foreign_tz = pytz.timezone(tz_name)
        bd_tz = pytz.timezone("Asia/Dhaka")
        now_foreign = datetime.now(foreign_tz).replace(hour=int(hour_24), minute=int(minute), second=0, microsecond=0)
        bd_dt = now_foreign.astimezone(bd_tz)
        return bd_dt.strftime("%H:%M")
    except Exception:
        return f"{int(hour_24):02d}:{int(minute):02d}"


def analyze_user_intent(user_text):
    learned_rules = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "কোনো নিয়ম নেই"
    current_schedule = f"{BOT_MEMORY.get('post_time')} BD Time ({BOT_MEMORY.get('timezone_note')})"

    router_prompt = (
        "তুমি একটি স্মার্ট AI এজেন্টের ব্রেইন (Intent Router)। ইউজারের মেসেজটি পড়ে বুঝে নাও সে কী করতে বলছে এবং নিচের JSON ফরম্যাটে উত্তর দাও:\n\n"
        f"বর্তমান সেভ করা নিয়মাবলি: {learned_rules}\n"
        f"বর্তমান নির্ধারিত পোস্টের সময়: {current_schedule}\n"
        f"ইউজারের নতুন মেসেজ: \"{user_text}\"\n\n"
        "সম্ভাব্য action গুলো হলো:\n"
        "1. 'set_schedule' — যদি ইউজার পোস্ট বা কনটেন্ট তৈরির সময় নির্ধারণ বা পরিবর্তন করতে বলে।\n"
        "2. 'teach_rule' — যদি ইউজার ভবিষ্যতের জন্য কোনো স্থায়ী নিয়ম, টার্গেট অডিয়েন্স, বিষয় বা নির্দেশনা মনে রাখতে বলে।\n"
        "3. 'generate_now' — যদি ইউজার এখনই ইউটিউব/ফেসবুকের দৈনিক কনটেন্ট প্যাকেজ তৈরি করতে বলে।\n"
        "4. 'create_image' — যদি ইউজার আলাদাভাবে কোনো ছবি বানাতে বলে।\n"
        "5. 'create_video' — যদি ইউজার আলাদাভাবে কোনো ভিডিও বা রিলস/শর্টস বানাতে বলে।\n"
        "6. 'create_website' — যদি ইউজার কোনো ওয়েবসাইট কোড/ফাইল বানাতে বলে।\n"
        "7. 'show_status' — যদি ইউজার জানতে চায় বট কী কী নিয়ম শিখেছে, কোন সার্ভার চলছে বা ফেসবুক/ইউটিউব কানেক্টেড আছে কি না।\n"
        "8. 'general_task' — ওপরেরগুলো ছাড়া অন্য যেকোনো নতুন কাজ, প্রশ্ন, স্ক্রিপ্ট লেখা, আইডিয়া বা সাধারণ কথাবার্তা।\n\n"
        "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
        "{\n"
        '  "action": "উপরের ৮টির যেকোনো একটি",\n'
        '  "aspect_ratio": "1:1, 16:9 অথবা 9:16 (উল্লেখ না থাকলে 1:1)",\n'
        '  "tz_iana": "IANA টাইমজোন যেমন America/New_York, Asia/Dhaka ইত্যাদি",\n'
        '  "hour_24": 9,\n'
        '  "minute": 0,\n'
        '  "human_time_label": "যেমন: আমেরিকার সময় সকাল ৯:০০ AM",\n'
        '  "clean_payload": "কাজের মূল বিষয়বস্তু বা শেখানোর নিয়মটি গুছিয়ে লেখা"\n'
        "}"
    )

    raw = call_gemini([{"parts": [{"text": router_prompt}]}], fast_mode=True)
    json_match = re.search(r"\{.*\}", raw, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(0))
        except Exception:
            pass
    return {"action": "general_task", "aspect_ratio": "1:1", "clean_payload": user_text}


# ==========================================
# টেলিগ্রাম প্রাইভেট চ্যানেল (গোডাউন মেমোরি)
# ==========================================

def sync_memory_to_channel(note_text=None):
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        if note_text:
            HTTP.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={"chat_id": STORAGE_CHANNEL_ID, "text": f"📌 [SAVED UPDATE - {SERVER_NAME}]\n{note_text}"},
                timeout=(10, 20)
            )
        state_json = json.dumps(BOT_MEMORY, ensure_ascii=False)
        res = HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": STORAGE_CHANNEL_ID, "text": f"#BOT_MEMORY_STATE\n{state_json}"},
            timeout=(10, 20)
        ).json()
        if res.get("ok"):
            msg_id = res["result"]["message_id"]
            HTTP.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/pinChatMessage",
                json={"chat_id": STORAGE_CHANNEL_ID, "message_id": msg_id, "disable_notification": True},
                timeout=(10, 20)
            )
    except Exception as e:
        print(f"চ্যানেল মেমোরি সেভ ত্রুটি: {e}")


def load_memory_from_channel():
    global BOT_MEMORY
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getChat?chat_id={STORAGE_CHANNEL_ID}", timeout=(10, 20)).json()
        if res.get("ok") and "pinned_message" in res["result"]:
            pinned_text = res["result"]["pinned_message"].get("text", "")
            if "#BOT_MEMORY_STATE" in pinned_text:
                raw_json = pinned_text.split("#BOT_MEMORY_STATE\n", 1)[1]
                loaded = json.loads(raw_json)
                BOT_MEMORY.update(loaded)
    except Exception as e:
        print(f"মেমোরি রিকভার ত্রুটি: {e}")


def archive_file_to_channel(file_id, file_type, caption=""):
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        endpoint = "sendPhoto" if file_type == "photo" else "sendDocument"
        payload_key = "photo" if file_type == "photo" else "document"
        HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{endpoint}",
            json={"chat_id": STORAGE_CHANNEL_ID, payload_key: file_id, "caption": f"🗄️ [ARCHIVE] {caption}"},
            timeout=(10, 25)
        )
    except Exception as e:
        print(f"ফাইল আর্কাইভ ত্রুটি: {e}")


# ==========================================
# ইউনিভার্সাল মিডিয়া জেনারেটর (1:1, 16:9, 9:16)
# ==========================================

def generate_image_by_size(prompt, width=1080, height=1080, output_path="output.png"):
    clean_prompt = f"{prompt}, high resolution, clean composition, no text, no letters, no watermark, no logo, no signature"
    encoded_prompt = urllib.parse.quote(clean_prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width={width}&height={height}&nologo=true&model=flux"

    res = HTTP.get(url, timeout=(15, 120))
    res.raise_for_status()
    with Image.open(io.BytesIO(res.content)) as raw_img:
        img = raw_img.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
        img.save(output_path, format="PNG", optimize=True)
        img.close()
    gc.collect()
    return output_path


def generate_clean_bg_image(prompt, output_path="bg_1x1.png"):
    return generate_image_by_size(prompt, 1080, 1080, output_path)


def compose_with_main_photo(bg_path, main_photo_path, title_text, output_path="composed.png", is_youtube=False):
    bg = Image.open(bg_path).convert("RGBA")
    W, H = bg.size

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_ov = ImageDraw.Draw(overlay)
    if is_youtube:
        draw_ov.rectangle([(0, 0), (W, H)], fill=(0, 0, 0, 110))
    else:
        draw_ov.rectangle([(0, int(H * 0.52)), (W, H)], fill=(10, 10, 15, 200))
    bg = Image.alpha_composite(bg, overlay)
    overlay.close()

    if main_photo_path and os.path.exists(main_photo_path):
        try:
            with Image.open(main_photo_path) as raw_av:
                avatar_size = min(340, int(min(W, H) * 0.35))
                avatar = raw_av.convert("RGBA").resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)

                mask = Image.new("L", (avatar_size, avatar_size), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, avatar_size, avatar_size), fill=255)

                border_size = avatar_size + 16
                border = Image.new("RGBA", (border_size, border_size), (0, 0, 0, 0))
                ImageDraw.Draw(border).ellipse((0, 0, border_size, border_size), fill=(255, 215, 0, 255))

                pos_x = (W - border_size) - 60 if is_youtube else (W - border_size) // 2
                pos_y = (H - border_size) // 2 if is_youtube else int(H * 0.14)

                bg.paste(border, (pos_x, pos_y), border)
                bg.paste(avatar, (pos_x + 8, pos_y + 8), mask)
                avatar.close()
                mask.close()
                border.close()
        except Exception as e:
            print(f"মেইন ছবি বসানোর ত্রুটি: {e}")

    final_img = bg.convert("RGB")
    bg.close()
    draw = ImageDraw.Draw(final_img)

    try:
        font = ImageFont.truetype(FONT_PATH, 56 if is_youtube else 48, layout_engine=ImageFont.Layout.RAQM)
    except Exception:
        font = ImageFont.truetype(FONT_PATH, 56 if is_youtube else 48)

    wrap_width = 22 if is_youtube else 26
    wrapped_title = textwrap.fill(title_text, width=wrap_width)
    text_x = 60
    text_y = (H // 2) - 90 if is_youtube else int(H * 0.60)

    draw.multiline_text((text_x, text_y), wrapped_title, font=font, fill="#FFFFFF", spacing=14)
    final_img.save(output_path, format="PNG", optimize=True)
    final_img.close()
    gc.collect()
    return output_path


def generate_video_by_aspect(prompt, aspect_ratio="1:1", title_text="", use_main_photo=True, video_path="output_video.mp4"):
    """যেকোনো ফরম্যাটে (1:1, 16:9, 9:16) ভিডিও তৈরি করে"""
    sizes = {
        "1:1": (1080, 1080),
        "16:9": (1280, 720),
        "9:16": (1080, 1920)
    }
    W, H = sizes.get(aspect_ratio, (1080, 1080))
    is_yt = (aspect_ratio == "16:9")

    ts = int(time.time())
    raw_bg = f"temp_vid_raw_{ts}.png"
    main_photo_local = None
    frame_img_path = raw_bg

    try:
        generate_image_by_size(prompt, W, H, raw_bg)

        if use_main_photo and BOT_MEMORY.get("main_photo_file_id"):
            try:
                main_photo_local = f"saved_main_photo_{ts}.jpg"
                download_telegram_file(BOT_MEMORY["main_photo_file_id"], main_photo_local)
            except Exception:
                main_photo_local = None

        if title_text or main_photo_local:
            frame_img_path = compose_with_main_photo(
                raw_bg, main_photo_local, title_text,
                f"temp_vid_frame_{ts}.png", is_youtube=is_yt
            )

        duration = 6
        with Image.open(frame_img_path) as img_obj:
            base_img = img_obj.convert("RGB")

            def make_frame(t):
                scale = 1.0 + 0.12 * (t / duration)
                new_w, new_h = int(W * scale), int(H * scale)
                resized = base_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
                left = (new_w - W) // 2
                top = (new_h - H) // 2
                cropped = resized.crop((left, top, left + W, top + H))
                arr = np.array(cropped)
                resized.close()
                cropped.close()
                return arr

            clip = VideoClip(make_frame, duration=duration)
            clip.write_videofile(
                video_path,
                fps=20,
                codec="libx264",
                preset="ultrafast",
                threads=1,
                audio=False,
                logger=None
            )
            clip.close()
            base_img.close()
    finally:
        free_memory_and_files(raw_bg, main_photo_local, frame_img_path if frame_img_path != raw_bg else None)

    return video_path


# ==========================================
# দৈনিক স্বয়ংক্রিয় কনটেন্ট প্যাকেজ ও কনফার্মেশন
# ==========================================

def build_and_send_daily_package(target_chat_id, custom_topic=None):
    with HEAVY_TASK_LOCK:
        ts = int(time.time())
        yt_raw = f"yt_raw_{ts}.png"
        yt_thumb = f"yt_thumb_{ts}.png"
        yt_video = f"yt_vid_{ts}.mp4"
        fb_raw = f"fb_raw_{ts}.png"
        fb_photo = f"fb_photo_{ts}.png"
        fb_video = f"fb_reel_{ts}.mp4"
        main_photo_local = f"main_photo_{ts}.jpg"

        try:
            send_telegram_message(target_chat_id, "⏳ আপনার শেখানো নিয়ম ও টার্গেট অডিয়েন্স বিশ্লেষণ করে ইউটিউব (১৬:৯) ও ফেসবুক (১:১) কনটেন্ট তৈরি হচ্ছে...")

            rules_str = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "সাধারণ তথ্যমূলক ও আকর্ষণীয় কন্টেন্ট"
            topic_hint = f"আজকের বিশেষ বিষয়: {custom_topic}" if custom_topic else "আগের কনটেন্টের চেয়ে সম্পূর্ণ নতুন ও ইউনিক একটি টপিক বেছে নাও।"

            plan_prompt = (
                f"ইউজারের শেখানো নিয়ম ও টার্গেট অডিয়েন্স:\n{rules_str}\n"
                f"{topic_hint}\n\n"
                "এই নিয়ম অনুযায়ী নিচের JSON ফরম্যাটে একটি পূর্ণাঙ্গ সোশ্যাল মিডিয়া প্যাকেজ তৈরি করো:\n"
                "{\n"
                '  "yt_title": "ইউটিউব ভিডিওর আকর্ষণীয় টাইটেল (টার্গেট অডিয়েন্সের ভাষায়)",\n'
                '  "yt_description": "ইউটিউবের বিস্তারিত SEO ডেসক্রিপশন ও হ্যাশট্যাগ",\n'
                '  "yt_thumb_text": "থাম্বনেইলের ওপর বসানোর জন্য ছোট ৩-৫ শব্দের আকর্ষণীয় লেখা",\n'
                '  "yt_bg_prompt": "ইউটিউব থাম্বনেইলের ব্যাকগ্রাউন্ডের জন্য ইংরেজি ইমেজ প্রম্পট (কোনো টেক্সট ছাড়া)",\n'
                '  "fb_caption": "ফেসবুক পোস্ট ও রিলসের জন্য আকর্ষণীয় ক্যাপশন ও হ্যাশট্যাগ",\n'
                '  "fb_visual_title": "ফেসবুকের ১:১ ছবি/ভিডিওর ওপর বসানোর সংক্ষিপ্ত শিরোনাম",\n'
                '  "fb_bg_prompt": "ফেসবুকের ১:১ ভিডিও ও ছবির ব্যাকগ্রাউন্ডের জন্য ইংরেজি ইমেজ প্রম্পট (কোনো টেক্সট ছাড়া)"\n'
                "}"
            )

            raw_plan = call_gemini([{"parts": [{"text": plan_prompt}]}], fast_mode=True)
            json_match = re.search(r"\{.*\}", raw_plan, re.DOTALL)
            if not json_match:
                send_telegram_message(target_chat_id, "কনটেন্ট প্ল্যান তৈরি করতে সমস্যা হয়েছে, আবার চেষ্টা করুন।")
                return

            pkg = json.loads(json_match.group(0))

            has_main = False
            if BOT_MEMORY.get("main_photo_file_id"):
                try:
                    download_telegram_file(BOT_MEMORY["main_photo_file_id"], main_photo_local)
                    has_main = True
                except Exception:
                    has_main = False

            # YouTube থাম্বনেইল (16:9) ও ভিডিও (16:9 / 9:16 / 1:1)
            yt_format = BOT_MEMORY.get("yt_default_format", "16:9")
            generate_image_by_size(pkg["yt_bg_prompt"], 1280, 720, yt_raw)
            compose_with_main_photo(yt_raw, main_photo_local if has_main else None, pkg["yt_thumb_text"], yt_thumb, is_youtube=True)
            free_memory_and_files(yt_raw)
            generate_video_by_aspect(pkg["yt_bg_prompt"], yt_format, pkg["yt_thumb_text"], use_main_photo=True, video_path=yt_video)

            # Facebook ছবি (1:1) ও ভিডিও (1:1)
            generate_image_by_size(pkg["fb_bg_prompt"], 1080, 1080, fb_raw)
            compose_with_main_photo(fb_raw, main_photo_local if has_main else None, pkg["fb_visual_title"], fb_photo, is_youtube=False)
            free_memory_and_files(fb_raw, main_photo_local)
            generate_video_by_aspect(pkg["fb_bg_prompt"], "1:1", pkg["fb_visual_title"], use_main_photo=True, video_path=fb_video)

            yt_preview_text = (
                f"🎬 **YouTube কনটেন্ট প্রিভিউ ({yt_format})**\n\n"
                f"**টাইটেল:** {pkg['yt_title']}\n\n"
                f"**ডেসক্রিপশন:**\n{pkg['yt_description'][:800]}"
            )
            yt_res = send_telegram_photo(target_chat_id, yt_thumb, caption=yt_preview_text)
            yt_thumb_file_id = yt_res["result"]["photo"][-1]["file_id"] if yt_res and yt_res.get("ok") else None

            yt_vid_res = send_telegram_video(target_chat_id, yt_video, caption=f"YouTube ভিডিও প্রিভিউ ({yt_format})")
            yt_video_file_id = yt_vid_res["result"]["video"]["file_id"] if yt_vid_res and yt_vid_res.get("ok") else None

            fb_preview_text = (
                f"📱 **Facebook ১:১ পোস্ট ও রিলস প্রিভিউ**\n\n"
                f"**ক্যাপশন:**\n{pkg['fb_caption'][:800]}"
            )
            fb_photo_res = send_telegram_photo(target_chat_id, fb_photo, caption="১:১ ফেসবুক ছবি প্রিভিউ")
            fb_photo_file_id = fb_photo_res["result"]["photo"][-1]["file_id"] if fb_photo_res and fb_photo_res.get("ok") else None

            fb_vid_res = send_telegram_video(target_chat_id, fb_video, caption=fb_preview_text)
            fb_video_file_id = fb_vid_res["result"]["video"]["file_id"] if fb_vid_res and fb_vid_res.get("ok") else None

            draft_id = str(ts)
            PENDING_DRAFTS[draft_id] = {
                "package": pkg,
                "yt_thumb_file_id": yt_thumb_file_id,
                "yt_video_file_id": yt_video_file_id,
                "fb_photo_file_id": fb_photo_file_id,
                "fb_video_file_id": fb_video_file_id
            }

            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "✅ Approve & Publish", "callback_data": f"approve_{draft_id}"},
                        {"text": "❌ Reject (নতুন করে বানাও)", "callback_data": f"reject_{draft_id}"}
                    ]
                ]
            }
            HTTP.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={
                    "chat_id": target_chat_id,
                    "text": "উপরের কনটেন্ট, থাম্বনেইল ও ভিডিও যাচাই করুন। সব ঠিক থাকলে Approve চাপুন:",
                    "reply_markup": keyboard
                },
                timeout=(10, 20)
            )
        except Exception as e:
            send_telegram_message(target_chat_id, f"কনটেন্ট প্যাকেজ তৈরি করতে সমস্যা হয়েছে: {str(e)}")
        finally:
            free_memory_and_files(yt_raw, yt_thumb, yt_video, fb_raw, fb_photo, fb_video, main_photo_local)


def daily_scheduler_loop():
    global LAST_TRIGGERED_STAMP
    bd_tz = pytz.timezone("Asia/Dhaka")

    while True:
        try:
            now_bd = datetime.now(bd_tz)
            current_hm = now_bd.strftime("%H:%M")
            current_stamp = now_bd.strftime("%Y-%m-%d %H:%M")
            target_time = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)

            if current_hm == target_time and LAST_TRIGGERED_STAMP != current_stamp:
                if ADMIN_CHAT_ID:
                    LAST_TRIGGERED_STAMP = current_stamp
                    if not dispatch_heavy_task_to_best_server("daily_package", ADMIN_CHAT_ID, ""):
                        threading.Thread(target=build_and_send_daily_package, args=(ADMIN_CHAT_ID,), daemon=True).start()
        except Exception as e:
            print(f"শিডিউলার ত্রুটি: {e}")
        time.sleep(20)


# ==========================================
# প্রিভিউ কার্ড, PDF ও ওয়েবসাইট জেনারেটর
# ==========================================

def create_bangla_preview_card(sample_image_bytes, user_instruction, output_path="preview_card_1x1.png"):
    ts = int(time.time())
    bg_path = f"temp_card_bg_{ts}.png"
    try:
        b64_sample = base64.b64encode(sample_image_bytes).decode("utf-8")
        analysis_prompt = (
            f"এই ছবিটি একটি প্রিভিউ কার্ডের স্যাম্পল। ইউজারের নতুন নির্দেশনা হলো: '{user_instruction}'।\n"
            "১. স্যাম্পল কার্ডটির ডিজাইন, কালার থিম ও লেআউট দেখে নতুন কার্ডের জন্য একটি ইউনিক ব্যাকগ্রাউন্ডের ইংরেজি ইমেজ প্রম্পট দাও।\n"
            "২. কার্ডের ওপরে বসানোর জন্য বাংলা শিরোনাম (title) এবং সংক্ষিপ্ত মূল লেখা (body) তৈরি করো।\n"
            "৩. লেখার জন্য উপযুক্ত টেক্সট কালার (hex) এবং কার্ড বক্সের ব্যাকগ্রাউন্ড কালার (hex) দাও।\n"
            "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
            '{"bg_prompt": "...", "title": "...", "body": "...", "text_color": "#FFFFFF", "overlay_color": "#000000"}'
        )
        contents = [{"parts": [{"text": analysis_prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64_sample}}]}]
        raw_reply = call_gemini(contents, fast_mode=True)
        json_match = re.search(r"\{.*\}", raw_reply, re.DOTALL)
        design_data = json.loads(json_match.group(0)) if json_match else {
            "bg_prompt": "modern minimal aesthetic card background, soft lighting",
            "title": "নতুন প্রিভিউ কার্ড",
            "body": user_instruction,
            "text_color": "#FFFFFF",
            "overlay_color": "#111111"
        }

        generate_clean_bg_image(design_data["bg_prompt"], bg_path)
        img = Image.open(bg_path).convert("RGBA")
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw_ov = ImageDraw.Draw(overlay)
        ov_hex = design_data.get("overlay_color", "#000000").lstrip("#")
        if len(ov_hex) != 6:
            ov_hex = "000000"
        r, g, b = tuple(int(ov_hex[i:i+2], 16) for i in (0, 2, 4))
        draw_ov.rounded_rectangle([(80, 140), (1000, 940)], radius=35, fill=(r, g, b, 195))
        img = Image.alpha_composite(img, overlay).convert("RGB")
        overlay.close()

        draw = ImageDraw.Draw(img)
        try:
            title_font = ImageFont.truetype(FONT_PATH, 54, layout_engine=ImageFont.Layout.RAQM)
            body_font = ImageFont.truetype(FONT_REGULAR_PATH, 38, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            title_font = ImageFont.truetype(FONT_PATH, 54)
            body_font = ImageFont.truetype(FONT_REGULAR_PATH, 38)

        text_color = design_data.get("text_color", "#FFFFFF")
        draw.multiline_text((130, 200), textwrap.fill(design_data.get("title", ""), width=24), font=title_font, fill=text_color, spacing=14)
        draw.multiline_text((130, 380), textwrap.fill(design_data.get("body", ""), width=34), font=body_font, fill=text_color, spacing=16)

        img.save(output_path, format="PNG", optimize=True)
        img.close()
        return output_path
    finally:
        free_memory_and_files(bg_path)


def extract_pdf_style(pdf_path):
    doc = fitz.open(pdf_path)
    sample_text = ""
    dominant_color = (0.1, 0.1, 0.1)
    for page in doc[:2]:
        sample_text += page.get_text("text")[:1500]
        for b in page.get_text("dict").get("blocks", []):
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    c = s.get("color", 0)
                    if c != 0 and c != 16777215:
                        dominant_color = (((c >> 16) & 255) / 255.0, ((c >> 8) & 255) / 255.0, (c & 255) / 255.0)
                        break
    doc.close()
    return sample_text, dominant_color


def create_styled_bangla_pdf(sample_pdf_path, user_prompt, output_pdf="generated_bangla.pdf"):
    ts = int(time.time())
    img_path = f"pdf_inner_img_{ts}.png"
    try:
        sample_text, text_rgb = extract_pdf_style(sample_pdf_path)
        prompt = (
            f"নিচে একটি স্যাম্পল PDF-এর লেখার ধরন দেওয়া হলো:\n---\n{sample_text[:1000]}\n---\n"
            f"এই স্টাইল ও ফরম্যাট অনুসরণ করে ইউজারের নির্দেশনা অনুযায়ী সম্পূর্ণ বাংলায় নতুন PDF-এর কন্টেন্ট লেখো: '{user_prompt}'।\n"
            "উত্তরটি নিচের JSON ফরম্যাটে দাও:\n"
            '{"title": "প্রধান শিরোনাম", "image_prompt": "ইংরেজিতে ছবির বর্ণনা", "paragraphs": ["অনুচ্ছেদ ১", "অনুচ্ছেদ ২"]}'
        )
        raw = call_gemini([{"parts": [{"text": prompt}]}], fast_mode=True)
        json_match = re.search(r"\{.*\}", raw, re.DOTALL)
        pdf_data = json.loads(json_match.group(0)) if json_match else {
            "title": "নতুন ডকুমেন্ট",
            "image_prompt": "clean educational illustration, minimal style",
            "paragraphs": [raw]
        }

        generate_clean_bg_image(pdf_data["image_prompt"], img_path)
        pdfmetrics.registerFont(TTFont("BanglaBold", FONT_PATH))
        pdfmetrics.registerFont(TTFont("BanglaReg", FONT_REGULAR_PATH))

        c = canvas.Canvas(output_pdf, pagesize=A4)
        width, height = A4
        c.setFillColorRGB(*text_rgb)
        c.setFont("BanglaBold", 20)
        c.drawString(50, height - 70, pdf_data.get("title", "শিরোনাম"))
        c.setStrokeColorRGB(*text_rgb)
        c.setLineWidth(2)
        c.line(50, height - 85, width - 50, height - 85)
        c.drawImage(img_path, 50, height - 330, width=220, height=220)

        y_pos = height - 365
        c.setFont("BanglaReg", 13)
        for para in pdf_data.get("paragraphs", []):
            for line in textwrap.wrap(para, width=68):
                if y_pos < 60:
                    c.showPage()
                    c.setFillColorRGB(*text_rgb)
                    c.setFont("BanglaReg", 13)
                    y_pos = height - 60
                c.drawString(50, y_pos, line)
                y_pos -= 22
            y_pos -= 12
        c.save()
        return output_pdf
    finally:
        free_memory_and_files(img_path)


def clean_html_code(raw_text):
    code_match = re.search(r"```(?:html)?\s*(.*?)```", raw_text, re.DOTALL | re.IGNORECASE)
    return code_match.group(1).strip() if code_match else raw_text.strip()


def generate_verified_website_file(business_info, output_html="generated_website.html"):
    draft_prompt = (
        f"নিচের তথ্য অনুযায়ী একটি পরিচ্ছন্ন, রেসপন্সিভ সিঙ্গেল-ফাইল HTML ও CSS ওয়েবসাইট কোড লেখো (ইনলাইন CSS সহ):\n"
        f"তথ্য: {business_info}\n"
        "শুধুমাত্র পূর্ণাঙ্গ HTML কোড দাও।"
    )
    html_code = clean_html_code(call_gemini([{"parts": [{"text": draft_prompt}]}], fast_mode=True))
    for pass_num in range(2, 4):
        review_prompt = (
            f"এটি ওয়েবসাইট কোডের যাচাইকরণ ধাপ #{pass_num}। "
            "কোডটিতে কোনো HTML ট্যাগ ভাঙা আছে কি না বা CSS লেআউটে কোনো বাগ আছে কি না তা যাচাই করে নির্ভুল HTML কোড দাও:\n\n"
            f"{html_code}"
        )
        html_code = clean_html_code(call_gemini([{"parts": [{"text": review_prompt}]}], fast_mode=True))
    with open(output_html, "w", encoding="utf-8") as f:
        f.write(html_code)
    return output_html


# ==========================================
# টেলিগ্রাম হেল্পার ফাংশনসমূহ
# ==========================================

def download_telegram_file(file_id, save_path):
    res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}", timeout=(10, 20)).json()
    file_path = res["result"]["file_path"]
    file_bytes = HTTP.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}", timeout=(15, 60)).content
    with open(save_path, "wb") as f:
        f.write(file_bytes)
    return file_bytes


def send_telegram_message(chat_id, text):
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": chunk},
            timeout=(10, 20)
        )


def send_telegram_photo(chat_id, photo_path, caption=""):
    with open(photo_path, "rb") as f:
        res = HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"photo": f},
            timeout=(15, 45)
        )
    return res.json() if res.status_code == 200 else None


def send_telegram_document(chat_id, doc_path, caption=""):
    with open(doc_path, "rb") as f:
        res = HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"document": f},
            timeout=(15, 60)
        )
    return res.json() if res.status_code == 200 else None


def send_telegram_video(chat_id, video_path, caption=""):
    with open(video_path, "rb") as f:
        res = HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"video": f},
            timeout=(15, 90)
        )
    return res.json() if res.status_code == 200 else None


# ==========================================
# স্মার্ট ইন্টেন্ট এক্সিকিউটর
# ==========================================

def process_natural_command(chat_id, user_text):
    try:
        HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction",
            json={"chat_id": chat_id, "action": "typing"},
            timeout=(5, 10)
        )
    except Exception:
        pass

    try:
        intent = analyze_user_intent(user_text)
        action = intent.get("action", "general_task")
        payload = intent.get("clean_payload", user_text)
        aspect_ratio = intent.get("aspect_ratio", "1:1")

        if action == "set_schedule":
            tz_iana = intent.get("tz_iana", "Asia/Dhaka")
            hour_24 = intent.get("hour_24", 20)
            minute = intent.get("minute", 0)
            label = intent.get("human_time_label", f"{hour_24}:{minute:02d}")

            bd_time_str = convert_foreign_time_to_bd(tz_iana, hour_24, minute)
            BOT_MEMORY["post_time"] = bd_time_str
            BOT_MEMORY["timezone_note"] = f"{label} ({tz_iana})"
            sync_memory_to_channel(f"সময় আপডেট: {label} -> বাংলাদেশ সময় {bd_time_str}")

            send_telegram_message(
                chat_id,
                f"⏰ বুঝেছি! **{label}** অনুযায়ী আমি সময় সেট করে নিয়েছি।\n"
                f"এখন থেকে প্রতিদিন **বাংলাদেশ সময় {bd_time_str}**-এ আপনার কাছে কনটেন্ট তৈরি হয়ে কনফার্মেশন আসবে।"
            )

        elif action == "teach_rule":
            BOT_MEMORY["instructions"].append(payload)
            sync_memory_to_channel(payload)
            send_telegram_message(chat_id, f"🧠 স্থায়ীভাবে শিখে নিলাম এবং গোডাউনে সেভ করলাম:\n\"{payload}\"")

        elif action == "generate_now":
            if not dispatch_heavy_task_to_best_server("daily_package", chat_id, payload):
                build_and_send_daily_package(chat_id, payload)

        elif action == "create_image":
            if not dispatch_heavy_task_to_best_server("create_image", chat_id, payload, aspect_ratio):
                with HEAVY_TASK_LOCK:
                    img_file = f"output_{int(time.time())}.png"
                    try:
                        send_telegram_message(chat_id, f"{aspect_ratio} ওয়াটারমার্ক-মুক্ত ছবি তৈরি হচ্ছে...")
                        sizes = {"1:1": (1080, 1080), "16:9": (1280, 720), "9:16": (1080, 1920)}
                        w, h = sizes.get(aspect_ratio, (1080, 1080))
                        generate_image_by_size(payload, w, h, img_file)
                        send_telegram_photo(chat_id, img_file, caption=f"{aspect_ratio} ওয়াটারমার্ক-মুক্ত ছবি")
                    finally:
                        free_memory_and_files(img_file)

        elif action == "create_video":
            if not dispatch_heavy_task_to_best_server("create_video", chat_id, payload, aspect_ratio):
                with HEAVY_TASK_LOCK:
                    vid_file = f"vid_{int(time.time())}.mp4"
                    try:
                        send_telegram_message(chat_id, f"{aspect_ratio} ওয়াটারমার্ক-মুক্ত ভিডিও তৈরি হচ্ছে...")
                        generate_video_by_aspect(payload, aspect_ratio, video_path=vid_file)
                        send_telegram_video(chat_id, vid_file, caption=f"{aspect_ratio} ভিডিও")
                    finally:
                        free_memory_and_files(vid_file)

        elif action == "create_website":
            html_file = f"website_{int(time.time())}.html"
            try:
                send_telegram_message(chat_id, "ওয়েবসাইট কোড তৈরি ও ৩ ধাপে যাচাইকরণ চলছে, একটু অপেক্ষা করুন...")
                generate_verified_website_file(payload, html_file)
                send_telegram_document(chat_id, html_file, caption="৩ ধাপে যাচাইকৃত HTML ওয়েবসাইট ফাইল")
            finally:
                free_memory_and_files(html_file)

        elif action == "show_status":
            t_bd = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)
            t_note = BOT_MEMORY.get("timezone_note", "Bangladesh Time")
            rules_txt = "\n".join([f"{i+1}. {r}" for i, r in enumerate(BOT_MEMORY["instructions"])]) if BOT_MEMORY["instructions"] else "কোনো বিশেষ নিয়ম এখনো সেভ নেই।"
            has_photo = "হ্যাঁ (সেভ করা আছে)" if BOT_MEMORY.get("main_photo_file_id") else "না (এখনো দেওয়া হয়নি)"
            metrics = get_server_metrics()
            active_models = DYNAMIC_MODEL_CACHE["models"][:3] if DYNAMIC_MODEL_CACHE["models"] else ["Auto-Discovering..."]
            fb_status = "✅ চালু (Direct API)" if (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN) else ("✅ চালু (Make.com Webhook)" if MAKE_WEBHOOK_URL else "⏳ টোকেন বাকি")
            yt_status = "✅ চালু" if (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN) else "⏳ টোকেন বাকি"

            send_telegram_message(
                chat_id,
                f"📊 **বর্তমান বট ও সার্ভার স্ট্যাটাস:**\n\n"
                f"🖥️ **সক্রিয় সার্ভার:** `{SERVER_NAME}` ({SERVER_ROLE})\n"
                f"🌐 **যুক্ত ওয়ার্কার সংখ্যা:** {len(WORKER_URLS)} টি\n"
                f"🧠 **ফ্রি র‍্যাম:** ~{metrics['free_ram_mb']} MB | **ডিস্ক:** ~{metrics['free_disk_mb']} MB\n"
                f"🤖 **অটো-মডেল:** `{', '.join(active_models)}`\n"
                f"🔑 **OpenRouter ব্যাকআপ:** {'✅ চালু' if OPENROUTER_API_KEY else 'বন্ধ'}\n"
                f"📘 **Facebook পেজ:** {fb_status}\n"
                f"🎬 **YouTube চ্যানেল:** {yt_status}\n"
                f"🟢 **চালু হয়েছে:** {START_TIME} (BD)\n"
                f"⏰ **শিডিউল:** প্রতিদিন বাংলাদেশ সময় **{t_bd}** ({t_note})\n"
                f"🖼️ **পেজের মেইন ছবি:** {has_photo}\n\n"
                f"📚 **শেখানো নিয়মাবলি:**\n{rules_txt}"
            )

        else:
            learned_context = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "কোনো বিশেষ নির্দেশনা নেই।"
            dynamic_sys = (
                "তুমি ইউজারের অত্যন্ত দক্ষ পার্সোনাল AI এজেন্ট ও কনটেন্ট ম্যানেজার। "
                f"ইউজারের শেখানো স্থায়ী নিয়মাবলি:\n{learned_context}\n"
                "ইউজার যে নতুন কাজটি করতে বলেছেন বা প্রশ্ন করেছেন তা দ্রুত, পরিপূর্ণ ও নির্ভুলভাবে উত্তর দাও।"
            )
            reply = call_gemini([{"parts": [{"text": user_text}]}], system_instruction=dynamic_sys, fast_mode=True)
            send_telegram_message(chat_id, reply)

    except Exception as e:
        send_telegram_message(chat_id, f"কাজটি প্রসেস করতে গিয়ে সমস্যা হয়েছে: {str(e)}")


def handle_voice_message(chat_id, voice_id):
    local_voice = f"user_voice_{int(time.time())}.ogg"
    send_telegram_message(chat_id, "🎙️ আপনার ভয়েস মেসেজটি শুনছি...")
    try:
        voice_bytes = download_telegram_file(voice_id, local_voice)
        spoken_text = transcribe_telegram_voice(voice_bytes)
        send_telegram_message(chat_id, f"🗣️ আপনি বলেছেন: \"{spoken_text}\"")
        process_natural_command(chat_id, spoken_text)
    except Exception as e:
        send_telegram_message(chat_id, f"ভয়েস মেসেজ বুঝতে সমস্যা হয়েছে: {str(e)}")
    finally:
        free_memory_and_files(local_voice)


def handle_photo_message(chat_id, file_id, caption):
    ts = int(time.time())
    local_sample = f"sample_card_{ts}.jpg"
    out_card = f"preview_card_{ts}.png"
    try:
        if any(k in caption.lower() for k in ["মেইন ছবি", "main photo", "পেইজের ছবি", "পেজের ছবি", "সেভ"]):
            BOT_MEMORY["main_photo_file_id"] = file_id
            archive_file_to_channel(file_id, "photo", "পেজের মেইন ছবি (Main Avatar)")
            sync_memory_to_channel("পেজের মেইন ছবি আপডেট করা হয়েছে।")
            send_telegram_message(chat_id, "✅ আপনার পেজের মেইন ছবিটি প্রাইভেট চ্যানেল গোডাউনে স্থায়ীভাবে সেভ করা হয়েছে!")
        else:
            with HEAVY_TASK_LOCK:
                archive_file_to_channel(file_id, "photo", caption or "স্যাম্পল ছবি")
                prompt_inst = caption if caption else "এই ডিজাইনে একটি নতুন বাংলা প্রিভিউ কার্ড তৈরি করো"
                send_telegram_message(chat_id, "ছবিটি গোডাউনে সেভ হয়েছে এবং নতুন বাংলা প্রিভিউ কার্ড তৈরি হচ্ছে...")
                img_bytes = download_telegram_file(file_id, local_sample)
                create_bangla_preview_card(img_bytes, prompt_inst, out_card)
                send_telegram_photo(chat_id, out_card, caption="নতুন বাংলা প্রিভিউ কার্ড (১:১, Watermark-Free)")
    except Exception as e:
        send_telegram_message(chat_id, f"ছবি প্রসেস করতে সমস্যা হয়েছে: {str(e)}")
    finally:
        free_memory_and_files(local_sample, out_card)


def handle_document_message(chat_id, file_id, file_name, mime_type, caption):
    ts = int(time.time())
    local_pdf = f"sample_input_{ts}.pdf"
    out_pdf = f"generated_bangla_{ts}.pdf"
    try:
        archive_file_to_channel(file_id, "document", f"{file_name} - {caption}")
        BOT_MEMORY["saved_docs"].append(file_name)
        sync_memory_to_channel(f"নতুন ডকুমেন্ট সেভ হয়েছে: {file_name}")

        if "সেভ" in caption or "save" in caption.lower():
            send_telegram_message(chat_id, f"✅ '{file_name}' ফাইলটি প্রাইভেট চ্যানেল গোডাউনে স্থায়ীভাবে সংরক্ষণ করা হয়েছে।")
        elif mime_type == "application/pdf":
            with HEAVY_TASK_LOCK:
                prompt_inst = caption if caption else "এই PDF-এর স্টাইলে একটি নতুন বাংলা PDF তৈরি করো"
                send_telegram_message(chat_id, "PDF-টি গোডাউনে সেভ হয়েছে এবং ওই স্টাইলে নতুন বাংলা PDF তৈরি হচ্ছে...")
                download_telegram_file(file_id, local_pdf)
                create_styled_bangla_pdf(local_pdf, prompt_inst, out_pdf)
                send_telegram_document(chat_id, out_pdf, caption="আপনার দেওয়া স্টাইলে তৈরি নতুন বাংলা PDF")
    except Exception as e:
        send_telegram_message(chat_id, f"ফাইল প্রসেস করতে সমস্যা হয়েছে: {str(e)}")
    finally:
        free_memory_and_files(local_pdf, out_pdf)


# ==========================================
# মেইন টেলিগ্রাম পোলিং লুপ
# ==========================================

def telegram_polling():
    if SERVER_ROLE == "WORKER":
        print(f"[{SERVER_NAME}] WORKER মোডে চালু হয়েছে।")
        return

    if not TELEGRAM_TOKEN:
        print("ত্রুটি: TELEGRAM_TOKEN পাওয়া যায়নি!")
        return

    if SERVER_ROLE == "BACKUP":
        while True:
            try:
                test_res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates", params={"timeout": 5}, timeout=(10, 15)).json()
                if test_res.get("ok"):
                    break
            except Exception:
                pass
            time.sleep(20)

    load_memory_from_channel()
    try:
        HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteWebhook", timeout=(10, 15))
    except Exception:
        pass

    offset = None
    print(f"[{SERVER_NAME}] টেলিগ্রাম স্মার্ট এজেন্ট সক্রিয় হয়েছে!")

    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            response = HTTP.get(url, params={"timeout": 25, "offset": offset}, timeout=(10, 35)).json()

            if not response.get("ok"):
                if response.get("error_code") == 409:
                    time.sleep(15)
                continue

            for update in response.get("result", []):
                offset = update["update_id"] + 1

                if "callback_query" in update:
                    cb = update["callback_query"]
                    cb_id = cb["id"]
                    chat_id = cb["message"]["chat"]["id"]
                    data = cb.get("data", "")

                    try:
                        HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery", json={"callback_query_id": cb_id}, timeout=(5, 10))
                    except Exception:
                        pass

                    if data.startswith("approve_"):
                        draft_id = data.split("_", 1)[1]
                        threading.Thread(target=publish_approved_draft, args=(chat_id, draft_id), daemon=True).start()

                    elif data.startswith("reject_"):
                        draft_id = data.split("_", 1)[1]
                        if draft_id in PENDING_DRAFTS:
                            del PENDING_DRAFTS[draft_id]
                        send_telegram_message(chat_id, "🔄 ঠিক আছে! আমি আগের ডিজাইন বাদ দিয়ে সম্পূর্ণ নতুন আইডিয়া ও ছবি দিয়ে আবার তৈরি করছি...")
                        if not dispatch_heavy_task_to_best_server("daily_package", chat_id, ""):
                            threading.Thread(target=build_and_send_daily_package, args=(chat_id,), daemon=True).start()
                    continue

                message = update.get("message")
                if not message:
                    continue

                chat_id = message["chat"]["id"]

                if "voice" in message:
                    voice_id = message["voice"]["file_id"]
                    threading.Thread(target=handle_voice_message, args=(chat_id, voice_id), daemon=True).start()
                    continue

                if "photo" in message:
                    caption = message.get("caption", "").strip()
                    file_id = message["photo"][-1]["file_id"]
                    threading.Thread(target=handle_photo_message, args=(chat_id, file_id, caption), daemon=True).start()
                    continue

                if "document" in message:
                    doc = message["document"]
                    file_id = doc["file_id"]
                    file_name = doc.get("file_name", "document.pdf")
                    mime_type = doc.get("mime_type", "")
                    caption = message.get("caption", "").strip()
                    threading.Thread(target=handle_document_message, args=(chat_id, file_id, file_name, mime_type, caption), daemon=True).start()
                    continue

                if "text" not in message:
                    continue

                user_text = message["text"].strip()

                if user_text == "/start":
                    welcome = (
                        f"আসসালামু আলাইকুম! আমি আপনার স্মার্ট AI ম্যানেজার (`{SERVER_NAME}`)।\n\n"
                        "আপনি **লিখে বা ভয়েস মেসেজে** যা বলবেন আমি তা বুঝে কাজ করব:\n"
                        "• **সময় সেট করতে:** বলুন *\"আমেরিকার সময় সকাল ৯টায় পাবলিশ করবে\"*\n"
                        "• **নিয়ম শেখাতে:** বলুন *\"ইউটিউবের জন্য আমেরিকার অডিয়েন্সদের টার্গেট করে ভিডিও বানাবে\"*\n"
                        "• **ভিডিও বানাতে:** বলুন *\"১৬:৯ বা ৯:১৬ সাইজে একটা ভিডিও বানাও\"*\n"
                        "• **মেইন ছবি দিতে:** ছবি পাঠিয়ে ক্যাপশনে লিখুন *\"মেইন ছবি\"*\n"
                        "• **এখনই কাজ দেখতে:** বলুন *\"এখনই আজকের কনটেন্ট বানিয়ে দেখাও\"*\n"
                        "• **স্ট্যাটাস দেখতে:** বলুন *\"বর্তমান স্ট্যাটাস দেখাও\"*"
                    )
                    send_telegram_message(chat_id, welcome)
                else:
                    threading.Thread(target=process_natural_command, args=(chat_id, user_text), daemon=True).start()

        except Exception as e:
            print(f"Polling ত্রুটি: {e}")
            time.sleep(3)


# ==========================================
# ২৪/৭ সার্ভার সচল রাখার Keep-Alive সিস্টেম
# ==========================================

def keep_alive_self_ping():
    while True:
        time.sleep(600)
        if SELF_URL:
            try:
                HTTP.get(f"{SELF_URL.rstrip('/')}/ping", timeout=(10, 15))
            except Exception:
                pass


threading.Thread(target=background_model_cache_loop, daemon=True).start()
threading.Thread(target=telegram_polling, daemon=True).start()
if SERVER_ROLE != "WORKER":
    threading.Thread(target=daily_scheduler_loop, daemon=True).start()
threading.Thread(target=keep_alive_self_ping, daemon=True).start()


# ==========================================
# Flask ওয়েব ও মাল্টি-সার্ভার রাউটসমূহ
# ==========================================

@app.route("/")
def home():
    return jsonify({
        "status": "active",
        "server": SERVER_NAME,
        "role": SERVER_ROLE,
        "workers_connected": len(WORKER_URLS),
        "openrouter_enabled": bool(OPENROUTER_API_KEY),
        "facebook_ready": bool((FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN) or MAKE_WEBHOOK_URL),
        "make_webhook_enabled": bool(MAKE_WEBHOOK_URL),
        "youtube_ready": bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN),
        "auto_models": DYNAMIC_MODEL_CACHE["models"],
        "started_at_bd": START_TIME,
        "scheduled_post_bd": BOT_MEMORY.get("post_time")
    })


@app.route("/ping")
def ping():
    return "PONG - Server is awake 24/7!", 200


@app.route("/health")
def health():
    return jsonify(get_server_metrics()), 200


@app.route("/execute", methods=["POST"])
def execute_remote_task():
    data = request.get_json(silent=True) or {}
    if data.get("secret") != WORKER_SECRET:
        return jsonify({"error": "Unauthorized"}), 403

    task_type = data.get("task_type")
    chat_id = data.get("chat_id")
    payload = data.get("payload", "")
    aspect_ratio = data.get("aspect_ratio", "1:1")

    if task_type == "daily_package":
        threading.Thread(target=build_and_send_daily_package, args=(chat_id, payload), daemon=True).start()
    elif task_type == "create_video":
        def run_vid():
            with HEAVY_TASK_LOCK:
                vid_file = f"vid_{int(time.time())}.mp4"
                try:
                    generate_video_by_aspect(payload, aspect_ratio, video_path=vid_file)
                    send_telegram_video(chat_id, vid_file, caption=f"{aspect_ratio} ভিডিও (প্রসেস করেছে: {SERVER_NAME})")
                finally:
                    free_memory_and_files(vid_file)
        threading.Thread(target=run_vid, daemon=True).start()
    elif task_type == "create_image":
        def run_img():
            with HEAVY_TASK_LOCK:
                img_file = f"img_{int(time.time())}.png"
                try:
                    sizes = {"1:1": (1080, 1080), "16:9": (1280, 720), "9:16": (1080, 1920)}
                    w, h = sizes.get(aspect_ratio, (1080, 1080))
                    generate_image_by_size(payload, w, h, img_file)
                    send_telegram_photo(chat_id, img_file, caption=f"{aspect_ratio} ছবি (প্রসেস করেছে: {SERVER_NAME})")
                finally:
                    free_memory_and_files(img_file)
        threading.Thread(target=run_img, daemon=True).start()

    return jsonify({"status": "accepted", "worker": SERVER_NAME}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
