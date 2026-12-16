import os
import io
import re
import time
import json
import base64
import textwrap
import urllib.parse
import threading
from datetime import datetime
import pytz
import requests
import numpy as np
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from moviepy.editor import VideoClip
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from flask import Flask, jsonify

app = Flask(__name__)

# ==========================================
# Environment Variables (Render / Server)
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
STORAGE_CHANNEL_ID = os.environ.get("STORAGE_CHANNEL_ID")  # প্রাইভেট চ্যানেল ID (-100...)
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")            # আপনার নিজের টেলিগ্রাম ID
DEFAULT_POST_TIME = os.environ.get("POST_TIME", "20:00")   # ডিফল্ট সময় (BD Time)

# ২৪/৭ সচল রাখা ও মাল্টি-সার্ভার ব্যাকআপ ভেরিয়েবল
SERVER_NAME = os.environ.get("SERVER_NAME", "Render-Primary")
SERVER_ROLE = os.environ.get("SERVER_ROLE", "PRIMARY").upper()  # PRIMARY অথবা BACKUP
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL")

# ব্যবহৃত মডেলসমূহ (অপরিবর্তিত)
PRIMARY_MODEL = "gemini-4-hydrogen"
BACKUP_MODEL = "gemini-3.8-flash"

# বাংলা ফন্ট ফাইল
FONT_PATH = "NotoSansBengali-Bold.ttf"
FONT_REGULAR_PATH = "NotoSansBengali-Regular.ttf"

# ইন-মেমোরি ও স্টোরেজ স্টেট
BOT_MEMORY = {
    "instructions": [],             # ইউজারের শেখানো সব নিয়ম ও টার্গেট অডিয়েন্স
    "main_photo_file_id": None,     # পেজের মেইন ছবির Telegram file_id
    "saved_docs": [],               # প্রাইভেট চ্যানেলে সেভ করা PDF ও ফাইলের তালিকা
    "post_time": DEFAULT_POST_TIME, # বাংলাদেশ সময় (HH:MM)
    "timezone_note": "Bangladesh Time (Asia/Dhaka)"
}
PENDING_DRAFTS = {}                 # Approve/Reject অপেক্ষমাণ ড্রাফটসমূহ
LAST_TRIGGERED_STAMP = None         # দৈনিক শিডিউল ট্র্যাকার
START_TIME = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p")


def ensure_bangla_fonts():
    """বাংলা লেখা যেন ভেঙে না যায় সেজন্য Noto Sans Bengali ফন্ট ডাউনলোড করে"""
    fonts = {
        FONT_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Bold.ttf",
        FONT_REGULAR_PATH: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf"
    }
    for path, url in fonts.items():
        if not os.path.exists(path):
            try:
                r = requests.get(url, timeout=30)
                if r.status_code == 200:
                    with open(path, "wb") as f:
                        f.write(r.content)
            except Exception as e:
                print(f"ফন্ট ডাউনলোড ত্রুটি ({path}): {e}")


ensure_bangla_fonts()


