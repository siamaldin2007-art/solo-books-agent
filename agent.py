import os
import io
import re
import gc
import time
import json
import hashlib
import zipfile
import base64
import shutil
import textwrap
import urllib.parse
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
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
# কম র‍্যাম, স্টোরেজ সুরক্ষা, লক ও প্যারালাল সাব-এজেন্ট পুল
# ==========================================
HEAVY_TASK_LOCK = threading.Semaphore(1)
MEMORY_LOCK = threading.Lock()
TELEMETRY_LOCK = threading.Lock()
UPDATE_GUARD_LOCK = threading.Lock()
SUB_AGENT_POOL = ThreadPoolExecutor(max_workers=3)


def free_memory_and_files(*file_paths):
    """কাজ শেষ হওয়া মাত্র সার্ভারের স্টোরেজ ও র‍্যাম খালি করে দেয়"""
    unique_paths = set(p for p in file_paths if p and isinstance(p, str))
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
        backoff_factor=1.2,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST", "PUT", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=25, pool_maxsize=25)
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

# ==========================================
# ইন-মেমোরি, এরর-লার্নিং, টপিক-ইউনিকনেস ও চেকপয়েন্ট স্টেট
# ==========================================
BOT_MEMORY = {
    "instructions": [],
    "error_lessons": [],      # নিজের ভুল থেকে শেখার ডায়েরি (Self-Correction Memory)
    "past_topics": [],        # ডুপ্লিকেট পোস্ট ঠেকানোর মেমোরি (Topic Uniqueness)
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
TASK_CHECKPOINTS = {}      # {chat_id: {"task": str, "step": int, "data": dict, "ts": float}}
CHAT_HISTORY = {}          # {chat_id: deque([{"role": str, "text": str}], maxlen=6)}
FAILED_PUBLISH_QUEUE = []  # [{"chat_id": int, "type": str, "payload": dict, "retries": int, "next_try": float}]
PROCESSED_UPDATES = deque(maxlen=250)  # টেলিগ্রাম ডুপ্লিকেট ওয়েবহুক গার্ড

LAST_TRIGGERED_STAMP = None
START_TIME = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p")

# ডাইনামিক ও সক্ষমতা-ভিত্তিক মডেল ক্যাশ (Fast বনাম Smart আলাদা)
DYNAMIC_MODEL_CACHE = {
    "fast_models": [],
    "smart_models": [],
    "metadata": {},          # {model_name: {"input_limit": int, "output_limit": int, "desc": str}}
    "last_updated": 0
}
MODEL_CACHE_LOCK = threading.Lock()

# কোটা/বিলিং/অ্যাক্সেস সমস্যায় পড়া মডেলগুলোর সাময়িক কুলডাউন
QUARANTINED_MODELS = {}    # {model_name: unblock_timestamp}
QUARANTINE_LOCK = threading.Lock()

# সময়ের সাথে নিজেকে দ্রুত করার ইঞ্জিন (Adaptive Latency & Success Tracker)
MODEL_STATS = {}           # {model_name: {"avg_latency": float, "ok": int, "fail": int}}
MODEL_STATS_LOCK = threading.Lock()

# টোকেন ও স্পিড অডিট টেলিমেট্রি (Token Telemetry & Cache)
TOKEN_STATS = {
    "total_prompt_tokens": 0,
    "total_output_tokens": 0,
    "cache_hits": 0,
    "zero_token_routes": 0,
    "by_task": {}            # {task_tag: {"prompt": int, "output": int, "calls": int}}
}
RESPONSE_CACHE = {}        # {md5_hash: {"reply": str, "ts": float}}
CACHE_TTL_SECONDS = 1800   # ৩০ মিনিট


# ==========================================
# ন্যাচারাল ভাষা, বাংলিশ ও শর্টকাট নর্মালাইজার
# ==========================================
CASUAL_REPLACEMENTS = [
    (re.compile(r"\btnx\b", re.IGNORECASE), "thanks"),
    (re.compile(r"\bthx\b", re.IGNORECASE), "thanks"),
    (re.compile(r"\bty\b", re.IGNORECASE), "thank you"),
    (re.compile(r"\bpls\b", re.IGNORECASE), "please"),
    (re.compile(r"\bplz\b", re.IGNORECASE), "please"),
    (re.compile(r"\bu\b", re.IGNORECASE), "you"),
    (re.compile(r"\bur\b", re.IGNORECASE), "your"),
    (re.compile(r"\br\b", re.IGNORECASE), "are"),
    (re.compile(r"\bmsg\b", re.IGNORECASE), "message"),
    (re.compile(r"\bfb\b", re.IGNORECASE), "Facebook"),
    (re.compile(r"\byt\b", re.IGNORECASE), "YouTube"),
    (re.compile(r"\bimg\b", re.IGNORECASE), "image"),
    (re.compile(r"\bpic\b", re.IGNORECASE), "photo"),
    (re.compile(r"\bvid\b", re.IGNORECASE), "video"),
    (re.compile(r"\bweb\b", re.IGNORECASE), "website"),
    (re.compile(r"\bcarousel\b", re.IGNORECASE), "ক্যারোজেল"),
    (re.compile(r"\bpost\b", re.IGNORECASE), "পোস্ট"),
    (re.compile(r"\bpub\b", re.IGNORECASE), "পাবলিশ"),
    (re.compile(r"\basap\b", re.IGNORECASE), "এখনই"),
]


def normalize_casual_input(text):
    """বাংলা, ইংরেজি, বাংলিশ, শর্টকাট ও মৌখিক কথাবার্তাকে প্রসেসযোগ্য রূপে গুছিয়ে নেয়"""
    if not text:
        return ""
    cleaned = re.sub(r"\s+", " ", str(text).strip())
    for regex, replacement in CASUAL_REPLACEMENTS:
        cleaned = regex.sub(replacement, cleaned)
    cleaned = re.sub(r"([a-zA-Z])\1{2,}", r"\1\1", cleaned)
    return cleaned.strip()


# ==========================================
# ওয়েবহুক ডুপ্লিকেট গার্ড, কনভারসেশন মেমোরি ও টোকেন টেলিমেট্রি
# ==========================================
def is_duplicate_update(update_id):
    """টেলিগ্রাম থেকে একই মেসেজ দুবার এলে ব্লক করে"""
    if update_id is None:
        return False
    with UPDATE_GUARD_LOCK:
        if update_id in PROCESSED_UPDATES:
            return True
        PROCESSED_UPDATES.append(update_id)
        return False


def add_chat_turn(chat_id, role, text):
    """ফলো-আপ নির্দেশনা বোঝার জন্য শেষ ৬টি মেসেজ সংক্ষেপে মনে রাখে"""
    if not chat_id or not text:
        return
    with MEMORY_LOCK:
        if chat_id not in CHAT_HISTORY:
            CHAT_HISTORY[chat_id] = deque(maxlen=6)
        CHAT_HISTORY[chat_id].append({"role": role, "text": str(text)[:220]})


def get_compact_chat_history(chat_id):
    with MEMORY_LOCK:
        turns = list(CHAT_HISTORY.get(chat_id, []))
    if not turns:
        return ""
    return "\n".join(f"{t['role']}: {t['text']}" for t in turns[-4:])


def record_token_usage(task_tag, prompt_tokens=0, output_tokens=0):
    """কোথায় কত টোকেন খরচ হচ্ছে তা রিয়েল-টাইমে হিসাব রাখে"""
    with TELEMETRY_LOCK:
        TOKEN_STATS["total_prompt_tokens"] += int(prompt_tokens or 0)
        TOKEN_STATS["total_output_tokens"] += int(output_tokens or 0)
        stat = TOKEN_STATS["by_task"].setdefault(task_tag, {"prompt": 0, "output": 0, "calls": 0})
        stat["prompt"] += int(prompt_tokens or 0)
        stat["output"] += int(output_tokens or 0)
        stat["calls"] += 1


def record_past_topic(topic_title):
    """ভবিষ্যতে একই টপিকে ডুপ্লিকেট পোস্ট ঠেকাতে শিরোনাম সেভ রাখে"""
    if not topic_title:
        return
    clean_t = str(topic_title).strip()[:100]
    with MEMORY_LOCK:
        if clean_t not in BOT_MEMORY["past_topics"]:
            BOT_MEMORY["past_topics"].append(clean_t)
            if len(BOT_MEMORY["past_topics"]) > 30:
                BOT_MEMORY["past_topics"].pop(0)


def save_task_checkpoint(chat_id, task_name, step, data):
    """মাঝপথে নেটওয়ার্ক/সার্ভার বন্ধ হলেও যেন সেখান থেকেই শুরু করা যায়"""
    with MEMORY_LOCK:
        TASK_CHECKPOINTS[str(chat_id)] = {
            "task": task_name,
            "step": step,
            "data": data,
            "ts": time.time()
        }


def clear_task_checkpoint(chat_id):
    with MEMORY_LOCK:
        TASK_CHECKPOINTS.pop(str(chat_id), None)


def queue_failed_publish(chat_id, pub_type, payload, delay_seconds=300):
    """পাবলিশ ব্যর্থ হলে অটো-রিট্রাই কিউতে যুক্ত করে"""
    with MEMORY_LOCK:
        if len(FAILED_PUBLISH_QUEUE) < 20:
            FAILED_PUBLISH_QUEUE.append({
                "chat_id": chat_id,
                "type": pub_type,
                "payload": payload,
                "retries": 0,
                "next_try": time.time() + delay_seconds
            })


def quarantine_model(model_name, status_code=429, seconds=None):
    """কোটা বা অ্যাক্সেস ত্রুটি পেলে মডেলটিকে সাময়িকভাবে কুলডাউনে পাঠায়"""
    if seconds is None:
        seconds = 900 if status_code in (402, 403) else 300
    with QUARANTINE_LOCK:
        QUARANTINED_MODELS[model_name] = time.time() + seconds


def is_model_quarantined(model_name):
    now = time.time()
    with QUARANTINE_LOCK:
        until = QUARANTINED_MODELS.get(model_name, 0)
        if until <= now:
            QUARANTINED_MODELS.pop(model_name, None)
            return False
        return True


def record_model_performance(model_name, latency, success=True):
    """প্রতিটি AI কলের গতি ও সফলতা ট্র্যাক করে সময়ের সাথে সেরা মডেল উপরে তুলে আনে"""
    with MODEL_STATS_LOCK:
        stat = MODEL_STATS.get(model_name, {"avg_latency": latency, "ok": 0, "fail": 0})
        stat["avg_latency"] = round((stat["avg_latency"] * 0.6) + (latency * 0.4), 3)
        if success:
            stat["ok"] += 1
        else:
            stat["fail"] += 1
        MODEL_STATS[model_name] = stat


def record_error_lesson(context_name, error_msg):
    """কোনো ভুল বা API এরর হলে তা থ্রেড-সেফভাবে মেমোরিতে সেভ করে যেন পরবর্তীতে সংশোধন করতে পারে"""
    lesson = f"[{context_name}] এড়িয়ে চলো: {str(error_msg)[:140]}"
    with MEMORY_LOCK:
        if lesson not in BOT_MEMORY["error_lessons"]:
            BOT_MEMORY["error_lessons"].append(lesson)
            if len(BOT_MEMORY["error_lessons"]) > 15:
                BOT_MEMORY["error_lessons"].pop(0)


def get_compact_rules_and_lessons():
    """টোকেন বাঁচাতে শুধু সর্বশেষ ও গুরুত্বপূর্ণ নিয়ম এবং ভুলের নোট সংক্ষিপ্ত আকারে রিটার্ন করে"""
    with MEMORY_LOCK:
        rules = BOT_MEMORY.get("instructions", [])[-6:]
        lessons = BOT_MEMORY.get("error_lessons", [])[-4:]
    parts = []
    if rules:
        parts.append("নিয়ম: " + " | ".join(r[:120] for r in rules))
    if lessons:
        parts.append("পূর্বের ভুল (সংশোধন): " + " | ".join(lessons))
    return "\n".join(parts) if parts else "কোনো বিশেষ নিয়ম নেই।"


def ensure_bangla_fonts():
    fonts = {
        FONT_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Bold.ttf",
        FONT_REGULAR_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf"
    }
    for path, url in fonts.items():
        if not os.path.exists(path) or os.path.getsize(path) < 10000:
            try:
                r = HTTP.get(url, timeout=(15, 45))
                if r.status_code == 200 and len(r.content) > 10000:
                    with open(path, "wb") as f:
                        f.write(r.content)
            except Exception as e:
                print(f"ফন্ট ডাউনলোড ত্রুটি ({path}): {e}")


def load_safe_font(font_path, size):
    """ফন্ট না থাকলে বা RAQM না থাকলেও যেন ক্র্যাশ না করে"""
    if not os.path.exists(font_path) or os.path.getsize(font_path) < 10000:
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
# Facebook (Photo + Carousel + 1:1 Reel/Video) ও YouTube অটো-পাবলিশিং ইঞ্জিন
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
        record_error_lesson("FB_Photo", err_msg)
        return False, f"ছবি পোস্ট এরর: {err_msg}"
    except Exception as e:
        record_error_lesson("FB_Photo_Exception", e)
        return False, f"ছবি আপলোড ত্রুটি: {e}"


def publish_facebook_carousel(photo_paths, caption=""):
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return False, "Facebook টোকেন (FB_PAGE_ID বা FB_PAGE_ACCESS_TOKEN) সেট করা হয়নি।"

    valid_paths = [p for p in photo_paths if p and os.path.exists(p)]
    if not valid_paths:
        return False, "আপলোড করার জন্য কোনো ছবির ফাইল পাওয়া যায়নি।"

    if len(valid_paths) == 1:
        return publish_facebook_photo(valid_paths[0], caption)

    attached_media = []
    photo_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"

    for path in valid_paths[:10]:
        try:
            with open(path, "rb") as f:
                res = HTTP.post(
                    photo_url,
                    data={"published": "false", "access_token": FB_PAGE_ACCESS_TOKEN},
                    files={"source": f},
                    timeout=(15, 60)
                ).json()
            if "id" in res:
                attached_media.append({"media_fbid": res["id"]})
            else:
                print(f"ক্যারোজেলের ছবি আপলোড এরর ({path}): {res}")
        except Exception as e:
            print(f"ক্যারোজেলের ছবি আপলোড ত্রুটি ({path}): {e}")

    if not attached_media:
        return False, "কোনো ছবিই ফেসবুকে আপলোড করা সম্ভব হয়নি।"

    try:
        feed_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/feed"
        payload = {
            "message": caption,
            "attached_media": json.dumps(attached_media),
            "access_token": FB_PAGE_ACCESS_TOKEN
        }
        feed_res = HTTP.post(feed_url, data=payload, timeout=(15, 45)).json()
        if "id" in feed_res:
            return True, f"ক্যারোজেল পোস্ট ({len(attached_media)}টি ছবি) পাবলিশ হয়েছে (ID: {feed_res['id']})"
        err_msg = feed_res.get("error", {}).get("message", str(feed_res))
        record_error_lesson("FB_Carousel", err_msg)
        return False, f"ক্যারোজেল পোস্ট এরর: {err_msg}"
    except Exception as e:
        return False, f"ক্যারোজেল পাবলিশ ত্রুটি: {e}"


def publish_facebook_reel_or_video(video_path, caption="", as_reel=True):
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
        record_error_lesson("FB_Video", err_msg)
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
    ts = int(time.time())
    local_photo = f"direct_fb_photo_{ts}.jpg"
    try:
        send_telegram_message(chat_id, "⏳ ছবিটি দেখে ক্যাপশন তৈরি করে সরাসরি Facebook পেজে পোস্ট করা হচ্ছে...")
        img_bytes = download_telegram_file(file_id, local_photo)
        b64_img = base64.b64encode(img_bytes).decode("utf-8")

        compact_rules = get_compact_rules_and_lessons()
        clean_inst = normalize_casual_input(instruction) or "উপযুক্ত ক্যাপশন দাও"
        cap_prompt = (
            f"ছবিটি দেখো। নির্দেশনা: '{clean_inst}'।\n"
            f"{compact_rules}\n"
            "একটি আকর্ষণীয় Facebook ক্যাপশন ও হ্যাশট্যাগ লেখো। শুধু ক্যাপশন দেবে।"
        )
        try:
            contents = [{"parts": [{"text": cap_prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}}]}]
            generated_caption = call_gemini(contents, fast_mode=True, task_tag="fb_caption", max_output_tokens=300)
        except Exception:
            generated_caption = instruction or "নতুন আপডেট! #update"

        fb_ok, fb_msg = publish_facebook_photo(local_photo, generated_caption)
        if not fb_ok:
            queue_failed_publish(chat_id, "fb_saved_photo", {"file_id": file_id, "instruction": instruction})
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
        record_error_lesson("YT_Upload", e)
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
# ৩-স্তরের AI ইঞ্জিন (মেটাডেটা-ভিত্তিক ডিসকভারি + টোকেন অডিট + কোয়ারেন্টিন + ক্যাশ)
# ==========================================
def _extract_version_score(name):
    nums = re.findall(r"\d+(?:\.\d+)?", name or "")
    return float(nums[0]) if nums else 0.0


