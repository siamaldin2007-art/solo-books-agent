import os
import io
import re
import gc
import time
import json
import asyncio
import hashlib
import zipfile
import base64
import shutil
import textwrap
import urllib.parse
import threading
import subprocess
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
    import edge_tts
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False

try:
    from moviepy.editor import VideoClip, ImageClip, AudioFileClip
except ImportError:
    from moviepy import VideoClip, ImageClip, AudioFileClip

from flask import Flask, jsonify, request, Response

app = Flask(__name__)

# ==========================================
# র‍্যাম, স্টোরেজ সুরক্ষা, লক ও প্যারালাল পুল
# ==========================================
HEAVY_TASK_LOCK = threading.Semaphore(1)
MEMORY_LOCK = threading.Lock()
TELEMETRY_LOCK = threading.Lock()
UPDATE_GUARD_LOCK = threading.Lock()
SUB_AGENT_POOL = ThreadPoolExecutor(max_workers=3)


def free_memory_and_files(*file_paths):
    for path in set(p for p in file_paths if p and isinstance(p, str)):
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
    gc.collect()


def create_resilient_session():
    session = requests.Session()
    retry_strategy = Retry(
        total=3, backoff_factor=1.2,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST", "PUT", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=25, pool_maxsize=25)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


HTTP = create_resilient_session()

# ==========================================
# Environment Variables
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
CUSTOM_OPENAI_BASE_URL = os.environ.get("CUSTOM_OPENAI_BASE_URL", "")
CUSTOM_OPENAI_API_KEY = os.environ.get("CUSTOM_OPENAI_API_KEY", "")
CUSTOM_OPENAI_MODEL = os.environ.get("CUSTOM_OPENAI_MODEL", "")

STORAGE_CHANNEL_ID = os.environ.get("STORAGE_CHANNEL_ID")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
DEFAULT_POST_TIME = os.environ.get("POST_TIME", "08:00")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_USERNAME = os.environ.get("GITHUB_USERNAME", "")
GITHUB_PRIVATE_REPO = os.environ.get("GITHUB_PRIVATE_REPO", "")
GITHUB_PAGES_REPO = os.environ.get("GITHUB_PAGES_REPO", "")

# একক ও আনলিমিটেড মাল্টি-পেজ / মাল্টি-চ্যানেল সাপোর্ট
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_PAGE_ACCESS_TOKEN = os.environ.get("FB_PAGE_ACCESS_TOKEN")
FB_VERIFY_TOKEN = os.environ.get("FB_VERIFY_TOKEN", "my_secret_token_123")
FB_PAGES_JSON = os.environ.get("FB_PAGES_JSON", "")

YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN")
YT_CHANNELS_JSON = os.environ.get("YT_CHANNELS_JSON", "")

SERVER_NAME = os.environ.get("SERVER_NAME", "Primary-Server")
SERVER_ROLE = os.environ.get("SERVER_ROLE", "PRIMARY").upper()
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SPACE_HOST") or os.environ.get("APP_URL", "")
if SELF_URL and not SELF_URL.startswith("http"):
    SELF_URL = f"https://{SELF_URL}"

FONT_PATH = "NotoSansBengali-Bold.ttf"
FONT_REGULAR_PATH = "NotoSansBengali-Regular.ttf"

# কঠোর ১০০% বাংলা-অনলি ও সেলফ-অ্যাওয়ারনেস সিস্টেম প্রম্পট
STRICT_SYSTEM_PROMPT = (
    "তুমি 'Solo Books' এবং যুক্ত থাকা সকল Facebook পেজ ও YouTube চ্যানেলের বুদ্ধিমান, এক্সপার্ট ও সৎ বাংলা AI এজেন্ট। "
    "কঠোর নিয়ম:\n"
    "১. তুমি সর্বদা ১০০% খাঁটি ও সাবলীল বাংলায় উত্তর দেবে। কোনো অবস্থাতেই চীনা (Chinese), স্প্যানিশ (Spanish), জার্মান (German) বা অন্য কোনো বিদেশি ভাষার শব্দ ব্যবহার করবে না।\n"
    "২. শুধুমাত্র টেকনিক্যাল টার্ম (যেমন: API, YouTube, Facebook, GitHub, PDF, Render) প্রয়োজন হলে ইংরেজিতে লিখতে পারবে।\n"
    "৩. তোমার সক্ষমতা সম্পর্কে সৎ থাকবে:\n"
    "   - তুমি যা সরাসরি পারো: ১:১ প্রমোশনাল ছবি ও ১০ সেকেন্ডের রিলস ভিডিও তৈরি, ছবিতে লোগো/সিম্বল বসানো, ইউটিউব ভিডিও ও থাম্বনেইল তৈরি, টপিক ও অডিয়েন্স রিসার্চ, নির্দিষ্ট বা সকল Facebook পেজ ও YouTube চ্যানেলে পোস্ট পাবলিশ, কমেন্টে অটো-রিপ্লাই (AI ও PDF ইবুক), PDF থেকে প্রিভিউ কার্ড বানানো, ওয়েবসাইট বানানো ও GitHub Pages-এ ডিপ্লয় করা, ভয়েস মেসেজ শোনা ও বোঝা, এবং নতুন নিয়ম মেমোরিতে সেভ করা।\n"
    "   - তুমি যা সরাসরি পারো না: সরাসরি Facebook পেজের Admin/ইন্টারনাল সেটিংস বদলানো বা টোকেন ছাড়া বাইরের অ্যাপে লগইন করা।\n"
    "৪. ব্যবহারকারী যা জানতে চাইছে ঠিক সেটারই সরাসরি, সংক্ষিপ্ত ও নির্ভুল উত্তর দেবে।"
)

# ==========================================
# ইন-মেমোরি স্টেট (আনলিমিটেড পেজ ও চ্যানেলসহ)
# ==========================================
BOT_MEMORY = {
    "instructions": [],
    "error_lessons": [],
    "past_topics": [],
    "page_symbol_file_id": None,
    "saved_docs": [],
    "deployed_sites": [],
    "video_series": [],
    "performance_notes": [],
    "previous_registry": None,
    "pending_whats_new": None,
    "last_research_date": "",
    "fb_pages": [],      # [{"name": "Solo Books", "page_id": "...", "access_token": "..."}]
    "yt_channels": [],   # [{"name": "Main Channel", "client_id": "...", "client_secret": "...", "refresh_token": "..."}]
    "model_registry": {
        "preferred_text_provider": "auto",
        "github_model": os.environ.get("GITHUB_MODEL", "gpt-4o-mini"),
        "groq_model": os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "openrouter_model": os.environ.get("OPENROUTER_MODEL", "openrouter/free"),
        "custom_model": CUSTOM_OPENAI_MODEL,
        "voice_us_male": "en-US-ChristopherNeural",
        "voice_us_female": "en-US-AriaNeural",
        "voice_bn_male": "bn-BD-PradeepNeural",
        "voice_bn_female": "bn-BD-NabanitaNeural",
        "image_provider": "pollinations"
    },
    "post_time": DEFAULT_POST_TIME,
    "timezone_note": "Bangladesh Time (Asia/Dhaka)"
}

PENDING_DRAFTS = {}
PENDING_MONTHLY_UPDATE = {}
LAST_USER_PHOTO = {}
WEBSITE_PREVIEWS = {}
PROCESSED_UPDATES = deque(maxlen=250)
PROCESSED_FB_COMMENTS = deque(maxlen=300)
LAST_ALERT_TIME = {}

LAST_TRIGGERED_STAMP = None
START_TIME = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p")
DYNAMIC_MODEL_CACHE = {"fast_models": [], "smart_models": [], "last_updated": 0}
MODEL_CACHE_LOCK = threading.Lock()
QUARANTINED_MODELS = {}
QUARANTINE_LOCK = threading.Lock()
RESPONSE_CACHE = {}
CACHE_TTL_SECONDS = 1800


def get_all_fb_pages():
    pages, seen = [], set()
    with MEMORY_LOCK:
        mem_pages = list(BOT_MEMORY.get("fb_pages", []))
    for p in mem_pages:
        pid, tok = str(p.get("page_id", "")).strip(), str(p.get("access_token", "")).strip()
        if pid and tok and pid not in seen:
            seen.add(pid)
            pages.append({"name": p.get("name") or f"FB Page {pid[-4:]}", "page_id": pid, "access_token": tok})
    if FB_PAGES_JSON:
        try:
            env_list = json.loads(FB_PAGES_JSON)
            if isinstance(env_list, list):
                for p in env_list:
                    pid, tok = str(p.get("page_id", "")).strip(), str(p.get("access_token", "")).strip()
                    if pid and tok and pid not in seen:
                        seen.add(pid)
                        pages.append({"name": p.get("name") or f"FB Page {pid[-4:]}", "page_id": pid, "access_token": tok})
        except Exception:
            pass
    if FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN and str(FB_PAGE_ID).strip() not in seen:
        pages.append({"name": "Default FB Page", "page_id": str(FB_PAGE_ID).strip(), "access_token": str(FB_PAGE_ACCESS_TOKEN).strip()})
    return pages


def get_all_yt_channels():
    channels, seen = [], set()
    with MEMORY_LOCK:
        mem_ch = list(BOT_MEMORY.get("yt_channels", []))
    for c in mem_ch:
        rt = str(c.get("refresh_token", "")).strip()
        if rt and rt not in seen:
            seen.add(rt)
            channels.append({
                "name": c.get("name") or f"YT Channel {len(channels)+1}",
                "client_id": c.get("client_id") or YOUTUBE_CLIENT_ID,
                "client_secret": c.get("client_secret") or YOUTUBE_CLIENT_SECRET,
                "refresh_token": rt
            })
    if YT_CHANNELS_JSON:
        try:
            env_list = json.loads(YT_CHANNELS_JSON)
            if isinstance(env_list, list):
                for c in env_list:
                    rt = str(c.get("refresh_token", "")).strip()
                    if rt and rt not in seen:
                        seen.add(rt)
                        channels.append({
                            "name": c.get("name") or f"YT Channel {len(channels)+1}",
                            "client_id": c.get("client_id") or YOUTUBE_CLIENT_ID,
                            "client_secret": c.get("client_secret") or YOUTUBE_CLIENT_SECRET,
                            "refresh_token": rt
                        })
        except Exception:
            pass
    if YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN and YOUTUBE_REFRESH_TOKEN.strip() not in seen:
        channels.append({
            "name": "Default YT Channel",
            "client_id": YOUTUBE_CLIENT_ID,
            "client_secret": YOUTUBE_CLIENT_SECRET,
            "refresh_token": YOUTUBE_REFRESH_TOKEN.strip()
        })
    return channels


def find_target_fb_page(name_hint=""):
    if not name_hint:
        return None
    q = name_hint.lower().strip()
    for p in get_all_fb_pages():
        if q in p["name"].lower() or q == str(p["page_id"]):
            return p
    return None


def find_target_yt_channel(name_hint=""):
    if not name_hint:
        return None
    q = name_hint.lower().strip()
    for c in get_all_yt_channels():
        if q in c["name"].lower():
            return c
    return None


def send_critical_alert(source, message):
    now = time.time()
    if now - LAST_ALERT_TIME.get(source, 0) < 600:
        return
    LAST_ALERT_TIME[source] = now
    if ADMIN_CHAT_ID:
        send_telegram_message(ADMIN_CHAT_ID, f"🚨 **জরুরি অ্যালার্ট ({source})**\n\n{message}")


def _github_headers():
    return {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def github_upload_file(repo_name, file_path, content_bytes, commit_message="Auto update by Solo Books Agent"):
    if not (GITHUB_TOKEN and GITHUB_USERNAME and repo_name):
        return False, "GitHub কনফিগারেশন সেট করা নেই।"
    try:
        clean_repo = repo_name.strip().split("/")[-1]
        url = f"https://api.github.com/repos/{GITHUB_USERNAME}/{clean_repo}/contents/{file_path}"
        get_res = HTTP.get(url, headers=_github_headers(), timeout=(10, 20))
        sha = get_res.json().get("sha") if get_res.status_code == 200 else None
        payload = {"message": commit_message, "content": base64.b64encode(content_bytes).decode("utf-8")}
        if sha:
            payload["sha"] = sha
        put_res = HTTP.put(url, headers=_github_headers(), json=payload, timeout=(15, 45))
        if put_res.status_code in (200, 201):
            return True, f"{clean_repo}/{file_path}"
        return False, f"GitHub API Error ({put_res.status_code}): {put_res.text[:200]}"
    except Exception as e:
        return False, str(e)


def github_read_file(repo_name, file_path):
    if not (GITHUB_TOKEN and GITHUB_USERNAME and repo_name):
        return None
    try:
        clean_repo = repo_name.strip().split("/")[-1]
        url = f"https://api.github.com/repos/{GITHUB_USERNAME}/{clean_repo}/contents/{file_path}"
        res = HTTP.get(url, headers=_github_headers(), timeout=(10, 20))
        if res.status_code == 200:
            return base64.b64decode(res.json().get("content", ""))
    except Exception:
        pass
    return None


def save_memory_to_github():
    if not (GITHUB_TOKEN and GITHUB_USERNAME and GITHUB_PRIVATE_REPO):
        return
    try:
        with MEMORY_LOCK:
            data = json.dumps(BOT_MEMORY, ensure_ascii=False, indent=2).encode("utf-8")
        github_upload_file(GITHUB_PRIVATE_REPO, "backups/bot_memory.json", data, "Sync BOT_MEMORY backup")
    except Exception:
        pass


def load_memory_from_github():
    if not (GITHUB_TOKEN and GITHUB_USERNAME and GITHUB_PRIVATE_REPO):
        return False
    try:
        raw = github_read_file(GITHUB_PRIVATE_REPO, "backups/bot_memory.json")
        if raw:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                with MEMORY_LOCK:
                    reg_default = dict(BOT_MEMORY["model_registry"])
                    BOT_MEMORY.update(loaded)
                    reg_default.update(BOT_MEMORY.get("model_registry", {}))
                    BOT_MEMORY["model_registry"] = reg_default
                    for k in ("error_lessons", "instructions", "past_topics", "saved_docs", "deployed_sites", "video_series", "performance_notes", "fb_pages", "yt_channels"):
                        BOT_MEMORY.setdefault(k, [])
                return True
    except Exception:
        pass
    return False
def deploy_website_to_github_pages(chat_id, site_id, custom_slug=""):
    site = WEBSITE_PREVIEWS.get(site_id)
    if not site:
        send_telegram_message(chat_id, "❌ এই ওয়েবসাইটটির প্রিভিউ পাওয়া যায়নি বা মেয়াদ শেষ হয়েছে।")
        return
    if not (GITHUB_TOKEN and GITHUB_USERNAME and GITHUB_PAGES_REPO):
        send_telegram_message(chat_id, "⚠️ GitHub Pages ডিপ্লয়ের জন্য Render-এ `GITHUB_TOKEN`, `GITHUB_USERNAME`, এবং `GITHUB_PAGES_REPO` সেট করুন।")
        return
    slug = re.sub(r"[^a-z0-9-]", "-", (custom_slug or site_id).lower()).strip("-") or site_id
    html_bytes = site["html"].encode("utf-8")
    if GITHUB_PRIVATE_REPO:
        github_upload_file(GITHUB_PRIVATE_REPO, f"backups/websites/{slug}.html", html_bytes, f"Backup {slug}")
    ok, msg = github_upload_file(GITHUB_PAGES_REPO, f"{slug}/index.html", html_bytes, f"Deploy {slug} to GitHub Pages")
    if ok:
        clean_pages = GITHUB_PAGES_REPO.strip().split("/")[-1]
        live_url = f"https://{GITHUB_USERNAME}.github.io/{clean_pages}/{slug}/"
        with MEMORY_LOCK:
            BOT_MEMORY.setdefault("deployed_sites", []).append({"slug": slug, "url": live_url, "deployed_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M")})
        sync_memory_to_channel(note_text=f"🌐 নতুন ওয়েবসাইট ডিপ্লয়: {live_url}")
        send_telegram_message(chat_id, f"✅ ওয়েবসাইট GitHub Pages-এ পাবলিশ হয়েছে!\n\n🌐 লাইভ লিংক:\n{live_url}")
    else:
        send_telegram_message(chat_id, f"❌ ডিপ্লয় সমস্যা: {msg}")


def save_video_series_episode(series_name, part_num, current_title, summary, next_part_topic):
    entry = {
        "series_name": series_name.strip()[:80],
        "part_num": int(part_num),
        "title": current_title.strip()[:120],
        "summary": summary.strip()[:300],
        "next_part_topic": next_part_topic.strip()[:250],
        "created_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M")
    }
    with MEMORY_LOCK:
        BOT_MEMORY.setdefault("video_series", []).append(entry)
        if len(BOT_MEMORY["video_series"]) > 50:
            BOT_MEMORY["video_series"].pop(0)
    sync_memory_to_channel(note_text=f"🎬 সিরিজ সেভ: {series_name} (Part {part_num})")
    return entry


