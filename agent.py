import os
import re
import gc
import time
import json
import random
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
    from gradio_client import Client, handle_file
    HAS_GRADIO = True
except ImportError:
    HAS_GRADIO = False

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
STATE_LOCK = threading.Lock()
TELEMETRY_LOCK = threading.Lock()
UPDATE_GUARD_LOCK = threading.Lock()
POLLINATIONS_LOCK = threading.Lock()
SUB_AGENT_POOL = ThreadPoolExecutor(max_workers=6)

MAX_PENDING_DRAFTS = 120
MAX_WEBSITE_PREVIEWS = 60
MAX_RESPONSE_CACHE = 400
DRAFT_TTL_SECONDS = 86400
LAST_POLLINATIONS_CALL = 0.0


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
        total=3,
        backoff_factor=1.2,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST", "PUT", "OPTIONS"],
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
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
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

STRICT_SYSTEM_PROMPT = (
    "তুমি 'Solo Books' এবং যুক্ত থাকা সকল Facebook পেজ ও YouTube চ্যানেলের বুদ্ধিমান, এক্সপার্ট ও সৎ বাংলা AI এজেন্ট। "
    "কঠোর নিয়ম:\n"
    "১. তুমি সর্বদা ১০০% খাঁটি ও সাবলীল বাংলায় উত্তর দেবে। কোনো অবস্থাতেই চীনা, স্প্যানিশ, জার্মান বা অন্য কোনো বিদেশি ভাষার শব্দ ব্যবহার করবে না।\n"
    "২. শুধুমাত্র টেকনিক্যাল টার্ম (যেমন: API, YouTube, Facebook, GitHub, PDF, Render) প্রয়োজন হলে ইংরেজিতে লিখতে পারবে।\n"
    "৩. ব্যবহারকারী যা জানতে চাইছে ঠিক সেটারই সরাসরি, সংক্ষিপ্ত ও নির্ভুল উত্তর দেবে।"
)

BOT_MEMORY = {
    "instructions": [],
    "error_lessons": [],
    "past_topics": [],
    "upcoming_books": [],
    "page_symbol_file_id": None,
    "saved_docs": [],
    "deployed_sites": [],
    "video_series": [],
    "performance_notes": [],
    "fb_pages": [],
    "yt_channels": [],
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
        "image_provider": "pollinations",
    },
    "post_time": DEFAULT_POST_TIME,
    "timezone_note": "Bangladesh Time (Asia/Dhaka)",
}

SCENE_ENVIRONMENTS = [
    "cozy sunlit bookstore in Dhaka with wooden shelves and warm daylight",
    "quiet university campus courtyard under green trees in the morning",
    "modern minimalist cafe corner with laptops and books",
    "peaceful apartment balcony with potted plants during golden hour",
    "calm public library reading table with notebooks and lamp glow",
    "clean modern office break area with large glass windows",
]

CHARACTER_PAIRS = [
    {
        "a_name": "তানহা",
        "a_gender": "female",
        "a_look": "young Bangladeshi woman in pastel salwar kameez",
        "b_name": "রাফি",
        "b_gender": "male",
        "b_look": "young Bangladeshi man with glasses and navy shirt",
    },
    {
        "a_name": "সুমনা",
        "a_gender": "female",
        "a_look": "Bangladeshi university student woman holding a notebook, teal kurti",
        "b_name": "নাঈম",
        "b_gender": "male",
        "b_look": "young Bangladeshi entrepreneur man in casual olive jacket",
    },
    {
        "a_name": "ফারিয়া",
        "a_gender": "female",
        "a_look": "young Bangladeshi professional woman in cream blazer",
        "b_name": "সাকিব",
        "b_gender": "male",
        "b_look": "young Bangladeshi reader man in casual panjabi",
    },
]

LOCAL_DIALOGUE_TEMPLATES = [
    (
        "সিদ্ধান্ত নিতে দেরি হওয়া",
        "তানহা", "female", "রাফি", "male",
        "কাজে নামার আগে এত ভয় আর দ্বিধা লাগে কেন?",
        "ছোট ধাপ দিয়ে শুরু করো। Solo Books পেজ ফলো করলে সহজ সমাধান পাবে।",
    ),
    (
        "মনোযোগ ও অভ্যাস",
        "সুমনা", "female", "নাঈম", "male",
        "পড়া বা কাজে মন বসাতে পারছি না, কী করব?",
        "প্রতিদিন ১০ মিনিটের অভ্যাস গড়ো। Solo Books-এর গাইড পেজ ফলো করে রাখো।",
    ),
    (
        "আত্মবিশ্বাসের ঘাটতি",
        "ফারিয়া", "female", "সাকিব", "male",
        "নিজের ওপর ভরসা হারিয়ে ফেললে ঘুরে দাঁড়াব কীভাবে?",
        "নিজের প্রতি সদয় হও আর ছোট জয়গুলো টুকে রাখো। Solo Books পেজে যুক্ত থাকো।",
    ),
]

PENDING_DRAFTS = {}
LAST_USER_PHOTO = {}
WEBSITE_PREVIEWS = {}
PROCESSED_UPDATES = deque(maxlen=500)
PROCESSED_FB_COMMENTS = deque(maxlen=500)
LAST_ALERT_TIME = {}

LAST_TRIGGERED_STAMP = None
START_TIME = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p")
DYNAMIC_MODEL_CACHE = {"fast_models": [], "smart_models": [], "last_updated": 0}
MODEL_CACHE_LOCK = threading.Lock()
QUARANTINED_MODELS = {}
QUARANTINE_LOCK = threading.Lock()
RESPONSE_CACHE = {}
CACHE_TTL_SECONDS = 1800
STARTUP_DONE = False
STARTUP_LOCK = threading.Lock()


def _prune_mapping(mapping, max_items, ttl_seconds=None, ts_key="created_at"):
    now = time.time()
    if ttl_seconds is not None:
        expired = [k for k, v in mapping.items() if isinstance(v, dict) and (now - v.get(ts_key, now)) > ttl_seconds]
        for k in expired:
            mapping.pop(k, None)
    while len(mapping) > max_items:
        mapping.pop(next(iter(mapping)), None)


def set_draft(draft_id, draft_data):
    with STATE_LOCK:
        _prune_mapping(PENDING_DRAFTS, MAX_PENDING_DRAFTS, DRAFT_TTL_SECONDS)
        draft_data["created_at"] = time.time()
        PENDING_DRAFTS[draft_id] = draft_data


def get_draft(draft_id):
    with STATE_LOCK:
        _prune_mapping(PENDING_DRAFTS, MAX_PENDING_DRAFTS, DRAFT_TTL_SECONDS)
        return PENDING_DRAFTS.get(draft_id)


def pop_draft(draft_id):
    with STATE_LOCK:
        return PENDING_DRAFTS.pop(draft_id, None)


def set_website_preview(site_id, site_data):
    with STATE_LOCK:
        _prune_mapping(WEBSITE_PREVIEWS, MAX_WEBSITE_PREVIEWS, DRAFT_TTL_SECONDS)
        site_data["created_at"] = time.time()
        WEBSITE_PREVIEWS[site_id] = site_data


def get_website_preview(site_id):
    with STATE_LOCK:
        return WEBSITE_PREVIEWS.get(site_id)