def call_gemini(contents, system_instruction="তুমি একজন অত্যন্ত বুদ্ধিমান বাংলা AI এজেন্ট ও সোশ্যাল মিডিয়া ম্যানেজার। সবসময় নির্ভুল ও পরিচ্ছন্ন বাংলায় উত্তর দেবে।"):
    if not GEMINI_API_KEY:
        raise Exception("Environment Variable-এ GEMINI_API_KEY সেট করা নেই।")

    last_err = None
    for model_name in [PRIMARY_MODEL, BACKUP_MODEL]:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
            data = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": contents
            }
            res = requests.post(url, json=data, timeout=60)
            res.raise_for_status()
            return res.json()["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:
            last_err = e
            continue
    raise last_err


# ==========================================
# ভয়েস মেসেজ ট্রান্সক্রিপশন ও স্মার্ট ইন্টেন্ট ডিটেক্টর
# ==========================================

def transcribe_telegram_voice(voice_bytes):
    """টেলিগ্রামের ভয়েস মেসেজ (OGG) শুনে বাংলায় টেক্সটে রূপান্তর করে"""
    b64_audio = base64.b64encode(voice_bytes).decode("utf-8")
    contents = [{
        "parts": [
            {"text": "এই ভয়েস মেসেজটি মনোযোগ দিয়ে শোনো এবং ইউজার ঠিক যা বলেছেন তা হুবহু বাংলা টেক্সটে লিখে দাও। অতিরিক্ত কোনো কথা লিখবে না।"},
            {"inline_data": {"mime_type": "audio/ogg", "data": b64_audio}}
        ]
    }]
    return call_gemini(contents).strip()


def convert_foreign_time_to_bd(tz_name, hour_24, minute):
    """যেকোনো দেশের টাইমজোনের সময়কে সঠিকভাবে বাংলাদেশ সময়ে (Asia/Dhaka) রূপান্তর করে"""
    try:
        foreign_tz = pytz.timezone(tz_name)
        bd_tz = pytz.timezone("Asia/Dhaka")
        now_foreign = datetime.now(foreign_tz).replace(hour=int(hour_24), minute=int(minute), second=0, microsecond=0)
        bd_dt = now_foreign.astimezone(bd_tz)
        return bd_dt.strftime("%H:%M")
    except Exception:
        return f"{int(hour_24):02d}:{int(minute):02d}"


def analyze_user_intent(user_text):
    """ইউজারের যেকোনো স্বাভাবিক কথা বা ভয়েস টেক্সট বিশ্লেষণ করে সিদ্ধান্ত নেয় বটকে কী কাজ করতে হবে"""
    learned_rules = "\n".join(BOT_MEMORY["instructions"]) if BOT_MEMORY["instructions"] else "কোনো নিয়ম নেই"
    current_schedule = f"{BOT_MEMORY.get('post_time')} BD Time ({BOT_MEMORY.get('timezone_note')})"

    router_prompt = (
        "তুমি একটি স্মার্ট AI এজেন্টের ব্রেইন (Intent Router)। ইউজারের মেসেজটি পড়ে বুঝে নাও সে কী করতে বলছে এবং নিচের JSON ফরম্যাটে উত্তর দাও:\n\n"
        f"বর্তমান সেভ করা নিয়মাবলি: {learned_rules}\n"
        f"বর্তমান নির্ধারিত পোস্টের সময়: {current_schedule}\n"
        f"ইউজারের নতুন মেসেজ: \"{user_text}\"\n\n"
        "সম্ভাব্য action গুলো হলো:\n"
        "1. 'set_schedule' — যদি ইউজার পোস্ট বা কনটেন্ট তৈরির সময় নির্ধারণ বা পরিবর্তন করতে বলে (যেমন: 'আমেরিকার সময় সকাল ৯টায় পাবলিশ করো' বা 'রাত ১০টায় পোস্ট করবে')।\n"
        "2. 'teach_rule' — যদি ইউজার ভবিষ্যতের জন্য কোনো স্থায়ী নিয়ম, টার্গেট অডিয়েন্স, বিষয় বা নির্দেশনা মনে রাখতে বলে।\n"
        "3. 'generate_now' — যদি ইউজার এখনই ইউটিউব/ফেসবুকের দৈনিক কনটেন্ট প্যাকেজ তৈরি করতে বলে।\n"
        "4. 'create_image' — যদি ইউজার আলাদাভাবে কোনো ১:১ ছবি বানাতে বলে।\n"
        "5. 'create_video' — যদি ইউজার আলাদাভাবে কোনো ১:১ ভিডিও বা রিলস বানাতে বলে।\n"
        "6. 'create_website' — যদি ইউজার কোনো ওয়েবসাইট কোড/ফাইল বানাতে বলে।\n"
        "7. 'show_status' — যদি ইউজার জানতে চায় বট কী কী নিয়ম শিখেছে, কোন সার্ভার চলছে বা কখন পোস্ট করবে।\n"
        "8. 'general_task' — ওপরেরগুলো ছাড়া অন্য যেকোনো নতুন কাজ, প্রশ্ন, স্ক্রিপ্ট লেখা, আইডিয়া বা সাধারণ কথাবার্তা।\n\n"
        "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
        "{\n"
        '  "action": "উপরের ৮টির যেকোনো একটি",\n'
        '  "tz_iana": "যদি set_schedule হয় তবে ওই দেশের IANA টাইমজোন যেমন America/New_York, Europe/London, Asia/Dubai, Asia/Dhaka ইত্যাদি",\n'
        '  "hour_24": 9,\n'
        '  "minute": 0,\n'
        '  "human_time_label": "যেমন: আমেরিকার সময় সকাল ৯:০০ AM",\n'
        '  "clean_payload": "কাজের মূল বিষয়বস্তু বা শেখানোর নিয়মটি গুছিয়ে লেখা"\n'
        "}"
    )

    raw = call_gemini([{"parts": [{"text": router_prompt}]}])
    json_match = re.search(r"\{.*\}", raw, re.DOTALL)
    if json_match:
        return json.loads(json_match.group(0))
    return {"action": "general_task", "clean_payload": user_text}


# ==========================================
# টেলিগ্রাম প্রাইভেট চ্যানেল (গোডাউন মেমোরি)
# ==========================================

def sync_memory_to_channel(note_text=None):
    """নতুন শেখানো নিয়ম বা সময় প্রাইভেট চ্যানেলে সেভ ও পিন করে রাখে"""
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        if note_text:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                json={"chat_id": STORAGE_CHANNEL_ID, "text": f"📌 [SAVED UPDATE - {SERVER_NAME}]\n{note_text}"},
                timeout=15
            )
        state_json = json.dumps(BOT_MEMORY, ensure_ascii=False)
        res = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": STORAGE_CHANNEL_ID, "text": f"#BOT_MEMORY_STATE\n{state_json}"},
            timeout=15
        ).json()
        if res.get("ok"):
            msg_id = res["result"]["message_id"]
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/pinChatMessage",
                json={"chat_id": STORAGE_CHANNEL_ID, "message_id": msg_id, "disable_notification": True},
                timeout=15
            )
    except Exception as e:
        print(f"চ্যানেল মেমোরি সেভ ত্রুটি: {e}")


