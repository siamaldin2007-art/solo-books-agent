import os
import io
import re
import gc
import time
import json
import zipfile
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

try:
    from moviepy.editor import VideoClip
except ImportError:
    from moviepy import VideoClip

from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from flask import Flask, jsonify, request, Response

app = Flask(__name__)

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
# Environment Variables (Render / GitHub / Koyeb)
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
STORAGE_CHANNEL_ID = os.environ.get("STORAGE_CHANNEL_ID")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
DEFAULT_POST_TIME = os.environ.get("POST_TIME", "20:00")

# Facebook পেজ অটো-পাবলিশ ও ওয়েবহুক ভেরিয়েবল
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_PAGE_ACCESS_TOKEN = os.environ.get("FB_PAGE_ACCESS_TOKEN")
FB_VERIFY_TOKEN = os.environ.get("FB_VERIFY_TOKEN", "my_secret_token_123")

# YouTube চ্যানেল অটো-পাবলিশ ভেরিয়েবল
YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN")

# মাল্টি-সার্ভার লোড ব্যালেন্সিং ভেরিয়েবল
SERVER_NAME = os.environ.get("SERVER_NAME", "Primary-Server")
SERVER_ROLE = os.environ.get("SERVER_ROLE", "PRIMARY").upper()
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SPACE_HOST") or os.environ.get("APP_URL", "")
if SELF_URL and not SELF_URL.startswith("http"):
    SELF_URL = f"https://{SELF_URL}"

WORKER_URLS = [u.strip().rstrip("/") for u in os.environ.get("WORKER_URLS", "").split(",") if u.strip()]
WORKER_SECRET = os.environ.get("WORKER_SECRET", "change_this_secret_key")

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
    "yt_default_format": "16:9",
    "fb_reel_format": "1:1"
}
PENDING_DRAFTS = {}        # {draft_id: {...}}
LAST_USER_PHOTO = {}       # {chat_id: {"file_id": "...", "caption": "...", "timestamp": float}}
WEBSITE_PREVIEWS = {}      # {site_id: {"html": "...", "info": "...", "created_at": "..."}}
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


def load_safe_font(font_path, size):
    """ফন্ট না থাকলে বা RAQM না থাকলেও যেন ক্র্যাশ না করে"""
    if not os.path.exists(font_path):
        ensure_bangla_fonts()
    if os.path.exists(font_path):
        try:
            return ImageFont.truetype(font_path, size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            try:
                return ImageFont.truetype(font_path, size)
            except Exception:
                pass
    return ImageFont.load_default()


ensure_bangla_fonts()


def is_authorized_user(chat_id):
    if not ADMIN_CHAT_ID:
        return True
    return str(chat_id) == str(ADMIN_CHAT_ID).strip()


# ==========================================
# স্মার্ট মাল্টি-সার্ভার লোড ব্যালেন্সার
# ==========================================
def get_server_metrics():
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
# Facebook (Photo + 1:1 Reel/Video আলাদা ক্যাপশনে) ও YouTube অটো-পাবলিশিং ইঞ্জিন
# ==========================================
def publish_facebook_photo(photo_path, caption=""):
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return False, "Facebook টোকেন (FB_PAGE_ID বা FB_PAGE_ACCESS_TOKEN) সেট করা হয়নি।"
    if not photo_path or not os.path.exists(photo_path):
        return False, "ছবির ফাইল পাওয়া যায়নি।"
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
            return True, f"ছবি পাবলিশ হয়েছে (ID: {res.get('post_id') or res.get('id')})"
        err_msg = res.get("error", {}).get("message", str(res))
        return False, f"ছবি পোস্ট এরর: {err_msg}"
    except Exception as e:
        return False, f"ছবি আপলোড ত্রুটি: {e}"


def publish_facebook_reel_or_video(video_path, caption="", as_reel=True):
    """প্রথমে Reels API দিয়ে চেষ্টা করে; ১:১ রেশিও রিজেক্ট করলে সাধারণ ১:১ ভিডিও হিসেবে পাবলিশ করে"""
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return False, "Facebook টোকেন (FB_PAGE_ID বা FB_PAGE_ACCESS_TOKEN) সেট করা হয়নি।"
    if not video_path or not os.path.exists(video_path):
        return False, "ভিডিও ফাইল পাওয়া যায়নি।"

    if as_reel:
        try:
            start_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/video_reels"
            start_res = HTTP.post(
                start_url,
                data={"upload_phase": "start", "access_token": FB_PAGE_ACCESS_TOKEN},
                timeout=(15, 30)
            ).json()

            if "video_id" in start_res and "upload_url" in start_res:
                video_id = start_res["video_id"]
                upload_url = start_res["upload_url"]
                file_size = os.path.getsize(video_path)

                with open(video_path, "rb") as vf:
                    up_res = HTTP.post(
                        upload_url,
                        headers={
                            "Authorization": f"OAuth {FB_PAGE_ACCESS_TOKEN}",
                            "offset": "0",
                            "file_size": str(file_size)
                        },
                        data=vf,
                        timeout=(30, 180)
                    ).json()

                if up_res.get("success") or "h" in up_res:
                    fin_res = HTTP.post(
                        start_url,
                        data={
                            "upload_phase": "finish",
                            "video_id": video_id,
                            "video_state": "PUBLISHED",
                            "description": caption,
                            "access_token": FB_PAGE_ACCESS_TOKEN
                        },
                        timeout=(15, 45)
                    ).json()
                    if fin_res.get("success") or "post_id" in fin_res:
                        return True, f"Facebook Reel (1:1) পাবলিশ হয়েছে (ID: {video_id})"
        except Exception as re_err:
            print(f"Reels API fallback হচ্ছে সাধারণ ভিডিওতে: {re_err}")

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
            return True, f"Facebook ভিডিও (1:1) পাবলিশ হয়েছে (ID: {res['id']})"
        err_msg = res.get("error", {}).get("message", str(res))
        return False, f"ভিডিও পোস্ট এরর: {err_msg}"
    except Exception as e:
        return False, f"ভিডিও আপলোড ত্রুটি: {e}"


def publish_to_facebook(photo_path=None, video_path=None, photo_caption="", reel_caption="", caption=""):
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return False, "Facebook টোকেন (FB_PAGE_ID বা FB_PAGE_ACCESS_TOKEN) এখনো Environment Variable-এ সেট করা হয়নি।"

    results = []
    any_ok = False
    any_fail = False

    if photo_path and os.path.exists(photo_path):
        ok, msg = publish_facebook_photo(photo_path, photo_caption or caption)
        results.append(msg)
        any_ok = any_ok or ok
        any_fail = any_fail or (not ok)

    if video_path and os.path.exists(video_path):
        ok, msg = publish_facebook_reel_or_video(video_path, reel_caption or caption, as_reel=True)
        results.append(msg)
        any_ok = any_ok or ok
        any_fail = any_fail or (not ok)

    if not results:
        return False, "কোনো মিডিয়া ফাইল পাওয়া যায়নি।"

    return (any_ok and not any_fail), " | ".join(results)


def post_saved_photo_to_facebook(chat_id, file_id, instruction=""):
    """আগে পাঠানো যেকোনো ছবি সরাসরি ক্যাপশন লিখে Facebook পেজে পোস্ট করে"""
    ts = int(time.time())
    local_photo = f"direct_fb_photo_{ts}.jpg"
    try:
        send_telegram_message(chat_id, "⏳ ছবিটি দেখে ক্যাপশন তৈরি করে সরাসরি Facebook পেজে পোস্ট করা হচ্ছে...")
        img_bytes = download_telegram_file(file_id, local_photo)
        b64_img = base64.b64encode(img_bytes).decode("utf-8")

        rules_str = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "কোনো বিশেষ নিয়ম নেই।"
        cap_prompt = (
            f"এই ছবিটি দেখো। ইউজারের নির্দেশনা: '{instruction or 'উপযুক্ত ক্যাপশন দিয়ে পোস্ট করো'}'।\n"
            f"পেজের শেখানো নিয়মাবলি: {rules_str}\n"
            "এই ছবির সাথে মিল রেখে একটি আকর্ষণীয় Facebook পোস্টের ক্যাপশন ও প্রাসঙ্গিক হ্যাশট্যাগ লিখে দাও। শুধুমাত্র ক্যাপশনটি দেবে, কোনো অতিরিক্ত ভূমিকা নয়।"
        )
        try:
            contents = [{"parts": [{"text": cap_prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}}]}]
            generated_caption = call_gemini(contents, fast_mode=True)
        except Exception:
            generated_caption = instruction or "নতুন আপডেট! #update"

        fb_ok, fb_msg = publish_facebook_photo(local_photo, generated_caption)
        icon = "✅" if fb_ok else "❌"
        send_telegram_message(
            chat_id,
            f"{icon} Facebook পোস্ট রিপোর্ট: {fb_msg}\n\n"
            f"📝 ব্যবহৃত ক্যাপশন:\n{generated_caption}"
        )
    except Exception as e:
        send_telegram_message(chat_id, f"❌ ছবিটি Facebook-এ পোস্ট করতে সমস্যা হয়েছে: {e}")
    finally:
        free_memory_and_files(local_photo)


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
        return False, "YouTube টোকেন (YOUTUBE_CLIENT_ID / SECRET / REFRESH_TOKEN) এখনো সেট করা হয়নি।"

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