def get_latest_website_id():
    with STATE_LOCK:
        return next(reversed(WEBSITE_PREVIEWS)) if WEBSITE_PREVIEWS else None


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
        cid = (c.get("client_id") or YOUTUBE_CLIENT_ID or "").strip()
        csec = (c.get("client_secret") or YOUTUBE_CLIENT_SECRET or "").strip()
        if rt and cid and csec and rt not in seen:
            seen.add(rt)
            channels.append({
                "name": c.get("name") or f"YT Channel {len(channels)+1}",
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rt,
            })
    if YT_CHANNELS_JSON:
        try:
            env_list = json.loads(YT_CHANNELS_JSON)
            if isinstance(env_list, list):
                for c in env_list:
                    rt = str(c.get("refresh_token", "")).strip()
                    cid = (c.get("client_id") or YOUTUBE_CLIENT_ID or "").strip()
                    csec = (c.get("client_secret") or YOUTUBE_CLIENT_SECRET or "").strip()
                    if rt and cid and csec and rt not in seen:
                        seen.add(rt)
                        channels.append({
                            "name": c.get("name") or f"YT Channel {len(channels)+1}",
                            "client_id": cid,
                            "client_secret": csec,
                            "refresh_token": rt,
                        })
        except Exception:
            pass
    if YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN and YOUTUBE_REFRESH_TOKEN.strip() not in seen:
        channels.append({
            "name": "Default YT Channel",
            "client_id": YOUTUBE_CLIENT_ID.strip(),
            "client_secret": YOUTUBE_CLIENT_SECRET.strip(),
            "refresh_token": YOUTUBE_REFRESH_TOKEN.strip(),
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
    with STATE_LOCK:
        if now - LAST_ALERT_TIME.get(source, 0) < 600:
            return
        LAST_ALERT_TIME[source] = now
    if ADMIN_CHAT_ID:
        send_telegram_message(ADMIN_CHAT_ID, f"🚨 জরুরি অ্যালার্ট ({source})\n\n{message}")


def _github_headers():
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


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


def trigger_github_youtube_render(topic, scenes_data):
    if not (GITHUB_TOKEN and GITHUB_USERNAME and GITHUB_PRIVATE_REPO):
        return False, "GitHub কনফিগারেশন সেট করা নেই।"
    try:
        clean_repo = GITHUB_PRIVATE_REPO.strip().split("/")[-1]
        url = f"https://api.github.com/repos/{GITHUB_USERNAME}/{clean_repo}/dispatches"
        payload = {"event_type": "render-youtube", "client_payload": {"topic": topic, "scenes": scenes_data}}
        res = HTTP.post(url, headers=_github_headers(), json=payload, timeout=(10, 25))
        if res.status_code in (200, 201, 204):
            return True, "GitHub Actions-এ রেন্ডারিং শুরু হয়েছে!"
        return False, f"GitHub Dispatch Error ({res.status_code}): {res.text[:200]}"
    except Exception as e:
        return False, str(e)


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
                    for k in ("error_lessons", "instructions", "past_topics", "upcoming_books", "saved_docs", "deployed_sites", "video_series", "performance_notes", "fb_pages", "yt_channels"):
                        BOT_MEMORY.setdefault(k, [])
                return True
    except Exception:
        pass
    return False


def deploy_website_to_github_pages(chat_id, site_id, custom_slug=""):
    site = get_website_preview(site_id)
    if not site:
        send_telegram_message(chat_id, "❌ এই ওয়েবসাইটটির প্রিভিউ পাওয়া যায়নি বা মেয়াদ শেষ হয়েছে।")
        return
    if not (GITHUB_TOKEN and GITHUB_USERNAME and GITHUB_PAGES_REPO):
        send_telegram_message(chat_id, "⚠️ GitHub Pages ডিপ্লয়ের জন্য GITHUB_TOKEN, GITHUB_USERNAME এবং GITHUB_PAGES_REPO সেট করুন।")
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
            BOT_MEMORY.setdefault("deployed_sites", []).append({
                "slug": slug,
                "url": live_url,
                "deployed_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M"),
            })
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
        "created_at": datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %H:%M"),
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
        FONT_REGULAR_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf",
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
        timeout=(15, 90),
    )
    if res.status_code in (402, 403, 429):
        quarantine_model(model_name, res.status_code)
    res.raise_for_status()
    return res.json()["choices"][0]["message"]["content"].strip()


def call_free_no_key_ai(prompt_text, system_instruction=STRICT_SYSTEM_PROMPT):
    res = HTTP.post(
        "https://text.pollinations.ai/",
        json={"messages": [{"role": "system", "content": system_instruction}, {"role": "user", "content": prompt_text}], "model": "openai"},
        timeout=(15, 90),
    )
    if res.status_code == 200 and res.text.strip():
        return res.text.strip()
    raise Exception("ফ্রি কি-বিহীন AI থেকে উত্তর পাওয়া যায়নি।")


def build_local_fallback_package(topic_hint=""):
    topic, a_name, a_gen, b_name, b_gen, q_bn, ans_bn = random.choice(LOCAL_DIALOGUE_TEMPLATES)
    env = random.choice(SCENE_ENVIRONMENTS)
    title = topic_hint.strip()[:50] or topic
    return {
        "topic": title,
        "badge": "Solo Books শিক্ষা",
        "card_title": title,
        "card_subtitle": "ছোট অভ্যাসেই বড় বদল। পেজটি ফলো করুন।",
        "image_prompt_en": f"1:1 comic illustration of Bangladeshi youth discussing in {env}, no text",
        "video_prompt_en": f"10-second 1:1 scene in {env}, no text",
        "dialogue_scenes": [
            {"speaker_name": a_name, "gender": a_gen, "dialogue_bn": q_bn, "image_prompt_en": f"Close-up 1:1 portrait in {env}, no text"},
            {"speaker_name": b_name, "gender": b_gen, "dialogue_bn": ans_bn, "image_prompt_en": f"Close-up 1:1 portrait in {env}, no text"},
        ],
        "fb_reel_caption": f"{title} — সহজ সমাধান ও নিয়মিত আপডেটের জন্য Solo Books পেজ ফলো করুন! #SoloBooks #BanglaReels #SelfGrowth #Mindset #Books",
        "fb_photo_caption": f"{title} নিয়ে আজকের আলোচনা। নতুন বই ও গাইডের জন্য Solo Books ফলো করুন। #SoloBooks #BanglaBooks",
        "yt_title": f"{title} | Solo Books",
        "yt_description": f"{title} — বাংলায় সংক্ষিপ্ত আলোচনা ও সমাধান।",
    }


def call_gemini(contents, system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, enable_web_search=False, task_tag="general", max_output_tokens=None):
    cache_key = None
    if not any("inline_data" in p for item in contents for p in item.get("parts", [])):
        cache_key = hashlib.md5(json.dumps({"sys": system_instruction, "c": contents, "f": fast_mode}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        with STATE_LOCK:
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
                        with STATE_LOCK:
                            _prune_mapping(RESPONSE_CACHE, MAX_RESPONSE_CACHE, CACHE_TTL_SECONDS, "ts")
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

    if task_tag == "daily_package":
        return json.dumps(build_local_fallback_package(prompt_str[:40]), ensure_ascii=False)
    raise Exception(f"সব AI প্রোভাইডার ব্যর্থ হয়েছে। ত্রুটি: {last_err}")


def transcribe_voice_message(audio_path, mime_type="audio/ogg"):
    mp3_path = audio_path.rsplit(".", 1)[0] + "_conv.mp3"
    target_path, target_mime = audio_path, mime_type
    try:
        subprocess.run(["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", "-b:a", "64k", mp3_path], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 500:
            target_path, target_mime = mp3_path, "audio/mp3"
    except Exception:
        pass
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
                            timeout=(15, 60),
                        )
                    if res.status_code == 200:
                        txt = (res.json().get("text") or "").strip()
                        if txt:
                            return txt
                except Exception:
                    pass
        if GEMINI_API_KEY and os.path.exists(target_path):
            try:
                with open(target_path, "rb") as af:
                    b64 = base64.b64encode(af.read()).decode("utf-8")
                contents = [{"parts": [{"inline_data": {"mime_type": target_mime, "data": b64}}, {"text": "এই ভয়েস মেসেজে ব্যবহারকারী যা বলেছেন তা হুবহু বাংলা টেক্সটে লিখে দাও।"}]}]
                models = [m for m in DYNAMIC_MODEL_CACHE.get("fast_models", []) if not is_model_quarantined(m)] or refresh_gemini_models_cache().get("fast_models", [])
                for model_name in models:
                    try:
                        r = HTTP.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}", json={"contents": contents}, timeout=(15, 60))
                        if r.status_code == 200:
                            parts = [p["text"] for p in (r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])) if "text" in p]
                            if parts and parts[0].strip():
                                return parts[0].strip()
                    except Exception:
                        pass
            except Exception:
                pass
        return None
    finally:
        free_memory_and_files(mp3_path)