def load_memory_from_channel():
    """সার্ভার রিস্টার্ট বা ব্যাকআপ সার্ভার চালু হলে প্রাইভেট চ্যানেল থেকে সব নিয়ম ও মেইন ছবি রিকভার করে"""
    global BOT_MEMORY
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        res = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getChat?chat_id={STORAGE_CHANNEL_ID}", timeout=15).json()
        if res.get("ok") and "pinned_message" in res["result"]:
            pinned_text = res["result"]["pinned_message"].get("text", "")
            if "#BOT_MEMORY_STATE" in pinned_text:
                raw_json = pinned_text.split("#BOT_MEMORY_STATE\n", 1)[1]
                loaded = json.loads(raw_json)
                BOT_MEMORY.update(loaded)
                print(f"[{SERVER_NAME}] প্রাইভেট চ্যানেল থেকে মেমোরি রিকভার হয়েছে!")
    except Exception as e:
        print(f"মেমোরি রিকভার ত্রুটি: {e}")


def archive_file_to_channel(file_id, file_type, caption=""):
    """ছবি বা PDF ফাইল প্রাইভেট চ্যানেল গোডাউনে সংরক্ষণ করে"""
    if not STORAGE_CHANNEL_ID or not TELEGRAM_TOKEN:
        return
    try:
        endpoint = "sendPhoto" if file_type == "photo" else "sendDocument"
        payload_key = "photo" if file_type == "photo" else "document"
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{endpoint}",
            json={"chat_id": STORAGE_CHANNEL_ID, payload_key: file_id, "caption": f"🗄️ [ARCHIVE] {caption}"},
            timeout=20
        )
    except Exception as e:
        print(f"ফাইল আর্কাইভ ত্রুটি: {e}")


# ==========================================
# মিডিয়া জেনারেটর (১:১ ফেসবুক ও ১৬:৯ ইউটিউব)
# ==========================================