def publish_approved_draft(chat_id, draft_id, target="all"):
    draft = PENDING_DRAFTS.get(draft_id)
    if not draft:
        send_telegram_message(chat_id, "এই ড্রাফটটির মেয়াদ শেষ হয়ে গেছে বা কোনো পেন্ডিং ড্রাফট নেই।")
        return

    pkg = draft["package"]
    fb_photo_id = draft.get("fb_photo_file_id")
    fb_video_id = draft.get("fb_video_file_id")
    yt_video_id = draft.get("yt_video_file_id") or fb_video_id
    yt_thumb_id = draft.get("yt_thumb_file_id")

    use_fb = target in ("all", "facebook", "fb_photo", "fb_reel") and bool(FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN)
    use_yt = target in ("all", "youtube") and bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN)

    ts = int(time.time())
    local_fb_photo = f"pub_fb_photo_{ts}.png" if (use_fb and target in ("all", "facebook", "fb_photo") and fb_photo_id) else None
    local_fb_video = f"pub_fb_video_{ts}.mp4" if (use_fb and target in ("all", "facebook", "fb_reel") and fb_video_id) else None
    local_yt_video = f"pub_yt_video_{ts}.mp4" if (use_yt and yt_video_id) else None
    local_yt_thumb = f"pub_yt_thumb_{ts}.png" if (use_yt and yt_thumb_id) else None

    try:
        send_telegram_message(chat_id, "🚀 আপনার অনুমোদিত কনটেন্ট নির্ধারিত প্ল্যাটফর্মে পাবলিশ করা হচ্ছে...")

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
        if target in ("all", "facebook", "fb_photo", "fb_reel"):
            fb_photo_cap = pkg.get("fb_photo_caption") or pkg.get("fb_caption", "")
            fb_reel_cap = pkg.get("fb_reel_caption") or pkg.get("fb_caption", "")
            fb_ok, fb_msg = publish_to_facebook(
                photo_path=local_fb_photo,
                video_path=local_fb_video,
                photo_caption=fb_photo_cap,
                reel_caption=fb_reel_cap
            )
            icon = "✅" if fb_ok else "❌"
            report_lines.append(f"{icon} Facebook: {fb_msg}")

        if target in ("all", "youtube"):
            yt_ok, yt_msg = publish_to_youtube(
                local_yt_video,
                pkg.get("yt_title", "New Video"),
                pkg.get("yt_description", ""),
                local_yt_thumb
            )
            icon = "✅" if yt_ok else "❌"
            report_lines.append(f"{icon} YouTube: {yt_msg}")

        if target == "all":
            PENDING_DRAFTS.pop(draft_id, None)

        send_telegram_message(chat_id, "পাবলিশিং রিপোর্ট:\n\n" + "\n\n".join(report_lines))
    except Exception as e:
        send_telegram_message(chat_id, f"পাবলিশ করতে গিয়ে সমস্যা হয়েছে: {e}")
    finally:
        free_memory_and_files(local_fb_photo, local_fb_video, local_yt_video, local_yt_thumb)
# ==========================================
# ৩-স্তরের AI ইঞ্জিন (Gemini + Search Grounding + OpenRouter + Free AI)
# ==========================================
def refresh_gemini_models_cache():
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
        preferred = [m for m in candidates if "flash" in m] + [m for m in candidates if "flash" not in m]
        fast_and_free = []
        for model_name in preferred[:6]:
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
        elif preferred:
            DYNAMIC_MODEL_CACHE["models"] = preferred[:4]
            DYNAMIC_MODEL_CACHE["last_updated"] = time.time()
    except Exception as e:
        print(f"মডেল ডিসকভারি ত্রুটি: {e}")
    finally:
        MODEL_CACHE_LOCK.release()

    return DYNAMIC_MODEL_CACHE["models"]


def get_available_gemini_models():
    if DYNAMIC_MODEL_CACHE["models"]:
        return DYNAMIC_MODEL_CACHE["models"]
    return ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]


def background_model_cache_loop():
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