def run_topic_research(chat_id, niche_hint=""):
    send_telegram_action(chat_id, "typing")
    prompt = (
        f"তুমি একজন দক্ষ সোশ্যাল মিডিয়া ও YouTube কনটেন্ট স্ট্র্যাটেজিস্ট।\n{get_compact_rules_and_lessons()}\n"
        f"বিষয়/নিশ: {niche_hint or 'আত্মউন্নয়ন, বই ও ক্যারিয়ার (Solo Books)'}\n\n"
        "১০০% খাঁটি বাংলায় দাও:\n১. সেরা ৪টি ট্রেন্ডিং টপিক\n২. প্রতিটি টপিকের হুক\n৩. সেরা টাইটেল ও হ্যাশট্যাগ কৌশল"
    )
    try:
        report = call_gemini([{"parts": [{"text": prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=False, enable_web_search=True, max_output_tokens=1000)
        send_telegram_message(chat_id, f"🔍 টপিক ও অডিয়েন্স রিসার্চ রিপোর্ট\n━━━━━━━━━━━━━━━━━━\n{report}")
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
                    send_critical_alert(f"FB Token ({p['name']})", f"{p['name']} পেজের টোকেনের মেয়াদ শেষ!")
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
                                HTTP.post(
                                    "https://graph.facebook.com/v21.0/me/messages",
                                    data={"recipient": json.dumps({"id": sid}), "message": json.dumps({"attachment": {"type": "file", "payload": {"is_reusable": True}}}), "access_token": tok},
                                    files={"filedata": (doc["file_name"], pf, "application/pdf")},
                                    timeout=(20, 90),
                                )
                            HTTP.post(f"https://graph.facebook.com/v21.0/{cid}/comments", data={"message": "✅ আপনার ইনবক্সে PDF ই-বুকটি পাঠানো হয়েছে!", "access_token": tok}, timeout=(10, 20))
                        finally:
                            free_memory_and_files(local_pdf)
                else:
                    try:
                        reply_txt = call_gemini([{"parts": [{"text": f"একজন পাঠক কমেন্ট করেছেন: \"{msg}\"। তাকে ১-২ লাইনে আন্তরিক ও খাঁটি বাংলায় রিপ্লাই দাও।"}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=150)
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
            return False, f"পেজ ID {target_page_id} পাওয়া যায়নি।"
    reports, ok_any = [], False
    for p in pages:
        res_p = []
        if photo_path and os.path.exists(photo_path):
            try:
                with open(photo_path, "rb") as f:
                    r = HTTP.post(f"https://graph.facebook.com/v21.0/{p['page_id']}/photos", data={"caption": photo_caption, "access_token": p["access_token"]}, files={"source": f}, timeout=(15, 60)).json()
                if "id" in r or "post_id" in r:
                    res_p.append("Photo OK")
                    ok_any = True
                else:
                    res_p.append(f"Photo Error: {r.get('error', {}).get('message', '')}")
            except Exception as e:
                res_p.append(f"Photo Error: {e}")
        if video_path and os.path.exists(video_path):
            try:
                with open(video_path, "rb") as f:
                    r = HTTP.post(f"https://graph-video.facebook.com/v21.0/{p['page_id']}/videos", data={"description": reel_caption, "access_token": p["access_token"]}, files={"source": f}, timeout=(20, 180)).json()
                if "id" in r:
                    res_p.append("Video OK")
                    ok_any = True
                else:
                    res_p.append(f"Video Error: {r.get('error', {}).get('message', '')}")
            except Exception as e:
                res_p.append(f"Video Error: {e}")
        reports.append(f"[{p['name']}] " + (" | ".join(res_p) if res_p else "Nothing to post"))
    return ok_any, "\n".join(reports)


def publish_to_youtube(video_path, title, description, thumb_path=None, target_channel_name=None):
    channels = get_all_yt_channels()
    if not channels or not (video_path and os.path.exists(video_path)):
        return False, "কোনো YouTube চ্যানেল যুক্ত নেই বা ভিডিও ফাইল পাওয়া যায়নি।"
    if target_channel_name:
        channels = [c for c in channels if c["name"].lower() == target_channel_name.lower()]
        if not channels:
            return False, f"চ্যানেল {target_channel_name} পাওয়া যায়নি।"
    reports, ok_any = [], False
    for c in channels:
        try:
            t_res = HTTP.post(
                "https://oauth2.googleapis.com/token",
                data={"client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": c["refresh_token"], "grant_type": "refresh_token"},
                timeout=(10, 20),
            ).json()
            token = t_res.get("access_token")
            if not token:
                reports.append(f"[{c['name']}] টোকেন ত্রুটি")
                continue
            meta = {"snippet": {"title": title[:95], "description": description[:4500], "categoryId": "22"}, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
            init = HTTP.post(
                "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(os.path.getsize(video_path))},
                json=meta,
                timeout=(15, 30),
            )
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
    draft = get_draft(draft_id)
    if not draft:
        send_telegram_message(chat_id, "ড্রাফটটির মেয়াদ শেষ হয়েছে।")
        return
    pkg, ts = draft["package"], int(time.time())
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
            ok, msg = publish_to_facebook(lp if target != "fb_reel" else None, lv if target != "fb_photo" else None, pkg.get("fb_photo_caption", ""), pkg.get("fb_reel_caption", ""), target_page_id=draft.get("target_fb_id"))
            lines.append(f"{'✅' if ok else '❌'} Facebook:\n{msg}")
        if target in ("all", "youtube"):
            ok, msg = publish_to_youtube(lv, pkg.get("yt_title", "New Video"), pkg.get("yt_description", ""), lt, target_channel_name=draft.get("target_yt_name"))
            lines.append(f"{'✅' if ok else '❌'} YouTube:\n{msg}")
        if target == "all":
            pop_draft(draft_id)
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
        if len(state_json) > 3900:
            return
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
        pt = ((res.get("result") or {}).get("pinned_message") or {}).get("text", "")
        if "#BOT_MEMORY_STATE" in pt:
            loaded = json.loads(pt.split("#BOT_MEMORY_STATE\n", 1)[1])
            if isinstance(loaded, dict):
                with MEMORY_LOCK:
                    reg_default = dict(BOT_MEMORY["model_registry"])
                    BOT_MEMORY.update(loaded)
                    reg_default.update(BOT_MEMORY.get("model_registry", {}))
                    BOT_MEMORY["model_registry"] = reg_default
                    for k in ("error_lessons", "instructions", "past_topics", "upcoming_books", "saved_docs", "deployed_sites", "video_series", "performance_notes", "fb_pages", "yt_channels"):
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
    try:
        with open(path, "rb") as f:
            data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto", data=data, files={"photo": f}, timeout=(15, 60)).json()
    except Exception:
        return None


def send_telegram_video(chat_id, path, caption="", reply_markup=None):
    if not (TELEGRAM_TOKEN and path and os.path.exists(path)):
        return None
    try:
        with open(path, "rb") as f:
            data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo", data=data, files={"video": f}, timeout=(20, 180)).json()
    except Exception:
        return None


def send_telegram_document(chat_id, path, caption="", reply_markup=None):
    if not (TELEGRAM_TOKEN and path and os.path.exists(path)):
        return None
    try:
        with open(path, "rb") as f:
            data = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            return HTTP.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument", data=data, files={"document": f}, timeout=(20, 90)).json()
    except Exception:
        return None


def download_telegram_file(file_id, save_path):
    info = HTTP.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}", timeout=(10, 20)).json()
    fp = (info.get("result") or {}).get("file_path")
    if not fp:
        raise RuntimeError("Telegram getFile missing file_path")
    res = HTTP.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}", timeout=(15, 60))
    res.raise_for_status()
    with open(save_path, "wb") as f:
        f.write(res.content)
    return res.content


def _aspect_to_size(aspect_ratio="1:1"):
    return (1280, 720) if aspect_ratio == "16:9" else ((720, 1280) if aspect_ratio == "9:16" else (1080, 1080))


def generate_free_ai_image(prompt_en, output_path="ai_img.png", width=1080, height=1080):
    global LAST_POLLINATIONS_CALL
    if BOT_MEMORY.get("model_registry", {}).get("image_provider") == "local":
        return False
    try:
        with POLLINATIONS_LOCK:
            elapsed = time.time() - LAST_POLLINATIONS_CALL
            if LAST_POLLINATIONS_CALL > 0 and elapsed < 46:
                time.sleep(46 - elapsed)
            clean_p = urllib.parse.quote(f"{prompt_en}, cinematic, sharp focus, high quality, no text, no watermark")
            req_w = 768 if width == height else (1024 if width > height else 576)
            req_h = 768 if width == height else (576 if width > height else 1024)
            url = f"https://image.pollinations.ai/prompt/{clean_p}?width={req_w}&height={req_h}&nologo=true&seed={random.randint(100, 99999)}"
            res = HTTP.get(url, timeout=(15, 60))
            LAST_POLLINATIONS_CALL = time.time()
        if res.status_code == 200 and len(res.content) > 10000:
            with open(output_path, "wb") as f:
                f.write(res.content)
            Image.open(output_path).convert("RGB").resize((width, height), Image.Resampling.LANCZOS).save(output_path, "PNG", optimize=True)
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
        datas = sym.getdata()
        new_data = [(255, 255, 255, 0) if (i[0] > 235 and i[1] > 235 and i[2] > 235) else i for i in datas]
        sym.putdata(new_data)
        bbox = sym.getbbox()
        if bbox:
            sym = sym.crop(bbox)
        w, h = base.size
        s_size = int(min(w, h) * 0.13)
        sym.thumbnail((s_size, s_size), Image.Resampling.LANCZOS)
        base.paste(sym, (w - sym.width - int(w * 0.04), int(h * 0.04)), sym)
        base.convert("RGB").save(image_path, "PNG", optimize=True)
    except Exception:
        pass
    finally:
        free_memory_and_files(tmp_sym)


def overlay_logo_on_video_ffmpeg(video_in, video_out):
    sym_id = BOT_MEMORY.get("page_symbol_file_id")
    if not (sym_id and os.path.exists(video_in)):
        if os.path.exists(video_in) and video_in != video_out:
            shutil.copy2(video_in, video_out)
        return False
    tmp_raw, tmp_clean = f"vlogo_raw_{int(time.time() * 1000)}.png", f"vlogo_clean_{int(time.time() * 1000)}.png"
    try:
        download_telegram_file(sym_id, tmp_raw)
        sym = Image.open(tmp_raw).convert("RGBA")
        datas = sym.getdata()
        new_data = [(255, 255, 255, 0) if (i[0] > 235 and i[1] > 235 and i[2] > 235) else i for i in datas]
        sym.putdata(new_data)
        bbox = sym.getbbox()
        if bbox:
            sym = sym.crop(bbox)
        sym.save(tmp_clean, "PNG")
        cmd = [
            "ffmpeg", "-y", "-i", video_in, "-i", tmp_clean,
            "-filter_complex", "[1:v]scale=130:-1[logo];[0:v][logo]overlay=W-w-25:25",
            "-c:v", "libx264", "-preset", "ultrafast", "-x264opts", "rc-lookahead=5:bframes=1:ref=1", "-threads", "2", "-c:a", "copy", video_out,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        if video_in != video_out and os.path.exists(video_in):
            shutil.copy2(video_in, video_out)
        return False
    finally:
        free_memory_and_files(tmp_raw, tmp_clean)


def burn_bangla_subtitle_on_image(image_path, subtitle_text):
    if not (image_path and os.path.exists(image_path) and subtitle_text):
        return
    try:
        img = Image.open(image_path).convert("RGBA")
        w, h = img.size
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = load_safe_font(FONT_PATH, int(min(w, h) * 0.045))
        lines = textwrap.wrap(subtitle_text.strip(), width=26)[:2]
        if not lines:
            return
        line_h = int(min(w, h) * 0.065)
        box_h = len(lines) * line_h + 34
        y_start = h - box_h - int(h * 0.06)
        draw.rounded_rectangle([int(w * 0.06), y_start, int(w * 0.94), y_start + box_h], radius=20, fill=(10, 15, 25, 200), outline=(212, 175, 55, 180), width=2)
        curr_y = y_start + 14
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            tw = bbox[2] - bbox[0]
            draw.text(((w - tw) // 2, curr_y), line, font=font, fill=(255, 255, 255, 255))
            curr_y += line_h
        Image.alpha_composite(img, overlay).convert("RGB").save(image_path, "PNG", optimize=True)
    except Exception:
        pass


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


def render_low_ram_scene_clip(image_path, audio_path, output_path, duration=15):
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", image_path, "-i", audio_path,
        "-vf", "scale=1280:720",
        "-c:v", "libx264", "-preset", "veryfast",
        "-x264opts", "rc-lookahead=5:bframes=1:ref=1",
        "-threads", "2", "-filter_threads", "1",
        "-c:a", "aac", "-b:a", "128k",
        "-t", str(duration), "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", output_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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


def generate_veo_image_to_video(prompt_en, image_path=None, output_path="veo_out.mp4", aspect_ratio="1:1"):
    if not GEMINI_API_KEY:
        return False, "GEMINI_API_KEY সেট করা নেই।"
    veo_models = ["veo-2.0-generate-001", "veo-3.0-generate-preview"]
    headers = {"Content-Type": "application/json"}
    instance_data = {"prompt": prompt_en}
    if image_path and os.path.exists(image_path):
        try:
            with open(image_path, "rb") as img_f:
                instance_data["image"] = {"bytesBase64Encoded": base64.b64encode(img_f.read()).decode("utf-8"), "mimeType": "image/png"}
        except Exception:
            pass
    payload = {"instances": [instance_data], "parameters": {"aspectRatio": aspect_ratio, "sampleCount": 1}}
    for model in veo_models:
        try:
            res = HTTP.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:predictLongRunning?key={GEMINI_API_KEY}", headers=headers, json=payload, timeout=(15, 45))
            if res.status_code != 200:
                continue
            op_name = res.json().get("name")
            if not op_name:
                continue
            poll_url = f"https://generativelanguage.googleapis.com/v1beta/{op_name}?key={GEMINI_API_KEY}"
            for _ in range(28):
                time.sleep(8)
                poll_res = HTTP.get(poll_url, timeout=(10, 30))
                if poll_res.status_code != 200:
                    continue
                data = poll_res.json()
                if data.get("done"):
                    samples = data.get("response", {}).get("generateVideoResponse", {}).get("generatedSamples", [])
                    if samples and samples[0].get("video", {}).get("uri"):
                        v_uri = samples[0]["video"]["uri"]
                        v_bytes = HTTP.get(f"{v_uri}&key={GEMINI_API_KEY}" if "?" in v_uri else f"{v_uri}?key={GEMINI_API_KEY}", timeout=(20, 120)).content
                        if len(v_bytes) > 50000:
                            with open(output_path, "wb") as f:
                                f.write(v_bytes)
                            return True, "OK"
                    break
        except Exception:
            pass
    return False, "Veo বিলিং/কোটা সীমাবদ্ধতা।"


def create_free_lip_sync_video_hf(image_path, audio_path, output_path="lipsync_out.mp4"):
    if not (HAS_GRADIO and os.path.exists(image_path) and os.path.exists(audio_path)):
        return False
    lip_sync_spaces = ["vinthony/SadTalker", "KwaiVGI/LivePortrait", "manavisrani07/gradio-lipsync-wav2lip"]
    for space in lip_sync_spaces:
        try:
            client = Client(space, verbose=False)
            if "SadTalker" in space:
                res = client.predict(source_image=handle_file(image_path), driven_audio=handle_file(audio_path), preprocess="crop", still_mode=True, use_enhancer=False, api_name="/test")
            else:
                res = client.predict(video=handle_file(image_path), audio=handle_file(audio_path), api_name="/predict")
            v_path = res.get("video") if isinstance(res, dict) else (res[0] if isinstance(res, (list, tuple)) else res)
            if v_path and os.path.exists(str(v_path)):
                shutil.copy2(str(v_path), output_path)
                return True
        except Exception:
            pass
    return False


def create_cinematic_talking_reel_ffmpeg(image_path, bangla_script_text, output_path="reel_out.mp4"):
    aud_path = f"reel_voice_{int(time.time() * 1000)}.mp3"
    has_audio, duration = False, 10.0
    if HAS_EDGE_TTS and bangla_script_text:
        try:
            generate_tts_audio(bangla_script_text[:280], aud_path, voice=BOT_MEMORY.get("model_registry", {}).get("voice_bn_male", "bn-BD-PradeepNeural"))
            if os.path.exists(aud_path) and os.path.getsize(aud_path) > 1000:
                has_audio = True
                ac = AudioFileClip(aud_path)
                duration = max(8.0, min(ac.duration + 0.5, 25.0))
                ac.close()
        except Exception:
            pass
    try:
        fps = 24
        total_frames = int(duration * fps)
        zoom_filter = f"scale=1200:1200,zoompan=z='min(zoom+0.0012,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s=1080x1080:fps={fps}"
        cmd = (
            ["ffmpeg", "-y", "-loop", "1", "-i", image_path, "-i", aud_path, "-vf", zoom_filter, "-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-x264opts", "rc-lookahead=5:bframes=1:ref=1", "-threads", "2", "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p", output_path]
            if has_audio else
            ["ffmpeg", "-y", "-loop", "1", "-i", image_path, "-vf", zoom_filter, "-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-x264opts", "rc-lookahead=5:bframes=1:ref=1", "-threads", "2", "-pix_fmt", "yuv420p", output_path]
        )
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False
    finally:
        free_memory_and_files(aud_path)


def build_multi_scene_dialogue_reel(scenes, base_ts, final_video_out):
    temp_files, clip_paths = [], []
    reg = BOT_MEMORY.get("model_registry", {})
    try:
        for idx, s in enumerate(scenes[:3]):
            speaker_gender = (s.get("gender") or ("female" if idx % 2 == 0 else "male")).lower()
            voice = reg.get("voice_bn_female", "bn-BD-NabanitaNeural") if "female" in speaker_gender else reg.get("voice_bn_male", "bn-BD-PradeepNeural")
            dialogue_bn = (s.get("dialogue_bn") or "").strip()
            img_prompt = s.get("image_prompt_en") or "young Bangladeshi person speaking naturally in a warm sunlit library, close-up portrait, cinematic illustration, no text"
            raw_img, aud_p, clip_p = f"ms_img_{base_ts}_{idx}.png", f"ms_aud_{base_ts}_{idx}.mp3", f"ms_clip_{base_ts}_{idx}.mp4"
            temp_files.extend([raw_img, aud_p, clip_p])
            if not generate_free_ai_image(img_prompt, raw_img, 1080, 1080):
                create_styled_card_image(s.get("speaker_name", "Solo Books"), dialogue_bn, f"সংলাপ {idx+1}", raw_img, "1:1", idx)
            duration, has_audio = 5.0, False
            if HAS_EDGE_TTS and dialogue_bn:
                try:
                    generate_tts_audio(dialogue_bn[:220], aud_p, voice=voice)
                    if os.path.exists(aud_p) and os.path.getsize(aud_p) > 800:
                        has_audio = True
                        ac = AudioFileClip(aud_p)
                        duration = max(3.5, min(ac.duration + 0.4, 12.0))
                        ac.close()
                except Exception:
                    pass
            sub_img = f"ms_sub_{base_ts}_{idx}.png"
            temp_files.append(sub_img)
            shutil.copy2(raw_img, sub_img)
            burn_bangla_subtitle_on_image(sub_img, dialogue_bn)
            if not (has_audio and create_free_lip_sync_video_hf(raw_img, aud_p, clip_p)):
                fps = 24
                total_frames = int(duration * fps)
                zoom_expr = "min(zoom+0.0015,1.14)" if idx % 2 == 0 else "if(eq(on,1),1.14,max(zoom-0.0015,1.0))"
                vf = f"scale=1200:1200,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s=1080x1080:fps={fps}"
                cmd = (
                    ["ffmpeg", "-y", "-loop", "1", "-i", sub_img, "-i", aud_p, "-vf", vf, "-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-x264opts", "rc-lookahead=5:bframes=1:ref=1", "-threads", "2", "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p", clip_p]
                    if has_audio else
                    ["ffmpeg", "-y", "-loop", "1", "-i", sub_img, "-vf", vf, "-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-x264opts", "rc-lookahead=5:bframes=1:ref=1", "-threads", "2", "-pix_fmt", "yuv420p", clip_p]
                )
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            clip_paths.append(clip_p)
        return bool(clip_paths and concat_videos_ffmpeg(clip_paths, final_video_out))
    except Exception:
        return False
    finally:
        free_memory_and_files(*temp_files)


def generate_daily_content_package(chat_id, topic_hint="", target_fb_name=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে চেষ্টা করুন।")
        return
    ts = int(time.time())
    fp, fv, yt = f"df_{ts}.png", f"dv_{ts}.mp4", f"dy_{ts}.png"
    target_fb = find_target_fb_page(target_fb_name)
    label = f" ({target_fb['name']})" if target_fb else " (সকল পেজ)"
    has_yt = len(get_all_yt_channels()) > 0
    try:
        send_telegram_message(chat_id, f"🎬 আজকের নতুন ছবি ও মাল্টি-ক্যারেক্টার ডায়লগ ভিডিও{label} তৈরি হচ্ছে...")
        with MEMORY_LOCK:
            past_topics_str = ", ".join(BOT_MEMORY.get("past_topics", [])[-15:]) or "নেই"
        env = random.choice(SCENE_ENVIRONMENTS)
        pair = random.choice(CHARACTER_PAIRS)
        prompt = (
            "You are the daily content director for the 'Solo Books' Facebook page.\n"
            f"Today's Environment: {env}\n"
            f"Today's Characters: {pair['a_name']} ({pair['a_look']}) and {pair['b_name']} ({pair['b_look']})\n"
            f"Rules: {get_compact_rules_and_lessons()}\nPast topics (NEVER repeat): {past_topics_str}\n"
            f"User hint: {topic_hint or 'daily life problem solved by reading/following Solo Books'}\n"
            "Output strict JSON ONLY with a 2-to-3 scene natural Bangla dialogue where one person shares a real-life problem "
            "and the other explains how Solo Books helped, ending with a friendly follow CTA:\n"
            '{"topic":"","badge":"Solo Books শিক্ষা","card_title":"","card_subtitle":"","image_prompt_en":"","video_prompt_en":"",'
            '"dialogue_scenes":[{"speaker_name":"","gender":"female","dialogue_bn":"","image_prompt_en":""},{"speaker_name":"","gender":"male","dialogue_bn":"","image_prompt_en":""}],'
            '"fb_reel_caption":"","fb_photo_caption":"","yt_title":"","yt_description":""}'
        )
        try:
            raw_pkg = call_gemini([{"parts": [{"text": prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=False, task_tag="daily_package", max_output_tokens=2000)
            pkg = safe_parse_json(raw_pkg, default=None) or build_local_fallback_package(topic_hint)
        except Exception:
            pkg = build_local_fallback_package(topic_hint)

        topic = pkg.get("topic") or "আজকের আত্মউন্নয়ন টিপস"
        warnings = verify_content_uniqueness_and_policy(topic, pkg.get("fb_photo_caption", ""))
        record_past_topic(topic)

        if not generate_free_ai_image(pkg.get("image_prompt_en") or topic, fp, 1080, 1080):
            create_styled_card_image(pkg.get("card_title", topic), pkg.get("card_subtitle", ""), pkg.get("badge", "আপডেট"), fp, "1:1", ts % 3)
        else:
            overlay_brand_symbol(fp)

        raw_vid = f"raw_vid_{ts}.mp4"
        veo_ok, _ = generate_veo_image_to_video(pkg.get("video_prompt_en") or topic, image_path=fp, output_path=raw_vid, aspect_ratio="1:1")
        if not veo_ok:
            scenes = pkg.get("dialogue_scenes") or []
            if not (scenes and build_multi_scene_dialogue_reel(scenes, ts, raw_vid)):
                create_cinematic_talking_reel_ffmpeg(fp, f"{pkg.get('card_title', topic)}। {pkg.get('card_subtitle', '')}", raw_vid)

        overlay_logo_on_video_ffmpeg(raw_vid, fv)
        free_memory_and_files(raw_vid)

        pr = send_telegram_photo(chat_id, fp, caption=f"🖼️ ক্যাপশন{label}:\n{pkg.get('fb_photo_caption', '')}")
        vr = send_telegram_video(chat_id, fv, caption=f"🎬 রিলস ক্যাপশন{label}:\n{pkg.get('fb_reel_caption', '')}")

        tr = None
        if has_yt:
            create_styled_card_image(pkg.get("yt_title", topic), pkg.get("card_subtitle", ""), "Solo Books", yt, "16:9", (ts + 1) % 3)
            tr = send_telegram_photo(chat_id, yt, caption=f"▶️ YouTube: {pkg.get('yt_title', '')}")

        did = f"draft_{ts}"
        set_draft(did, {
            "package": pkg,
            "target_fb_id": target_fb["page_id"] if target_fb else None,
            "target_yt_name": None,
            "fb_photo_file_id": ((pr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"),
            "fb_video_file_id": (vr or {}).get("result", {}).get("video", {}).get("file_id"),
            "yt_thumb_file_id": ((tr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id") if tr else None,
        })
        fb_label = target_fb["name"] if target_fb else f"সব FB ({len(get_all_fb_pages())})"
        buttons = [[{"text": f"📘 {fb_label}-এ পাবলিশ", "callback_data": f"pub_fb:{did}"}]]
        if has_yt:
            buttons[0].append({"text": f"▶️ সব YT ({len(get_all_yt_channels())})", "callback_data": f"pub_yt:{did}"})
            buttons.insert(0, [{"text": "✅ সব জায়গায় পাবলিশ", "callback_data": f"pub_all:{did}"}])
        buttons.append([{"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{did}"}])
        w_txt = ("\n\n⚠️ " + "\n⚠️ ".join(warnings)) if warnings else ""
        send_telegram_message(chat_id, f"ড্রাফট প্রস্তুত ({did}){w_txt}\nপছন্দ হলে নিচের বাটনে চাপ দিয়ে পাবলিশ করুন:", reply_markup={"inline_keyboard": buttons})
    except Exception as e:
        send_telegram_message(chat_id, f"❌ কনটেন্ট তৈরিতে সমস্যা: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(fp, fv, yt)


def generate_upcoming_series_banner(chat_id, theme_hint=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি কাজ চলছে।")
        return
    ts = int(time.time())
    out_p = f"upcoming_series_{ts}.png"
    try:
        with MEMORY_LOCK:
            past_docs = [d.get("title", "") for d in BOT_MEMORY.get("saved_docs", [])]
            past_upcoming = BOT_MEMORY.get("upcoming_books", [])
        avoid_list = ", ".join(set(past_docs + past_upcoming)) or "নেই"
        prompt = (
            "Editorial director for 'Solo Books' Bangla ebook page.\n"
            f"Avoid repeating: {avoid_list}\nTheme: {theme_hint or 'high-demand Bangla self-improvement'}\n"
            'JSON only: {"series_subtitle":"","books":["বই ১","বই ২","বই ৩"],"bg_prompt_en":"3 standing books on sunlit desk, no text"}'
        )
        try:
            data = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, max_output_tokens=800), default={})
        except Exception:
            data = {}
        books = (data.get("books") or ["সময় ব্যবস্থাপনার সহজ কৌশল", "মানসিক চাপ কমানোর উপায়", "দ্রুত শেখার বৈজ্ঞানিক পদ্ধতি"])[:3]
        subtitle = data.get("series_subtitle") or "নিজের দক্ষতা ও মানসিক সক্ষমতা বৃদ্ধি"

        if not generate_free_ai_image(data.get("bg_prompt_en") or "warm sunlit desk with three books, no text", out_p, 1080, 1080):
            img = Image.new("RGB", (1080, 1080), (24, 34, 48))
        else:
            img = Image.open(out_p).convert("RGB").resize((1080, 1080), Image.Resampling.LANCZOS)

        draw = ImageDraw.Draw(img)
        f_title, f_sub, f_book, f_badge = load_safe_font(FONT_PATH, 58), load_safe_font(FONT_REGULAR_PATH, 32), load_safe_font(FONT_PATH, 30), load_safe_font(FONT_PATH, 26)
        draw.rectangle([0, 0, 1080, 290], fill=(15, 23, 42))
        draw.text((120, 95), "আসছে নতুন বই সিরিজ!", font=f_title, fill=(245, 208, 97))
        draw.text((120, 185), subtitle[:42], font=f_sub, fill=(255, 255, 255))
        draw.rounded_rectangle([850, 25, 1050, 115], radius=16, fill=(245, 208, 97))
        draw.text((872, 48), "শীঘ্রই আসছে!", font=f_badge, fill=(15, 23, 42))
        card_colors = [(22, 78, 99), (15, 23, 42), (20, 83, 45)]
        for i, b_title in enumerate(books):
            x1, y1 = 75 + i * 320, 360 if i != 1 else 320
            draw.rounded_rectangle([x1, y1, x1 + 290, 770], radius=18, fill=card_colors[i % 3], outline=(245, 208, 97), width=3)
            yc = y1 + 85
            for line in textwrap.wrap(b_title, width=14)[:4]:
                draw.text((x1 + 26, yc), line, font=f_book, fill=(255, 255, 255))
                yc += 48
        draw.rounded_rectangle([90, 880, 990, 1015], radius=26, fill=(245, 208, 97))
        draw.text((165, 920), "পরবর্তী সিরিজের জন্য পেজটি Follow করে রাখুন!", font=f_sub, fill=(15, 23, 42))
        img.save(out_p, "PNG", optimize=True)
        overlay_brand_symbol(out_p)

        with MEMORY_LOCK:
            BOT_MEMORY.setdefault("upcoming_books", []).extend(books)
            BOT_MEMORY["upcoming_books"] = BOT_MEMORY["upcoming_books"][-30:]
        sync_memory_to_channel(note_text="📚 নতুন ৩টি আপকামিং বই সেভ হয়েছে")
        send_telegram_photo(chat_id, out_p, caption="📚 আসছে নতুন বই সিরিজ — " + subtitle + "\n\n" + "\n".join(f"✅ {b}" for b in books) + "\n\n#SoloBooks #NewBookSeries #BanglaEbook")
    except Exception as e:
        send_telegram_message(chat_id, f"❌ আপকামিং সিরিজ ব্যানার ত্রুটি: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(out_p)


def generate_ebook_pdf(chat_id, book_topic):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি কাজ চলছে।")
        return
    ts = int(time.time())
    pdf_path = f"ebook_{ts}.pdf"
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        ensure_bangla_fonts()
        pdfmetrics.registerFont(TTFont("NotoBn", FONT_REGULAR_PATH))
        pdfmetrics.registerFont(TTFont("NotoBnBold", FONT_PATH))
        prompt = (
            f"Short practical Bangla ebook on '{book_topic}' for Solo Books.\n"
            'JSON only: {"title":"","subtitle":"","chapters":[{"title":"","body":"","pro_tip":"","exercise":""}]}'
        )
        try:
            data = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, max_output_tokens=2500), default={})
        except Exception:
            data = {}
        title = data.get("title") or book_topic
        chapters = data.get("chapters") or [{"title": title, "body": "ছোট ধাপে নিয়মিত অনুশীলন করলে যেকোনো দক্ষতা গড়ে ওঠে।", "pro_tip": "আজই শুরু করুন।", "exercise": "১টি কাজ লিখে ফেলুন।"}]

        c = canvas.Canvas(pdf_path, pagesize=A4)
        w, h = A4
        c.setFillColorRGB(0.06, 0.09, 0.16)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFillColorRGB(0.96, 0.82, 0.38)
        c.setFont("NotoBnBold", 20)
        c.drawCentredString(w / 2, h - 140, "SOLO BOOKS")
        c.setFillColorRGB(1, 1, 1)
        c.setFont("NotoBnBold", 26)
        y = h / 2 + 40
        for line in textwrap.wrap(title, width=22):
            c.drawCentredString(w / 2, y, line)
            y -= 40
        c.setFont("NotoBn", 15)
        c.drawCentredString(w / 2, y - 20, data.get("subtitle", "সহজ ভাষায় কার্যকরী গাইড"))
        c.showPage()

        for idx, ch in enumerate(chapters[:8], start=1):
            c.setFillColorRGB(0.08, 0.12, 0.2)
            c.setFont("NotoBnBold", 18)
            c.drawString(50, h - 80, f"অধ্যায় {idx}: {ch.get('title', '')[:45]}")
            c.setFont("NotoBn", 13)
            y = h - 130
            for line in textwrap.wrap(ch.get("body", ""), width=58):
                c.drawString(50, y, line)
                y -= 24
            y -= 16
            c.setFont("NotoBnBold", 12)
            c.drawString(50, y, f"প্রো টিপস: {ch.get('pro_tip', '')[:65]}")
            c.drawString(50, y - 28, f"আজকের অনুশীলন: {ch.get('exercise', '')[:65]}")
            c.setFont("NotoBn", 10)
            c.drawCentredString(w / 2, 35, f"Solo Books • পৃষ্ঠা {idx + 1}")
            c.showPage()

        c.save()
        res = send_telegram_document(chat_id, pdf_path, caption=f"📚 আপনার নতুন ই-বুক প্রস্তুত: {title}")
        fid = ((res or {}).get("result", {}).get("document") or {}).get("file_id")
        if fid:
            register_ebook_in_memory(fid, f"{title[:40]}.pdf", title)
    except Exception as e:
        send_telegram_message(chat_id, f"❌ PDF তৈরিতে সমস্যা: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(pdf_path)


def generate_pro_youtube_video(chat_id, topic_request, is_next_part=False, target_yt_name="", use_github_actions=False):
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
            ctx_prompt = f"Previous Episode (Part {prev_ctx['part_num']}): {prev_ctx['title']} | Summary: {prev_ctx['summary']}\nNext Topic: {prev_ctx['next_part_topic']}"
        else:
            series_name, part_num = topic_request[:40], 1
            ctx_prompt = f"New Video: {topic_request}"

        reg = BOT_MEMORY.get("model_registry", {})
        prompt = (
            f"Expert YouTube Scriptwriter.\n{ctx_prompt}\n{get_compact_rules_and_lessons()}\n"
            "Hook -> 3-6 scenes -> Outro teasing Next Part & Subscribe.\n"
            f"Voice options: {reg.get('voice_bn_male')}, {reg.get('voice_bn_female')}, {reg.get('voice_us_male')}, {reg.get('voice_us_female')}.\n"
            'JSON only: {"series_name":"","title":"","summary":"","next_part_topic":"","description":"","tags":[],"voice":"","thumb_title":"","thumb_prompt_en":"","scenes":[{"title":"","narration":"","visual_prompt":"","badge":"SCENE 1"}]}'
        )
        data = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, max_output_tokens=2500), default={})
        scenes = data.get("scenes", [])
        if not scenes:
            raise Exception("স্ক্রিপ্ট তৈরি হয়নি।")

        if use_github_actions and GITHUB_TOKEN and GITHUB_PRIVATE_REPO:
            ok, msg = trigger_github_youtube_render(data.get("title", topic_request), scenes)
            if ok:
                send_telegram_message(chat_id, f"🚀 GitHub Actions সার্ভারে বড় YouTube ভিডিও রেন্ডারিং শুরু হয়েছে!\nশিরোনাম: {data.get('title', topic_request)}")
                return

        send_telegram_message(chat_id, f"🎬 Low-Memory FFmpeg ইঞ্জিনে YouTube ভিডিও ({ch_label}) তৈরি হচ্ছে...")
        series_name = data.get("series_name") or series_name
        voice_name = data.get("voice") or reg.get("voice_bn_male", "bn-BD-PradeepNeural")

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
            burn_bangla_subtitle_on_image(img_p, s.get("narration", "")[:90])
            generate_tts_audio(s.get("narration", ""), aud_p, voice=voice_name)
            ac = AudioFileClip(aud_p)
            dur = max(3.5, ac.duration)
            ac.close()
            render_low_ram_scene_clip(img_p, aud_p, chk_p, duration=dur)
            chunk_paths.append(chk_p)
            gc.collect()

        if not concat_videos_ffmpeg(chunk_paths, video_out):
            raise Exception("FFmpeg দিয়ে ভিডিও জোড়া লাগাতে ব্যর্থ।")
        temp_files.append(video_out)

        save_video_series_episode(series_name, part_num, data.get("title", ""), data.get("summary", ""), data.get("next_part_topic", ""))
        record_past_topic(data.get("title", ""))

        t_res = send_telegram_photo(chat_id, thumb_out, caption=f"🖼️ থাম্বনেইল (Part {part_num}): {data.get('title', '')}")
        v_res = send_telegram_video(chat_id, video_out, caption=f"🎬 {data.get('title', '')}\n\n{data.get('description', '')}")

        did = f"ytpro_{ts}"
        set_draft(did, {
            "package": {"yt_title": data.get("title", "New Video"), "yt_description": f"{data.get('description', '')}\n\nTags: {', '.join(data.get('tags', []))}"},
            "target_fb_id": None,
            "target_yt_name": target_yt["name"] if target_yt else None,
            "yt_video_file_id": (v_res or {}).get("result", {}).get("video", {}).get("file_id"),
            "yt_thumb_file_id": ((t_res or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"),
        })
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
        set_website_preview(sid, {"html": html_code, "info": request_text[:100]})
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
        slides = parsed.get("slides") or [{"badge": "কার্ড ১", "title": doc_entry["title"], "subtitle": "সহজ ভাষায় নতুন অধ্যায়"}]
        for idx, s in enumerate(slides[:15]):
            p = f"pc_{ts}_{idx}.png"
            create_styled_card_image(s.get("title", doc_entry["title"]), s.get("subtitle", ""), s.get("badge", f"কার্ড {idx+1}"), p, "1:1", idx)
            cards.append(p)
            send_telegram_photo(chat_id, p, caption=f"প্রিভিউ {idx+1}: {s.get('title', '')}")
        send_telegram_message(chat_id, f"✅ {len(cards)}টি প্রিভিউ কার্ড তৈরি!\n\n{parsed.get('caption', '')}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(local_pdf, *cards)


def build_status_report():
    m = get_server_metrics()
    return (
        f"🤖 {SERVER_NAME} — বর্তমান সিস্টেম স্ট্যাটাস\n━━━━━━━━━━━━━━━━━━\n"
        f"💾 র‍্যাম ফ্রি: {m['free_ram_mb']} MB | ডিস্ক ফ্রি: {m['free_disk_mb']} MB\n"
        f"📅 ডেইলি পোস্টের সময়: {BOT_MEMORY.get('post_time')} BD Time\n"
        f"• Gemini: {'✅' if GEMINI_API_KEY else '❌'} | GitHub Actions: {'✅' if (GITHUB_TOKEN and GITHUB_PRIVATE_REPO) else '❌'}\n"
        f"• Groq (ভয়েস+AI): {'✅' if GROQ_API_KEY else '❌'} | OpenRouter: {'✅' if OPENROUTER_API_KEY else '❌'}\n"
        f"• লিপ-সিংক (Gradio): {'✅' if HAS_GRADIO else '❌'} | ভয়েস (Edge-TTS): {'✅' if HAS_EDGE_TTS else '❌'}\n"
        f"• লোগো/সিম্বল সেভ: {'✅' if BOT_MEMORY.get('page_symbol_file_id') else '❌'}\n"
        f"• যুক্ত FB পেজ: {len(get_all_fb_pages())}টি | YT চ্যানেল: {len(get_all_yt_channels())}টি"
    )


def execute_command(chat_id, text):
    send_telegram_action(chat_id, "typing")
    fb_names = ", ".join(p["name"] for p in get_all_fb_pages()) or "নেই"
    yt_names = ", ".join(c["name"] for c in get_all_yt_channels()) or "নেই"
    router_prompt = (
        f"তুমি 'Solo Books' বটের স্মার্ট AI রাউটার। ব্যবহারকারীর কথাটি পড়ে JSON ফরম্যাটে উত্তর দাও:\n"
        f"FB পেজ: {fb_names} | YT চ্যানেল: {yt_names}\nকথা: \"{text}\"\n"
        "action সমূহ: status, research, daily_content, upcoming_series, create_ebook, youtube_video, youtube_long, next_part, pdf_preview, website, deploy_website, list_pages, add_fb, add_yt, save_rule, analytics, chat\n"
        'JSON Format ONLY: {"action": "...", "topic": "...", "target_name": "...", "name": "...", "page_id": "...", "token": "...", "refresh_token": "...", "reply": "..."}'
    )
    try:
        raw_res = call_gemini([{"parts": [{"text": router_prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=500)
        intent = safe_parse_json(raw_res, default={"action": "chat", "reply": raw_res})
    except Exception:
        intent = {"action": "chat", "reply": "দুঃখিত, এই মুহূর্তে প্রসেস করতে সাময়িক সমস্যা হচ্ছে।"}

    action = (intent.get("action") or "chat").strip().lower()
    topic = (intent.get("topic") or text).strip()
    target_name = (intent.get("target_name") or "").strip()

    if action == "status":
        send_telegram_message(chat_id, build_status_report())
    elif action == "research":
        SUB_AGENT_POOL.submit(run_topic_research, chat_id, topic)
    elif action == "daily_content":
        SUB_AGENT_POOL.submit(generate_daily_content_package, chat_id, topic, target_name)
    elif action == "upcoming_series":
        SUB_AGENT_POOL.submit(generate_upcoming_series_banner, chat_id, topic)
    elif action == "create_ebook":
        SUB_AGENT_POOL.submit(generate_ebook_pdf, chat_id, topic)
    elif action == "youtube_long":
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, topic, False, target_name, True)
    elif action == "youtube_video":
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, topic, False, target_name, False)
    elif action == "next_part":
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, topic, True, target_name, False)
    elif action == "pdf_preview":
        SUB_AGENT_POOL.submit(generate_pdf_preview_cards, chat_id, topic)
    elif action == "website":
        SUB_AGENT_POOL.submit(generate_full_website, chat_id, topic)
    elif action == "deploy_website":
        latest_id = get_latest_website_id()
        if latest_id:
            SUB_AGENT_POOL.submit(deploy_website_to_github_pages, chat_id, latest_id, "")
        else:
            send_telegram_message(chat_id, "ডিপ্লয় করার মতো কোনো ওয়েবসাইট প্রিভিউ নেই।")
    elif action == "list_pages":
        fb_l = "\n".join(f"• {p['name']} ({p['page_id']})" for p in get_all_fb_pages()) or "• কোনো পেজ যুক্ত নেই"
        yt_l = "\n".join(f"• {c['name']}" for c in get_all_yt_channels()) or "• কোনো চ্যানেল যুক্ত নেই"
        send_telegram_message(chat_id, f"📘 Facebook পেজসমূহ:\n{fb_l}\n\n▶️ YouTube চ্যানেলসমূহ:\n{yt_l}")
    elif action == "add_fb":
        name, pid, tok = intent.get("name", "").strip(), intent.get("page_id", "").strip(), intent.get("token", "").strip()
        if name and pid and tok:
            with MEMORY_LOCK:
                BOT_MEMORY["fb_pages"] = [p for p in BOT_MEMORY.get("fb_pages", []) if str(p.get("page_id")) != pid] + [{"name": name, "page_id": pid, "access_token": tok}]
            sync_memory_to_channel(note_text=f"📘 নতুন FB পেজ যুক্ত: {name}")
            send_telegram_message(chat_id, f"✅ Facebook পেজ {name} যুক্ত হয়েছে!")
        else:
            send_telegram_message(chat_id, "⚠️ পেজের নাম, Page ID এবং Access Token দিন।")
    elif action == "add_yt":
        name, rt = intent.get("name", "").strip(), intent.get("refresh_token", "").strip()
        if name and rt:
            with MEMORY_LOCK:
                BOT_MEMORY["yt_channels"] = [c for c in BOT_MEMORY.get("yt_channels", []) if c.get("refresh_token") != rt] + [{"name": name, "refresh_token": rt}]
            sync_memory_to_channel(note_text=f"▶️ নতুন YT চ্যানেল যুক্ত: {name}")
            send_telegram_message(chat_id, f"✅ YouTube চ্যানেল {name} যুক্ত হয়েছে!")
        else:
            send_telegram_message(chat_id, "⚠️ চ্যানেলের নাম ও Refresh Token দিন।")
    elif action == "save_rule":
        with MEMORY_LOCK:
            BOT_MEMORY.setdefault("instructions", []).append(text[:300])
        sync_memory_to_channel(note_text=f"📌 নতুন নিয়ম সেভ: {text[:60]}")
        send_telegram_message(chat_id, f"✅ নতুন নিয়ম সেভ হয়েছে:\n\"{text[:300]}\"")
    elif action == "analytics":
        SUB_AGENT_POOL.submit(fetch_performance_insights)
        send_telegram_message(chat_id, "📊 অ্যানালিটিক্স আপডেট হচ্ছে...")
    else:
        send_telegram_message(chat_id, intent.get("reply") or "আমি বুঝতে পেরেছি, আরেকটু বিস্তারিত বললে ভালো হয়।")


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
                pop_draft(val)
                send_telegram_message(chat_id, "🗑 ড্রাফট বাতিল করা হয়েছে।")
            elif cmd == "deploy_site":
                SUB_AGENT_POOL.submit(deploy_website_to_github_pages, chat_id, val, "")
            elif cmd == "next_ep":
                SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, val, True, "", False)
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
        send_telegram_message(chat_id, f"📚 ই-বুক সেভ হয়েছে: {entry['title']} ({entry['id']})")
        return
    if "photo" in msg:
        fid, cap = msg["photo"][-1]["file_id"], (msg.get("caption") or "").strip()
        if any(k in cap.lower() for k in ["symbol", "logo", "সিম্বল", "লোগো", "চিহ্ন"]):
            with MEMORY_LOCK:
                BOT_MEMORY["page_symbol_file_id"] = fid
            sync_memory_to_channel(note_text="✅ পেজের সিম্বল আপডেট হয়েছে।")
            send_telegram_message(chat_id, "✅ সিম্বল সেভ হয়েছে! প্রতিটি নতুন ছবি ও ভিডিওর ডান কোণায় এটি স্বচ্ছভাবে বসবে।")
            return
        LAST_USER_PHOTO[chat_id] = {"file_id": fid, "caption": cap}
        send_telegram_message(chat_id, "📸 ছবি সেভ হয়েছে!")
        return
    if "voice" in msg or "audio" in msg:
        v_obj = msg.get("voice") or msg.get("audio")
        fid, mime = v_obj.get("file_id"), v_obj.get("mime_type", "audio/ogg")
        local_audio = f"voice_{int(time.time())}.{'mp3' if 'mp3' in mime or 'mpeg' in mime else 'ogg'}"
        try:
            send_telegram_action(chat_id, "typing")
            download_telegram_file(fid, local_audio)
            transcribed = transcribe_voice_message(local_audio, mime_type=mime)
            if transcribed:
                send_telegram_message(chat_id, f"🎙 আপনি বলেছেন: \"{transcribed}\"")
                execute_command(chat_id, transcribed)
            else:
                send_telegram_message(chat_id, "⚠️ ভয়েস মেসেজটি স্পষ্টভাবে বোঝা যায়নি।")
        finally:
            free_memory_and_files(local_audio)
        return
    text = (msg.get("text") or "").strip()
    if text:
        if text == "/start":
            send_telegram_message(chat_id, "👋 Solo Books এক্সপার্ট AI এজেন্ট প্রস্তুত! সাধারণ বাংলায় লিখে বা ভয়েসে যা খুশি বলুন।")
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


@app.route("/health", methods=["GET", "HEAD"])
@app.route("/ping", methods=["GET", "HEAD"])
def health():
    return jsonify(get_server_metrics())


@app.route("/preview/<site_id>", methods=["GET"])
def preview_website(site_id):
    site = get_website_preview(site_id)
    return Response(site["html"], mimetype="text/html") if site else Response("<h1>পাওয়া যায়নি</h1>", status=404)


@app.route("/webhook", methods=["POST"])
@app.route("/telegram/<token>", methods=["POST"])
def telegram_webhook(token=None):
    if TELEGRAM_WEBHOOK_SECRET:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != TELEGRAM_WEBHOOK_SECRET:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
    elif TELEGRAM_TOKEN and token and token != TELEGRAM_TOKEN:
        return jsonify({"ok": False, "error": "invalid token"}), 403
    SUB_AGENT_POOL.submit(process_telegram_update, request.get_json(silent=True) or {})
    return jsonify({"ok": True})


@app.route("/fb_webhook", methods=["GET", "POST"])
def facebook_webhook():
    if request.method == "GET":
        return (request.args.get("hub.challenge"), 200) if request.args.get("hub.verify_token") == FB_VERIFY_TOKEN else ("Forbidden", 403)
    SUB_AGENT_POOL.submit(handle_facebook_webhook_event, request.get_json(silent=True) or {})
    return "EVENT_RECEIVED", 200


def startup_init():
    global STARTUP_DONE
    with STARTUP_LOCK:
        if STARTUP_DONE:
            return
        STARTUP_DONE = True
    load_memory_from_channel()
    if GEMINI_API_KEY:
        threading.Thread(target=background_model_cache_loop, daemon=True).start()
    if SERVER_ROLE == "PRIMARY":
        threading.Thread(target=background_scheduler_loop, daemon=True).start()


startup_init()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), threaded=True)