def generate_image_by_size(prompt, width=1080, height=1080, output_path="output.png"):
    clean_prompt = f"{prompt}, high resolution, clean composition, no text, no letters, no watermark, no logo, no signature"
    encoded_prompt = urllib.parse.quote(clean_prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width={width}&height={height}&nologo=true&model=flux"

    res = requests.get(url, timeout=60)
    res.raise_for_status()
    img = Image.open(io.BytesIO(res.content)).convert("RGB")
    img = img.resize((width, height), Image.Resampling.LANCZOS)
    img.save(output_path, format="PNG")
    return output_path


def generate_clean_bg_image(prompt, output_path="bg_1x1.png"):
    return generate_image_by_size(prompt, 1080, 1080, output_path)


def compose_with_main_photo(bg_path, main_photo_path, title_text, output_path="composed_1x1.png", is_youtube=False):
    bg = Image.open(bg_path).convert("RGBA")
    W, H = bg.size

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_ov = ImageDraw.Draw(overlay)
    if is_youtube:
        draw_ov.rectangle([(0, 0), (W, H)], fill=(0, 0, 0, 110))
    else:
        draw_ov.rectangle([(0, int(H * 0.52)), (W, H)], fill=(10, 10, 15, 200))
    bg = Image.alpha_composite(bg, overlay)

    if main_photo_path and os.path.exists(main_photo_path):
        try:
            avatar = Image.open(main_photo_path).convert("RGBA")
            avatar_size = 340 if is_youtube else 300
            avatar = avatar.resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)

            mask = Image.new("L", (avatar_size, avatar_size), 0)
            draw_mask = ImageDraw.Draw(mask)
            draw_mask.ellipse((0, 0, avatar_size, avatar_size), fill=255)

            border_size = avatar_size + 16
            border = Image.new("RGBA", (border_size, border_size), (0, 0, 0, 0))
            draw_border = ImageDraw.Draw(border)
            draw_border.ellipse((0, 0, border_size, border_size), fill=(255, 215, 0, 255))

            pos_x = (W - border_size) - 60 if is_youtube else (W - border_size) // 2
            pos_y = (H - border_size) // 2 if is_youtube else 140

            bg.paste(border, (pos_x, pos_y), border)
            bg.paste(avatar, (pos_x + 8, pos_y + 8), mask)
        except Exception as e:
            print(f"মেইন ছবি বসানোর ত্রুটি: {e}")

    final_img = bg.convert("RGB")
    draw = ImageDraw.Draw(final_img)

    try:
        font = ImageFont.truetype(FONT_PATH, 56 if is_youtube else 48, layout_engine=ImageFont.Layout.RAQM)
    except Exception:
        font = ImageFont.truetype(FONT_PATH, 56 if is_youtube else 48)

    wrap_width = 22 if is_youtube else 28
    wrapped_title = textwrap.fill(title_text, width=wrap_width)
    text_x = 60
    text_y = (H // 2) - 90 if is_youtube else int(H * 0.60)

    draw.multiline_text((text_x, text_y), wrapped_title, font=font, fill="#FFFFFF", spacing=14)
    final_img.save(output_path, format="PNG")
    return output_path


def generate_1x1_video_file(prompt, title_text="", use_main_photo=True, video_path="fb_reel_1x1.mp4"):
    raw_bg = generate_clean_bg_image(prompt, "temp_vid_raw.png")

    main_photo_local = None
    if use_main_photo and BOT_MEMORY.get("main_photo_file_id"):
        try:
            download_telegram_file(BOT_MEMORY["main_photo_file_id"], "saved_main_photo.jpg")
            main_photo_local = "saved_main_photo.jpg"
        except Exception:
            pass

    if title_text or main_photo_local:
        frame_img_path = compose_with_main_photo(raw_bg, main_photo_local, title_text, "temp_vid_frame.png", is_youtube=False)
    else:
        frame_img_path = raw_bg

    duration = 7
    base_img = Image.open(frame_img_path).convert("RGB")

    def make_frame(t):
        scale = 1.0 + 0.14 * (t / duration)
        new_size = int(1080 * scale)
        resized = base_img.resize((new_size, new_size), Image.Resampling.BILINEAR)
        left = (new_size - 1080) // 2
        top = (new_size - 1080) // 2
        return np.array(resized.crop((left, top, left + 1080, top + 1080)))

    clip = VideoClip(make_frame, duration=duration)
    clip.write_videofile(video_path, fps=24, codec="libx264", audio=False, logger=None)
    clip.close()
    return video_path


# ==========================================
# দৈনিক স্বয়ংক্রিয় কনটেন্ট প্যাকেজ ও কনফার্মেশন
# ==========================================

def build_and_send_daily_package(target_chat_id, custom_topic=None):
    send_telegram_message(target_chat_id, "⏳ আপনার শেখানো নিয়ম ও টার্গেট অডিয়েন্স বিশ্লেষণ করে ইউটিউব ও ফেসবুক কনটেন্ট তৈরি হচ্ছে...")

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

    raw_plan = call_gemini([{"parts": [{"text": plan_prompt}]}])
    json_match = re.search(r"\{.*\}", raw_plan, re.DOTALL)
    if not json_match:
        send_telegram_message(target_chat_id, "কনটেন্ট প্ল্যান তৈরি করতে সমস্যা হয়েছে, আবার চেষ্টা করুন।")
        return

    pkg = json.loads(json_match.group(0))

    main_photo_local = None
    if BOT_MEMORY.get("main_photo_file_id"):
        try:
            download_telegram_file(BOT_MEMORY["main_photo_file_id"], "saved_main_photo.jpg")
            main_photo_local = "saved_main_photo.jpg"
        except Exception:
            pass

    yt_raw = generate_image_by_size(pkg["yt_bg_prompt"], 1280, 720, "yt_raw.png")
    yt_thumb = compose_with_main_photo(yt_raw, main_photo_local, pkg["yt_thumb_text"], "yt_thumbnail.png", is_youtube=True)

    fb_raw = generate_image_by_size(pkg["fb_bg_prompt"], 1080, 1080, "fb_raw.png")
    fb_photo = compose_with_main_photo(fb_raw, main_photo_local, pkg["fb_visual_title"], "fb_photo_1x1.png", is_youtube=False)

    fb_video = generate_1x1_video_file(pkg["fb_bg_prompt"], pkg["fb_visual_title"], use_main_photo=True, video_path="fb_reel_1x1.mp4")

    draft_id = str(int(time.time()))
    PENDING_DRAFTS[draft_id] = {
        "package": pkg,
        "yt_thumb": yt_thumb,
        "fb_photo": fb_photo,
        "fb_video": fb_video
    }

    yt_preview_text = (
        f"🎬 **YouTube কনটেন্ট প্রিভিউ**\n\n"
        f"**টাইটেল:** {pkg['yt_title']}\n\n"
        f"**ডেসক্রিপশন:**\n{pkg['yt_description'][:800]}"
    )
    send_telegram_photo(target_chat_id, yt_thumb, caption=yt_preview_text)

    fb_preview_text = (
        f"📱 **Facebook ১:১ পোস্ট ও রিলস প্রিভিউ**\n\n"
        f"**ক্যাপশন:**\n{pkg['fb_caption'][:800]}"
    )
    send_telegram_photo(target_chat_id, fb_photo, caption="১:১ ফেসবুক ছবি প্রিভিউ")
    send_telegram_video(target_chat_id, fb_video, caption=fb_preview_text)

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve (সব ঠিক আছে)", "callback_data": f"approve_{draft_id}"},
                {"text": "❌ Reject (নতুন করে বানাও)", "callback_data": f"reject_{draft_id}"}
            ]
        ]
    }
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json={
            "chat_id": target_chat_id,
            "text": "উপরের কনটেন্ট, থাম্বনেইল ও ১:১ ভিডিও যাচাই করুন। কোনো ভুল না থাকলে Approve চাপুন:",
            "reply_markup": keyboard
        },
        timeout=15
    )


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
                    build_and_send_daily_package(ADMIN_CHAT_ID)
        except Exception as e:
            print(f"শিডিউলার ত্রুটি: {e}")
        time.sleep(20)