def call_gemini(contents, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট ও সোশ্যাল মিডিয়া ম্যানেজার। সবসময় নির্ভুল ও পরিচ্ছন্ন বাংলায় উত্তর দেবে।", fast_mode=True, enable_web_search=False):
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
                if enable_web_search:
                    data["tools"] = [{"google_search": {}}]

                res = HTTP.post(url, json=data, timeout=(15, 180))

                if res.status_code == 400 and enable_web_search and "tools" in data:
                    del data["tools"]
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


def safe_parse_json(raw_text, default=None):
    if not raw_text:
        return default
    cleaned = re.sub(r"```(?:json)?", "", raw_text).replace("```", "").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return default
    try:
        return json.loads(match.group(0))
    except Exception:
        return default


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


def analyze_user_intent(user_text, chat_id=None):
    learned_rules = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "কোনো নিয়ম নেই"
    current_schedule = f"{BOT_MEMORY.get('post_time')} BD Time ({BOT_MEMORY.get('timezone_note')})"
    has_draft = bool(PENDING_DRAFTS)
    has_last_photo = bool(chat_id and chat_id in LAST_USER_PHOTO)

    router_prompt = (
        "তুমি একটি স্মার্ট AI এজেন্টের ব্রেইন (Intent Router)। ইউজারের মেসেজটি পড়ে বুঝে নাও সে কী করতে বলছে এবং নিচের JSON ফরম্যাটে উত্তর দাও:\n\n"
        f"বর্তমান সেভ করা নিয়মাবলি: {learned_rules}\n"
        f"বর্তমান নির্ধারিত পোস্টের সময়: {current_schedule}\n"
        f"অনুমোদনের অপেক্ষায় দৈনিক ড্রাফট আছে কি না: {'হ্যাঁ' if has_draft else 'না'}\n"
        f"ইউজার সম্প্রতি কোনো ছবি পাঠিয়েছেন কি না: {'হ্যাঁ' if has_last_photo else 'না'}\n"
        f"ইউজারের নতুন মেসেজ: \"{user_text}\"\n\n"
        "সম্ভাব্য action গুলো হলো:\n"
        "1. 'publish_last_photo' — ইউজার যদি সম্প্রতি পাঠানো ছবিটি পোস্ট/পাবলিশ করতে বলে (যেমন: 'এটা পোস্ট করো', 'পোস্ট করে দাও', 'ফেসবুকে দাও')।\n"
        "2. 'publish_pending' — ইউজার যদি আগে তৈরি করা দৈনিক কনটেন্ট প্যাকেজটি (YouTube/FB ছবি/রিলস) পোস্ট করতে বলে।\n"
        "3. 'set_schedule' — পোস্ট বা কনটেন্ট তৈরির সময় নির্ধারণ বা পরিবর্তন করতে বললে।\n"
        "4. 'teach_rule' — ভবিষ্যতের জন্য কোনো স্থায়ী নিয়ম, টার্গেট অডিয়েন্স, বিষয় বা নির্দেশনা মনে রাখতে বললে।\n"
        "5. 'generate_now' — এখনই ইউটিউব/ফেসবুকের দৈনিক কনটেন্ট প্যাকেজ তৈরি করতে বললে।\n"
        "6. 'create_preview_card' — ইউজার যদি স্পষ্টভাবে 'প্রিভিউ কার্ড' বানাতে বলে।\n"
        "7. 'create_image' — আলাদাভাবে কোনো ছবি বানাতে বললে।\n"
        "8. 'create_video' — আলাদাভাবে কোনো ভিডিও বা রিলস/শর্টস বানাতে বললে (Facebook রিলসের ডিফল্ট রেশিও 1:1)।\n"
        "9. 'create_website' — কোনো স্থান, প্রতিষ্ঠান বা ব্যবসার জন্য ওয়েবসাইট বানাতে বললে।\n"
        "10. 'show_status' — বট কী কী নিয়ম শিখেছে, কোন সার্ভার চলছে বা ফেসবুক/ইউটিউব কানেক্টেড আছে কি না জানতে চাইলে।\n"
        "11. 'general_task' — ওপরেরগুলো ছাড়া অন্য যেকোনো নতুন কাজ, প্রশ্ন বা সাধারণ কথাবার্তা।\n\n"
        "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
        "{\n"
        '  "action": "উপরের ১১টির যেকোনো একটি",\n'
        '  "publish_target": "all, facebook, youtube, fb_photo অথবা fb_reel",\n'
        '  "aspect_ratio": "1:1, 16:9 অথবা 9:16 (উল্লেখ না থাকলে ও রিলসের ক্ষেত্রে 1:1, ইউটিউবের ক্ষেত্রে 16:9)",\n'
        '  "tz_iana": "IANA টাইমজোন যেমন America/New_York, Asia/Dhaka ইত্যাদি",\n'
        '  "hour_24": 9,\n'
        '  "minute": 0,\n'
        '  "human_time_label": "যেমন: আমেরিকার সময় সকাল ৯:০০ AM",\n'
        '  "clean_payload": "কাজের মূল বিষয়বস্তু বা নির্দেশনা"\n'
        "}"
    )

    raw = call_gemini([{"parts": [{"text": router_prompt}]}], fast_mode=True)
    parsed = safe_parse_json(raw)
    if parsed:
        return parsed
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
            json={"chat_id": STORAGE_CHANNEL_ID, payload_key: file_id, "caption": f"🗄 [ARCHIVE] {caption}"},
            timeout=(10, 25)
        )
    except Exception as e:
        print(f"ফাইল আর্কাইভ ত্রুটি: {e}")