def _score_model_metadata(name, meta):
    """নাম ছাড়াই outputTokenLimit, description ও পূর্বের পারফরম্যান্স দিয়ে Fast/Smart স্কোর নির্ণয় করে"""
    out_limit = int(meta.get("output_limit", 0) or 0)
    desc = (meta.get("desc") or "").lower()
    ver = _extract_version_score(name)

    smart_bonus = 0.0
    if out_limit >= 32768:
        smart_bonus += 4.0
    elif out_limit >= 16384:
        smart_bonus += 2.0
    if any(k in desc for k in ("reasoning", "complex", "coding", "deep", "analysis")):
        smart_bonus += 2.5

    fast_bonus = 0.0
    if any(k in desc for k in ("low latency", "fast", "lite", "efficient", "real-time")):
        fast_bonus += 3.0
    if 0 < out_limit <= 16384:
        fast_bonus += 1.5

    with MODEL_STATS_LOCK:
        stat = MODEL_STATS.get(name, {})
        latency = float(stat.get("avg_latency", 2.5))
        ok = int(stat.get("ok", 0))
        fail = int(stat.get("fail", 0))

    reliability = (ok + 1) / (ok + fail + 2)
    speed_score = (ver * 1.5) + fast_bonus + (reliability * 3.0) - min(latency, 10.0) * 0.4
    smart_score = (ver * 1.5) + smart_bonus + (reliability * 3.0) - min(latency, 15.0) * 0.15
    return speed_score, smart_score