# ==========================================
# আগের সব ফিচার (প্রিভিউ কার্ড, PDF, ওয়েবসাইট)
# ==========================================

def create_bangla_preview_card(sample_image_bytes, user_instruction, output_path="preview_card_1x1.png"):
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
    raw_reply = call_gemini(contents)
    json_match = re.search(r"\{.*\}", raw_reply, re.DOTALL)
    design_data = json.loads(json_match.group(0)) if json_match else {
        "bg_prompt": "modern minimal aesthetic card background, soft lighting",
        "title": "নতুন প্রিভিউ কার্ড",
        "body": user_instruction,
        "text_color": "#FFFFFF",
        "overlay_color": "#111111"
    }

    bg_path = generate_clean_bg_image(design_data["bg_prompt"], "temp_card_bg.png")
    img = Image.open(bg_path).convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw_ov = ImageDraw.Draw(overlay)
    ov_hex = design_data.get("overlay_color", "#000000").lstrip("#")
    if len(ov_hex) != 6:
        ov_hex = "000000"
    r, g, b = tuple(int(ov_hex[i:i+2], 16) for i in (0, 2, 4))
    draw_ov.rounded_rectangle([(80, 140), (1000, 940)], radius=35, fill=(r, g, b, 195))
    img = Image.alpha_composite(img, overlay).convert("RGB")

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

    img.save(output_path, format="PNG")
    return output_path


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
    sample_text, text_rgb = extract_pdf_style(sample_pdf_path)
    prompt = (
        f"নিচে একটি স্যাম্পল PDF-এর লেখার ধরন দেওয়া হলো:\n---\n{sample_text[:1000]}\n---\n"
        f"এই স্টাইল ও ফরম্যাট অনুসরণ করে ইউজারের নির্দেশনা অনুযায়ী সম্পূর্ণ বাংলায় নতুন PDF-এর কন্টেন্ট লেখো: '{user_prompt}'।\n"
        "উত্তরটি নিচের JSON ফরম্যাটে দাও:\n"
        '{"title": "প্রধান শিরোনাম", "image_prompt": "ইংরেজিতে ছবির বর্ণনা", "paragraphs": ["অনুচ্ছেদ ১", "অনুচ্ছেদ ২"]}'
    )
    raw = call_gemini([{"parts": [{"text": prompt}]}])
    json_match = re.search(r"\{.*\}", raw, re.DOTALL)
    pdf_data = json.loads(json_match.group(0)) if json_match else {
        "title": "নতুন ডকুমেন্ট",
        "image_prompt": "clean educational illustration, minimal style",
        "paragraphs": [raw]
    }

    img_path = generate_clean_bg_image(pdf_data["image_prompt"], "pdf_inner_img.png")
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


def clean_html_code(raw_text):
    code_match = re.search(r"```(?:html)?\s*(.*?)```", raw_text, re.DOTALL | re.IGNORECASE)
    return code_match.group(1).strip() if code_match else raw_text.strip()


def generate_verified_website_file(business_info, output_html="generated_website.html"):
    draft_prompt = (
        f"নিচের তথ্য অনুযায়ী একটি পরিচ্ছন্ন, রেসপন্সিভ সিঙ্গেল-ফাইল HTML ও CSS ওয়েবসাইট কোড লেখো (ইনলাইন CSS সহ):\n"
        f"তথ্য: {business_info}\n"
        "শুধুমাত্র পূর্ণাঙ্গ HTML কোড দাও।"
    )
    html_code = clean_html_code(call_gemini([{"parts": [{"text": draft_prompt}]}]))
    for pass_num in range(2, 4):
        review_prompt = (
            f"এটি ওয়েবসাইট কোডের যাচাইকরণ ধাপ #{pass_num}। "
            "কোডটিতে কোনো HTML ট্যাগ ভাঙা আছে কি না বা CSS লেআউটে কোনো বাগ আছে কি না তা যাচাই করে নির্ভুল HTML কোড দাও:\n\n"
            f"{html_code}"
        )
        html_code = clean_html_code(call_gemini([{"parts": [{"text": review_prompt}]}]))
    with open(output_html, "w", encoding="utf-8") as f:
        f.write(html_code)
    return output_html