# ==========================================
# ইউনিভার্সাল মিডিয়া জেনারেটর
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
        draw_ov.rectangle([(0, int(H * 0.56)), (W, H)], fill=(10, 10, 15, 200))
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

    font_size = 56 if is_youtube else 48
    font = load_safe_font(FONT_PATH, font_size)

    wrap_width = 22 if is_youtube else 26
    wrapped_title = textwrap.fill(title_text, width=wrap_width)
    text_x = 60
    text_y = (H // 2) - 90 if is_youtube else int(H * 0.62)

    draw.multiline_text((text_x, text_y), wrapped_title, font=font, fill="#FFFFFF", spacing=14)
    final_img.save(output_path, format="PNG", optimize=True)
    final_img.close()
    gc.collect()
    return output_path


def generate_video_by_aspect(prompt, aspect_ratio="1:1", title_text="", use_main_photo=True, video_path="output_video.mp4"):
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
        fb_reel = f"fb_reel_{ts}.mp4"
        main_photo_local = f"main_photo_{ts}.jpg"

        try:
            send_telegram_message(target_chat_id, "⏳ আপনার শেখানো নিয়ম অনুযায়ী YouTube ভিডিও (১৬:৯), Facebook ছবি (১:১) ও Facebook রিলস (১:১) আলাদা ক্যাপশনসহ তৈরি হচ্ছে...")

            rules_str = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "সাধারণ তথ্যমূলক ও আকর্ষণীয় কন্টেন্ট"
            topic_hint = f"আজকের বিশেষ বিষয়: {custom_topic}" if custom_topic else "আগের কনটেন্টের চেয়ে সম্পূর্ণ নতুন ও ইউনিক একটি টপিক বেছে নাও।"

            plan_prompt = (
                f"ইউজারের শেখানো নিয়ম ও টার্গেট অডিয়েন্স:\n{rules_str}\n"
                f"{topic_hint}\n\n"
                "এই নিয়ম অনুযায়ী নিচের JSON ফরম্যাটে একটি পূর্ণাঙ্গ সোশ্যাল মিডিয়া প্যাকেজ তৈরি করো (ফেসবুক ছবির ক্যাপশন ও ফেসবুক রিলসের ক্যাপশন অবশ্যই আলাদা হবে):\n"
                "{\n"
                '  "yt_title": "ইউটিউব ভিডিওর আকর্ষণীয় টাইটেল",\n'
                '  "yt_description": "ইউটিউবের বিস্তারিত SEO ডেসক্রিপশন ও হ্যাশট্যাগ",\n'
                '  "yt_thumb_text": "থাম্বনেইলের ওপর বসানোর ছোট ৩-৫ শব্দের লেখা",\n'
                '  "yt_bg_prompt": "ইউটিউব থাম্বনেইলের ব্যাকগ্রাউন্ডের জন্য ইংরেজি ইমেজ প্রম্পট (কোনো টেক্সট ছাড়া)",\n'
                '  "fb_photo_caption": "ফেসবুকের ১:১ ছবির জন্য আলাদা আকর্ষণীয় ক্যাপশন ও হ্যাশট্যাগ",\n'
                '  "fb_reel_caption": "ফেসবুকের ১:১ রিলসের জন্য আলাদা আকর্ষণীয় ক্যাপশন ও হ্যাশট্যাগ",\n'
                '  "fb_visual_title": "ফেসবুকের ছবি ও রিলসের ওপর বসানোর সংক্ষিপ্ত শিরোনাম",\n'
                '  "fb_bg_prompt": "ফেসবুকের ছবি ও রিলসের ব্যাকগ্রাউন্ডের জন্য ইংরেজি ইমেজ প্রম্পট (কোনো টেক্সট ছাড়া)"\n'
                "}"
            )

            raw_plan = call_gemini([{"parts": [{"text": plan_prompt}]}], fast_mode=True)
            pkg = safe_parse_json(raw_plan)
            if not pkg:
                send_telegram_message(target_chat_id, "কনটেন্ট প্ল্যান তৈরি করতে সমস্যা হয়েছে, আবার চেষ্টা করুন।")
                return

            has_main = False
            if BOT_MEMORY.get("main_photo_file_id"):
                try:
                    download_telegram_file(BOT_MEMORY["main_photo_file_id"], main_photo_local)
                    has_main = True
                except Exception:
                    has_main = False

            # YouTube (16:9)
            yt_format = BOT_MEMORY.get("yt_default_format", "16:9")
            generate_image_by_size(pkg["yt_bg_prompt"], 1280, 720, yt_raw)
            compose_with_main_photo(yt_raw, main_photo_local if has_main else None, pkg["yt_thumb_text"], yt_thumb, is_youtube=True)
            free_memory_and_files(yt_raw)
            generate_video_by_aspect(pkg["yt_bg_prompt"], yt_format, pkg["yt_thumb_text"], use_main_photo=True, video_path=yt_video)

            # Facebook Photo (1:1)
            generate_image_by_size(pkg["fb_bg_prompt"], 1080, 1080, fb_raw)
            compose_with_main_photo(fb_raw, main_photo_local if has_main else None, pkg["fb_visual_title"], fb_photo, is_youtube=False)
            free_memory_and_files(fb_raw, main_photo_local)

            # Facebook Reel (1:1)
            fb_reel_ratio = BOT_MEMORY.get("fb_reel_format", "1:1")
            generate_video_by_aspect(pkg["fb_bg_prompt"], fb_reel_ratio, pkg["fb_visual_title"], use_main_photo=True, video_path=fb_reel)

            yt_preview_text = (
                f"🎬 YouTube কনটেন্ট প্রিভিউ ({yt_format})\n\n"
                f"টাইটেল: {pkg['yt_title']}\n\n"
                f"ডেসক্রিপশন:\n{pkg['yt_description'][:750]}"
            )
            yt_res = send_telegram_photo(target_chat_id, yt_thumb, caption=yt_preview_text)
            yt_thumb_file_id = yt_res["result"]["photo"][-1]["file_id"] if yt_res and yt_res.get("ok") else None

            yt_vid_res = send_telegram_video(target_chat_id, yt_video, caption=f"YouTube ভিডিও প্রিভিউ ({yt_format})")
            yt_video_file_id = yt_vid_res["result"]["video"]["file_id"] if yt_vid_res and yt_vid_res.get("ok") else None

            fb_photo_caption = pkg.get("fb_photo_caption") or pkg.get("fb_caption", "")
            fb_photo_res = send_telegram_photo(target_chat_id, fb_photo, caption=f"🖼 Facebook ১:১ ছবি প্রিভিউ\n\n{fb_photo_caption[:800]}")
            fb_photo_file_id = fb_photo_res["result"]["photo"][-1]["file_id"] if fb_photo_res and fb_photo_res.get("ok") else None

            fb_reel_caption = pkg.get("fb_reel_caption") or pkg.get("fb_caption", "")
            fb_vid_res = send_telegram_video(target_chat_id, fb_reel, caption=f"📱 Facebook {fb_reel_ratio} রিলস প্রিভিউ\n\n{fb_reel_caption[:800]}")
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
                    [{"text": "✅ সবগুলোতে পাবলিশ করো", "callback_data": f"approve_all_{draft_id}"}],
                    [
                        {"text": "📘 FB ছবি", "callback_data": f"approve_fbphoto_{draft_id}"},
                        {"text": "📱 FB রিলস", "callback_data": f"approve_fbreel_{draft_id}"},
                        {"text": "🎬 YouTube", "callback_data": f"approve_yt_{draft_id}"}
                    ],
                    [{"text": "❌ Reject (নতুন করে বানাও)", "callback_data": f"reject_{draft_id}"}]
                ]
            }
            HTTP.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={
                    "chat_id": target_chat_id,
                    "text": "উপরের YouTube ভিডিও, Facebook ছবি ও Facebook রিলস (1:1) যাচাই করুন। পাবলিশ করতে নিচের বাটন চাপুন:",
                    "reply_markup": keyboard
                },
                timeout=(10, 20)
            )
        except Exception as e:
            send_telegram_message(target_chat_id, f"কনটেন্ট প্যাকেজ তৈরি করতে সমস্যা হয়েছে: {str(e)}")
        finally:
            free_memory_and_files(yt_raw, yt_thumb, yt_video, fb_raw, fb_photo, fb_reel, main_photo_local)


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
# প্রিভিউ কার্ড (শুধু চাইলে বানাবে), PDF ও ওয়েবসাইট
# ==========================================
def create_bangla_preview_card(sample_image_bytes, user_instruction, output_path="preview_card_1x1.png"):
    ts = int(time.time())
    bg_path = f"temp_card_bg_{ts}.png"
    default_design = {
        "bg_prompt": "modern minimal aesthetic card background, soft gradient lighting",
        "title": "নতুন প্রিভিউ কার্ড",
        "body": user_instruction or "আকর্ষণীয় বাংলা কনটেন্ট",
        "text_color": "#FFFFFF",
        "overlay_color": "#111111"
    }
    try:
        design_data = default_design
        if sample_image_bytes:
            try:
                b64_sample = base64.b64encode(sample_image_bytes).decode("utf-8")
                analysis_prompt = (
                    f"এই ছবিটি একটি প্রিভিউ কার্ডের স্যাম্পল। ইউজারের নির্দেশনা: '{user_instruction}'।\n"
                    "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
                    '{"bg_prompt": "english prompt without text", "title": "ছোট বাংলা শিরোনাম", "body": "সংক্ষিপ্ত বাংলা লেখা", "text_color": "#FFFFFF", "overlay_color": "#000000"}'
                )
                contents = [{"parts": [{"text": analysis_prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64_sample}}]}]
                raw_reply = call_gemini(contents, fast_mode=True)
                parsed = safe_parse_json(raw_reply)
                if parsed and "bg_prompt" in parsed:
                    design_data = parsed
            except Exception as ai_err:
                print(f"প্রিভিউ কার্ড AI বিশ্লেষণ ফলব্যাক: {ai_err}")

        generate_clean_bg_image(design_data["bg_prompt"], bg_path)
        img = Image.open(bg_path).convert("RGBA")
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw_ov = ImageDraw.Draw(overlay)
        ov_hex = str(design_data.get("overlay_color", "#000000")).lstrip("#")
        if len(ov_hex) != 6:
            ov_hex = "000000"
        r, g, b = tuple(int(ov_hex[i:i+2], 16) for i in (0, 2, 4))
        draw_ov.rounded_rectangle([(80, 140), (1000, 940)], radius=35, fill=(r, g, b, 195))
        img = Image.alpha_composite(img, overlay).convert("RGB")
        overlay.close()

        draw = ImageDraw.Draw(img)
        title_font = load_safe_font(FONT_PATH, 54)
        body_font = load_safe_font(FONT_REGULAR_PATH, 38)

        text_color = design_data.get("text_color", "#FFFFFF")
        draw.multiline_text((130, 200), textwrap.fill(str(design_data.get("title", "")), width=24), font=title_font, fill=text_color, spacing=14)
        draw.multiline_text((130, 380), textwrap.fill(str(design_data.get("body", "")), width=34), font=body_font, fill=text_color, spacing=16)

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
        for b in page.get("dict").get("blocks", []) if hasattr(page, "dict") else page.get_text("dict").get("blocks", []):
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
        pdf_data = safe_parse_json(raw) or {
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


def generate_verified_website_package(business_info, site_id=None):
    if not site_id:
        site_id = f"site_{int(time.time())}"

    research_prompt = (
        f"বাংলাদেশ বা উল্লিখিত স্থানের নিচের প্রতিষ্ঠান/ব্যবসা সম্পর্কে ইন্টারনেট থেকে বাস্তব ও সঠিক তথ্য খুঁজে দাও:\n"
        f"বিষয়: {business_info}\n\n"
        "যা যা খুঁজবে: পূর্ণ নাম, অবস্থান/ঠিকানা, সেবা বা পণ্য, যোগাযোগ নম্বর/ইমেইল (পাওয়া গেলে), এবং সময়সূচি। "
        "যদি কোনো তথ্য না পাওয়া যায়, বানিয়ে লিখবে না—সেটি 'তথ্য উল্লেখ নেই' বলে জানিয়ে দেবে।"
    )
    researched_info = call_gemini(
        [{"parts": [{"text": research_prompt}]}],
        system_instruction="তুমি একজন ওয়েব রিসার্চার। বাস্তব তথ্যের ওপর ভিত্তি করে সংক্ষিপ্ত সারসংক্ষেপ দাও।",
        enable_web_search=True
    )

    draft_prompt = (
        f"নিচের তথ্য অনুযায়ী একটি আধুনিক, প্রফেশনাল ও মোবাইল-রেসপন্সিভ সিঙ্গেল-ফাইল HTML/CSS/JS ওয়েবসাইট তৈরি করো:\n\n"
        f"ইউজারের নির্দেশনা: {business_info}\n"
        f"সংগৃহীত তথ্য:\n{researched_info}\n\n"
        "শর্তাবলি:\n"
        "১. Google Fonts থেকে 'Hind Siliguri' ও 'Inter' ফন্ট যুক্ত করবে।\n"
        "২. Hero সেকশন, About, Services/Products, Contact ও Footer রাখবে।\n"
        "৩. ইনলাইন CSS ও হালকা JS রাখবে যেন শুধু index.html ফাইলটি যেকোনো হোস্টিংয়ে আপলোড করলেই চলে।\n"
        "শুধুমাত্র পূর্ণাঙ্গ HTML কোড দাও।"
    )
    html_code = clean_html_code(call_gemini([{"parts": [{"text": draft_prompt}]}], fast_mode=True))

    review_prompt = (
        "নিচের HTML ওয়েবসাইট কোডে কোনো ভাঙা ট্যাগ, CSS রেসপন্সিভ বাগ বা অসম্পূর্ণ অংশ থাকলে ঠিক করে পূর্ণাঙ্গ HTML কোড দাও:\n\n"
        f"{html_code}"
    )
    html_code = clean_html_code(call_gemini([{"parts": [{"text": review_prompt}]}], fast_mode=True))

    if len(WEBSITE_PREVIEWS) >= 15:
        oldest_key = next(iter(WEBSITE_PREVIEWS))
        WEBSITE_PREVIEWS.pop(oldest_key, None)
    WEBSITE_PREVIEWS[site_id] = {
        "html": html_code,
        "info": business_info,
        "created_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M %p")
    }

    zip_path = f"{site_id}_client_package.zip"
    deploy_guide = (
        f"# ওয়েবসাইট ডেলিভারি ও হোস্টিং গাইড\n\n"
        f"প্রজেক্ট: {business_info}\n\n"
        "## প্যাকেজে যা আছে:\n"
        "- index.html — মূল ওয়েবসাইট\n"
        "- netlify.toml — Netlify-তে ১ ক্লিকে হোস্ট করার কনফিগারেশন\n"
        "- CLIENT_HANDOFF_GUIDE.txt — ক্লায়েন্টকে হস্তান্তরের এই গাইড\n\n"
        "## লাইভ করার সহজ উপায়:\n"
        "1. Netlify Drop: https://app.netlify.com/drop এ গিয়ে ফোল্ডারটি ড্র্যাগ-এন্ড-ড্রপ করলেই লাইভ লিংক পাবেন।\n"
        "2. Vercel / GitHub Pages: index.html আপলোড করে Deploy করুন।\n"
        "3. cPanel / Shared Hosting: public_html ফোল্ডারে index.html আপলোড করুন।\n"
    )
    netlify_toml = '[[redirects]]\n  from = "/*"\n  to = "/index.html"\n  status = 200\n'

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.html", html_code.encode("utf-8"))
        zf.writestr("netlify.toml", netlify_toml.encode("utf-8"))
        zf.writestr("CLIENT_HANDOFF_GUIDE.txt", deploy_guide.encode("utf-8"))

    preview_url = f"{SELF_URL.rstrip('/')}/preview/{site_id}" if SELF_URL else None
    return zip_path, preview_url, researched_info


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


