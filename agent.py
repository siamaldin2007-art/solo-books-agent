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

FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_PAGE_ACCESS_TOKEN = os.environ.get("FB_PAGE_ACCESS_TOKEN")
FB_VERIFY_TOKEN = os.environ.get("FB_VERIFY_TOKEN", "my_secret_token_123")
YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN")

SERVER_NAME = os.environ.get("SERVER_NAME", "Primary-Server")
SERVER_ROLE = os.environ.get("SERVER_ROLE", "PRIMARY").upper()
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SPACE_HOST") or os.environ.get("APP_URL", "")
if SELF_URL and not SELF_URL.startswith("http"):
    SELF_URL = f"https://{SELF_URL}"

FONT_PATH = "NotoSansBengali-Bold.ttf"
FONT_REGULAR_PATH = "NotoSansBengali-Regular.ttf"

# কঠোর বাংলা-অনলি ও সেলফ-অ্যাওয়ারনেস সিস্টেম প্রম্পট
STRICT_SYSTEM_PROMPT = (
    "তুমি 'Solo Books' পেজের বুদ্ধিমান ও সৎ বাংলা AI এজেন্ট ও সোশ্যাল মিডিয়া ম্যানেজার। "
    "কঠোর নিয়ম:\n"
    "১. তুমি সর্বদা ১০০% খাঁটি ও সাবলীল বাংলায় উত্তর দেবে। কোনো অবস্থাতেই চীনা (Chinese), স্প্যানিশ (Spanish), জার্মান (German) বা অন্য কোনো বিদেশি ভাষার শব্দ ব্যবহার করবে না।\n"
    "২. শুধুমাত্র টেকনিক্যাল টার্ম (যেমন: API, YouTube, Facebook, GitHub, PDF, Render) প্রয়োজন হলে ইংরেজিতে লিখতে পারবে।\n"
    "৩. তোমার নিজের সক্ষমতা সম্পর্কে সৎ থাকবে:\n"
    "   - তুমি যা সরাসরি পারো: ইউটিউব ভিডিও ও রিলস তৈরি, ছবিতে লোগো/সিম্বল বসানো, ডেইলি কনটেন্ট তৈরি, PDF ই-বুক থেকে প্রিভিউ কার্ড বানানো, ওয়েবসাইট বানানো ও GitHub Pages-এ ডিপ্লয় করা, ভয়েস মেসেজ শোনা ও বোঝা, নতুন নিয়ম মেমোরিতে সেভ করা, এবং API টোকেন থাকলে Facebook ও YouTube-এ পোস্ট পাবলিশ করা।\n"
    "   - তুমি যা সরাসরি পারো না: সরাসরি Facebook পেজের Admin/ইন্টারনাল সেটিংস বদলানো বা পাসওয়ার্ড ছাড়া বাইরের অ্যাপে লগইন করা।\n"
    "৪. ব্যবহারকারী যা জানতে চাইছে ঠিক সেটারই সরাসরি, সংক্ষিপ্ত ও নির্ভুল উত্তর দেবে—পুরনো অপ্রাসঙ্গিক কথা টেনে আনবে না।"
)

# ==========================================
# ইন-মেমোরি স্টেট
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
                    for k in ("error_lessons", "instructions", "past_topics", "saved_docs", "deployed_sites", "video_series", "performance_notes"):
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