def refresh_gemini_models_cache(probe_limit=8):
    """Google API থেকে generateContent মডেল ও মেটাডেটা এনে Fast ও Smart ক্যাশ আপডেট করে"""
    if not GEMINI_API_KEY:
        return {"fast_models": [], "smart_models": []}

    if not MODEL_CACHE_LOCK.acquire(blocking=False):
        return {
            "fast_models": list(DYNAMIC_MODEL_CACHE["fast_models"]),
            "smart_models": list(DYNAMIC_MODEL_CACHE["smart_models"])
        }

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        res = HTTP.get(url, timeout=(10, 20))
        if res.status_code != 200:
            record_error_lesson("Gemini_ListModels", f"HTTP {res.status_code}")
            return {
                "fast_models": list(DYNAMIC_MODEL_CACHE["fast_models"]),
                "smart_models": list(DYNAMIC_MODEL_CACHE["smart_models"])
            }

        all_models = res.json().get("models", [])
        skip_keywords = ("embedding", "imagen", "veo", "tts", "audio", "robotics", "aqa", "bis")
        metadata_map = {}
        candidates = []

        for m in all_models:
            name = (m.get("name") or "").replace("models/", "")
            methods = m.get("supportedGenerationMethods", [])
            if not name or "generateContent" not in methods:
                continue
            lower_n = name.lower()
            if any(skip in lower_n for skip in skip_keywords):
                continue

            meta = {
                "input_limit": m.get("inputTokenLimit", 0),
                "output_limit": m.get("outputTokenLimit", 0),
                "desc": m.get("description", "")
            }
            metadata_map[name] = meta
            candidates.append(name)

        candidates.sort(key=lambda n: (_extract_version_score(n), metadata_map[n].get("output_limit", 0)), reverse=True)

        probed_ok = []
        for model_name in candidates[:probe_limit]:
            if is_model_quarantined(model_name):
                continue
            try:
                test_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                t0 = time.time()
                test_res = HTTP.post(
                    test_url,
                    json={
                        "contents": [{"parts": [{"text": "1"}]}],
                        "generationConfig": {"maxOutputTokens": 4}
                    },
                    timeout=(5, 10)
                )
                latency = time.time() - t0
                if test_res.status_code == 200:
                    record_model_performance(model_name, latency, success=True)
                    probed_ok.append(model_name)
                elif test_res.status_code in (402, 403, 429):
                    quarantine_model(model_name, test_res.status_code)
                    record_model_performance(model_name, latency, success=False)
            except Exception:
                continue

        pool = probed_ok if probed_ok else [m for m in candidates[:6] if not is_model_quarantined(m)]

        fast_sorted = sorted(pool, key=lambda n: _score_model_metadata(n, metadata_map.get(n, {}))[0], reverse=True)
        smart_sorted = sorted(pool, key=lambda n: _score_model_metadata(n, metadata_map.get(n, {}))[1], reverse=True)

        DYNAMIC_MODEL_CACHE["fast_models"] = fast_sorted
        DYNAMIC_MODEL_CACHE["smart_models"] = smart_sorted
        DYNAMIC_MODEL_CACHE["metadata"] = metadata_map
        DYNAMIC_MODEL_CACHE["last_updated"] = time.time()
    except Exception as e:
        record_error_lesson("Model_Discovery", e)
        print(f"মডেল ডিসকভারি ত্রুটি: {e}")
    finally:
        MODEL_CACHE_LOCK.release()

    return {
        "fast_models": list(DYNAMIC_MODEL_CACHE["fast_models"]),
        "smart_models": list(DYNAMIC_MODEL_CACHE["smart_models"])
    }


def get_available_gemini_models(fast_mode=True):
    """সক্রিয় ও কোয়ারেন্টিন-মুক্ত মডেল লিস্ট রিটার্ন করে"""
    fast_list = [m for m in DYNAMIC_MODEL_CACHE.get("fast_models", []) if not is_model_quarantined(m)]
    smart_list = [m for m in DYNAMIC_MODEL_CACHE.get("smart_models", []) if not is_model_quarantined(m)]

    if fast_mode:
        ordered = fast_list + [m for m in smart_list if m not in fast_list]
    else:
        ordered = smart_list + [m for m in fast_list if m not in smart_list]

    if ordered:
        with MODEL_STATS_LOCK:
            ordered.sort(
                key=lambda m: (
                    MODEL_STATS.get(m, {}).get("fail", 0),
                    MODEL_STATS.get(m, {}).get("avg_latency", 9.9)
                )
            )
    return ordered


def background_model_cache_loop():
    while True:
        if GEMINI_API_KEY:
            try:
                refresh_gemini_models_cache()
            except Exception as e:
                print(f"ব্যাকগ্রাউন্ড মডেল ক্যাশ ত্রুটি: {e}")
        time.sleep(21600)  # ৬ ঘণ্টা পরপর রিফ্রেশ