def send_telegram_message(chat_id, text, reply_markup=None):
    if not chat_id or not TELEGRAM_TOKEN:
        return
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        payload = {"chat_id": chat_id, "text": chunk}
        if reply_markup and i + 4000 >= len(text):
            payload["reply_markup"] = reply_markup
        HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json=payload,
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
        intent = analyze_user_intent(user_text, chat_id=chat_id)
        action = intent.get("action", "general_task")
        payload = intent.get("clean_payload", user_text)
        aspect_ratio = intent.get("aspect_ratio", "1:1")

        lower_text = user_text.lower()
        if any(w in lower_text for w in ["পোস্ট করো", "পোস্ট করে দাও", "post it", "post koro", "পাবলিশ করো"]):
            last_photo = LAST_USER_PHOTO.get(chat_id)
            if last_photo and (not PENDING_DRAFTS or last_photo["timestamp"] >= max(float(k) for k in PENDING_DRAFTS.keys())):
                post_saved_photo_to_facebook(chat_id, last_photo["file_id"], user_text)
                return

        if action == "publish_last_photo":
            last_photo = LAST_USER_PHOTO.get(chat_id)
            if not last_photo:
                send_telegram_message(chat_id, "পোস্ট করার জন্য সম্প্রতি কোনো ছবি পাওয়া যায়নি। আগে ছবিটি পাঠান।")
                return
            post_saved_photo_to_facebook(chat_id, last_photo["file_id"], payload or user_text)

        elif action == "publish_pending":
            if not PENDING_DRAFTS:
                last_photo = LAST_USER_PHOTO.get(chat_id)
                if last_photo:
                    post_saved_photo_to_facebook(chat_id, last_photo["file_id"], payload or user_text)
                    return
                send_telegram_message(chat_id, "এই মুহূর্তে পাবলিশ করার মতো কোনো পেন্ডিং ড্রাফট নেই। আগে ছবি পাঠান অথবা বলুন 'এখনই কনটেন্ট বানাও'।")
                return
            latest_draft_id = sorted(PENDING_DRAFTS.keys())[-1]
            target = intent.get("publish_target", "all")
            publish_approved_draft(chat_id, latest_draft_id, target=target)

        elif action == "create_preview_card":
            last_photo = LAST_USER_PHOTO.get(chat_id)
            if not last_photo:
                send_telegram_message(chat_id, "প্রিভিউ কার্ড বানাতে চাইলে আগে একটি স্যাম্পল ছবি পাঠান।")
                return
            ts = int(time.time())
            local_sample = f"sample_card_{ts}.jpg"
            out_card = f"preview_card_{ts}.png"
            with HEAVY_TASK_LOCK:
                try:
                    send_telegram_message(chat_id, "🎨 আপনার নির্দেশ অনুযায়ী বাংলা প্রিভিউ কার্ড তৈরি হচ্ছে...")
                    img_bytes = download_telegram_file(last_photo["file_id"], local_sample)
                    create_bangla_preview_card(img_bytes, payload, out_card)
                    send_telegram_photo(chat_id, out_card, caption="বাংলা প্রিভিউ কার্ড (1:1)")
                finally:
                    free_memory_and_files(local_sample, out_card)

        elif action == "set_schedule":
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
                f"⏰ বুঝেছি! {label} অনুযায়ী আমি সময় সেট করে নিয়েছি।\n"
                f"এখন থেকে প্রতিদিন বাংলাদেশ সময় {bd_time_str}-এ আপনার কাছে কনটেন্ট তৈরি হয়ে কনফার্মেশন আসবে।"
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
                        send_telegram_message(chat_id, f"{aspect_ratio} ওয়াটারমার্ক-মুক্ত ভিডিও/রিলস তৈরি হচ্ছে...")
                        generate_video_by_aspect(payload, aspect_ratio, video_path=vid_file)
                        send_telegram_video(chat_id, vid_file, caption=f"{aspect_ratio} ভিডিও")
                    finally:
                        free_memory_and_files(vid_file)

        elif action == "create_website":
            zip_file = None
            try:
                send_telegram_message(chat_id, "🌐 ইন্টারনেট থেকে তথ্য খুঁজে ওয়েবসাইট, লাইভ প্রিভিউ ও ক্লায়েন্ট হ্যান্ডওভার ZIP প্যাকেজ তৈরি হচ্ছে...")
                zip_file, preview_url, researched = generate_verified_website_package(payload)
                preview_line = f"🔗 লাইভ প্রিভিউ দেখতে ক্লিক করুন:\n{preview_url}\n\n" if preview_url else "ℹ️ সার্ভারে APP_URL সেট করা থাকলে এখানে লাইভ প্রিভিউ লিংকও পাবেন।\n\n"
                send_telegram_document(
                    chat_id,
                    zip_file,
                    caption=f"✅ ওয়েবসাইট ও ক্লায়েন্ট হ্যান্ডওভার প্যাকেজ প্রস্তুত!\n\n{preview_line}ভেতরে আছে: index.html, netlify.toml ও CLIENT_HANDOFF_GUIDE.txt"
                )
            finally:
                free_memory_and_files(zip_file)

        elif action == "show_status":
            t_bd = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)
            t_note = BOT_MEMORY.get("timezone_note", "Bangladesh Time")
            rules_txt = "\n".join([f"{i+1}. {r}" for i, r in enumerate(BOT_MEMORY["instructions"])]) if BOT_MEMORY["instructions"] else "কোনো বিশেষ নিয়ম এখনো সেভ নেই।"
            has_photo = "হ্যাঁ (সেভ করা আছে)" if BOT_MEMORY.get("main_photo_file_id") else "না (এখনো দেওয়া হয়নি)"
            metrics = get_server_metrics()
            active_models = DYNAMIC_MODEL_CACHE["models"][:3] if DYNAMIC_MODEL_CACHE["models"] else ["Auto-Discovering..."]
            fb_status = "✅ চালু (Direct Graph API)" if (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN) else "⏳ টোকেন বাকি"
            yt_status = "✅ চালু" if (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN) else "⏳ টোকেন বাকি"

            send_telegram_message(
                chat_id,
                f"📊 বর্তমান বট ও সার্ভার স্ট্যাটাস:\n\n"
                f"🖥 সক্রিয় সার্ভার: {SERVER_NAME} ({SERVER_ROLE})\n"
                f"🧠 ফ্রি র‍্যাম: ~{metrics['free_ram_mb']} MB | ডিস্ক: ~{metrics['free_disk_mb']} MB\n"
                f"🤖 অটো-মডেল: {', '.join(active_models)}\n"
                f"📘 Facebook পেজ: {fb_status} (রিলস রেশিও: 1:1)\n"
                f"🎬 YouTube চ্যানেল: {yt_status}\n"
                f"🟢 চালু হয়েছে: {START_TIME} (BD)\n"
                f"⏰ শিডিউল: প্রতিদিন বাংলাদেশ সময় {t_bd} ({t_note})\n"
                f"🖼 পেজের মেইন ছবি: {has_photo}\n"
                f"📝 পেন্ডিং ড্রাফট: {len(PENDING_DRAFTS)} টি\n\n"
                f"📚 শেখানো নিয়মাবলি:\n{rules_txt}"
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
    send_telegram_message(chat_id, "🎙 আপনার ভয়েস মেসেজটি শুনছি...")
    try:
        voice_bytes = download_telegram_file(voice_id, local_voice)
        spoken_text = transcribe_telegram_voice(voice_bytes)
        send_telegram_message(chat_id, f"🗣 আপনি বলেছেন: \"{spoken_text}\"")
        process_natural_command(chat_id, spoken_text)
    except Exception as e:
        send_telegram_message(chat_id, f"ভয়েস মেসেজ বুঝতে সমস্যা হয়েছে: {str(e)}")
    finally:
        free_memory_and_files(local_voice)


def handle_photo_message(chat_id, file_id, caption):
    LAST_USER_PHOTO[chat_id] = {
        "file_id": file_id,
        "caption": caption,
        "timestamp": time.time()
    }
    cap_lower = (caption or "").lower()

    try:
        if any(k in cap_lower for k in ["মেইন ছবি", "main photo", "পেইজের ছবি", "পেজের ছবি"]):
            BOT_MEMORY["main_photo_file_id"] = file_id
            archive_file_to_channel(file_id, "photo", "পেজের মেইন ছবি (Main Avatar)")
            sync_memory_to_channel("পেজের মেইন ছবি আপডেট করা হয়েছে।")
            send_telegram_message(chat_id, "✅ আপনার পেজের মেইন ছবিটি স্থায়ীভাবে সেভ করা হয়েছে!")

        elif any(k in cap_lower for k in ["post", "পোস্ট", "publish", "পাবলিশ", "আপলোড", "upload", "caption", "ক্যাপশন", "ফেসবুক", "fb", "পেজে"]):
            post_saved_photo_to_facebook(chat_id, file_id, caption)

        elif any(k in cap_lower for k in ["প্রিভিউ কার্ড", "preview card", "কার্ড বানাও", "কার্ড তৈরি"]):
            ts = int(time.time())
            local_sample = f"sample_card_{ts}.jpg"
            out_card = f"preview_card_{ts}.png"
            with HEAVY_TASK_LOCK:
                try:
                    archive_file_to_channel(file_id, "photo", caption)
                    send_telegram_message(chat_id, "🎨 বাংলা প্রিভিউ কার্ড তৈরি হচ্ছে...")
                    img_bytes = download_telegram_file(file_id, local_sample)
                    create_bangla_preview_card(img_bytes, caption, out_card)
                    send_telegram_photo(chat_id, out_card, caption="বাংলা প্রিভিউ কার্ড (1:1)")
                finally:
                    free_memory_and_files(local_sample, out_card)

        else:
            keyboard = {
                "inline_keyboard": [
                    [{"text": "📘 Facebook-এ পোস্ট করো (অটো ক্যাপশন)", "callback_data": "photo_act_fbpost"}],
                    [{"text": "🖼 পেজের মেইন ছবি সেভ করো", "callback_data": "photo_act_main"}],
                    [{"text": "🎨 বাংলা প্রিভিউ কার্ড বানাও", "callback_data": "photo_act_card"}]
                ]
            }
            send_telegram_message(
                chat_id,
                "ছবিটি পেয়েছি! এটি দিয়ে কী করব বাটন চাপুন অথবা লিখে বলুন (যেমন: \"এটা পোস্ট করে দাও\"):",
                reply_markup=keyboard
            )
    except Exception as e:
        send_telegram_message(chat_id, f"ছবি প্রসেস করতে সমস্যা হয়েছে: {str(e)}")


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
                    if not is_authorized_user(chat_id):
                        continue
                    data = cb.get("data", "")

                    try:
                        HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery", json={"callback_query_id": cb_id}, timeout=(5, 10))
                    except Exception:
                        pass

                    if data == "photo_act_fbpost":
                        last_photo = LAST_USER_PHOTO.get(chat_id)
                        if last_photo:
                            threading.Thread(target=post_saved_photo_to_facebook, args=(chat_id, last_photo["file_id"], last_photo.get("caption", "")), daemon=True).start()
                        else:
                            send_telegram_message(chat_id, "ছবিটি আর মেমোরিতে নেই। দয়া করে আবার পাঠান।")

                    elif data == "photo_act_main":
                        last_photo = LAST_USER_PHOTO.get(chat_id)
                        if last_photo:
                            BOT_MEMORY["main_photo_file_id"] = last_photo["file_id"]
                            archive_file_to_channel(last_photo["file_id"], "photo", "পেজের মেইন ছবি (Main Avatar)")
                            sync_memory_to_channel("পেজের মেইন ছবি আপডেট করা হয়েছে।")
                            send_telegram_message(chat_id, "✅ পেজের মেইন ছবি হিসেবে স্থায়ীভাবে সেভ করা হয়েছে!")

                    elif data == "photo_act_card":
                        last_photo = LAST_USER_PHOTO.get(chat_id)
                        if last_photo:
                            def run_card():
                                ts = int(time.time())
                                local_s = f"sample_card_{ts}.jpg"
                                out_c = f"preview_card_{ts}.png"
                                with HEAVY_TASK_LOCK:
                                    try:
                                        send_telegram_message(chat_id, "🎨 বাংলা প্রিভিউ কার্ড তৈরি হচ্ছে...")
                                        img_bytes = download_telegram_file(last_photo["file_id"], local_s)
                                        create_bangla_preview_card(img_bytes, last_photo.get("caption") or "আকর্ষণীয় বাংলা প্রিভিউ কার্ড", out_c)
                                        send_telegram_photo(chat_id, out_c, caption="বাংলা প্রিভিউ কার্ড (1:1)")
                                    finally:
                                        free_memory_and_files(local_s, out_c)
                            threading.Thread(target=run_card, daemon=True).start()

                    elif data.startswith("approve_all_"):
                        draft_id = data.replace("approve_all_", "", 1)
                        threading.Thread(target=publish_approved_draft, args=(chat_id, draft_id, "all"), daemon=True).start()
                    elif data.startswith("approve_fbphoto_"):
                        draft_id = data.replace("approve_fbphoto_", "", 1)
                        threading.Thread(target=publish_approved_draft, args=(chat_id, draft_id, "fb_photo"), daemon=True).start()
                    elif data.startswith("approve_fbreel_"):
                        draft_id = data.replace("approve_fbreel_", "", 1)
                        threading.Thread(target=publish_approved_draft, args=(chat_id, draft_id, "fb_reel"), daemon=True).start()
                    elif data.startswith("approve_yt_"):
                        draft_id = data.replace("approve_yt_", "", 1)
                        threading.Thread(target=publish_approved_draft, args=(chat_id, draft_id, "youtube"), daemon=True).start()
                    elif data.startswith("reject_"):
                        draft_id = data.split("_", 1)[1]
                        PENDING_DRAFTS.pop(draft_id, None)
                        send_telegram_message(chat_id, "🔄 ঠিক আছে! আগের ডিজাইন বাদ দিয়ে নতুন করে তৈরি করছি...")
                        if not dispatch_heavy_task_to_best_server("daily_package", chat_id, ""):
                            threading.Thread(target=build_and_send_daily_package, args=(chat_id,), daemon=True).start()
                    continue

                message = update.get("message")
                if not message:
                    continue

                chat_id = message["chat"]["id"]
                if not is_authorized_user(chat_id):
                    send_telegram_message(chat_id, "দুঃখিত, এই বটটি শুধুমাত্র অ্যাডমিনের জন্য সংরক্ষিত।")
                    continue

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
                        f"আসসালামু আলাইকুম! আমি আপনার স্মার্ট AI ম্যানেজার ({SERVER_NAME})।\n\n"
                        "• যেকোনো ছবি পোস্ট করতে: ছবি পাঠিয়ে বাটন চাপুন অথবা পরে লিখুন \"এটা পোস্ট করে দাও\"\n"
                        "• এখনই কনটেন্ট বানাতে: \"এখনই আজকের কনটেন্ট বানিয়ে দেখাও\" (YouTube 16:9 + FB ছবি 1:1 + FB রিলস 1:1 আলাদা ক্যাপশনসহ)\n"
                        "• ওয়েবসাইট বানাতে: \"[প্রতিষ্ঠানের নাম ও ঠিকানা] এর জন্য ওয়েবসাইট বানাও\"\n"
                        "• প্রিভিউ কার্ড বানাতে: ছবি পাঠিয়ে লিখুন \"প্রিভিউ কার্ড বানাও\"\n"
                        "• স্ট্যাটাস দেখতে: \"বর্তমান স্ট্যাটাস দেখাও\""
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


# ব্যাকগ্রাউন্ড থ্রেড চালু (Render/Gunicorn-এ অবশ্যই --workers 1 রাখবেন)
if os.environ.get("RUN_MAIN") != "false":
    threading.Thread(target=background_model_cache_loop, daemon=True).start()
    threading.Thread(target=telegram_polling, daemon=True).start()
    if SERVER_ROLE != "WORKER":
        threading.Thread(target=daily_scheduler_loop, daemon=True).start()
    threading.Thread(target=keep_alive_self_ping, daemon=True).start()


# ==========================================
# Flask ওয়েব, ফেসবুক ওয়েবহুক (/webhook) ও মাল্টি-সার্ভার রাউটসমূহ
# ==========================================
@app.route("/")
def home():
    return jsonify({
        "status": "active",
        "server": SERVER_NAME,
        "role": SERVER_ROLE,
        "facebook_ready": bool(FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN),
        "webhook_ready": True,
        "youtube_ready": bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN),
        "fb_reel_ratio": "1:1",
        "auto_models": DYNAMIC_MODEL_CACHE["models"],
        "started_at_bd": START_TIME,
        "scheduled_post_bd": BOT_MEMORY.get("post_time"),
        "pending_drafts": len(PENDING_DRAFTS),
        "website_previews": len(WEBSITE_PREVIEWS)
    })