# ==========================================
# ৫-স্তরের AI ইঞ্জিন (কঠোর বাংলা-অনলি)
# ==========================================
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
    """ভয়েস মেসেজকে বাংলা টেক্সটে রূপান্তর করে (Groq Whisper -> Gemini ফলব্যাক)"""
    if GROQ_API_KEY and os.path.exists(audio_path):
        try:
            with open(audio_path, "rb") as af:
                res = HTTP.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    files={"file": (os.path.basename(audio_path), af, mime_type)},
                    data={"model": "whisper-large-v3", "language": "bn"},
                    timeout=(15, 60)
                )
            if res.status_code == 200:
                txt = (res.json().get("text") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass

    if GEMINI_API_KEY and os.path.exists(audio_path):
        try:
            with open(audio_path, "rb") as af:
                b64 = base64.b64encode(af.read()).decode("utf-8")
            contents = [{
                "parts": [
                    {"inline_data": {"mime_type": mime_type, "data": b64}},
                    {"text": "এই ভয়েস মেসেজে ব্যবহারকারী যা বলেছেন তা শুধুমাত্র হুবহু বাংলা টেক্সটে লিখে দাও। অন্য কোনো অতিরিক্ত কথা বলবে না।"}
                ]
            }]
            return call_gemini(contents, system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=400)
        except Exception:
            pass
    return None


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
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return
    try:
        url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/posts?fields=message,likes.summary(true),comments.summary(true)&limit=10&access_token={FB_PAGE_ACCESS_TOKEN}"
        res = HTTP.get(url, timeout=(10, 20)).json()
        if "error" in res:
            if res["error"].get("code") == 190:
                send_critical_alert("Facebook Token", "আপনার FB_PAGE_ACCESS_TOKEN-এর মেয়াদ শেষ হয়েছে!")
            return
        posts = res.get("data", [])
        if not posts:
            return
        top = sorted(posts, key=lambda p: (p.get("likes", {}).get("summary", {}).get("total_count", 0) + p.get("comments", {}).get("summary", {}).get("total_count", 0)), reverse=True)[:3]
        notes = [f"টপ পোস্ট ({p.get('likes', {}).get('summary', {}).get('total_count', 0)} লাইক): {(p.get('message') or '')[:60]}" for p in top]
        with MEMORY_LOCK:
            BOT_MEMORY["performance_notes"] = notes
        sync_memory_to_channel(note_text="📊 সাপ্তাহিক Facebook অ্যানালিটিক্স আপডেট হয়েছে।")
    except Exception:
        pass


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
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                val = change.get("value", {})
                if change.get("field") != "feed" or val.get("item") != "comment" or val.get("verb") != "add":
                    continue
                cid, sid, msg = val.get("comment_id"), (val.get("from") or {}).get("id"), (val.get("message") or "").strip()
                if is_duplicate_fb_comment(cid) or (sid and FB_PAGE_ID and str(sid) == str(FB_PAGE_ID)) or not msg:
                    continue
                if any(k in msg.lower() for k in ["free", "pdf", "book", "ইবুক", "বই"]):
                    doc = find_ebook_in_memory(msg)
                    if doc:
                        local_pdf = f"dm_{int(time.time())}.pdf"
                        try:
                            download_telegram_file(doc["file_id"], local_pdf)
                            with open(local_pdf, "rb") as pf:
                                HTTP.post("https://graph.facebook.com/v21.0/me/messages", data={"recipient": json.dumps({"id": sid}), "message": json.dumps({"attachment": {"type": "file", "payload": {"is_reusable": True}}}), "access_token": FB_PAGE_ACCESS_TOKEN}, files={"filedata": (doc["file_name"], pf, "application/pdf")}, timeout=(20, 90))
                            HTTP.post(f"https://graph.facebook.com/v21.0/{cid}/comments", data={"message": "✅ আপনার ইনবক্সে PDF ই-বুকটি পাঠানো হয়েছে!", "access_token": FB_PAGE_ACCESS_TOKEN}, timeout=(10, 20))
                        finally:
                            free_memory_and_files(local_pdf)
    except Exception:
        pass


def publish_to_facebook(photo_path=None, video_path=None, photo_caption="", reel_caption=""):
    if not (FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN):
        return False, "Facebook টোকেন সেট করা নেই।"
    res, ok_any = [], False
    if photo_path and os.path.exists(photo_path):
        with open(photo_path, "rb") as f:
            r = HTTP.post(f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos", data={"caption": photo_caption, "access_token": FB_PAGE_ACCESS_TOKEN}, files={"source": f}, timeout=(15, 60)).json()
        if "id" in r or "post_id" in r:
            res.append("Photo OK")
            ok_any = True
        else:
            err = r.get("error", {})
            if err.get("code") == 190:
                send_critical_alert("Facebook Token", "FB_PAGE_ACCESS_TOKEN এক্সপায়ার হয়েছে!")
            res.append(f"Photo Error: {err.get('message', '')}")
    if video_path and os.path.exists(video_path):
        with open(video_path, "rb") as f:
            r = HTTP.post(f"https://graph-video.facebook.com/v21.0/{FB_PAGE_ID}/videos", data={"description": reel_caption, "access_token": FB_PAGE_ACCESS_TOKEN}, files={"source": f}, timeout=(20, 120)).json()
        if "id" in r:
            res.append("Video OK")
            ok_any = True
        else:
            res.append(f"Video Error: {r.get('error', {}).get('message', '')}")
    return ok_any, " | ".join(res)


def publish_to_youtube(video_path, title, description, thumb_path=None):
    if not (YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET and YOUTUBE_REFRESH_TOKEN and video_path and os.path.exists(video_path)):
        return False, "YouTube টোকেন বা ভিডিও ফাইল পাওয়া যায়নি।"
    try:
        t_res = HTTP.post("https://oauth2.googleapis.com/token", data={"client_id": YOUTUBE_CLIENT_ID, "client_secret": YOUTUBE_CLIENT_SECRET, "refresh_token": YOUTUBE_REFRESH_TOKEN, "grant_type": "refresh_token"}, timeout=(10, 20)).json()
        if "access_token" not in t_res:
            send_critical_alert("YouTube Token", "YOUTUBE_REFRESH_TOKEN কাজ করছে না!")
            return False, "YouTube টোকেন ত্রুটি।"
        token = t_res["access_token"]
        meta = {"snippet": {"title": title[:95], "description": description[:4500], "categoryId": "22"}, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
        init = HTTP.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(os.path.getsize(video_path))}, json=meta, timeout=(15, 30))
        init.raise_for_status()
        with open(video_path, "rb") as vf:
            vid = HTTP.put(init.headers["Location"], headers={"Content-Type": "video/mp4"}, data=vf, timeout=(20, 180)).json().get("id")
        if vid and thumb_path and os.path.exists(thumb_path):
            with open(thumb_path, "rb") as tf:
                HTTP.post(f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={vid}", headers={"Authorization": f"Bearer {token}", "Content-Type": "image/png"}, data=tf, timeout=(15, 45))
        return True, f"https://youtu.be/{vid}"
    except Exception as e:
        send_critical_alert("YouTube Upload", str(e))
        return False, str(e)


def publish_approved_draft(chat_id, draft_id, target="all"):
    draft = PENDING_DRAFTS.get(draft_id)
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
            ok, msg = publish_to_facebook(lp if target != "fb_reel" else None, lv if target != "fb_photo" else None, pkg.get("fb_photo_caption", ""), pkg.get("fb_reel_caption", ""))
            lines.append(f"{'✅' if ok else '❌'} Facebook: {msg}")
        if target in ("all", "youtube"):
            ok, msg = publish_to_youtube(lv, pkg.get("yt_title", "New Video"), pkg.get("yt_description", ""), lt)
            lines.append(f"{'✅' if ok else '❌'} YouTube: {msg}")
        if target == "all":
            PENDING_DRAFTS.pop(draft_id, None)
        send_telegram_message(chat_id, "পাবলিশিং রিপোর্ট:\n\n" + "\n".join(lines))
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
                    for k in ("error_lessons", "instructions", "past_topics", "saved_docs", "deployed_sites", "video_series", "performance_notes"):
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


def generate_pro_youtube_video(chat_id, topic_request, is_next_part=False):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        send_telegram_message(chat_id, "⏳ আরেকটি ভারী কাজ চলছে। শেষ হলে চেষ্টা করুন।")
        return
    ts, temp_files, chunk_paths = int(time.time()), [], []
    video_out, thumb_out = f"yt_pro_{ts}.mp4", f"yt_pro_thumb_{ts}.png"
    try:
        prev_ctx = find_next_part_context(topic_request) if is_next_part else None
        if prev_ctx:
            series_name, part_num = prev_ctx["series_name"], prev_ctx["part_num"] + 1
            send_telegram_message(chat_id, f"⏭ **{series_name}** সিরিজের **Part {part_num}** তৈরি হচ্ছে...")
            ctx_prompt = f"Previous Episode (Part {prev_ctx['part_num']}): {prev_ctx['title']} | Summary: {prev_ctx['summary']}\nNext Topic: {prev_ctx['next_part_topic']}"
        else:
            series_name, part_num = topic_request[:40], 1
            send_telegram_message(chat_id, "🎬 প্রফেশনাল YouTube স্ক্রিপ্ট, AI ছবি ও ফ্রি ভয়েসওভার তৈরি হচ্ছে...")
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

        warnings = verify_content_uniqueness_and_policy(data.get("title", ""), data.get("description", ""))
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
        warn_txt = ("\n\n⚠️ " + "\n⚠️ ".join(warnings)) if warnings else ""
        v_res = send_telegram_video(chat_id, video_out, caption=f"🎬 **{data.get('title', '')}**\n⏭ পরের পর্ব: {data.get('next_part_topic', '')}{warn_txt}")

        did = f"ytpro_{ts}"
        PENDING_DRAFTS[did] = {"package": {"yt_title": data.get("title", "New Video"), "yt_description": f"{data.get('description', '')}\n\nTags: {', '.join(data.get('tags', []))}"}, "yt_video_file_id": (v_res or {}).get("result", {}).get("video", {}).get("file_id"), "yt_thumb_file_id": ((t_res or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id")}
        kb = {"inline_keyboard": [[{"text": "▶️ YouTube-এ পাবলিশ", "callback_data": f"pub_yt:{did}"}, {"text": "⏭ নেক্সট পার্ট", "callback_data": f"next_ep:{series_name[:20]}"}], [{"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{did}"}]]}
        send_telegram_message(chat_id, "✅ ভিডিও প্রস্তুত ও সিরিজ মেমোরিতে সেভ হয়েছে!", reply_markup=kb)
    except Exception as e:
        send_telegram_message(chat_id, f"❌ প্রফেশনাল ভিডিও ত্রুটি: {e}")
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(*temp_files)


def run_monthly_research_and_verify(chat_id=None, send_report_now=False):
    target_chat = chat_id or ADMIN_CHAT_ID
    if not target_chat:
        return
    try:
        reg = BOT_MEMORY.get("model_registry", {})
        prompt = (
            f"Current Date: {datetime.now(pytz.timezone('Asia/Dhaka')).strftime('%Y-%m-%d')}\n"
            f"Config: {json.dumps(reg, ensure_ascii=False)}\n"
            "Search for latest FREE/open-source AI models & edge-tts voices. Verify 3 steps: Compatibility, Safety, Value.\n"
            'JSON only: {"whats_new_summary":"","verified_updates":{"groq_model":"","openrouter_model":"","github_model":"","voice_us_male":""},"verification_notes":"","code_tips":""}'
        )
        parsed = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, enable_web_search=True, max_output_tokens=1400), default={})
        if not parsed or not parsed.get("whats_new_summary"):
            return
        upd_id = f"upd_{int(time.time())}"
        PENDING_MONTHLY_UPDATE.clear()
        PENDING_MONTHLY_UPDATE[upd_id] = parsed
        with MEMORY_LOCK:
            BOT_MEMORY["last_research_date"] = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d")
            BOT_MEMORY["pending_whats_new"] = parsed
        sync_memory_to_channel(note_text="🔍 মাসিক আপডেট রিসার্চ সম্পন্ন।")
        if send_report_now:
            send_whats_new_report(target_chat, upd_id, parsed)
    except Exception as e:
        if send_report_now:
            send_telegram_message(target_chat, f"⚠️ আপডেট রিসার্চ ত্রুটি: {e}")


def send_whats_new_report(chat_id, upd_id, parsed):
    msg = (
        f"✨ **What's New — মাসিক AI আপগ্রেড রিপোর্ট**\n━━━━━━━━━━━━━━━━━━\n"
        f"{parsed.get('whats_new_summary', '')}\n\n"
        f"🛡 **৩-স্তরের যাচাইকরণ:**\n{parsed.get('verification_notes', '')}\n\n"
        f"💡 **অতিরিক্ত পরামর্শ:**\n{parsed.get('code_tips', '')}"
    )
    kb = {"inline_keyboard": [[{"text": "✅ এখনই আপডেট করুন", "callback_data": f"apply_upd:{upd_id}"}], [{"text": "⏭ পরে করব", "callback_data": f"skip_upd:{upd_id}"}]]}
    send_telegram_message(chat_id, msg, reply_markup=kb)


def apply_verified_update(chat_id, upd_id=None):
    parsed = PENDING_MONTHLY_UPDATE.get(upd_id) if upd_id else BOT_MEMORY.get("pending_whats_new")
    if not parsed:
        send_telegram_message(chat_id, "ℹ️ পেন্ডিং কোনো আপডেট নেই। বলুন: 'নতুন মডেল আসছে নাকি দেখো'।")
        return
    applied = []
    with MEMORY_LOCK:
        BOT_MEMORY["previous_registry"] = dict(BOT_MEMORY.get("model_registry", {}))
        reg = BOT_MEMORY.setdefault("model_registry", {})
        for k, v in parsed.get("verified_updates", {}).items():
            if v and isinstance(v, str) and v.strip():
                reg[k] = v.strip()
                applied.append(f"• {k} → `{v.strip()}`")
        BOT_MEMORY.pop("pending_whats_new", None)
    PENDING_MONTHLY_UPDATE.clear()
    sync_memory_to_channel(note_text="🚀 মাসিক আপগ্রেড প্রয়োগ হয়েছে।")
    send_telegram_message(chat_id, "✅ **আপডেট সম্পন্ন!** (সমস্যা হলে বলবেন: 'আগের অবস্থায় ফিরে যাও')\n\n" + ("\n".join(applied) if applied else "সবকিছু আপ-টু-ডেট ছিল।"))


def rollback_model_registry(chat_id):
    with MEMORY_LOCK:
        prev = BOT_MEMORY.get("previous_registry")
        if not prev:
            send_telegram_message(chat_id, "ℹ️ ফিরে যাওয়ার মতো কোনো পুরনো ব্যাকআপ নেই।")
            return
        BOT_MEMORY["model_registry"] = dict(prev)
        BOT_MEMORY["previous_registry"] = None
    sync_memory_to_channel(note_text="↩️ মডেল রেজিস্ট্রি আগের অবস্থায় (Rollback) ফেরানো হয়েছে।")
    send_telegram_message(chat_id, "↩️ সফলভাবে আগের স্থিতিশীল সেটিংসে ফিরে যাওয়া হয়েছে!")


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


def generate_daily_content_package(chat_id, topic_hint=""):
    if not HEAVY_TASK_LOCK.acquire(blocking=False):
        return
    ts = int(time.time())
    fp, fv, yt = f"df_{ts}.png", f"dv_{ts}.mp4", f"dy_{ts}.png"
    try:
        prompt = f"Solo Books ডেইলি কনটেন্ট। {get_compact_rules_and_lessons()}\nইঙ্গিত: {topic_hint or 'আত্মউন্নয়ন'}\nJSON: {{\"topic\":\"\",\"badge\":\"টিপস\",\"card_title\":\"\",\"card_subtitle\":\"\",\"fb_photo_caption\":\"\",\"fb_reel_caption\":\"\",\"yt_title\":\"\",\"yt_description\":\"\"}}"
        pkg = safe_parse_json(call_gemini([{"parts": [{"text": prompt}]}], fast_mode=False, max_output_tokens=1000), default={})
        topic = pkg.get("topic") or "আজকের আপডেট"
        warnings = verify_content_uniqueness_and_policy(topic, pkg.get("fb_photo_caption", ""))
        record_past_topic(topic)
        create_styled_card_image(pkg.get("card_title", topic), pkg.get("card_subtitle", ""), pkg.get("badge", "আপডেট"), fp, "1:1", ts % 3)
        create_styled_card_image(pkg.get("yt_title", topic), pkg.get("card_subtitle", ""), "Solo Books", yt, "16:9", (ts + 1) % 3)
        base_img = Image.open(fp).convert("RGB").resize((1080, 1080), Image.Resampling.LANCZOS)
        clip = VideoClip(lambda t: np.array(base_img), duration=4.0)
        clip.write_videofile(fv, fps=10, codec="libx264", audio=False, preset="ultrafast", logger=None)
        clip.close()
        pr = send_telegram_photo(chat_id, fp, caption=pkg.get("fb_photo_caption", ""))
        vr = send_telegram_video(chat_id, fv, caption=pkg.get("fb_reel_caption", ""))
        tr = send_telegram_photo(chat_id, yt, caption=f"YouTube: {pkg.get('yt_title', '')}")
        did = f"draft_{ts}"
        PENDING_DRAFTS[did] = {"package": pkg, "fb_photo_file_id": ((pr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id"), "fb_video_file_id": (vr or {}).get("result", {}).get("video", {}).get("file_id"), "yt_thumb_file_id": ((tr or {}).get("result", {}).get("photo") or [{}])[-1].get("file_id")}
        kb = {"inline_keyboard": [[{"text": "✅ সব পাবলিশ", "callback_data": f"pub_all:{did}"}, {"text": "📘 শুধু FB", "callback_data": f"pub_fb:{did}"}], [{"text": "▶️ শুধু YT", "callback_data": f"pub_yt:{did}"}, {"text": "🗑 বাতিল", "callback_data": f"pub_cancel:{did}"}]]}
        w_txt = ("\n\n⚠️ " + "\n⚠️ ".join(warnings)) if warnings else ""
        send_telegram_message(chat_id, f"ড্রাফট প্রস্তুত (`{did}`){w_txt}", reply_markup=kb)
    finally:
        HEAVY_TASK_LOCK.release()
        free_memory_and_files(fp, fv, yt)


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
# স্ট্যাটাস রিপোর্ট, স্মার্ট Intent Detection ও ভয়েস হ্যান্ডেলিং
# ==========================================
def build_status_report():
    m = get_server_metrics()
    return (
        f"🤖 {SERVER_NAME} — বর্তমান সিস্টেম স্ট্যাটাস\n━━━━━━━━━━━━━━━━━━\n"
        f"💾 র‍্যাম ফ্রি: {m['free_ram_mb']} MB | ডিস্ক ফ্রি: {m['free_disk_mb']} MB\n"
        f"📅 ডেইলি পোস্টের সময়: {BOT_MEMORY.get('post_time')} BD Time\n"
        f"• Gemini: {'✅' if GEMINI_API_KEY else '❌'} | GitHub Models: {'✅' if GITHUB_TOKEN else '❌'}\n"
        f"• Groq (ভয়েস+AI): {'✅' if GROQ_API_KEY else '❌'} | OpenRouter: {'✅' if OPENROUTER_API_KEY else '❌'}\n"
        f"• Edge-TTS: {'✅' if HAS_EDGE_TTS else '❌'} | লোগো/সিম্বল সেভ: {'✅' if BOT_MEMORY.get('page_symbol_file_id') else '❌'}\n"
        f"• Facebook টোকেন: {'✅' if FB_PAGE_ACCESS_TOKEN else '❌'} | YouTube টোকেন: {'✅' if YOUTUBE_REFRESH_TOKEN else '❌'}\n"
        f"🎬 সিরিজ: {len(BOT_MEMORY.get('video_series', []))} | ই-বুক: {len(BOT_MEMORY.get('saved_docs', []))} | সেভ করা নিয়ম: {len(BOT_MEMORY.get('instructions', []))}"
    )


def execute_command(chat_id, text):
    tl = text.lower().strip()
    # ১. সরাসরি ফিক্সড কমান্ড ম্যাচিং
    if any(k in tl for k in ["/status", "স্ট্যাটাস", "status", "সিস্টেম রিপোর্ট", "অবস্থা দেখাও"]):
        send_telegram_message(chat_id, build_status_report())
    elif any(k in tl for k in ["রোলব্যাক", "rollback", "আগের অবস্থায়", "আগের অবস্থায়"]):
        rollback_model_registry(chat_id)
    elif any(k in tl for k in ["আপডেট করো", "আপগ্রেড করো", "update now", "upgrade"]):
        SUB_AGENT_POOL.submit(apply_verified_update, chat_id, None)
    elif any(k in tl for k in ["নতুন মডেল", "আপডেট আছে", "রিসার্চ করো", "whats new", "হোয়াটস নিউ"]):
        send_telegram_message(chat_id, "🔍 নতুন ফ্রি মডেল ও আপগ্রেড খুঁজে ৩ ধাপে যাচাই করা হচ্ছে...")
        SUB_AGENT_POOL.submit(run_monthly_research_and_verify, chat_id, True)
    elif any(k in tl for k in ["নেক্সট পার্ট", "next part", "পরের পর্ব"]):
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, text, True)
    elif any(k in tl for k in ["ইউটিউব ভিডিও", "youtube video", "প্রফেশনাল ভিডিও"]):
        SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, text, False)
    elif any(k in tl for k in ["পিডিএফ প্রিভিউ", "বইয়ের প্রিভিউ", "pdf preview"]):
        SUB_AGENT_POOL.submit(generate_pdf_preview_cards, chat_id, text)
    elif any(k in tl for k in ["ওয়েবসাইট বানাও", "ওয়েবসাইট বানাও", "website", "ল্যান্ডিং পেজ"]):
        SUB_AGENT_POOL.submit(generate_full_website, chat_id, text)
    elif any(k in tl for k in ["ডিপ্লয়", "ডিপ্লয়", "deploy", "গিটহাবে পাবলিশ"]):
        if WEBSITE_PREVIEWS:
            SUB_AGENT_POOL.submit(deploy_website_to_github_pages, chat_id, list(WEBSITE_PREVIEWS.keys())[-1], "")
        else:
            send_telegram_message(chat_id, "ডিপ্লয় করার মতো কোনো ওয়েবসাইট প্রিভিউ নেই।")
    elif any(k in tl for k in ["আজকের কনটেন্ট", "generate now", "দৈনিক প্যাকেজ", "ডেইলি কনটেন্ট"]):
        SUB_AGENT_POOL.submit(generate_daily_content_package, chat_id, text)
    elif any(k in tl for k in ["অ্যানালিটিক্স", "রিপোর্ট দেখো"]):
        SUB_AGENT_POOL.submit(fetch_performance_insights)
        send_telegram_message(chat_id, "📊 Facebook অ্যানালিটিক্স আপডেট করা হচ্ছে...")
    elif any(k in tl for k in ["নিয়ম:", "নিয়ম:", "মনে রাখো", "নোট করো", "সবসময় ব্যবহার করবা", "সবসময় ব্যবহার করবা"]):
        with MEMORY_LOCK:
            BOT_MEMORY.setdefault("instructions", []).append(text[:300])
            if len(BOT_MEMORY["instructions"]) > 20:
                BOT_MEMORY["instructions"].pop(0)
        sync_memory_to_channel(note_text=f"📌 নতুন নিয়ম সেভ: {text[:60]}")
        send_telegram_message(chat_id, f"✅ আপনার নতুন নিয়মটি স্থায়ীভাবে সেভ করা হয়েছে:\n\n\"{text[:300]}\"")
    else:
        # ২. স্মার্ট Intent Detection ও সেলফ-অ্যাওয়ারনেস উত্তর
        send_telegram_action(chat_id, "typing")
        intent_prompt = (
            f"{get_compact_rules_and_lessons()}\n"
            f"ব্যবহারকারীর বর্তমান বার্তা: {text}\n\n"
            "নির্দেশনা: প্রথমে বোঝো ব্যবহারকারী কী চাচ্ছে। যদি সে এমন কোনো কাজ করতে বলে যা তুমি সরাসরি করতে পারো, "
            "তাকে পরিষ্কারভাবে বলো তুমি সেটি পারবে এবং কোন কমান্ড বা তথ্য দিলে শুরু করবে। "
            "যদি এমন কিছু বলে যা তুমি সরাসরি পারো না (যেমন সরাসরি ফেসবুকের সেটিংস বদলানো), তবে সৎভাবে বলো সেটি পারবে না। "
            "উত্তর হবে সংক্ষিপ্ত, সরাসরি এবং ১০০% খাঁটি বাংলায়।"
        )
        reply = call_gemini([{"parts": [{"text": intent_prompt}]}], system_instruction=STRICT_SYSTEM_PROMPT, fast_mode=True, max_output_tokens=600)
        send_telegram_message(chat_id, reply)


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
                SUB_AGENT_POOL.submit(generate_pro_youtube_video, chat_id, val, True)
            elif cmd == "apply_upd":
                SUB_AGENT_POOL.submit(apply_verified_update, chat_id, val)
            elif cmd == "skip_upd":
                PENDING_MONTHLY_UPDATE.pop(val, None)
                send_telegram_message(chat_id, "⏭ ঠিক আছে, পরে 'আপডেট করো' বললেই হবে।")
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

    # ভয়েস বা অডিও মেসেজ হ্যান্ডেলিং (নতুন যুক্ত)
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
                "👋 Solo Books AI এজেন্ট প্রস্তুত! কোনো কমান্ড মুখস্থ রাখার দরকার নেই—সাধারণ বাংলায় লিখুন বা ভয়েস পাঠান:\n"
                "• `বর্তমান স্ট্যাটাস দেখাও`\n"
                "• `ইউটিউব ভিডিও বানাও` | `নেক্সট পার্ট বানাও`\n"
                "• `আজকের কনটেন্ট বানাও` | `ওয়েবসাইট বানাও`\n"
                "• `নতুন মডেল আসছে নাকি দেখো` | `আপডেট করো`"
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
                SUB_AGENT_POOL.submit(generate_daily_content_package, ADMIN_CHAT_ID, "আজকের আপডেট")
            if now.weekday() == 4 and now.strftime("%H:%M") == "20:00":
                SUB_AGENT_POOL.submit(fetch_performance_insights)
            if now.day == 29 and now.strftime("%H:%M") == "22:00":
                SUB_AGENT_POOL.submit(run_monthly_research_and_verify, ADMIN_CHAT_ID, False)
            if now.day == 1 and now.strftime("%H:%M") == "09:00":
                p_upd = BOT_MEMORY.get("pending_whats_new")
                if p_upd:
                    send_whats_new_report(ADMIN_CHAT_ID, f"upd_{int(time.time())}", p_upd)
                else:
                    SUB_AGENT_POOL.submit(run_monthly_research_and_verify, ADMIN_CHAT_ID, True)
        except Exception:
            pass
        time.sleep(30)


@app.route("/", methods=["GET"])
def home():
    return jsonify({"status": "running", "server": SERVER_NAME, "start_time": START_TIME})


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