def _make_cache_key(contents, system_instruction, fast_mode, enable_web_search):
    has_inline = any("inline_data" in p for item in contents for p in item.get("parts", []))
    if has_inline:
        return None
    raw = json.dumps({
        "sys": system_instruction,
        "contents": contents,
        "fast": fast_mode,
        "web": enable_web_search
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _get_cached_reply(cache_key):
    if not cache_key:
        return None
    entry = RESPONSE_CACHE.get(cache_key)
    if not entry:
        return None
    if (time.time() - entry["ts"]) > CACHE_TTL_SECONDS:
        RESPONSE_CACHE.pop(cache_key, None)
        return None
    with TELEMETRY_LOCK:
        TOKEN_STATS["cache_hits"] += 1
    return entry["reply"]


def _set_cached_reply(cache_key, reply):
    if not cache_key or not reply:
        return
    if len(RESPONSE_CACHE) >= 200:
        oldest = next(iter(RESPONSE_CACHE))
        RESPONSE_CACHE.pop(oldest, None)
    RESPONSE_CACHE[cache_key] = {"reply": reply, "ts": time.time()}


def call_openrouter(prompt_text, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট। সবসময় পরিচ্ছন্ন বাংলায় উত্তর দেবে।", smart_mode=False):
    if not OPENROUTER_API_KEY:
        raise Exception("OPENROUTER_API_KEY সেট করা নেই।")

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": SELF_URL or "https://t.me",
        "X-Title": SERVER_NAME
    }

    free_models = (
        [
            "openrouter/free",
            "deepseek/deepseek-chat-v3-0324:free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "google/gemma-3-27b-it:free"
        ]
        if smart_mode
        else [
            "openrouter/free",
            "google/gemma-3-27b-it:free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "deepseek/deepseek-chat-v3-0324:free"
        ]
    )

    last_err = None
    for model_name in free_models:
        if is_model_quarantined(model_name):
            continue
        try:
            t0 = time.time()
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": prompt_text}
                ]
            }
            res = HTTP.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload, timeout=(15, 120))
            if res.status_code in (402, 403, 429):
                quarantine_model(model_name, res.status_code)
                continue
            if res.status_code == 404:
                continue

            res.raise_for_status()
            data = res.json()
            reply = (data.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
            if reply:
                record_model_performance(model_name, time.time() - t0, success=True)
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


def call_gemini(
    contents,
    system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট ও সোশ্যাল মিডিয়া ম্যানেজার। সবসময় নির্ভুল ও পরিচ্ছন্ন বাংলায় উত্তর দেবে।",
    fast_mode=True,
    enable_web_search=False,
    task_tag="general",
    max_output_tokens=None
):
    cache_key = _make_cache_key(contents, system_instruction, fast_mode, enable_web_search)
    cached = _get_cached_reply(cache_key)
    if cached:
        return cached

    last_err = None

    if GEMINI_API_KEY:
        candidate_models = get_available_gemini_models(fast_mode=fast_mode)
        if not candidate_models and not DYNAMIC_MODEL_CACHE.get("last_updated"):
            refreshed = refresh_gemini_models_cache(probe_limit=5)
            candidate_models = refreshed.get("fast_models" if fast_mode else "smart_models", [])

        for model_name in candidate_models:
            if is_model_quarantined(model_name):
                continue
            try:
                t0 = time.time()
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                data = {
                    "systemInstruction": {"parts": [{"text": system_instruction}]},
                    "contents": contents
                }
                if max_output_tokens:
                    data["generationConfig"] = {"maxOutputTokens": int(max_output_tokens)}
                if enable_web_search:
                    data["tools"] = [{"google_search": {}}]

                res = HTTP.post(url, json=data, timeout=(15, 180))

                if res.status_code == 400 and enable_web_search and "tools" in data:
                    del data["tools"]
                    res = HTTP.post(url, json=data, timeout=(15, 180))

                if res.status_code in (402, 403, 429):
                    quarantine_model(model_name, res.status_code)
                    record_model_performance(model_name, time.time() - t0, success=False)
                    continue
                if res.status_code == 404:
                    quarantine_model(model_name, 404, seconds=3600)
                    continue

                res.raise_for_status()
                resp_json = res.json()

                usage = resp_json.get("usageMetadata", {})
                record_token_usage(
                    task_tag,
                    usage.get("promptTokenCount", 0),
                    usage.get("candidatesTokenCount", 0)
                )

                candidates = resp_json.get("candidates", [])
                if not candidates:
                    continue

                parts = candidates[0].get("content", {}).get("parts", [])
                text_parts = [p["text"] for p in parts if "text" in p]
                if text_parts:
                    reply = "\n".join(text_parts).strip()
                    record_model_performance(model_name, time.time() - t0, success=True)
                    _set_cached_reply(cache_key, reply)
                    return reply
            except Exception as e:
                last_err = e
                record_model_performance(model_name, 5.0, success=False)
                continue

    extracted_text = []
    for item in contents:
        for part in item.get("parts", []):
            if "text" in part:
                extracted_text.append(part["text"])
    prompt_str = "\n".join(extracted_text).strip()

    if OPENROUTER_API_KEY and prompt_str:
        try:
            reply = call_openrouter(prompt_str, system_instruction, smart_mode=not fast_mode)
            _set_cached_reply(cache_key, reply)
            return reply
        except Exception as or_err:
            last_err = or_err

    if prompt_str:
        try:
            reply = call_free_no_key_ai(prompt_str, system_instruction)
            _set_cached_reply(cache_key, reply)
            return reply
        except Exception as fallback_err:
            last_err = fallback_err

    if last_err:
        record_error_lesson(f"AI_{task_tag}", last_err)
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
    except Exception as e:
        record_error_lesson("JSON_Parse", e)
        return default


# ==========================================
# এক্সপার্ট প্ল্যানিং ও নিরাপদ ডাইনামিক স্কিল রানার
# ==========================================
def expert_plan_task(user_goal, server_info=""):
    """নতুন বা জটিল কাজের জন্য ছোট ও বাস্তবসম্মত ধাপ তৈরি করে"""
    prompt = (
        f"কাজ: {normalize_casual_input(user_goal)}\n"
        f"সার্ভার অবস্থা: {server_info}\n"
        "ফ্রি সার্ভারের সীমাবদ্ধতা মাথায় রেখে সর্বোচ্চ ৩টি ছোট ও কার্যকর ধাপে পরিকল্পনা দাও।"
    )
    return call_gemini([{"parts": [{"text": prompt}]}], fast_mode=True, task_tag="expert_plan", max_output_tokens=250)


def run_safe_python_skill(code_str, context_data=None):
    """সীমিত ও নিরাপদ স্যান্ডবক্সে ছোট পাইথন লজিক চালায় (ক্ষতিকর মডিউল ব্লক করে)"""
    blocked = ("import os", "import sys", "subprocess", "shutil", "open(", "eval(", "exec(", "__import__")
    if any(b in code_str for b in blocked):
        return False, "নিরাপত্তার কারণে এই কোডটি চালানো যাবে না।"

    safe_builtins = {
        "len": len, "sum": sum, "min": min, "max": max, "round": round,
        "abs": abs, "str": str, "int": int, "float": float, "list": list,
        "dict": dict, "range": range, "sorted": sorted, "enumerate": enumerate
    }
    local_env = {"data": context_data or {}, "result": None}
    try:
        exec(code_str, {"__builtins__": safe_builtins}, local_env)
        return True, local_env.get("result")
    except Exception as e:
        record_error_lesson("Dynamic_Skill", e)
        return False, str(e)


# ==========================================
# ভাষা-নিরপেক্ষ ভয়েস ট্রান্সক্রিপশন, জিরো-টোকেন রাউটার ও ইন্টেন্ট ডিটেক্টর
# ==========================================
def transcribe_telegram_voice(voice_bytes):
    """বাংলা, ইংরেজি বা মিশ্র (বাংলিশ) ভয়েস হুবহু টেক্সটে রূপান্তর করে"""
    b64_audio = base64.b64encode(voice_bytes).decode("utf-8")
    contents = [{
        "parts": [
            {
                "text": (
                    "এই ভয়েস মেসেজটি মনোযোগ দিয়ে শোনো। বক্তা বাংলায় বললে বাংলায়, ইংরেজিতে বললে ইংরেজিতে, "
                    "এবং মিশ্র ভাষায় বললে সেভাবেই হুবহু ট্রান্সক্রাইব করো। অতিরিক্ত কোনো ব্যাখ্যা লিখবে না।"
                )
            },
            {"inline_data": {"mime_type": "audio/ogg", "data": b64_audio}}
        ]
    }]
    return call_gemini(contents, fast_mode=True, task_tag="voice_stt", max_output_tokens=300).strip()


def convert_foreign_time_to_bd(tz_name, hour_24, minute):
    try:
        foreign_tz = pytz.timezone(tz_name)
        bd_tz = pytz.timezone("Asia/Dhaka")
        now_foreign = datetime.now(foreign_tz).replace(hour=int(hour_24), minute=int(minute), second=0, microsecond=0)
        bd_dt = now_foreign.astimezone(bd_tz)
        return bd_dt.strftime("%H:%M")
    except Exception:
        return f"{int(hour_24):02d}:{int(minute):02d}"


def fast_zero_token_route(user_text, chat_id=None):
    """সহজ কমান্ডে AI কল না করেই ০ টোকেনে ইন্টেন্ট নির্ধারণ করে"""
    t = normalize_casual_input(user_text)
    tl = t.lower()

    if any(k in tl for k in ["স্ট্যাটাস", "status", "diag", "টোকেন রিপোর্ট", "মডেল কী", "কানেক্টেড"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "show_status", "aspect_ratio": "1:1", "clean_payload": t}

    if any(k in tl for k in ["/resume", "আগের কাজ", "মাঝখান থেকে", "রিজিউম"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "resume_task", "aspect_ratio": "1:1", "clean_payload": t}

    if any(w in tl for w in ["ক্যারোজেল", "কোরাসল", "১০টা ছবি", "10টা ছবি", "১০ টি ছবি", "10 টি ছবি", "১০টি প্রিভিউ", "একাধিক ছবি"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "create_carousel", "aspect_ratio": "1:1", "clean_payload": t}

    if chat_id and chat_id in LAST_USER_PHOTO and len(t) <= 50 and any(k in tl for k in ["পোস্ট করো", "পোস্ট দাও", "ফেসবুকে দাও", "পাবলিশ"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "publish_last_photo", "publish_target": "facebook", "aspect_ratio": "1:1", "clean_payload": t}

    if PENDING_DRAFTS and len(t) <= 45 and any(k in tl for k in ["ড্রাফট পোস্ট", "পেন্ডিং পোস্ট", "সব পাবলিশ", "অনুমোদন", "approve"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "publish_pending", "publish_target": "all", "aspect_ratio": "1:1", "clean_payload": t}

    if any(k in tl for k in ["এখনই কনটেন্ট", "দৈনিক প্যাকেজ", "generate now", "আজকের কনটেন্ট বানাও"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "generate_now", "aspect_ratio": "16:9", "clean_payload": t}

    if any(k in tl for k in ["ওয়েবসাইট বানাও", "website", "ল্যান্ডিং পেজ", "landing page"]):
        with TELEMETRY_LOCK:
            TOKEN_STATS["zero_token_routes"] += 1
        return {"action": "create_website", "aspect_ratio": "16:9", "clean_payload": t}

    return None


def analyze_user_intent(user_text, chat_id=None):
    fast_hit = fast_zero_token_route(user_text, chat_id=chat_id)
    if fast_hit:
        return fast_hit

    clean_text = normalize_casual_input(user_text)
    compact_ctx = get_compact_rules_and_lessons()
    history_ctx = get_compact_chat_history(chat_id) if chat_id else ""
    current_schedule = f"{BOT_MEMORY.get('post_time')} BD Time"
    has_draft = bool(PENDING_DRAFTS)
    has_last_photo = bool(chat_id and chat_id in LAST_USER_PHOTO)

    router_prompt = (
        "Intent Router। গ্রামার/বানান/বাংলিশ যাই হোক মূল উদ্দেশ্য বুঝে শুধু JSON দাও।\n"
        f"Context: {compact_ctx}\n"
        f"History:\n{history_ctx}\n"
        f"Schedule: {current_schedule} | Draft: {has_draft} | Photo: {has_last_photo}\n"
        f"Message: \"{clean_text}\"\n"
        "Actions: publish_last_photo, publish_pending, set_schedule, teach_rule, generate_now, "
        "create_preview_card, create_carousel, create_image, create_video, create_website, resume_task, show_status, general_task.\n"
        'JSON: {"action":"","publish_target":"all","aspect_ratio":"1:1","tz_iana":"Asia/Dhaka","hour_24":20,"minute":0,"human_time_label":"","clean_payload":""}'
    )

    raw = call_gemini([{"parts": [{"text": router_prompt}]}], fast_mode=True, task_tag="intent_router", max_output_tokens=220)
    parsed = safe_parse_json(raw)
    if parsed and parsed.get("action"):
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
        with MEMORY_LOCK:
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
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getChat?chat_id={STORAGE_CHANNEL_ID}", timeout=(10, 20)).json()
        pinned_text = (res.get("result") or {}).get("pinned_message", {}).get("text", "")
        if "#BOT_MEMORY_STATE" in pinned_text:
            raw_json = pinned_text.split("#BOT_MEMORY_STATE\n", 1)[1]
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                with MEMORY_LOCK:
                    BOT_MEMORY.update(loaded)
                    BOT_MEMORY.setdefault("error_lessons", [])
                    BOT_MEMORY.setdefault("instructions", [])
                    BOT_MEMORY.setdefault("past_topics", [])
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
# টেলিগ্রাম কমিউনিকেশন ও ফাইল হেল্পার
# ==========================================
def send_telegram_action(chat_id, action="typing"):
    if not TELEGRAM_TOKEN or not chat_id:
        return
    try:
        HTTP.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction",
            json={"chat_id": chat_id, "action": action},
            timeout=(3, 6)
        )
    except Exception:
        pass


def send_telegram_message(chat_id, text, reply_markup=None):
    if not TELEGRAM_TOKEN or not chat_id:
        return None
    text_str = str(text or "").strip()
    if not text_str:
        return None

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    chunks = [text_str[i:i + 3900] for i in range(0, len(text_str), 3900)]
    last_res = None
    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk}
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        try:
            r = HTTP.post(url, json=payload, timeout=(10, 25)).json()
            last_res = r
        except Exception as e:
            print(f"টেলিগ্রাম মেসেজ পাঠানোর ত্রুটি: {e}")
    return last_res


def send_telegram_photo(chat_id, photo_path, caption="", reply_markup=None):
    if not TELEGRAM_TOKEN or not photo_path or not os.path.exists(photo_path):
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    try:
        with open(photo_path, "rb") as f:
            data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            return HTTP.post(url, data=data, files={"photo": f}, timeout=(15, 60)).json()
    except Exception as e:
        print(f"টেলিগ্রাম ছবি পাঠানোর ত্রুটি: {e}")
        return None


def send_telegram_video(chat_id, video_path, caption="", reply_markup=None):
    if not TELEGRAM_TOKEN or not video_path or not os.path.exists(video_path):
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo"
    try:
        with open(video_path, "rb") as f:
            data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            return HTTP.post(url, data=data, files={"video": f}, timeout=(20, 120)).json()
    except Exception as e:
        print(f"টেলিগ্রাম ভিডিও পাঠানোর ত্রুটি: {e}")
        return None


def send_telegram_document(chat_id, doc_path, caption=""):
    if not TELEGRAM_TOKEN or not doc_path or not os.path.exists(doc_path):
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument"
    try:
        with open(doc_path, "rb") as f:
            return HTTP.post(
                url,
                data={"chat_id": chat_id, "caption": (caption or "")[:1000]},
                files={"document": f},
                timeout=(20, 90)
            ).json()
    except Exception as e:
        print(f"টেলিগ্রাম ডকুমেন্ট পাঠানোর ত্রুটি: {e}")
        return None


def download_telegram_file(file_id, save_path):
    if not TELEGRAM_TOKEN or not file_id:
        raise ValueError("TELEGRAM_TOKEN বা file_id পাওয়া যায়নি।")
    info = HTTP.get(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}",
        timeout=(10, 20)
    ).json()
    if not info.get("ok"):
        raise Exception(f"টেলিগ্রাম ফাইল তথ্য পাওয়া যায়নি: {info}")
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
    res = HTTP.get(dl_url, timeout=(15, 60))
    res.raise_for_status()
    with open(save_path, "wb") as f:
        f.write(res.content)
    return res.content


# ==========================================
# মিডিয়া ও গ্রাফিক্স ইঞ্জিন (প্রিভিউ কার্ড, ক্যারোজেল, ভিডিও)
# ==========================================
def _aspect_to_size(aspect_ratio="1:1"):
    if aspect_ratio == "16:9":
        return (1280, 720)
    if aspect_ratio == "9:16":
        return (720, 1280)
    return (1080, 1080)


def create_styled_card_image(title, subtitle="", badge="আপডেট", output_path="card.png", aspect_ratio="1:1", bg_theme=0):
    w, h = _aspect_to_size(aspect_ratio)
    palettes = [
        ((15, 23, 42), (30, 41, 59), (56, 189, 248)),
        ((24, 24, 27), (39, 39, 42), (244, 63, 94)),
        ((6, 78, 59), (17, 94, 89), (52, 211, 153)),
        ((49, 46, 129), (67, 56, 202), (167, 139, 250)),
    ]
    c_top, c_bot, accent = palettes[bg_theme % len(palettes)]

    img = Image.new("RGB", (w, h), c_top)
    draw = ImageDraw.Draw(img)

    # হালকা গ্রেডিয়েন্ট ব্যাকগ্রাউন্ড
    for y in range(0, h, 4):
        ratio = y / max(h, 1)
        r = int(c_top[0] + (c_bot[0] - c_top[0]) * ratio)
        g = int(c_top[1] + (c_bot[1] - c_top[1]) * ratio)
        b = int(c_top[2] + (c_bot[2] - c_top[2]) * ratio)
        draw.rectangle([(0, y), (w, y + 4)], fill=(r, g, b))

    # বর্ডার ও অ্যাকসেন্ট বার
    pad = int(min(w, h) * 0.06)
    draw.rounded_rectangle([pad, pad, w - pad, h - pad], radius=32, outline=accent, width=4)

    badge_font = load_safe_font(FONT_PATH, int(min(w, h) * 0.032))
    title_font = load_safe_font(FONT_PATH, int(min(w, h) * 0.068))
    sub_font = load_safe_font(FONT_REGULAR_PATH, int(min(w, h) * 0.038))

    # ব্যাজ
    draw.rounded_rectangle([pad + 40, pad + 40, pad + 280, pad + 100], radius=16, fill=accent)
    draw.text((pad + 60, pad + 52), str(badge)[:18], font=badge_font, fill=(15, 23, 42))

    # শিরোনাম
    wrap_chars = 24 if aspect_ratio == "1:1" else (34 if aspect_ratio == "16:9" else 18)
    wrapped_title = textwrap.wrap(str(title or "নতুন আপডেট"), width=wrap_chars)
    y_cursor = int(h * 0.28)
    for line in wrapped_title[:4]:
        draw.text((pad + 45, y_cursor), line, font=title_font, fill=(255, 255, 255))
        y_cursor += int(min(w, h) * 0.095)

    # সাবটাইটেল
    if subtitle:
        y_cursor += 24
        sub_wrap = textwrap.wrap(str(subtitle), width=wrap_chars + 12)
        for line in sub_wrap[:5]:
            draw.text((pad + 45, y_cursor), line, font=sub_font, fill=(203, 213, 225))
            y_cursor += int(min(w, h) * 0.056)

    # ফুটার
    draw.text((pad + 45, h - pad - 65), f"• {SERVER_NAME}", font=badge_font, fill=accent)
    img.save(output_path, "PNG", optimize=True)
    return output_path


def create_video_from_image(image_path, output_path="video.mp4", duration=4.0, aspect_ratio="1:1"):
    """র‍্যাম-সুরক্ষিত ভিডিও জেনারেটর (কম র‍্যাম হলে স্বয়ংক্রিয়ভাবে হালকা FPS ব্যবহার করে)"""
    w, h = _aspect_to_size(aspect_ratio)
    metrics = get_server_metrics()
    fps = 12 if metrics["free_ram_mb"] < 350 else 20

    base_img = Image.open(image_path).convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
    base_arr = np.array(base_img)

    def make_frame(t):
        # হালকা জুম-ইন অ্যানিমেশন
        zoom = 1.0 + (0.04 * (t / max(duration, 0.1)))
        zw, zh = int(w / zoom), int(h / zoom)
        x1 = (w - zw) // 2
        y1 = (h - zh) // 2
        cropped = base_img.crop((x1, y1, x1 + zw, y1 + zh)).resize((w, h), Image.Resampling.BILINEAR)
        return np.array(cropped)

    clip = None
    try:
        clip = VideoClip(make_frame, duration=duration)
        clip.write_videofile(
            output_path,
            fps=fps,
            codec="libx264",
            audio=False,
            preset="ultrafast",
            logger=None
        )
    finally:
        if clip:
            try:
                clip.close()
            except Exception:
                pass
        del base_arr
        gc.collect()
    return output_path


def generate_carousel_package(chat_id, topic):
    """একই টপিকে সর্বোচ্চ ১০টি স্লাইডের ক্যারোজেল বানিয়ে টেলিগ্রামে পাঠায় ও চাইলে Facebook-এ পোস্ট করে"""
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে আবার চেষ্টা করুন।")
        return

    ts = int(time.time())
    slide_paths = []
    try:
        send_telegram_action(chat_id, "upload_photo")
        send_telegram_message(chat_id, f"🎨 '{topic}' বিষয়ে ক্যারোজেল স্লাইড তৈরি হচ্ছে...")

        rules = get_compact_rules_and_lessons()
        prompt = (
            f"টপিক: {normalize_casual_input(topic)}\n{rules}\n"
            "একটি আকর্ষণীয় Facebook ক্যারোজেলের জন্য ৫ থেকে ১০টি স্লাইড ও একটি ক্যাপশন দাও। শুধু JSON দাও:\n"
            '{"caption":"","slides":[{"badge":"পয়েন্ট ১","title":"","subtitle":""}]}'
        )
        raw = call_gemini([{"parts": [{"text": prompt}]}], fast_mode=True, task_tag="carousel_plan", max_output_tokens=1000)
        parsed = safe_parse_json(raw, default={})
        slides = parsed.get("slides", [])[:10]
        caption = parsed.get("caption") or f"{topic}\n#bangla #update"

        if not slides:
            slides = [
                {"badge": "স্লাইড ১", "title": topic[:60], "subtitle": "গুরুত্বপূর্ণ তথ্য ও আপডেট"},
                {"badge": "স্লাইড ২", "title": "মূল পয়েন্ট", "subtitle": "বিস্তারিত জানতে ক্যাপশন পড়ুন"}
            ]

        for idx, s in enumerate(slides):
            p = f"carousel_{ts}_{idx}.png"
            create_styled_card_image(
                s.get("title", topic),
                s.get("subtitle", ""),
                s.get("badge", f"স্লাইড {idx + 1}"),
                output_path=p,
                aspect_ratio="1:1",
                bg_theme=idx
            )
            slide_paths.append(p)
            send_telegram_photo(chat_id, p, caption=f"স্লাইড {idx + 1}/{len(slides)}: {s.get('title', '')}")

        record_past_topic(topic)
        if FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN:
            fb_ok, fb_msg = publish_facebook_carousel(slide_paths, caption)
            icon = "✅" if fb_ok else "❌"
            send_telegram_message(chat_id, f"{icon} ক্যারোজেল রিপোর্ট: {fb_msg}")
        else:
            send_telegram_message(chat_id, f"✅ {len(slide_paths)}টি স্লাইড তৈরি হয়েছে!\n\n📝 প্রস্তাবিত ক্যাপশন:\n{caption}")
    except Exception as e:
        record_error_lesson("Carousel_Gen", e)
        send_telegram_message(chat_id, f"❌ ক্যারোজেল তৈরিতে সমস্যা: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(*slide_paths)


def create_bangla_pdf(title, body_text, output_path="doc.pdf"):
    """বাংলা ও ইংরেজি টেক্সটসহ নিরাপদ PDF তৈরি করে"""
    c = canvas.Canvas(output_path, pagesize=A4)
    width, height = A4

    font_name = "Helvetica"
    if os.path.exists(FONT_REGULAR_PATH):
        try:
            pdfmetrics.registerFont(TTFont("NotoBangla", FONT_REGULAR_PATH))
            font_name = "NotoBangla"
        except Exception:
            pass

    c.setFont(font_name, 16)
    c.drawString(50, height - 60, str(title)[:80])
    c.setFont(font_name, 11)
    y = height - 95

    for para in str(body_text).splitlines():
        wrapped = textwrap.wrap(para, width=78) or [""]
        for line in wrapped:
            if y < 50:
                c.showPage()
                c.setFont(font_name, 11)
                y = height - 60
            c.drawString(50, y, line)
            y -= 17
    c.save()
    return output_path


# ==========================================
# চেকপয়েন্ট-যুক্ত ওয়েবসাইট জেনারেটর (মাঝপথে বন্ধ হলে সেখান থেকেই শুরু!)
# ==========================================
def generate_full_website(chat_id, request_text, resume_state=None):
    """৪ ধাপে (Plan -> HTML Draft -> Verify -> Package) স্মার্ট ওয়েবসাইট তৈরি ও অটো-রিজিউম"""
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে /resume দিয়ে আবার শুরু করুন।")
        return

    ts = int(time.time())
    html_path = f"site_{ts}.html"
    zip_path = f"site_{ts}.zip"
    state = resume_state or {"step": 0, "request": request_text, "plan": "", "html": ""}

    try:
        req_text = state.get("request") or request_text
        send_telegram_action(chat_id, "typing")

        # ধাপ ১: পরিকল্পনা
        if state["step"] < 1:
            send_telegram_message(chat_id, "🧭 ধাপ ১/৩: ওয়েবসাইটের আধুনিক স্ট্রাকচার ও ডিজাইন প্ল্যান করা হচ্ছে...")
            plan = expert_plan_task(req_text, server_info=json.dumps(get_server_metrics()))
            state["plan"] = plan
            state["step"] = 1
            save_task_checkpoint(chat_id, "website", 1, state)

        # ধাপ ২: সম্পূর্ণ HTML/CSS/JS তৈরি (Smart মডেল দিয়ে)
        if state["step"] < 2:
            send_telegram_message(chat_id, "💻 ধাপ ২/৩: সম্পূর্ণ রেসপন্সিভ HTML/CSS/JS কোড তৈরি করা হচ্ছে...")
            build_prompt = (
                f"নিচের চাহিদা অনুযায়ী একটি আধুনিক, প্রিমিয়াম, মোবাইল-ফ্রেন্ডলি সিঙ্গেল-ফাইল HTML ওয়েবসাইট বানাও।\n"
                f"চাহিদা: {normalize_casual_input(req_text)}\n"
                f"পরিকল্পনা: {state.get('plan', '')}\n"
                "সব CSS ও JS একই ফাইলের ভেতর দাও। শুধুমাত্র সম্পূর্ণ <!DOCTYPE html>...</html> কোড দেবে।"
            )
            raw_html = call_gemini([{"parts": [{"text": build_prompt}]}], fast_mode=False, task_tag="website_draft", max_output_tokens=4000)
            cleaned_html = re.sub(r"^```(?:html)?\s*", "", raw_html.strip(), flags=re.IGNORECASE)
            cleaned_html = re.sub(r"\s*```$", "", cleaned_html.strip())
            state["html"] = cleaned_html
            state["step"] = 2
            save_task_checkpoint(chat_id, "website", 2, state)

        # ধাপ ৩: প্যাকেজিং ও লাইভ প্রিভিউ সেভ
        html_code = state.get("html", "")
        if "<html" not in html_code.lower():
            raise Exception("বৈধ HTML কোড তৈরি হয়নি।")

        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_code)

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(html_path, arcname="index.html")

        site_id = f"site_{ts}"
        WEBSITE_PREVIEWS[site_id] = {
            "html": html_code,
            "info": req_text[:100],
            "created_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M")
        }
        clear_task_checkpoint(chat_id)

        preview_note = f"\n🌐 লাইভ প্রিভিউ: {SELF_URL}/preview/{site_id}" if SELF_URL else ""
        send_telegram_document(chat_id, zip_path, caption=f"✅ আপনার ওয়েবসাইট প্রস্তুত!{preview_note}")
    except Exception as e:
        record_error_lesson("Website_Gen", e)
        send_telegram_message(
            chat_id,
            f"⚠️ ওয়েবসাইট তৈরির কাজ মাঝপথে থেমে গেছে (ধাপ {state.get('step', 0)} পর্যন্ত সেভ আছে)।\n"
            f"ত্রুটি: {e}\n"
            "💡 আবার ঠিক সেখান থেকে শুরু করতে `/resume` লিখুন।"
        )
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(html_path, zip_path)


# ==========================================
# প্যারালাল দৈনিক কনটেন্ট প্যাকেজ (Facebook + YouTube)
# ==========================================
def generate_daily_content_package(chat_id, topic_hint=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে চেষ্টা করুন।")
        return

    ts = int(time.time())
    fb_photo_path = f"daily_fb_{ts}.png"
    fb_video_path = f"daily_reel_{ts}.mp4"
    yt_thumb_path = f"daily_yt_thumb_{ts}.png"

    try:
        send_telegram_action(chat_id, "typing")
        send_telegram_message(chat_id, "🚀 প্যারালাল সাব-এজেন্টের মাধ্যমে দৈনিক কনটেন্ট প্যাকেজ তৈরি হচ্ছে...")

        with MEMORY_LOCK:
            past = BOT_MEMORY.get("past_topics", [])[-10:]
        avoid_str = ", ".join(past) if past else "নেই"
        rules = get_compact_rules_and_lessons()

        prompt = (
            f"ইঙ্গিত: {topic_hint or 'বাংলাদেশের দর্শকদের জন্য একটি কার্যকর ও ট্রেন্ডিং টিপস/আপডেট'}\n"
            f"আগের ব্যবহৃত টপিক (এড়িয়ে চলো): {avoid_str}\n"
            f"{rules}\n"
            "শুধু JSON দাও:\n"
            '{"topic":"","badge":"টিপস","card_title":"","card_subtitle":"",'
            '"fb_photo_caption":"","fb_reel_caption":"","yt_title":"","yt_description":""}'
        )
        raw = call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, task_tag="daily_package", max_output_tokens=900)
        pkg = safe_parse_json(raw)
        if not pkg:
            raise Exception("কনটেন্ট JSON তৈরি করা যায়নি।")

        topic = pkg.get("topic") or pkg.get("card_title") or "নতুন আপডেট"
        record_past_topic(topic)

        # ১ম ধাপ: Facebook কার্ড (1:1) ও YouTube থাম্বনেইল (16:9) সমান্তরালে তৈরি
        f_fb_img = SUB_AGENT_POOL.submit(
            create_styled_card_image,
            pkg.get("card_title", topic),
            pkg.get("card_subtitle", ""),
            pkg.get("badge", "আপডেট"),
            fb_photo_path,
            "1:1",
            ts % 4
        )
        f_yt_img = SUB_AGENT_POOL.submit(
            create_styled_card_image,
            pkg.get("yt_title", topic),
            pkg.get("card_subtitle", ""),
            "YouTube",
            yt_thumb_path,
            "16:9",
            (ts + 1) % 4
        )
        f_fb_img.result()
        f_yt_img.result()

        # ২য় ধাপ: 1:1 রিল ভিডিও তৈরি
        create_video_from_image(fb_photo_path, fb_video_path, duration=4.0, aspect_ratio="1:1")

        # টেলিগ্রামে পাঠিয়ে file_id সংগ্রহ
        p_res = send_telegram_photo(chat_id, fb_photo_path, caption=f"📘 Facebook পোস্ট ড্রাফট:\n{pkg.get('fb_photo_caption', '')}")
        v_res = send_telegram_video(chat_id, fb_video_path, caption=f"🎬 1:1 Reel ড্রাফট:\n{pkg.get('fb_reel_caption', '')}")
        t_res = send_telegram_photo(chat_id, yt_thumb_path, caption=f"▶️ YouTube থাম্বনেইল: {pkg.get('yt_title', '')}")

        draft_id = f"draft_{ts}"
        PENDING_DRAFTS[draft_id] = {
            "package": pkg,
            "fb_photo_file_id": ((p_res or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"),
            "fb_video_file_id": (v_res or {}).get("result", {}).get("video", {}).get("file_id"),
            "yt_thumb_file_id": ((t_res or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"),
            "created_at": time.time()
        }

        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ সব পাবলিশ", "callback_data": f"pub_all:{draft_id}"},
                    {"text": "📘 শুধু Facebook", "callback_data": f"pub_fb:{draft_id}"}
                ],
                [
                    {"text": "▶️ শুধু YouTube", "callback_data": f"pub_yt:{draft_id}"},
                    {"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{draft_id}"}
                ]
            ]
        }
        send_telegram_message(chat_id, f"ড্রাফট প্রস্তুত (`{draft_id}`)। নিচের বাটন থেকে অনুমোদন করুন:", reply_markup=keyboard)
    except Exception as e:
        record_error_lesson("Daily_Package", e)
        send_telegram_message(chat_id, f"❌ কনটেন্ট প্যাকেজ তৈরিতে ত্রুটি: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(fb_photo_path, fb_video_path, yt_thumb_path)
# ==========================================
# ডায়াগনস্টিক ও টোকেন অডিট রিপোর্ট
# ==========================================
def build_status_report():
    metrics = get_server_metrics()
    fast_models = get_available_gemini_models(fast_mode=True)[:3]
    smart_models = get_available_gemini_models(fast_mode=False)[:3]

    with TELEMETRY_LOCK:
        total_p = TOKEN_STATS["total_prompt_tokens"]
        total_o = TOKEN_STATS["total_output_tokens"]
        cache_hits = TOKEN_STATS["cache_hits"]
        zero_routes = TOKEN_STATS["zero_token_routes"]
        by_task = dict(TOKEN_STATS["by_task"])

    top_task = "নেই"
    if by_task:
        sorted_tasks = sorted(by_task.items(), key=lambda x: x[1]["prompt"] + x[1]["output"], reverse=True)
        name, tdata = sorted_tasks[0]
        top_task = f"{name} ({tdata['prompt'] + tdata['output']} টোকেন)"

    with MEMORY_LOCK:
        rules_cnt = len(BOT_MEMORY.get("instructions", []))
        err_cnt = len(BOT_MEMORY.get("error_lessons", []))
        topics_cnt = len(BOT_MEMORY.get("past_topics", []))
        post_time = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)
        has_checkpoint = bool(TASK_CHECKPOINTS)

    return (
        f"🤖 {SERVER_NAME} ({SERVER_ROLE}) — সিস্টেম রিপোর্ট\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"⏱ চালু আছে: {START_TIME} থেকে\n"
        f"💾 ফ্রি র‍্যাম: {metrics['free_ram_mb']} MB | ডিস্ক: {metrics['free_disk_mb']} MB\n"
        f"📅 ডেইলি পোস্ট সময়: {post_time} (BD Time)\n\n"
        f"⚡ দ্রুত মডেল: {', '.join(fast_models) if fast_models else 'খুঁজছে / ফলব্যাক মোড'}\n"
        f"🧠 বুদ্ধিমান মডেল: {', '.join(smart_models) if smart_models else 'খুঁজছে / ফলব্যাক মোড'}\n\n"
        f"📊 টোকেন ও স্পিড অডিট:\n"
        f"• মোট ইনপুট টোকেন: {total_p}\n"
        f"• মোট আউটপুট টোকেন: {total_o}\n"
        f"• ক্যাশ হিট (০ টোকেন): {cache_hits} বার\n"
        f"• ফাস্ট রাউট (০ টোকেন): {zero_routes} বার\n"
        f"• সর্বোচ্চ খরচ: {top_task}\n\n"
        f"🧠 মেমোরি: {rules_cnt}টি নিয়ম | {err_cnt}টি ভুলের শিক্ষা | {topics_cnt}টি অতীত টপিক\n"
        f"📌 পেন্ডিং ড্রাফট: {len(PENDING_DRAFTS)} | চেকপয়েন্ট: {'আছে (/resume)' if has_checkpoint else 'নেই'}"
    )


# ==========================================
# ইন্টেন্ট এক্সিকিউটর ও রিজিউম হ্যান্ডলার
# ==========================================
def execute_user_intent(chat_id, intent, original_text):
    action = intent.get("action", "general_task")
    payload = intent.get("clean_payload") or original_text
    aspect = intent.get("aspect_ratio", "1:1")

    if action == "show_status":
        send_telegram_message(chat_id, build_status_report())
        return

    if action == "resume_task":
        with MEMORY_LOCK:
            cp = TASK_CHECKPOINTS.get(str(chat_id))
        if not cp:
            send_telegram_message(chat_id, "ℹ️ রিজিউম করার মতো কোনো অসমাপ্ত কাজ পাওয়া যায়নি।")
            return
        if cp.get("task") == "website":
            send_telegram_message(chat_id, f"🔄 ওয়েবসাইটের কাজ ধাপ {cp.get('step', 0)} থেকে আবার শুরু করা হচ্ছে...")
            SUB_AGENT_POOL.submit(generate_full_website, chat_id, cp["data"].get("request", ""), cp["data"])
        else:
            send_telegram_message(chat_id, f"ℹ️ অসমাপ্ত কাজ ({cp.get('task')}) পাওয়া গেছে, কিন্তু অটো-রিজিউম সাপোর্ট নেই।")
        return

    if action == "teach_rule":
        clean_rule = str(payload).strip()
        with MEMORY_LOCK:
            if clean_rule and clean_rule not in BOT_MEMORY["instructions"]:
                BOT_MEMORY["instructions"].append(clean_rule)
        sync_memory_to_channel(note_text=f"নতুন নিয়ম: {clean_rule}")
        send_telegram_message(chat_id, f"✅ মনে রাখলাম! নতুন নিয়ম সেভ করা হয়েছে:\n\"{clean_rule}\"")
        return

    if action == "set_schedule":
        bd_time = convert_foreign_time_to_bd(
            intent.get("tz_iana", "Asia/Dhaka"),
            intent.get("hour_24", 20),
            intent.get("minute", 0)
        )
        with MEMORY_LOCK:
            BOT_MEMORY["post_time"] = bd_time
        sync_memory_to_channel(note_text=f"পোস্টের সময় পরিবর্তন: {bd_time} BD Time")
        send_telegram_message(chat_id, f"⏰ ডেইলি অটো-পোস্টের সময় সেট হয়েছে: **{bd_time} (বাংলাদেশ সময়)**")
        return

    if action == "publish_last_photo":
        last_photo = LAST_USER_PHOTO.get(chat_id)
        if not last_photo:
            send_telegram_message(chat_id, "কোনো সাম্প্রতিক ছবি পাওয়া যায়নি। আগে একটি ছবি পাঠান।")
            return
        SUB_AGENT_POOL.submit(post_saved_photo_to_facebook, chat_id, last_photo["file_id"], original_text)
        return

    if action == "publish_pending":
        if not PENDING_DRAFTS:
            send_telegram_message(chat_id, "বর্তমানে কোনো পেন্ডিং ড্রাফট নেই।")
            return
        latest_draft_id = list(PENDING_DRAFTS.keys())[-1]
        target = intent.get("publish_target", "all")
        SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, latest_draft_id, target)
        return

    if action == "generate_now":
        if not dispatch_heavy_task_to_best_server("generate_now", chat_id, payload, aspect):
            SUB_AGENT_POOL.submit(generate_daily_content_package, chat_id, payload)
        return

    if action == "create_carousel":
        if not dispatch_heavy_task_to_best_server("create_carousel", chat_id, payload, "1:1"):
            SUB_AGENT_POOL.submit(generate_carousel_package, chat_id, payload)
        return

    if action == "create_website":
        if not dispatch_heavy_task_to_best_server("create_website", chat_id, payload, "16:9"):
            SUB_AGENT_POOL.submit(generate_full_website, chat_id, payload)
        return

    if action in ("create_preview_card", "create_image"):
        ts = int(time.time())
        card_path = f"card_{ts}.png"
        try:
            create_styled_card_image(payload[:70], "আপনার নির্দেশনা অনুযায়ী তৈরি", "আপডেট", card_path, aspect_ratio=aspect, bg_theme=ts % 4)
            send_telegram_photo(chat_id, card_path, caption=f"✅ তৈরি হয়েছে ({aspect})")
        finally:
            free_memory_and_files(card_path)
        return

    if action == "create_video":
        ts = int(time.time())
        card_path = f"vcard_{ts}.png"
        vid_path = f"vid_{ts}.mp4"
        try:
            send_telegram_message(chat_id, "🎬 ভিডিও রেন্ডার হচ্ছে...")
            create_styled_card_image(payload[:70], "অ্যানিমেটেড ক্লিপ", "ভিডিও", card_path, aspect_ratio=aspect, bg_theme=ts % 4)
            create_video_from_image(card_path, vid_path, duration=4.0, aspect_ratio=aspect)
            send_telegram_video(chat_id, vid_path, caption=f"✅ ভিডিও প্রস্তুত ({aspect})")
        finally:
            free_memory_and_files(card_path, vid_path)
        return

    # সাধারণ প্রশ্ন ও কনভারসেশনাল উত্তর (History সহ)
    send_telegram_action(chat_id, "typing")
    compact_rules = get_compact_rules_and_lessons()
    history_ctx = get_compact_chat_history(chat_id)
    prompt = (
        f"{compact_rules}\n"
        f"আগের কথা:\n{history_ctx}\n"
        f"ইউজারের প্রশ্ন: {normalize_casual_input(original_text)}"
    )
    reply = call_gemini(
        [{"parts": [{"text": prompt}]}],
        fast_mode=True,
        enable_web_search=("খবর" in original_text or "আজ" in original_text or "দাম" in original_text),
        task_tag="general_chat",
        max_output_tokens=600
    )
    add_chat_turn(chat_id, "Assistant", reply)
    send_telegram_message(chat_id, reply)


def process_telegram_update(update):
    if is_duplicate_update(update.get("update_id")):
        return

    # ইনলাইন বাটন (Callback Query)
    if "callback_query" in update:
        cq = update["callback_query"]
        cq_id = cq.get("id")
        data = cq.get("data", "")
        chat_id = (cq.get("message") or {}).get("chat", {}).get("id")

        if TELEGRAM_TOKEN and cq_id:
            try:
                HTTP.post(
                    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery",
                    json={"callback_query_id": cq_id, "text": "কমান্ড গ্রহণ করা হয়েছে..."},
                    timeout=(5, 10)
                )
            except Exception:
                pass

        if not is_authorized_user(chat_id):
            return

        if ":" in data:
            cmd, draft_id = data.split(":", 1)
            if cmd == "pub_all":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, draft_id, "all")
            elif cmd == "pub_fb":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, draft_id, "facebook")
            elif cmd == "pub_yt":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, draft_id, "youtube")
            elif cmd == "pub_cancel":
                PENDING_DRAFTS.pop(draft_id, None)
                send_telegram_message(chat_id, f"🗑 ড্রাফট `{draft_id}` বাতিল করা হয়েছে।")
        return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return

    chat_id = (msg.get("chat") or {}).get("id")
    if not is_authorized_user(chat_id):
        send_telegram_message(chat_id, "⛔ এই বটটি শুধুমাত্র অনুমোদিত অ্যাডমিনের জন্য।")
        return

    # ছবি আপলোড হলে মনে রাখা
    if "photo" in msg:
        file_id = msg["photo"][-1]["file_id"]
        caption = (msg.get("caption") or "").strip()
        LAST_USER_PHOTO[chat_id] = {"file_id": file_id, "caption": caption, "timestamp": time.time()}
        archive_file_to_channel(file_id, "photo", caption)
        if caption:
            add_chat_turn(chat_id, "User", f"[ছবি পাঠিয়েছে] {caption}")
            intent = analyze_user_intent(caption, chat_id=chat_id)
            execute_user_intent(chat_id, intent, caption)
        else:
            send_telegram_message(chat_id, "📸 ছবিটি সংরক্ষিত হয়েছে! এটি Facebook-এ পোস্ট করতে চাইলে লিখুন: \"পোস্ট করো\"।")
        return

    # ভয়েস মেসেজ (বাংলা / ইংরেজি / বাংলিশ)
    user_text = (msg.get("text") or "").strip()
    if "voice" in msg and not user_text:
        send_telegram_action(chat_id, "typing")
        ts = int(time.time())
        ogg_path = f"voice_{ts}.ogg"
        try:
            voice_bytes = download_telegram_file(msg["voice"]["file_id"], ogg_path)
            user_text = transcribe_telegram_voice(voice_bytes)
            send_telegram_message(chat_id, f"🎙 যা শুনলাম: {user_text}")
        except Exception as e:
            send_telegram_message(chat_id, f"❌ ভয়েস বুঝতে সমস্যা হয়েছে: {e}")
            return
        finally:
            free_memory_and_files(ogg_path)

    if not user_text:
        return

    # স্পেশাল কমান্ড
    if user_text.startswith("/reset_cache"):
        RESPONSE_CACHE.clear()
        with QUARANTINE_LOCK:
            QUARANTINED_MODELS.clear()
        SUB_AGENT_POOL.submit(refresh_gemini_models_cache)
        send_telegram_message(chat_id, "🧹 ক্যাশ ও কোয়ারেন্টিন পরিষ্কার করা হয়েছে এবং মডেল তালিকা নতুন করে যাচাই হচ্ছে।")
        return

    if user_text.startswith("/start"):
        send_telegram_message(
            chat_id,
            "👋 স্বাগতম! আমি আপনার স্বয়ংক্রিয় AI এজেন্ট।\n"
            "বাংলা, ইংরেজি, বাংলিশ বা ভয়েসে যা খুশি বলুন—আমি বুঝে কাজ করব।\n\n"
            "• `/diag` বা `স্ট্যাটাস` — টোকেন ও স্পিড রিপোর্ট\n"
            "• `/resume` — মাঝপথে থেমে যাওয়া কাজ শুরু\n"
            "• `/reset_cache` — ক্যাশ ও মডেল রিফ্রেশ"
        )
        return

    send_telegram_action(chat_id, "typing")
    add_chat_turn(chat_id, "User", user_text)
    intent = analyze_user_intent(user_text, chat_id=chat_id)
    execute_user_intent(chat_id, intent, user_text)