@app.route("/webhook", methods=["GET", "POST"])
def facebook_webhook():
    # ১. মেটার ওয়েবহুক ভেরিফিকেশন (User এবং Page উভয়ের জন্য GET রিকোয়েস্ট)
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")

        if mode and token:
            if mode == "subscribe" and token == FB_VERIFY_TOKEN:
                print("WEBHOOK_VERIFIED SUCCESSFULLY")
                return challenge, 200
            else:
                return "Verification token mismatch", 403
        return "Bad Request", 400

    # ২. ফেসবুক পেজের নতুন মেসেজ ও কমেন্ট গ্রহণ (POST রিকোয়েস্ট)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if data.get("object") in ["page", "user"]:
            for entry in data.get("entry", []):
                # নতুন ইনবক্স মেসেজ এলে
                if "messaging" in entry:
                    for event in entry["messaging"]:
                        sender_id = event.get("sender", {}).get("id")
                        message = event.get("message", {})
                        text = message.get("text")
                        if text and ADMIN_CHAT_ID:
                            alert = f"📩 ফেসবুক পেজে নতুন মেসেজ!\nপ্রেরক ID: {sender_id}\nমেসেজ: {text}"
                            threading.Thread(target=send_telegram_message, args=(ADMIN_CHAT_ID, alert), daemon=True).start()

                # নতুন কমেন্ট বা পোস্ট আপডেট এলে
                if "changes" in entry:
                    for change in entry["changes"]:
                        field = change.get("field")
                        value = change.get("value", {})
                        if field == "feed" and value.get("item") == "comment" and value.get("verb") == "add":
                            sender_name = value.get("from", {}).get("name", "অজানা ইউজার")
                            comment_text = value.get("message", "")
                            if comment_text and ADMIN_CHAT_ID:
                                alert = f"💬 ফেসবুক পেজে নতুন কমেন্ট!\nনাম: {sender_name}\nকমেন্ট: {comment_text}"
                                threading.Thread(target=send_telegram_message, args=(ADMIN_CHAT_ID, alert), daemon=True).start()

            return "EVENT_RECEIVED", 200
        return "Not Found", 404


@app.route("/preview/<site_id>")
def preview_website(site_id):
    site = WEBSITE_PREVIEWS.get(site_id)
    if not site:
        return "এই ওয়েবসাইট প্রিভিউটির মেয়াদ শেষ হয়ে গেছে বা পাওয়া যায়নি।", 404
    return Response(site["html"], mimetype="text/html; charset=utf-8")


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