def find_next_part_context(user_hint=""):
    with MEMORY_LOCK:
        s_list = list(BOT_MEMORY.get("video_series", []))
    if not s_list:
        return None
    if not user_hint or any(k in user_hint.lower() for k in ["আগের", "শেষের", "লাস্ট", "last"]):
        return s_list[-1]
    q = user_hint.lower().strip()
    for item in reversed(s_list):
        if q in item.get("series_name", "").lower() or q in item.get("title", "").lower():
            return item
    return s_list[-1]


def is_duplicate_update(update_id):
    if update_id is None:
        return False
    with UPDATE_GUARD_LOCK:
        if update_id in PROCESSED_UPDATES:
            return True
        PROCESSED_UPDATES.append(update_id)
        return False


def is_duplicate_fb_comment(comment_id):
    if not comment_id:
        return False
    with UPDATE_GUARD_LOCK:
        if comment_id in PROCESSED_FB_COMMENTS:
            return True
        PROCESSED_FB_COMMENTS.append(comment_id)
        return False


def record_past_topic(topic_title):
    if not topic_title:
        return
    with MEMORY_LOCK:
        t = str(topic_title).strip()[:100]
        if t not in BOT_MEMORY["past_topics"]:
            BOT_MEMORY["past_topics"].append(t)
            if len(BOT_MEMORY["past_topics"]) > 30:
                BOT_MEMORY["past_topics"].pop(0)


def quarantine_model(model_name, status_code=429):
    with QUARANTINE_LOCK:
        QUARANTINED_MODELS[model_name] = time.time() + (900 if status_code in (402, 403) else 300)


def is_model_quarantined(model_name):
    with QUARANTINE_LOCK:
        until = QUARANTINED_MODELS.get(model_name, 0)
        if until <= time.time():
            QUARANTINED_MODELS.pop(model_name, None)
            return False
        return True


def get_compact_rules_and_lessons():
    with MEMORY_LOCK:
        rules = BOT_MEMORY.get("instructions", [])[-6:]
        perf = BOT_MEMORY.get("performance_notes", [])[-3:]
    parts = []
    if rules:
        parts.append("ব্যবহারকারীর সেভ করা নিয়ম: " + " | ".join(r[:140] for r in rules))
    if perf:
        parts.append("অ্যানালিটিক্স নোট: " + " | ".join(perf))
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
            except Exception:
                pass


def load_safe_font(font_path, size):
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
    return (not ADMIN_CHAT_ID) or (str(chat_id) == str(ADMIN_CHAT_ID).strip())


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
    return {"server": SERVER_NAME, "free_ram_mb": free_ram_mb, "free_disk_mb": free_disk_mb, "is_busy": HEAVY_TASK_LOCK._value == 0}


def refresh_gemini_models_cache(probe_limit=6):
    if not GEMINI_API_KEY or not MODEL_CACHE_LOCK.acquire(blocking=False):
        return {"fast_models": list(DYNAMIC_MODEL_CACHE["fast_models"]), "smart_models": list(DYNAMIC_MODEL_CACHE["smart_models"])}
    try:
        res = HTTP.get(f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}", timeout=(10, 20))
        if res.status_code != 200:
            return {"fast_models": [], "smart_models": []}
        skip = ("embedding", "imagen", "veo", "tts", "audio", "robotics", "aqa", "bis")
        cands = []
        for m in res.json().get("models", []):
            name = (m.get("name") or "").replace("models/", "")
            if name and "generateContent" in m.get("supportedGenerationMethods", []) and not any(k in name.lower() for k in skip):
                nums = re.findall(r"\d+(?:\.\d+)?", name)
                cands.append((name, float(nums[0]) if nums else 0.0, m.get("outputTokenLimit", 0)))
        cands.sort(key=lambda x: (x[1], x[2]), reverse=True)
        ok_list = [c[0] for c in cands[:probe_limit] if not is_model_quarantined(c[0])]
        DYNAMIC_MODEL_CACHE["fast_models"] = ok_list
        DYNAMIC_MODEL_CACHE["smart_models"] = ok_list
        DYNAMIC_MODEL_CACHE["last_updated"] = time.time()
    finally:
        MODEL_CACHE_LOCK.release()
    return {"fast_models": list(DYNAMIC_MODEL_CACHE["fast_models"]), "smart_models": list(DYNAMIC_MODEL_CACHE["smart_models"])}