# ==========================================
# ব্যাকগ্রাউন্ড লুপসমূহ (ডেইলি শিডিউলার ও ফেইলড পোস্ট অটো-রিট্রাই)
# ==========================================
def background_scheduler_loop():
    global LAST_TRIGGERED_STAMP
    bd_tz = pytz.timezone("Asia/Dhaka")
    while True:
        try:
            now_bd = datetime.now(bd_tz)
            stamp = now_bd.strftime("%Y-%m-%d %H:%M")
            target_time = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)

            if ADMIN_CHAT_ID and now_bd.strftime("%H:%M") == target_time and LAST_TRIGGERED_STAMP != stamp:
                LAST_TRIGGERED_STAMP = stamp
                SUB_AGENT_POOL.submit(generate_daily_content_package, ADMIN_CHAT_ID, "আজকের সেরা আপডেট")
        except Exception as e:
            print(f"শিডিউলার ত্রুটি: {e}")
        time.sleep(30)


def background_retry_loop():
    while True:
        try:
            now = time.time()
            due_items = []
            with MEMORY_LOCK:
                remaining = []
                for item in FAILED_PUBLISH_QUEUE:
                    if item["next_try"] <= now and item["retries"] < 2:
                        due_items.append(item)
                    elif item["retries"] < 2:
                        remaining.append(item)
                FAILED_PUBLISH_QUEUE[:] = remaining

            for item in due_items:
                item["retries"] += 1
                if item["type"] == "fb_saved_photo":
                    post_saved_photo_to_facebook(
                        item["chat_id"],
                        item["payload"]["file_id"],
                        item["payload"].get("instruction", "")
                    )
        except Exception as e:
            print(f"অটো-রিট্রাই লুপ ত্রুটি: {e}")
        time.sleep(60)