# ==========================================
# টেলিগ্রাম হেল্পার ফাংশনসমূহ
# ==========================================

def download_telegram_file(file_id, save_path):
    res = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}").json()
    file_path = res["result"]["file_path"]
    file_bytes = requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}").content
    with open(save_path, "wb") as f:
        f.write(file_bytes)
    return file_bytes


def send_telegram_message(chat_id, text):
    requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=15)


def send_telegram_photo(chat_id, photo_path, caption=""):
    with open(photo_path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto", data={"chat_id": chat_id, "caption": caption[:1024]}, files={"photo": f}, timeout=30)


def send_telegram_document(chat_id, doc_path, caption=""):
    with open(doc_path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument", data={"chat_id": chat_id, "caption": caption[:1024]}, files={"document": f}, timeout=45)


def send_telegram_video(chat_id, video_path, caption=""):
    with open(video_path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo", data={"chat_id": chat_id, "caption": caption[:1024]}, files={"video": f}, timeout=60)


# ==========================================
# স্মার্ট ইন্টেন্ট এক্সিকিউটর (টেক্সট ও ভয়েস উভয়ের জন্য)
# ==========================================

def process_natural_command(chat_id, user_text):
    requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})

    try:
        intent = analyze_user_intent(user_text)
        action = intent.get("action", "general_task")
        payload = intent.get("clean_payload", user_text)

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
                f"এখন থেকে প্রতিদিন **বাংলাদেশ সময় {bd_time_str}**-এ আপনার কাছে কনটেন্ট তৈরি হয়ে কনফার্মেশন আসবে (প্রাইভেট চ্যানেল গোডাউনে সেভ করা হয়েছে)।"
            )

        elif action == "teach_rule":
            BOT_MEMORY["instructions"].append(payload)
            sync_memory_to_channel(payload)
            send_telegram_message(chat_id, f"🧠 স্থায়ীভাবে শিখে নিলাম এবং গোডাউনে সেভ করলাম:\n\"{payload}\"")

        elif action == "generate_now":
            threading.Thread(target=build_and_send_daily_package, args=(chat_id, payload), daemon=True).start()

        elif action == "create_image":
            send_telegram_message(chat_id, "১:১ ওয়াটারমার্ক-মুক্ত ছবি তৈরি হচ্ছে...")
            img_file = generate_clean_bg_image(payload, "output_1x1.png")
            send_telegram_photo(chat_id, img_file, caption="১:১ (1080x1080) ওয়াটারমার্ক-মুক্ত ছবি")

        elif action == "create_video":
            send_telegram_message(chat_id, "১:১ ওয়াটারমার্ক-মুক্ত ভিডিও তৈরি হচ্ছে...")
            vid_file = generate_1x1_video_file(payload)
            send_telegram_video(chat_id, vid_file, caption="১:১ (1080x1080) ভিডিও")

        elif action == "create_website":
            send_telegram_message(chat_id, "ওয়েবসাইট কোড তৈরি ও ৩ ধাপে যাচাইকরণ চলছে, একটু অপেক্ষা করুন...")
            html_file = generate_verified_website_file(payload)
            send_telegram_document(chat_id, html_file, caption="৩ ধাপে যাচাইকৃত HTML ওয়েবসাইট ফাইল")

        elif action == "show_status":
            t_bd = BOT_MEMORY.get("post_time", DEFAULT_POST_TIME)
            t_note = BOT_MEMORY.get("timezone_note", "Bangladesh Time")
            rules_txt = "\n".join([f"{i+1}. {r}" for i, r in enumerate(BOT_MEMORY["instructions"])]) if BOT_MEMORY["instructions"] else "কোনো বিশেষ নিয়ম এখনো সেভ নেই।"
            has_photo = "হ্যাঁ (সেভ করা আছে)" if BOT_MEMORY.get("main_photo_file_id") else "না (এখনো দেওয়া হয়নি)"
            send_telegram_message(
                chat_id,
                f"📊 **বর্তমান বট ও সার্ভার স্ট্যাটাস:**\n\n"
                f"🖥️ **সক্রিয় সার্ভার:** `{SERVER_NAME}` ({SERVER_ROLE})\n"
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
                "ইউজার যে নতুন কাজটি করতে বলেছেন তা পরিপূর্ণ, প্রফেশনাল ও নির্ভুলভাবে করে দাও।"
            )
            reply = call_gemini([{"parts": [{"text": user_text}]}], system_instruction=dynamic_sys)
            send_telegram_message(chat_id, reply)

    except Exception as e:
        send_telegram_message(chat_id, f"কাজটি প্রসেস করতে গিয়ে সমস্যা হয়েছে: {str(e)}")