def background_model_cache_loop():
    while True:
        if GEMINI_API_KEY:
            try:
                refresh_gemini_models_cache()
            except Exception:
                pass
        time.sleep(21600)


def _call_openai_compatible(base_url, api_key, model_name, prompt_text, system_instruction):
    if not (base_url and api_key and model_name):
        raise Exception("প্রোভাইডার কনফিগারেশন অসম্পূর্ণ।")
    res = HTTP.post(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model_name, "messages": [{"role": "system", "content": system_instruction}, {"role": "user", "content": prompt_text}]},
        timeout=(15, 90)
    )
    if res.status_code in (402, 403, 429):
        quarantine_model(model_name, res.status_code)
    res.raise_for_status()
    return res.json()["choices"][0]["message"]["content"].strip()


def call_free_no_key_ai(prompt_text, system_instruction=STRICT_SYSTEM_PROMPT):
    res = HTTP.post(
        "https://text.pollinations.ai/",
        json={"messages": [{"role": "system", "content": system_instruction}, {"role": "user", "content": prompt_text}], "model": "openai"},
        timeout=(15, 90)
    )
    if res.status_code == 200 and res.text.strip():
        return res.text.strip()
    raise Exception("ফ্রি কি-বিহীন AI থেকে উত্তর পাওয়া যায়নি।")


def call_gemini(contents, system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, enable_web_search=False, task_tag="general", max_output_tokens=None):
    cache_key = None
    if not any("inline_data" in p for item in contents for p in item.get("parts", [])):
        cache_key = hashlib.md5(json.dumps({"sys": system_instruction, "c": contents, "f": fast_mode}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        entry = RESPONSE_CACHE.get(cache_key)
        if entry and (time.time() - entry["ts"]) <= CACHE_TTL_SECONDS:
            return entry["reply"]

    prompt_str = "\n".join(p["text"] for item in contents for p in item.get("parts", []) if "text" in p).strip()
    reg = BOT_MEMORY.get("model_registry", {})
    last_err = None

    if GEMINI_API_KEY:
        models = [m for m in DYNAMIC_MODEL_CACHE.get("fast_models", []) if not is_model_quarantined(m)] or refresh_gemini_models_cache().get("fast_models", [])
        for model_name in models:
            if is_model_quarantined(model_name):
                continue
            try:
                data = {"systemInstruction": {"parts": [{"text": system_instruction}]}, "contents": contents}
                if max_output_tokens:
                    data["generationConfig"] = {"maxOutputTokens": int(max_output_tokens)}
                if enable_web_search:
                    data["tools"] = [{"google_search": {}}]
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                res = HTTP.post(url, json=data, timeout=(15, 120))
                if res.status_code == 400 and enable_web_search and "tools" in data:
                    del data["tools"]
                    res = HTTP.post(url, json=data, timeout=(15, 120))
                if res.status_code in (402, 403, 429):
                    quarantine_model(model_name, res.status_code)
                    continue
                res.raise_for_status()
                parts = [p["text"] for p in (res.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])) if "text" in p]
                if parts:
                    reply = "\n".join(parts).strip()
                    if cache_key:
                        RESPONSE_CACHE[cache_key] = {"reply": reply, "ts": time.time()}
                    return reply
            except Exception as e:
                last_err = e

    if prompt_str and CUSTOM_OPENAI_BASE_URL and CUSTOM_OPENAI_API_KEY and reg.get("custom_model"):
        try:
            return _call_openai_compatible(CUSTOM_OPENAI_BASE_URL, CUSTOM_OPENAI_API_KEY, reg["custom_model"], prompt_str, system_instruction)
        except Exception as e:
            last_err = e

    if prompt_str and GITHUB_TOKEN:
        try:
            return _call_openai_compatible("https://models.inference.ai.azure.com", GITHUB_TOKEN, reg.get("github_model", "gpt-4o-mini"), prompt_str, system_instruction)
        except Exception as e:
            last_err = e

    if prompt_str and GROQ_API_KEY:
        try:
            return _call_openai_compatible("https://api.groq.com/openai/v1", GROQ_API_KEY, reg.get("groq_model", "llama-3.3-70b-versatile"), prompt_str, system_instruction)
        except Exception as e:
            last_err = e

    if prompt_str and OPENROUTER_API_KEY:
        try:
            return _call_openai_compatible("https://openrouter.ai/api/v1", OPENROUTER_API_KEY, reg.get("openrouter_model", "openrouter/free"), prompt_str, system_instruction)
        except Exception as e:
            last_err = e

    if prompt_str:
        try:
            return call_free_no_key_ai(prompt_str, system_instruction)
        except Exception as e:
            last_err = e

    raise Exception(f"সব AI প্রোভাইডার ব্যর্থ হয়েছে। ত্রুটি: {last_err}")


def transcribe_voice_message(audio_path, mime_type="audio/ogg"):
    """টেলিগ্রামের ভয়েস (.ogg) কে FFmpeg দিয়ে MP3 বানিয়ে Groq Whisper ও Gemini-তে নির্ভুলভাবে ট্রান্সক্রাইব করে"""
    mp3_path = audio_path.rsplit(".", 1)[0] + "_conv.mp3"
    target_path = audio_path
    target_mime = mime_type

    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", "-b:a", "64k", mp3_path],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 500:
            target_path = mp3_path
            target_mime = "audio/mp3"
    except Exception as e:
        print(f"[VOICE] FFmpeg convert error: {e}")

    try:
        if GROQ_API_KEY and os.path.exists(target_path):
            for w_model in ("whisper-large-v3-turbo", "whisper-large-v3"):
                try:
                    with open(target_path, "rb") as af:
                        res = HTTP.post(
                            "https://api.groq.com/openai/v1/audio/transcriptions",
                            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                            files={"file": ("voice.mp3" if target_mime == "audio/mp3" else os.path.basename(target_path), af, target_mime)},
                            data={"model": w_model, "language": "bn"},
                            timeout=(15, 60)
                        )
                    if res.status_code == 200:
                        txt = (res.json().get("text") or "").strip()
                        if txt:
                            return txt
                except Exception as e:
                    print(f"[VOICE] Groq {w_model} exception: {e}")

        if GEMINI_API_KEY and os.path.exists(target_path):
            try:
                with open(target_path, "rb") as af:
                    b64 = base64.b64encode(af.read()).decode("utf-8")
                contents = [{
                    "parts": [
                        {"inline_data": {"mime_type": target_mime, "data": b64}},
                        {"text": "এই ভয়েস মেসেজে ব্যবহারকারী যা বলেছেন তা হুবহু বাংলা টেক্সটে লিখে দাও। কোনো অতিরিক্ত কথা বা ভূমিকা লিখবে না।"}
                    ]
                }]
                models = [m for m in DYNAMIC_MODEL_CACHE.get("fast_models", []) if not is_model_quarantined(m)] or refresh_gemini_models_cache().get("fast_models", [])
                for model_name in models:
                    try:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                        r = HTTP.post(url, json={"contents": contents}, timeout=(15, 60))
                        if r.status_code == 200:
                            parts = [p["text"] for p in (r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])) if "text" in p]
                            if parts and parts[0].strip():
                                return parts[0].strip()
                    except Exception as e:
                        print(f"[VOICE] Gemini {model_name} exception: {e}")
            except Exception as e:
                print(f"[VOICE] Gemini audio prep error: {e}")
        return None
    finally:
        free_memory_and_files(mp3_path)