# ==========================================
# Flask ওয়েব রুট ও ওয়েবহুক এন্ডপয়েন্ট
# ==========================================
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "status": "running",
        "server": SERVER_NAME,
        "role": SERVER_ROLE,
        "start_time": START_TIME
    })


@app.route("/health", methods=["GET"])
def health():
    return jsonify(get_server_metrics())


@app.route("/preview/<site_id>", methods=["GET"])
def preview_website(site_id):
    site = WEBSITE_PREVIEWS.get(site_id)
    if not site:
        return Response("<h1>প্রিভিউ পাওয়া যায়নি বা মেয়াদ শেষ হয়েছে।</h1>", status=404, mimetype="text/html")
    return Response(site["html"], mimetype="text/html")


@app.route("/execute", methods=["POST"])
def worker_execute():
    data = request.get_json(silent=True) or {}
    if data.get("secret") != WORKER_SECRET:
        return jsonify({"error": "unauthorized"}), 403
    task_type = data.get("task_type")
    chat_id = data.get("chat_id")
    payload = data.get("payload", "")

    if task_type == "generate_now":
        SUB_AGENT_POOL.submit(generate_daily_content_package, chat_id, payload)
    elif task_type == "create_carousel":
        SUB_AGENT_POOL.submit(generate_carousel_package, chat_id, payload)
    elif task_type == "create_website":
        SUB_AGENT_POOL.submit(generate_full_website, chat_id, payload)
    return jsonify({"ok": True, "server": SERVER_NAME})


@app.route("/telegram/<token>", methods=["POST"])
def telegram_webhook_with_token(token=None):
    update = request.get_json(silent=True) or {}
    SUB_AGENT_POOL.submit(process_telegram_update, update)
    return jsonify({"ok": True})
    
@app.route("/fb_webhook", methods=["GET", "POST"])
def facebook_webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        if mode == "subscribe" and token == FB_VERIFY_TOKEN:
            return challenge, 200
        return "Forbidden", 403
    return "EVENT_RECEIVED", 200


def startup_init():
    load_memory_from_channel()
    if GEMINI_API_KEY:
        threading.Thread(target=background_model_cache_loop, daemon=True).start()
    if SERVER_ROLE == "PRIMARY":
        threading.Thread(target=background_scheduler_loop, daemon=True).start()
        threading.Thread(target=background_retry_loop, daemon=True).start()


startup_init()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, threaded=True)