# ==========================================
# মেইন টেলিগ্রাম পোলিং লুপ (মাল্টি-সার্ভার ব্যাকআপ সাপোর্টসহ)
# ==========================================

def telegram_polling():
    if not TELEGRAM_TOKEN:
        print("ত্রুটি: TELEGRAM_TOKEN পাওয়া যায়নি!")
        return

    # ব্যাকআপ সার্ভার হলে প্রাইমারি সার্ভার ডাউন না হওয়া পর্যন্ত অপেক্ষা করবে (Conflict এড়াতে)
    if SERVER_ROLE == "BACKUP":
        print(f"[{SERVER_NAME}] ব্যাকআপ মোডে চালু হয়েছে। প্রাইমারি সার্ভার সচল আছে কি না পর্যবেক্ষণ করছে...")
        while True:
            try:
                test_res = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates", params={"timeout": 5}, timeout=10).json()
                if test_res.get("ok"):
                    print(f"[{SERVER_NAME}] প্রাইমারি সার্ভার অফলাইন! ব্যাকআপ সার্ভার এখন নিয়ন্ত্রণ নিচ্ছে...")
                    break
            except Exception:
                pass
            time.sleep(20)

    load_memory_from_channel()
    requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteWebhook")
    offset = None
    print(f"[{SERVER_NAME}] টেলিগ্রাম স্মার্ট এজেন্ট সক্রিয় হয়েছে!")

    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            response = requests.get(url, params={"timeout": 30, "offset": offset}, timeout=35).json()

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

                    requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery", json={"callback_query_id": cb_id})

                    if data.startswith("approve_"):
                        draft_id = data.split("_", 1)[1]
                        if draft_id in PENDING_DRAFTS:
                            send_telegram_message(chat_id, "✅ কনফার্মেশন পাওয়া গেছে! এখন পরের ধাপে ফেসবুক ও ইউটিউব API যুক্ত করলেই এটি সরাসরি পাবলিশ হয়ে যাবে।")
                            del PENDING_DRAFTS[draft_id]
                        else:
                            send_telegram_message(chat_id, "এই ড্রাফটটির মেয়াদ শেষ হয়ে গেছে।")

                    elif data.startswith("reject_"):
                        draft_id = data.split("_", 1)[1]
                        if draft_id in PENDING_DRAFTS:
                            del PENDING_DRAFTS[draft_id]
                        send_telegram_message(chat_id, "🔄 ঠিক আছে! আমি আগের ডিজাইন বাদ দিয়ে সম্পূর্ণ নতুন আইডিয়া ও ছবি দিয়ে আবার তৈরি করছি...")
                        threading.Thread(target=build_and_send_daily_package, args=(chat_id,), daemon=True).start()
                    continue

                message = update.get("message")
                if not message:
                    continue

                chat_id = message["chat"]["id"]

                # ১. ভয়েস মেসেজ পাঠানো হলে
                if "voice" in message:
                    send_telegram_message(chat_id, "🎙️ আপনার ভয়েস মেসেজটি শুনছি...")
                    try:
                        voice_id = message["voice"]["file_id"]
                        voice_bytes = download_telegram_file(voice_id, "user_voice.ogg")
                        spoken_text = transcribe_telegram_voice(voice_bytes)
                        send_telegram_message(chat_id, f"🗣️ আপনি বলেছেন: \"{spoken_text}\"")
                        process_natural_command(chat_id, spoken_text)
                    except Exception as e:
                        send_telegram_message(chat_id, f"ভয়েস মেসেজ বুঝতে সমস্যা হয়েছে: {str(e)}")
                    continue

                # ২. ছবি পাঠানো হলে
                if "photo" in message:
                    caption = message.get("caption", "").strip()
                    file_id = message["photo"][-1]["file_id"]

                    if any(k in caption.lower() for k in ["মেইন ছবি", "main photo", "পেইজের ছবি", "পেজের ছবি", "সেভ"]):
                        BOT_MEMORY["main_photo_file_id"] = file_id
                        archive_file_to_channel(file_id, "photo", "পেজের মেইন ছবি (Main Avatar)")
                        sync_memory_to_channel("পেজের মেইন ছবি আপডেট করা হয়েছে।")
                        send_telegram_message(chat_id, "✅ আপনার পেজের মেইন ছবিটি প্রাইভেট চ্যানেল গোডাউনে স্থায়ীভাবে সেভ করা হয়েছে!")
                    else:
                        archive_file_to_channel(file_id, "photo", caption or "স্যাম্পল ছবি")
                        prompt_inst = caption if caption else "এই ডিজাইনে একটি নতুন বাংলা প্রিভিউ কার্ড তৈরি করো"
                        send_telegram_message(chat_id, "ছবিটি গোডাউনে সেভ হয়েছে এবং নতুন বাংলা প্রিভিউ কার্ড তৈরি হচ্ছে...")
                        try:
                            img_bytes = download_telegram_file(file_id, "sample_card.jpg")
                            new_card = create_bangla_preview_card(img_bytes, prompt_inst)
                            send_telegram_photo(chat_id, new_card, caption="নতুন বাংলা প্রিভিউ কার্ড (১:১, Watermark-Free)")
                        except Exception as e:
                            send_telegram_message(chat_id, f"কার্ড তৈরি করতে সমস্যা হয়েছে: {str(e)}")
                    continue

                # ৩. PDF ফাইল পাঠানো হলে
                if "document" in message:
                    doc = message["document"]
                    file_id = doc["file_id"]
                    file_name = doc.get("file_name", "document.pdf")
                    caption = message.get("caption", "").strip()

                    archive_file_to_channel(file_id, "document", f"{file_name} - {caption}")
                    BOT_MEMORY["saved_docs"].append(file_name)
                    sync_memory_to_channel(f"নতুন ডকুমেন্ট সেভ হয়েছে: {file_name}")

                    if "সেভ" in caption or "save" in caption.lower():
                        send_telegram_message(chat_id, f"✅ '{file_name}' ফাইলটি প্রাইভেট চ্যানেল গোডাউনে স্থায়ীভাবে সংরক্ষণ করা হয়েছে।")
                    elif doc.get("mime_type") == "application/pdf":
                        prompt_inst = caption if caption else "এই PDF-এর স্টাইলে একটি নতুন বাংলা PDF তৈরি করো"
                        send_telegram_message(chat_id, "PDF-টি গোডাউনে সেভ হয়েছে এবং ওই স্টাইলে নতুন বাংলা PDF তৈরি হচ্ছে...")
                        try:
                            download_telegram_file(file_id, "sample_input.pdf")
                            new_pdf = create_styled_bangla_pdf("sample_input.pdf", prompt_inst)
                            send_telegram_document(chat_id, new_pdf, caption="আপনার দেওয়া স্টাইলে তৈরি নতুন বাংলা PDF")
                        except Exception as e:
                            send_telegram_message(chat_id, f"PDF তৈরি করতে সমস্যা হয়েছে: {str(e)}")
                    continue

                # ৪. সাধারণ টেক্সট মেসেজ পাঠানো হলে
                if "text" not in message:
                    continue

                user_text = message["text"].strip()

                if user_text == "/start":
                    welcome = (
                        f"আসসালামু আলাইকুম! আমি আপনার স্মার্ট AI ম্যানেজার (`{SERVER_NAME}`)।\n\n"
                        "আপনি **লিখে বা ভয়েস মেসেজে** যা বলবেন আমি তা বুঝে কাজ করব:\n"
                        "• **সময় সেট করতে:** বলুন *\"আমেরিকার সময় সকাল ৯টায় পাবলিশ করবে\"*\n"
                        "• **নিয়ম শেখাতে:** বলুন *\"ইউটিউবের জন্য আমেরিকার অডিয়েন্সদের টার্গেট করে ভিডিও বানাবে\"*\n"
                        "• **মেইন ছবি দিতে:** ছবি পাঠিয়ে ক্যাপশনে লিখুন *\"মেইন ছবি\"*\n"
                        "• **এখনই কাজ দেখতে:** বলুন *\"এখনই আজকের কনটেন্ট বানিয়ে দেখাও\"*\n"
                        "• **স্ট্যাটাস দেখতে:** বলুন *\"বর্তমান স্ট্যাটাস দেখাও\"*"
                    )
                    send_telegram_message(chat_id, welcome)
                else:
                    process_natural_command(chat_id, user_text)

        except Exception as e:
            print(f"Polling ত্রুটি: {e}")
            time.sleep(5)


# ==========================================
# ২৪/৭ সার্ভার সচল রাখার Keep-Alive সিস্টেম
# ==========================================

def keep_alive_self_ping():
    """রেন্ডারের ফ্রি সার্ভার যাতে ঘুমিয়ে না যায় সেজন্য প্রতি ১০ মিনিট পরপর নিজেকে পিং করে"""
    while True:
        time.sleep(600)
        if RENDER_EXTERNAL_URL:
            try:
                requests.get(f"{RENDER_EXTERNAL_URL.rstrip('/')}/ping", timeout=15)
            except Exception:
                pass


threading.Thread(target=telegram_polling, daemon=True).start()
threading.Thread(target=daily_scheduler_loop, daemon=True).start()
threading.Thread(target=keep_alive_self_ping, daemon=True).start()


@app.route("/")
def home():
    return jsonify({
        "status": "active",
        "server": SERVER_NAME,
        "role": SERVER_ROLE,
        "started_at_bd": START_TIME,
        "scheduled_post_bd": BOT_MEMORY.get("post_time")
    })


@app.route("/ping")
def ping():
    return "PONG - Server is awake 24/7!", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