def run_topic_research(chat_id, niche_hint=""):
    """ভিডিও বা কনটেন্ট বানানোর আগে অডিয়েন্সের পছন্দ ও বেশি ভিউ পাওয়ার জন্য টপিক রিসার্চ করে"""
    send_telegram_action(chat_id, "typing")
    prompt = (
        f"তুমি একজন দক্ষ সোশ্যাল মিডিয়া ও YouTube কনটেন্ট স্ট্র্যাটেজিস্ট।\n"
        f"{get_compact_rules_and_lessons()}\n"
        f"বিষয়/নিশ: {niche_hint or 'আত্মউন্নয়ন, বই ও ক্যারিয়ার (Solo Books)'}\n\n"
        "বেশি ভিউ ও এনগেজমেন্ট আনার জন্য নিচের ফরম্যাটে একটি সংক্ষিপ্ত ও প্রফেশনাল রিসার্চ রিপোর্ট দাও (১০০% খাঁটি বাংলায়):\n"
        "১. সেরা ৪টি ট্রেন্ডিং ভিডিও/পোস্ট টপিক (কেন চলবে তা এক লাইনে)\n"
        "২. প্রতিটি টপিকের জন্য ১টি আকর্ষণীয় হুক (প্রথম ৩ সেকেন্ডের লাইন)\n"
        "৩. সেরা টাইটেল ও হ্যাশট্যাগ কৌশল"
    )
    try:
        report = call_gemini([{"parts": [{"text": prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=False, enable_web_search=True, max_output_tokens=1000)
        send_telegram_message(chat_id, f"🔍 **টপিক ও অডিয়েন্স রিসার্চ রিপোর্ট**\n━━━━━━━━━━━━━━━━━━\n{report}")
    except Exception as e:
        send_telegram_message(chat_id, f"❌ রিসার্চ রিপোর্ট তৈরিতে সমস্যা: {e}")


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
def verify_content_uniqueness_and_policy(topic_title, caption=""):
    warnings = []
    banned_words = ["hack", "crack", "pirated", "free money guaranteed", "ফ্রি টাকা"]
    combined = f"{topic_title} {caption}".lower()
    for w in banned_words:
        if w in combined:
            warnings.append(f"পলিসি সতর্কতা: '{w}' শব্দটি রিচ কমাতে পারে।")
    with MEMORY_LOCK:
        past = [p.lower() for p in BOT_MEMORY.get("past_topics", [])[-15:]]
    if topic_title.lower().strip() in past:
        warnings.append("ডুপ্লিকেট সতর্কতা: এই শিরোনামটি সম্প্রতি ব্যবহৃত হয়েছে।")
    return warnings


def fetch_performance_insights():
    pages = get_all_fb_pages()
    if not pages:
        return
    all_notes = []
    for p in pages:
        try:
            url = f"https://graph.facebook.com/v21.0/{p['page_id']}/posts?fields=message,likes.summary(true),comments.summary(true)&limit=5&access_token={p['access_token']}"
            res = HTTP.get(url, timeout=(10, 20)).json()
            if "error" in res:
                if res["error"].get("code") == 190:
                    send_critical_alert(f"FB Token ({p['name']})", f"{p['name']} পেজের টোকেনের মেয়াদ শেষ হয়েছে!")
                continue
            posts = res.get("data", [])
            if posts:
                top = sorted(posts, key=lambda x: (x.get("likes", {}).get("summary", {}).get("total_count", 0) + x.get("comments", {}).get("summary", {}).get("total_count", 0)), reverse=True)[0]
                all_notes.append(f"[{p['name']}] টপ পোস্ট ({top.get('likes', {}).get('summary', {}).get('total_count', 0)} লাইক): {(top.get('message') or '')[:45]}")
        except Exception:
            pass
    if all_notes:
        with MEMORY_LOCK:
            BOT_MEMORY["performance_notes"] = all_notes[-6:]
        sync_memory_to_channel(note_text="📊 সকল Facebook পেজের অ্যানালিটিক্স আপডেট হয়েছে।")


def register_ebook_in_memory(file_id, file_name, caption=""):
    clean_title = (caption or file_name or "Untitled Ebook").strip()[:120]
    doc_id = hashlib.md5(f"{file_id}_{file_name}".encode("utf-8")).hexdigest()[:8]
    entry = {"id": doc_id, "title": clean_title, "file_name": file_name or f"ebook_{doc_id}.pdf", "file_id": file_id}
    with MEMORY_LOCK:
        BOT_MEMORY["saved_docs"] = [d for d in BOT_MEMORY.get("saved_docs", []) if d.get("file_id") != file_id] + [entry]
    sync_memory_to_channel(note_text=f"📚 নতুন ই-বুক সেভ: {clean_title}")
    return entry


def find_ebook_in_memory(query_text):
    with MEMORY_LOCK:
        docs = list(BOT_MEMORY.get("saved_docs", []))
    if not docs:
        return None
    q = (query_text or "").lower().strip()
    for d in docs:
        if q and (d["id"].lower() in q or d["title"].lower() in q):
            return d
    return docs[-1]


def handle_facebook_webhook_event(payload):
    """PDF ই-বুক অটো-DM এবং যেকোনো সাধারণ কমেন্টে স্মার্ট AI বাংলা রিপ্লাই"""
    pages = get_all_fb_pages()
    page_token_map = {str(p["page_id"]): p["access_token"] for p in pages}
    try:
        for entry in payload.get("entry", []):
            entry_pid = str(entry.get("id", ""))
            tok = page_token_map.get(entry_pid) or (pages[0]["access_token"] if pages else None)
            if not tok:
                continue
            for change in entry.get("changes", []):
                val = change.get("value", {})
                if change.get("field") != "feed" or val.get("item") != "comment" or val.get("verb") != "add":
                    continue
                cid, sid, msg = val.get("comment_id"), (val.get("from") or {}).get("id"), (val.get("message") or "").strip()
                if is_duplicate_fb_comment(cid) or (sid and str(sid) in page_token_map) or not msg:
                    continue
                if any(k in msg.lower() for k in ["free", "pdf", "book", "ইবুক", "বই"]):
                    doc = find_ebook_in_memory(msg)
                    if doc:
                        local_pdf = f"dm_{int(time.time())}.pdf"
                        try:
                            download_telegram_file(doc["file_id"], local_pdf)
                            with open(local_pdf, "rb") as pf:
                                HTTP.post("https://graph.facebook.com/v21.0/me/messages", data={"recipient": json.dumps({"id": sid}), "message": json.dumps({"attachment": {"type": "file", "payload": {"is_reusable": True}}}), "access_token": tok}, files={"filedata": (doc["file_name"], pf, "application/pdf")}, timeout=(20, 90))
                            HTTP.post(f"https://graph.facebook.com/v21.0/{cid}/comments", data={"message": "✅ আপনার ইনবক্সে PDF ই-বুকটি পাঠানো হয়েছে!", "access_token": tok}, timeout=(10, 20))
                        finally:
                            free_memory_and_files(local_pdf)
                else:
                    # স্মার্ট AI অটো-রিপ্লাই যেকোনো সাধারণ কমেন্টের জন্য
                    try:
                        ai_prompt = f"তুমি একটি Facebook পেজের অ্যাডমিন। একজন পাঠক কমেন্ট করেছেন: \"{msg}\"। তাকে ১-২ লাইনে আন্তরিক, প্রফেশনাল ও ১০০% খাঁটি বাংলায় রিপ্লাই দাও।"
                        reply_txt = call_gemini([{"parts": [{"text": ai_prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=150)
                        if reply_txt:
                            HTTP.post(f"https://graph.facebook.com/v21.0/{cid}/comments", data={"message": reply_txt[:300], "access_token": tok}, timeout=(10, 20))
                    except Exception:
                        pass
    except Exception:
        pass


def publish_to_facebook(photo_path=None, video_path=None, photo_caption="", reel_caption="", target_page_id=None):
    pages = get_all_fb_pages()
    if not pages:
        return False, "কোনো Facebook পেজ যুক্ত করা নেই।"
    if target_page_id:
        pages = [p for p in pages if str(p["page_id"]) == str(target_page_id)]
        if not pages:
            return False, f"পেজ ID `{target_page_id}` পাওয়া যায়নি।"
    reports, ok_any = [], False
    for p in pages:
        res_p = []
        if photo_path and os.path.exists(photo_path):
            with open(photo_path, "rb") as f:
                r = HTTP.post(f"https://graph.facebook.com/v21.0/{p['page_id']}/photos", data={"caption": photo_caption, "access_token": p["access_token"]}, files={"source": f}, timeout=(15, 60)).json()
            if "id" in r or "post_id" in r:
                res_p.append("Photo OK")
                ok_any = True
            else:
                err = r.get("error", {})
                if err.get("code") == 190:
                    send_critical_alert(f"FB Token ({p['name']})", f"{p['name']} পেজের টোকেন এক্সপায়ার হয়েছে!")
                res_p.append(f"Photo Error: {err.get('message', '')}")
        if video_path and os.path.exists(video_path):
            with open(video_path, "rb") as f:
                r = HTTP.post(f"https://graph-video.facebook.com/v21.0/{p['page_id']}/videos", data={"description": reel_caption, "access_token": p["access_token"]}, files={"source": f}, timeout=(20, 120)).json()
            if "id" in r:
                res_p.append("Video OK")
                ok_any = True
            else:
                res_p.append(f"Video Error: {r.get('error', {}).get('message', '')}")
        reports.append(f"[{p['name']}] " + " | ".join(res_p))
    return ok_any, "\n".join(reports)


def publish_to_youtube(video_path, title, description, thumb_path=None, target_channel_name=None):
    channels = get_all_yt_channels()
    if not channels or not (video_path and os.path.exists(video_path)):
        return False, "কোনো YouTube চ্যানেল যুক্ত নেই বা ভিডিও ফাইল পাওয়া যায়নি।"
    if target_channel_name:
        channels = [c for c in channels if c["name"].lower() == target_channel_name.lower()]
        if not channels:
            return False, f"চ্যানেল `{target_channel_name}` পাওয়া যায়নি।"
    reports, ok_any = [], False
    for c in channels:
        try:
            t_res = HTTP.post("https://oauth2.googleapis.com/token", data={"client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": c["refresh_token"], "grant_type": "refresh_token"}, timeout=(10, 20)).json()
            if "access_token" not in t_res:
                send_critical_alert(f"YT Token ({c['name']})", f"{c['name']} চ্যানেলের টোকেন কাজ করছে না!")
                reports.append(f"[{c['name']}] টোকেন ত্রুটি")
                continue
            token = t_res["access_token"]
            meta = {"snippet": {"title": title[:95], "description": description[:4500], "categoryId": "22"}, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
            init = HTTP.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(os.path.getsize(video_path))}, json=meta, timeout=(15, 30))
            init.raise_for_status()
            with open(video_path, "rb") as vf:
                vid = HTTP.put(init.headers["Location"], headers={"Content-Type": "video/mp4"}, data=vf, timeout=(20, 180)).json().get("id")
            if vid and thumb_path and os.path.exists(thumb_path):
                with open(thumb_path, "rb") as tf:
                    HTTP.post(f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={vid}", headers={"Authorization": f"Bearer {token}", "Content-Type": "image/png"}, data=tf, timeout=(15, 45))
            ok_any = True
            reports.append(f"[{c['name']}] https://youtu.be/{vid}")
        except Exception as e:
            reports.append(f"[{c['name']}] ত্রুটি: {e}")
    return ok_any, "\n".join(reports)


def publish_approved_draft(chat_id, draft_id, target="all"):
    draft = PENDING_DRAFTS.get(draft_id)
    if not draft:
        send_telegram_message(chat_id, "ড্রাফটটির মেয়াদ শেষ হয়েছে।")
        return
    pkg, ts = draft["package"], int(time.time())
    target_fb_id = draft.get("target_fb_id")
    target_yt_name = draft.get("target_yt_name")
    lp = f"pub_p_{ts}.png" if draft.get("fb_photo_file_id") else None
    lv = f"pub_v_{ts}.mp4" if (draft.get("fb_video_file_id") or draft.get("yt_video_file_id")) else None
    lt = f"pub_t_{ts}.png" if draft.get("yt_thumb_file_id") else None
    try:
        if lp and target in ("all", "facebook", "fb_photo"):
            download_telegram_file(draft["fb_photo_file_id"], lp)
        if lv:
            download_telegram_file(draft.get("yt_video_file_id") or draft.get("fb_video_file_id"), lv)
        if lt and target in ("all", "youtube"):
            download_telegram_file(draft["yt_thumb_file_id"], lt)
        lines = []
        if target in ("all", "facebook", "fb_photo", "fb_reel"):
            ok, msg = publish_to_facebook(lp if target != "fb_reel" else None, lv if target != "fb_photo" else None, pkg.get("fb_photo_caption", ""), pkg.get("fb_reel_caption", ""), target_page_id=target_fb_id)
            lines.append(f"{'✅' if ok else '❌'} **Facebook:**\n{msg}")
        if target in ("all", "youtube"):
            ok, msg = publish_to_youtube(lv, pkg.get("yt_title", "New Video"), pkg.get("yt_description", ""), lt, target_channel_name=target_yt_name)
            lines.append(f"{'✅' if ok else '❌'} **YouTube:**\n{msg}")
        if target == "all":
            PENDING_DRAFTS.pop(draft_id, None)
        send_telegram_message(chat_id, "পাবলিশিং রিপোর্ট:\n\n" + "\n\n".join(lines))
    finally:
        free_memory_and_files(lp, lv, lt)


def sync_memory_to_channel(note_text=None):
    SUB_AGENT_POOL.submit(save_memory_to_github)
    if not (STORAGE_CHANNEL_ID and TELEGRAM_TOKEN):
        return
    try:
        if note_text:
            HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json={"chat_id": STORAGE_CHANNEL_ID, "text": f"📌 {note_text}"}, timeout=(10, 20))
        with MEMORY_LOCK:
            state_json = json.dumps(BOT_MEMORY, ensure_ascii=False)
        res = HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json={"chat_id": STORAGE_CHANNEL_ID, "text": f"#BOT_MEMORY_STATE\n{state_json}"}, timeout=(10, 20)).json()
        if res.get("ok"):
            HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/pinChatMessage", json={"chat_id": STORAGE_CHANNEL_ID, "message_id": res["result"]["message_id"], "disable_notification": True}, timeout=(10, 20))
    except Exception:
        pass


def load_memory_from_channel():
    if load_memory_from_github():
        return
    if not (STORAGE_CHANNEL_ID and TELEGRAM_TOKEN):
        return
    try:
        res = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getChat?chat_id={STORAGE_CHANNEL_ID}", timeout=(10, 20)).json()
        pt = (res.get("result") or {}).get("pinned_message", {}).get("text", "")
        if "#BOT_MEMORY_STATE" in pt:
            loaded = json.loads(pt.split("#BOT_MEMORY_STATE\n", 1)[1])
            if isinstance(loaded, dict):
                with MEMORY_LOCK:
                    reg_default = dict(BOT_MEMORY["model_registry"])
                    BOT_MEMORY.update(loaded)
                    reg_default.update(BOT_MEMORY.get("model_registry", {}))
                    BOT_MEMORY["model_registry"] = reg_default
                    for k in ("error_lessons", "instructions", "past_topics", "saved_docs", "deployed_sites", "video_series", "performance_notes", "fb_pages", "yt_channels"):
                        BOT_MEMORY.setdefault(k, [])
    except Exception:
        pass


def send_telegram_action(chat_id, action="typing"):
    if TELEGRAM_TOKEN and chat_id:
        try:
            HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction", json={"chat_id": chat_id, "action": action}, timeout=(3, 5))
        except Exception:
            pass


def send_telegram_message(chat_id, text, reply_markup=None):
    if not (TELEGRAM_TOKEN and chat_id and text):
        return None
    s, last = str(text), None
    for i in range(0, len(s), 3900):
        payload = {"chat_id": chat_id, "text": s[i:i + 3900]}
        if reply_markup and i + 3900 >= len(s):
            payload["reply_markup"] = reply_markup
        try:
            last = HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json=payload, timeout=(10, 25)).json()
        except Exception:
            pass
    return last


def send_telegram_photo(chat_id, path, caption="", reply_markup=None):
    if not (TELEGRAM_TOKEN and path and os.path.exists(path)):
        return None
    with open(path, "rb") as f:
        data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto", data=data, files={"photo": f}, timeout=(15, 60)).json()


def send_telegram_video(chat_id, path, caption="", reply_markup=None):
    if not (TELEGRAM_TOKEN and path and os.path.exists(path)):
        return None
    with open(path, "rb") as f:
        data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo", data=data, files={"video": f}, timeout=(20, 180)).json()


def send_telegram_document(chat_id, path, caption="", reply_markup=None):
    if not (TELEGRAM_TOKEN and path and os.path.exists(path)):
        return None
    with open(path, "rb") as f:
        data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument", data=data, files={"document": f}, timeout=(20, 90)).json()


def download_telegram_file(file_id, save_path):
    info = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}", timeout=(10, 20)).json()
    res = HTTP.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{info['result']['file_path']}", timeout=(15, 60))
    with open(save_path, "wb") as f:
        f.write(res.content)
    return res.content
def _aspect_to_size(aspect_ratio="1:1"):
    return (1280, 720) if aspect_ratio == "16:9" else ((720, 1280) if aspect_ratio == "9:16" else (1080, 1080))


def generate_free_ai_image(prompt_en, output_path="ai_img.png", width=1280, height=720):
    if BOT_MEMORY.get("model_registry", {}).get("image_provider") == "local":
        return False
    try:
        clean_p = urllib.parse.quote(f"{prompt_en}, cinematic, sharp focus, high quality, no text, no watermark")
        url = f"https://image.pollinations.ai/prompt/{clean_p}?width={width}&height={height}&nologo=true&seed={int(time.time()) % 9999}"
        res = HTTP.get(url, timeout=(15, 60))
        if res.status_code == 200 and len(res.content) > 10000:
            with open(output_path, "wb") as f:
                f.write(res.content)
            return True
    except Exception:
        pass
    return False


def overlay_brand_symbol(image_path):
    sym_id = BOT_MEMORY.get("page_symbol_file_id")
    if not (sym_id and os.path.exists(image_path)):
        return
    tmp_sym = f"tmp_sym_{int(time.time() * 1000)}.png"
    try:
        download_telegram_file(sym_id, tmp_sym)
        base = Image.open(image_path).convert("RGBA")
        sym = Image.open(tmp_sym).convert("RGBA")
        w, h = base.size
        s_size = int(min(w, h) * 0.14)
        sym.thumbnail((s_size, s_size), Image.Resampling.LANCZOS)
        base.paste(sym, (w - sym.width - int(w * 0.04), int(h * 0.04)), sym)
        base.convert("RGB").save(image_path, "PNG", optimize=True)
    except Exception:
        pass
    finally:
        free_memory_and_files(tmp_sym)


def create_styled_card_image(title, subtitle="", badge="আপডেট", output_path="card.png", aspect_ratio="1:1", bg_theme=0):
    w, h = _aspect_to_size(aspect_ratio)
    palettes = [((10, 25, 47), (17, 34, 64), (212, 175, 55)), ((15, 23, 42), (30, 41, 59), (56, 189, 248)), ((6, 44, 67), (17, 94, 89), (245, 208, 97))]
    c_top, c_bot, accent = palettes[bg_theme % len(palettes)]
    img = Image.new("RGB", (w, h), c_top)
    draw = ImageDraw.Draw(img)
    for y in range(0, h, 4):
        r = y / max(h, 1)
        draw.rectangle([(0, y), (w, y + 4)], fill=(int(c_top[0] + (c_bot[0] - c_top[0]) * r), int(c_top[1] + (c_bot[1] - c_top[1]) * r), int(c_top[2] + (c_bot[2] - c_top[2]) * r)))
    pad = int(min(w, h) * 0.06)
    draw.rounded_rectangle([pad, pad, w - pad, h - pad], radius=32, outline=accent, width=4)
    bf, tf, sf = load_safe_font(FONT_PATH, int(min(w, h) * 0.032)), load_safe_font(FONT_PATH, int(min(w, h) * 0.068)), load_safe_font(FONT_REGULAR_PATH, int(min(w, h) * 0.038))
    draw.rounded_rectangle([pad + 40, pad + 40, pad + 290, pad + 100], radius=16, fill=accent)
    draw.text((pad + 60, pad + 52), str(badge)[:18], font=bf, fill=(10, 25, 47))
    wc, yc = (24 if aspect_ratio == "1:1" else (34 if aspect_ratio == "16:9" else 18)), int(h * 0.28)
    for line in textwrap.wrap(str(title or "আপডেট"), width=wc)[:4]:
        draw.text((pad + 45, yc), line, font=tf, fill=(255, 255, 255))
        yc += int(min(w, h) * 0.095)
    if subtitle:
        yc += 20
        for line in textwrap.wrap(str(subtitle), width=wc + 12)[:5]:
            draw.text((pad + 45, yc), line, font=sf, fill=(203, 213, 225))
            yc += int(min(w, h) * 0.056)
    draw.text((pad + 45, h - pad - 65), "• Solo Books", font=bf, fill=accent)
    img.save(output_path, "PNG", optimize=True)
    overlay_brand_symbol(output_path)
    return output_path


def generate_tts_audio(text, output_path="voice.mp3", voice="en-US-ChristopherNeural"):
    if not HAS_EDGE_TTS:
        raise Exception("`edge-tts` ইনস্টল করা নেই।")
    async def _run():
        await edge_tts.Communicate(text, voice).save(output_path)
    asyncio.run(_run())
    return output_path


def concat_videos_ffmpeg(clip_paths, output_path):
    list_file = f"concat_{int(time.time())}.txt"
    try:
        with open(list_file, "w", encoding="utf-8") as f:
            for p in clip_paths:
                f.write(f"file '{os.path.abspath(p)}'\n")
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", output_path], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False
    finally:
        free_memory_and_files(list_file)


def generate_daily_content_package(chat_id, topic_hint="", target_fb_name=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে চেষ্টা করুন।")
        return
    ts = int(time.time())
    fp, fv, yt = f"df_{ts}.png", f"dv_{ts}.mp4", f"dy_{ts}.png"
    target_fb = find_target_fb_page(target_fb_name)
    label = f" ({target_fb['name']})" if target_fb else " (সকল পেজ)"
    try:
        send_telegram_message(chat_id, f"🎬 আজকের সম্পূর্ণ ইউনিক কনটেন্ট প্যাক{label} তৈরি হচ্ছে...")
        with MEMORY_LOCK:
            past_topics_str = ", ".join(BOT_MEMORY.get("past_topics", [])[-12:]) or "নেই"

        prompt = (
            "You are the daily content director and copy editor for the 'Solo Books' Facebook page.\n"
            f"Target Page: {target_fb['name'] if target_fb else 'Solo Books / All Pages'}\n"
            f"Rules: {get_compact_rules_and_lessons()}\n"
            f"Past topics (NEVER repeat): {past_topics_str}\n"
            f"User hint: {topic_hint or 'fresh daily self-improvement promotional topic'}\n\n"
            "STRICT ANTI-REPETITION RULES:\n"
            "1. Rotate visual formats (myth-breaking card, comic strip, cheat sheet, comparison card, insight card).\n"
            "2. Avoid repetitive props (no defaulting to tea/mug, phone checking, laptops unless story requires). Use shaded walkways, cafes, balconies, bookshelves, reading lounges.\n"
            "3. Cast diversity: Always multiple young Bangladeshi characters (rotating count & gender mix).\n"
            "4. Branding: ONLY gold and deep-blue 'Solo Books' emblem in top-right corner, clean frame, zero watermarks.\n"
            "5. Output strict JSON ONLY:\n"
            "{"
            '"topic": "Unique Bangla topic title",'
            '"badge": "কার্ডের ছোট ট্যাগ",'
            '"card_title": "Bangla title for image card (max 8 words)",'
            '"card_subtitle": "Bangla subtitle for image card (max 15 words)",'
            '"image_prompt_en": "Detailed English 1:1 promotional image prompt with gold & deep-blue branding, top-right emblem, clean frame",'
            '"video_prompt_en": "10-second 1:1 Reels/Video Prompt in English: Hook-Twist-Loop, seamless loop, multiple young Bangladeshi characters, exact lip-sync, matching Bangla subtitles, top-right gold/deep-blue Solo Books emblem",'
            '"fb_reel_caption": "Bangla Reel caption 100-200 chars, no links, EXACT 5 self-improvement hashtags, follow & share CTA",'
            '"fb_photo_caption": "Bangla Image caption under 400 chars, no links, 2-4 hashtags, comment free for ebook CTA, follow & share CTA",'
            '"yt_title": "Catchy Bangla YouTube title",'
            '"yt_description": "Bangla YouTube description",'
            '"publishing_reminder": "Location: Bagerhat, Khulna Division, Bangladesh | Mood/Emoji | Playlist name | Reminder to engage first 2 days"'
            "}"
        )

        pkg = safe_parse_json(
            call_gemini([{"parts": [{"text": prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=False, max_output_tokens=1800),
            default={}
        )
        topic = pkg.get("topic") or "আজকের আত্মউন্নয়ন টিপস"
        warnings = verify_content_uniqueness_and_policy(topic, pkg.get("fb_photo_caption", ""))
        record_past_topic(topic)

        if not generate_free_ai_image(pkg.get("image_prompt_en") or topic, fp, 1080, 1080):
            create_styled_card_image(pkg.get("card_title", topic), pkg.get("card_subtitle", ""), pkg.get("badge", "আপডেট"), fp, "1:1", ts % 3)
        else:
            overlay_brand_symbol(fp)

        create_styled_card_image(pkg.get("yt_title", topic), pkg.get("card_subtitle", ""), "Solo Books", yt, "16:9", (ts + 1) % 3)

        base_img = Image.open(fp).convert("RGB").resize((1080, 1080), Image.Resampling.LANCZOS)
        clip = VideoClip(lambda t: np.array(base_img), duration=10.0)
        clip.write_videofile(fv, fps=10, codec="libx264", audio=False, preset="ultrafast", logger=None)
        clip.close()

        pr = send_telegram_photo(chat_id, fp, caption=f"🖼️ **১:১ ছবি ক্যাপশন{label}:**\n{pkg.get('fb_photo_caption', '')}")
        vr = send_telegram_video(chat_id, fv, caption=f"🎬 **রিলস ক্যাপশন{label}:**\n{pkg.get('fb_reel_caption', '')}")
        tr = send_telegram_photo(chat_id, yt, caption=f"▶️ **YouTube:** {pkg.get('yt_title', '')}")

        pack_text = (
            f"📋 **আজকের কনটেন্ট প্যাক প্রম্পট ও গাইড**\n━━━━━━━━━━━━━━━━━━\n"
            f"📌 **টপিক:** {topic}\n\n"
            f"🎥 **10s Video Prompt (English):**\n{pkg.get('video_prompt_en', '')}\n\n"
            f"🖼️ **Image Prompt (English):**\n{pkg.get('image_prompt_en', '')}\n\n"
            f"📍 **Publishing Reminder:**\n{pkg.get('publishing_reminder', 'Bagerhat, Khulna Division, Bangladesh | প্রথম ২ দিন এনগেজমেন্ট বজায় রাখুন।')}"
        )
        send_telegram_message(chat_id, pack_text)

        did = f"draft_{ts}"
        PENDING_DRAFTS[did] = {
            "package": pkg,
            "target_fb_id": target_fb["page_id"] if target_fb else None,
            "target_yt_name": None,
            "fb_photo_file_id": ((pr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"),
            "fb_video_file_id": (vr or {}).get("result", {}).get("video", {}).get("file_id"),
            "yt_thumb_file_id": ((tr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id")
        }
        fb_label = target_fb["name"] if target_fb else f"সব FB ({len(get_all_fb_pages())})"
        kb = {
            "inline_keyboard": [
                [{"text": f"✅ সব জায়গায় পাবলিশ", "callback_data": f"pub_all:{did}"}],
                [{"text": f"📘 {fb_label}", "callback_data": f"pub_fb:{did}"}, {"text": f"▶️ সব YT ({len(get_all_yt_channels())})", "callback_data": f"pub_yt:{did}"}],
                [{"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{did}"}]
            ]
        }
        w_txt = ("\n\n⚠️ " + "\n⚠️ ".join(warnings)) if warnings else ""
        send_telegram_message(chat_id, f"ড্রাফট প্রস্তুত (`{did}`){w_txt}\nপছন্দ হলে নিচের বাটনে চাপ দিয়ে কনফার্ম করুন:", reply_markup=kb)
    except Exception as e:
        send_telegram_message(chat_id, f"❌ কনটেন্ট প্যাক তৈরিতে সমস্যা: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(fp, fv, yt)


def generate_pro_youtube_video(chat_id, topic_request, is_next_part=False, target_yt_name=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে চেষ্টা করুন।")
        return
    ts, temp_files, chunk_paths = int(time.time()), [], []
    video_out, thumb_out = f"yt_pro_{ts}.mp4", f"yt_pro_thumb_{ts}.png"
    target_yt = find_target_yt_channel(target_yt_name)
    ch_label = target_yt["name"] if target_yt else f"সব চ্যানেল ({len(get_all_yt_channels())})"
    try:
        prev_ctx = find_next_part_context(topic_request) if is_next_part else None
        if prev_ctx:
            series_name, part_num = prev_ctx["series_name"], prev_ctx["part_num"] + 1
            send_telegram_message(chat_id, f"⏭ **{series_name}** সিরিজের **Part {part_num}** ({ch_label}) তৈরি হচ্ছে...")
            ctx_prompt = f"Previous Episode (Part {prev_ctx['part_num']}): {prev_ctx['title']} | Summary: {prev_ctx['summary']}\nNext Topic: {prev_ctx['next_part_topic']}"
        else:
            series_name, part_num = topic_request[:40], 1
            send_telegram_message(chat_id, f"🎬 প্রফেশনাল YouTube স্ক্রিপ্ট, AI ছবি ও ফ্রি ভয়েসওভার ({ch_label}) তৈরি হচ্ছে...")
            ctx_prompt = f"New Video: {topic_request}"

        reg = BOT_MEMORY.get("model_registry", {})
        prompt = (
            f"Expert YouTube Scriptwriter.\n{ctx_prompt}\n{get_compact_rules_and_lessons()}\n"
            "Match audience language (USA -> American English). Hook -> 3-5 scenes -> Outro teasing Next Part & Subscribe.\n"
            f"Voice options: {reg.get('voice_us_male')}, {reg.get('voice_us_female')}, {reg.get('voice_bn_male')}, {reg.get('voice_bn_female')}.\n"
            'JSON only: {"series_name":"","title":"","summary":"","next_part_topic":"","description":"","tags":[],"voice":"","thumb_title":"","thumb_prompt_en":"","scenes":[{"title":"","narration":"","visual_prompt":"","badge":"SCENE 1"}]}'
        )
        data = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, max_output_tokens=2200), default={})
        scenes = data.get("scenes", [])
        if not scenes:
            raise Exception("স্ক্রিপ্ট তৈরি হয়নি।")
        series_name = data.get("series_name") or series_name
        voice_name = data.get("voice") or reg.get("voice_us_male", "en-US-ChristopherNeural")

        if not generate_free_ai_image(data.get("thumb_prompt_en") or data.get("title", ""), thumb_out, 1280, 720):
            create_styled_card_image(data.get("thumb_title", data.get("title", "")), "Watch Till The End!", f"PART {part_num}", thumb_out, "16:9", ts % 3)
        else:
            overlay_brand_symbol(thumb_out)
        temp_files.append(thumb_out)

        for idx, s in enumerate(scenes[:6]):
            img_p, aud_p, chk_p = f"s_{ts}_{idx}.png", f"a_{ts}_{idx}.mp3", f"c_{ts}_{idx}.mp4"
            temp_files.extend([img_p, aud_p, chk_p])
            if not generate_free_ai_image(s.get("visual_prompt") or s.get("title", ""), img_p, 1280, 720):
                create_styled_card_image(s.get("title", ""), s.get("narration", "")[:120], s.get("badge", f"SCENE {idx+1}"), img_p, "16:9", idx)
            else:
                overlay_brand_symbol(img_p)
            generate_tts_audio(s.get("narration", ""), aud_p, voice=voice_name)
            ac = AudioFileClip(aud_p)
            ic = ImageClip(img_p).set_duration(ac.duration).set_audio(ac)
            ic.write_videofile(chk_p, fps=12, codec="libx264", audio_codec="aac", preset="ultrafast", logger=None)
            ic.close()
            ac.close()
            chunk_paths.append(chk_p)

        if not concat_videos_ffmpeg(chunk_paths, video_out):
            raise Exception("FFmpeg দিয়ে ভিডিও জোড়া লাগাতে ব্যর্থ।")
        temp_files.append(video_out)

        save_video_series_episode(series_name, part_num, data.get("title", ""), data.get("summary", ""), data.get("next_part_topic", ""))
        record_past_topic(data.get("title", ""))

        t_res = send_telegram_photo(chat_id, thumb_out, caption=f"🖼️ থাম্বনেইল (Part {part_num}): {data.get('title', '')}")
        v_res = send_telegram_video(chat_id, video_out, caption=f"🎬 **{data.get('title', '')}**\n⏭ পরের পর্ব: {data.get('next_part_topic', '')}")

        did = f"ytpro_{ts}"
        PENDING_DRAFTS[did] = {
            "package": {"yt_title": data.get("title", "New Video"), "yt_description": f"{data.get('description', '')}\n\nTags: {', '.join(data.get('tags', []))}"},
            "target_fb_id": None,
            "target_yt_name": target_yt["name"] if target_yt else None,
            "yt_video_file_id": (v_res or {}).get("result", {}).get("video", {}).get("file_id"),
            "yt_thumb_file_id": ((t_res or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id")
        }
        kb = {"inline_keyboard": [[{"text": f"▶️ {ch_label}-এ পাবলিশ", "callback_data": f"pub_yt:{did}"}, {"text": "⏭ নেক্সট পার্ট", "callback_data": f"next_ep:{series_name[:20]}"}], [{"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{did}"}]]}
        send_telegram_message(chat_id, "✅ ভিডিও প্রস্তুত ও সিরিজ মেমোরিতে সেভ হয়েছে!", reply_markup=kb)
    except Exception as e:
        send_telegram_message(chat_id, f"❌ প্রফেশনাল ভিডিও ত্রুটি: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(*temp_files)


def generate_full_website(chat_id, request_text):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি কাজ চলছে।")
        return
    ts = int(time.time())
    html_p, zip_p = f"site_{ts}.html", f"site_{ts}.zip"
    try:
        raw = call_gemini([{"parts": [{"text": f"চাহিদা: {request_text}\nশুধু সম্পূর্ণ <!DOCTYPE html>...</html> দাও।"}]}], fast_mode=False, max_output_tokens=4000)
        html_code = re.sub(r"\s*```$", "", re.sub(r"^```(?:html)?\s*", "", raw.strip(), flags=re.IGNORECASE).strip())
        with open(html_p, "w", encoding="utf-8") as f:
            f.write(html_code)
        with zipfile.ZipFile(zip_p, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(html_p, arcname="index.html")
        sid = f"site_{ts}"
        WEBSITE_PREVIEWS[sid] = {"html": html_code, "info": request_text[:100]}
        kb = {"inline_keyboard": [[{"text": "🚀 GitHub Pages-এ পাবলিশ করুন", "callback_data": f"deploy_site:{sid}"}]]}
        send_telegram_document(chat_id, zip_p, caption=f"✅ ওয়েবসাইট প্রস্তুত!{f' 🌐 প্রিভিউ: {SELF_URL}/preview/{sid}' if SELF_URL else ''}", reply_markup=kb)
    except Exception as e:
        send_telegram_message(chat_id, f"❌ ওয়েবসাইট ত্রুটি: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(html_p, zip_p)


def generate_pdf_preview_cards(chat_id, query_text=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        return
    doc_entry = find_ebook_in_memory(query_text)
    if not doc_entry:
        HEAVY_TASK_LOCK.release()
        send_telegram_message(chat_id, "📚 কোনো PDF ই-বুক পাওয়া যায়নি।")
        return
    ts, local_pdf, cards = int(time.time()), f"p_{int(time.time())}.pdf", []
    try:
        download_telegram_file(doc_entry["file_id"], local_pdf)
        doc = fitz.open(local_pdf)
        txt = "\n".join(doc[i].get_text("text") for i in range(min(len(doc), 25)))[:8000]
        doc.close()
        parsed = safe_parse_json(call_gemini([{"parts": [{"text": f"বই: {doc_entry['title']}\n{txt}\n১০টি প্রিভিউ কার্ড JSON: {{\"caption\":\"\",\"slides\":[{{\"badge\":\"কার্ড ১\",\"title\":\"\",\"subtitle\":\"\"}}]}}"}]}], fast_mode=False, max_output_tokens=2000), default={})
        for idx, s in enumerate(parsed.get("slides", [])[:15]):
            p = f"pc_{ts}_{idx}.png"
            create_styled_card_image(s.get("title", doc_entry["title"]), s.get("subtitle", ""), s.get("badge", f"কার্ড {idx+1}"), p, "1:1", idx)
            cards.append(p)
            send_telegram_photo(chat_id, p, caption=f"প্রিভিউ {idx+1}: {s.get('title', '')}")
        send_telegram_message(chat_id, f"✅ {len(cards)}টি প্রিভিউ কার্ড তৈরি!\n\n{parsed.get('caption', '')}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(local_pdf, *cards)


# ==========================================
# স্ট্যাটাস রিপোর্ট ও স্মার্ট AI Intent Router
# ==========================================
def build_status_report():
    m = get_server_metrics()
    fb_list = get_all_fb_pages()
    yt_list = get_all_yt_channels()
    return (
        f"🤖 {SERVER_NAME} — বর্তমান সিস্টেম স্ট্যাটাস\n━━━━━━━━━━━━━━━━━━\n"
        f"💾 র‍্যাম ফ্রি: {m['free_ram_mb']} MB | ডিস্ক ফ্রি: {m['free_disk_mb']} MB\n"
        f"📅 ডেইলি পোস্টের সময়: {BOT_MEMORY.get('post_time')} BD Time\n"
        f"• Gemini: {'✅' if GEMINI_API_KEY else '❌'} | GitHub Models: {'✅' if GITHUB_TOKEN else '❌'}\n"
        f"• Groq (ভয়েস+AI): {'✅' if GROQ_API_KEY else '❌'} | OpenRouter: {'✅' if OPENROUTER_API_KEY else '❌'}\n"
        f"• লোগো/সিম্বল সেভ: {'✅' if BOT_MEMORY.get('page_symbol_file_id') else '❌'}\n"
        f"• যুক্ত Facebook পেজ: **{len(fb_list)}টি**\n"
        f"• যুক্ত YouTube চ্যানেল: **{len(yt_list)}টি**\n"
        f"🎬 সিরিজ: {len(BOT_MEMORY.get('video_series', []))} | ই-বুক: {len(BOT_MEMORY.get('saved_docs', []))} | নিয়ম: {len(BOT_MEMORY.get('instructions', []))}"
    )


def execute_command(chat_id, text):
    """কোনো কমান্ড মুখস্থ না রেখেই ব্যবহারকারীর সাধারণ বাংলা কথা বুঝে সঠিক কাজ চালু করার AI Router"""
    send_telegram_action(chat_id, "typing")
    fb_names = ", ".join(p["name"] for p in get_all_fb_pages()) or "নেই"
    yt_names = ", ".join(c["name"] for c in get_all_yt_channels()) or "নেই"

    router_prompt = (
        f"তুমি 'Solo Books' বটের স্মার্ট AI রাউটার। ব্যবহারকারীর নিচের সাধারণ কথাটি মনোযোগ দিয়ে পড়ো এবং "
        f"সে আসলেই কোন কাজটি করতে চাইছে তা চিহ্নিত করে শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n\n"
        f"যুক্ত Facebook পেজসমূহ: {fb_names}\n"
        f"যুক্ত YouTube চ্যানেলসমূহ: {yt_names}\n"
        f"ব্যবহারকারীর কথা: \"{text}\"\n\n"
        "সম্ভাব্য action সমূহ:\n"
        "- \"status\": সার্ভার বা বটের বর্তমান অবস্থা/স্ট্যাটাস জানতে চাইলে।\n"
        "- \"research\": ভিডিও/পোস্টের জন্য টপিক রিসার্চ, ট্রেন্ডিং আইডিয়া বা হুক জানতে চাইলে (topic এ বিষয় দাও)।\n"
        "- \"daily_content\": আজকের/ডেইলি ছবি, রিলস ভিডিও, ক্যাপশন বা প্রমোশনাল প্যাক বানাতে বললে (নির্দিষ্ট পেজ বললে target_name এ নাম দাও)।\n"
        "- \"youtube_video\": বড় ইউটিউব ভিডিও বা প্রফেশনাল ভিডিও বানাতে বললে (topic এ বিষয়, নির্দিষ্ট চ্যানেল বললে target_name এ নাম দাও)।\n"
        "- \"next_part\": আগের ভিডিও সিরিজের পরের পর্ব বা নেক্সট পার্ট বানাতে বললে।\n"
        "- \"pdf_preview\": কোনো PDF বা ই-বুক থেকে প্রিভিউ কার্ড বানাতে বললে।\n"
        "- \"website\": ওয়েবসাইট বা ল্যান্ডিং পেজ বানাতে বললে।\n"
        "- \"deploy_website\": তৈরি করা ওয়েবসাইট গিটহাবে পাবলিশ বা ডিপ্লয় করতে বললে।\n"
        "- \"list_pages\": যুক্ত থাকা সকল Facebook পেজ বা YouTube চ্যানেলের লিস্ট দেখতে চাইলে।\n"
        "- \"add_fb\": নতুন Facebook পেজ যুক্ত করতে চাইলে (name, page_id, token বের করো)।\n"
        "- \"add_yt\": নতুন YouTube চ্যানেল যুক্ত করতে চাইলে (name, refresh_token বের করো)।\n"
        "- \"save_rule\": নতুন কোনো স্থায়ী নিয়ম মনে রাখতে বা নোট করতে বললে।\n"
        "- \"analytics\": ফেসবুক পেজের অ্যানালিটিক্স বা পোস্টের পারফরম্যান্স রিপোর্ট দেখতে চাইলে।\n"
        "- \"chat\": সাধারণ প্রশ্ন বা আলোচনা (reply এ সরাসরি ১০০% খাঁটি বাংলায় উত্তর দাও)।\n\n"
        'JSON Format ONLY: {"action": "...", "topic": "...", "target_name": "...", "name": "...", "page_id": "...", "token": "...", "refresh_token": "...", "reply": "..."}'
    )

    try:
        raw_res = call_gemini([{"parts": [{"text": router_prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=500)
        intent = safe_parse_json(raw_res, default={"action": "chat", "reply": raw_res})
    except Exception:
        intent = {"action": "chat", "reply": "দুঃখিত, এই মুহূর্তে আপনার কথাটি প্রসেস করতে সাময়িক সমস্যা হচ্ছে। একটু পর আবার চেষ্টা করুন।"}

    action = (intent.get("action") or "chat").strip().lower()
    topic = (intent.get("topic") or text).strip()
    target_name = (intent.get("target_name") or "").strip()

    if action == "status":
        send_telegram_message(chat_id, build_status_report())
    elif action == "research":
        SUB_AGENT_POOL.submit(run_topic_research, chat_id, topic)
    elif action == "daily_content":
        SUB_AGENT_POOL.submit(generate_daily_content_package, chat_id, topic, target_name)
    elif action == "youtube_video":
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, topic, False, target_name)
    elif action == "next_part":
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, topic, True, target_name)
    elif action == "pdf_preview":
        SUB_AGENT_POOL.submit(generate_pdf_preview_cards, chat_id, topic)
    elif action == "website":
        SUB_AGENT_POOL.submit(generate_full_website, chat_id, topic)
    elif action == "deploy_website":
        if WEBSITE_PREVIEWS:
            SUB_AGENT_POOL.submit(deploy_website_to_github_pages, chat_id, list(WEBSITE_PREVIEWS.keys())[-1], "")
        else:
            send_telegram_message(chat_id, "ডিপ্লয় করার মতো কোনো ওয়েবসাইট প্রিভিউ নেই। আগে একটি ওয়েবসাইট বানাতে বলুন।")
    elif action == "list_pages":
        fb_l = "\n".join(f"• {p['name']} (`{p['page_id']}`)" for p in get_all_fb_pages()) or "• কোনো পেজ যুক্ত নেই"
        yt_l = "\n".join(f"• {c['name']}" for c in get_all_yt_channels()) or "• কোনো চ্যানেল যুক্ত নেই"
        send_telegram_message(chat_id, f"📘 **যুক্ত Facebook পেজসমূহ:**\n{fb_l}\n\n▶️ **যুক্ত YouTube চ্যানেলসমূহ:**\n{yt_l}")
    elif action == "add_fb":
        name, pid, tok = intent.get("name", "").strip(), intent.get("page_id", "").strip(), intent.get("token", "").strip()
        if name and pid and tok:
            with MEMORY_LOCK:
                BOT_MEMORY.setdefault("fb_pages", [])
                BOT_MEMORY["fb_pages"] = [p for p in BOT_MEMORY["fb_pages"] if str(p.get("page_id")) != pid]
                BOT_MEMORY["fb_pages"].append({"name": name, "page_id": pid, "access_token": tok})
            sync_memory_to_channel(note_text=f"📘 নতুন FB পেজ যুক্ত: {name}")
            send_telegram_message(chat_id, f"✅ Facebook পেজ **{name}** (`{pid}`) সফলভাবে যুক্ত হয়েছে!\nমোট পেজ: {len(get_all_fb_pages())}টি")
        else:
            send_telegram_message(chat_id, "⚠️ নতুন Facebook পেজ যুক্ত করতে পেজের **নাম**, **Page ID**, এবং **Access Token** একসাথে লিখে বা ভয়েসে দিন।")
    elif action == "add_yt":
        name, rt = intent.get("name", "").strip(), intent.get("refresh_token", "").strip()
        if name and rt:
            with MEMORY_LOCK:
                BOT_MEMORY.setdefault("yt_channels", [])
                BOT_MEMORY["yt_channels"] = [c for c in BOT_MEMORY["yt_channels"] if c.get("refresh_token") != rt]
                BOT_MEMORY["yt_channels"].append({"name": name, "refresh_token": rt})
            sync_memory_to_channel(note_text=f"▶️ নতুন YT চ্যানেল যুক্ত: {name}")
            send_telegram_message(chat_id, f"✅ YouTube চ্যানেল **{name}** সফলভাবে যুক্ত হয়েছে!\nমোট চ্যানেল: {len(get_all_yt_channels())}টি")
        else:
            send_telegram_message(chat_id, "⚠️ নতুন YouTube চ্যানেল যুক্ত করতে চ্যানেলের **নাম** এবং **Refresh Token** দিন।")
    elif action == "save_rule":
        with MEMORY_LOCK:
            BOT_MEMORY.setdefault("instructions", []).append(text[:300])
            if len(BOT_MEMORY["instructions"]) > 20:
                BOT_MEMORY["instructions"].pop(0)
        sync_memory_to_channel(note_text=f"📌 নতুন নিয়ম সেভ: {text[:60]}")
        send_telegram_message(chat_id, f"✅ আপনার নতুন নিয়মটি স্থায়ীভাবে সেভ করা হয়েছে:\n\n\"{text[:300]}\"")
    elif action == "analytics":
        SUB_AGENT_POOL.submit(fetch_performance_insights)
        send_telegram_message(chat_id, "📊 সকল Facebook পেজের অ্যানালিটিক্স আপডেট করা হচ্ছে...")
    else:
        send_telegram_message(chat_id, intent.get("reply") or "আমি বুঝতে পেরেছি, তবে কাজটি করার জন্য আরেকটু বিস্তারিত বললে ভালো হয়।")


def process_telegram_update(update):
    if is_duplicate_update(update.get("update_id")):
        return
    if "callback_query" in update:
        cq = update["callback_query"]
        data, chat_id = cq.get("data", ""), (cq.get("message") or {}).get("chat", {}).get("id")
        if is_authorized_user(chat_id) and ":" in data:
            cmd, val = data.split(":", 1)
            if cmd == "pub_all":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, val, "all")
            elif cmd == "pub_fb":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, val, "facebook")
            elif cmd == "pub_yt":
                SUB_AGENT_POOL.submit(publish_approved_draft, chat_id, val, "youtube")
            elif cmd == "pub_cancel":
                PENDING_DRAFTS.pop(val, None)
                send_telegram_message(chat_id, "🗑 ড্রাফট বাতিল করা হয়েছে।")
            elif cmd == "deploy_site":
                SUB_AGENT_POOL.submit(deploy_website_to_github_pages, chat_id, val, "")
            elif cmd == "next_ep":
                SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, val, True, "")
        return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    if not is_authorized_user(chat_id):
        return

    if "document" in msg:
        d = msg["document"]
        entry = register_ebook_in_memory(d["file_id"], d.get("file_name", "ebook.pdf"), msg.get("caption", ""))
        send_telegram_message(chat_id, f"📚 ই-বুক সেভ হয়েছে: **{entry['title']}** (`{entry['id']}`)")
        return

    if "photo" in msg:
        fid, cap = msg["photo"][-1]["file_id"], (msg.get("caption") or "").strip()
        if any(k in cap.lower() for k in ["symbol", "logo", "সিম্বল", "লোগো", "চিহ্ন"]):
            with MEMORY_LOCK:
                BOT_MEMORY["page_symbol_file_id"] = fid
            sync_memory_to_channel(note_text="✅ পেজের সিম্বল আপডেট হয়েছে।")
            send_telegram_message(chat_id, "✅ সিম্বলটি স্থায়ীভাবে সেভ হয়েছে! এখন থেকে প্রতিটি নতুন ছবি ও ভিডিওর ওপরে এটি স্বয়ংক্রিয়ভাবে বসবে।")
            return
        LAST_USER_PHOTO[chat_id] = {"file_id": fid, "caption": cap}
        send_telegram_message(chat_id, "📸 ছবি সেভ হয়েছে! এটিকে পেজের লোগো/সিম্বল করতে চাইলে ক্যাপশনে 'সিম্বল' লিখে পাঠান।")
        return

    if "voice" in msg or "audio" in msg:
        v_obj = msg.get("voice") or msg.get("audio")
        fid = v_obj.get("file_id")
        mime = v_obj.get("mime_type", "audio/ogg")
        ext = "mp3" if "mpeg" in mime or "mp3" in mime else "ogg"
        local_audio = f"voice_{int(time.time())}.{ext}"
        try:
            send_telegram_action(chat_id, "typing")
            download_telegram_file(fid, local_audio)
            transcribed = transcribe_voice_message(local_audio, mime_type=mime)
            if transcribed:
                send_telegram_message(chat_id, f"🎙 আপনি বলেছেন: \"{transcribed}\"")
                execute_command(chat_id, transcribed)
            else:
                send_telegram_message(chat_id, "⚠️ দুঃখিত, ভয়েস মেসেজটি স্পষ্টভাবে টেক্সটে রূপান্তর করা যায়নি। দয়া করে আবার বলুন অথবা লিখে পাঠান।")
        finally:
            free_memory_and_files(local_audio)
        return

    text = (msg.get("text") or "").strip()
    if text:
        if text == "/start":
            send_telegram_message(
                chat_id,
                "👋 Solo Books এক্সপার্ট AI এজেন্ট প্রস্তুত!\n"
                "কোনো কমান্ড মুখস্থ রাখার দরকার নেই—সাধারণ বাংলায় লিখে বা ভয়েসে যা খুশি বলুন:\n"
                "• আজকের জন্য ভিডিও আর ছবি বানায়া দাও\n"
                "• কোন বিষয়ে ভিডিও বানালে বেশি ভিউ আসবে রিসার্চ করো\n"
                "• বটটা ঠিকঠাক চলতেছে নাকি দেখো\n"
                "• আমার কয়টা পেজ ও চ্যানেল যুক্ত আছে?"
            )
            return
        execute_command(chat_id, text)


def background_scheduler_loop():
    global LAST_TRIGGERED_STAMP
    bd_tz = pytz.timezone("Asia/Dhaka")
    while True:
        try:
            now = datetime.now(bd_tz)
            st = now.strftime("%Y-%m-%d %H:%M")
            if ADMIN_CHAT_ID and now.strftime("%H:%M") == BOT_MEMORY.get("post_time", DEFAULT_POST_TIME) and LAST_TRIGGERED_STAMP != st:
                LAST_TRIGGERED_STAMP = st
                SUB_AGENT_POOL.submit(generate_daily_content_package, ADMIN_CHAT_ID, "আজকের আপডেট", "")
            if now.weekday() == 4 and now.strftime("%H:%M") == "20:00":
                SUB_AGENT_POOL.submit(fetch_performance_insights)
        except Exception:
            pass
        time.sleep(30)


@app.route("/", methods=["GET"])
def home():
    return jsonify({"status": "running", "server": SERVER_NAME, "start_time": START_TIME, "fb_pages": len(get_all_fb_pages()), "yt_channels": len(get_all_yt_channels())})


@app.route("/health", methods=["GET"])
@app.route("/ping", methods=["GET"])
def health():
    return jsonify(get_server_metrics())


@app.route("/preview/<site_id>", methods=["GET"])
def preview_website(site_id):
    site = WEBSITE_PREVIEWS.get(site_id)
    return Response(site["html"], mimetype="text/html") if site else Response("<h1>পাওয়া যায়নি</h1>", status=404)


@app.route("/webhook", methods=["POST"])
@app.route("/telegram/<token>", methods=["POST"])
def telegram_webhook(token=None):
    SUB_AGENT_POOL.submit(process_telegram_update, request.get_json(silent=True) or {})
    return jsonify({"ok": True})


@app.route("/fb_webhook", methods=["GET", "POST"])
def facebook_webhook():
    if request.method == "GET":
        return (request.args.get("hub.challenge"), 200) if request.args.get("hub.verify_token") == FB_VERIFY_TOKEN else ("Forbidden", 403)
    SUB_AGENT_POOL.submit(handle_facebook_webhook_event, request.get_json(silent=True) or {})
    return "EVENT_RECEIVED", 200


def startup_init():
    load_memory_from_channel()
    if GEMINI_API_KEY:
        threading.Thread(target=background_model_cache_loop, daemon=True).start()
    if SERVER_ROLE == "PRIMARY":
        threading.Thread(target=background_scheduler_loop, daemon=True).start()


startup_init()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), threaded=True)
