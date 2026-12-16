import os
import io
import time
import json
import threading
import requests
from flask import Flask, request
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from google import genai
from google.genai import types
from openai import OpenAI
from github import Github
from fpdf import FPDF

# --- Environment Variables ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO")  # যেমন: username/solo-books-agent
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_ACCESS_TOKEN = os.environ.get("FB_ACCESS_TOKEN")
FB_VERIFY_TOKEN = os.environ.get("FB_VERIFY_TOKEN", "solo_books_verify_123")

# --- AI Clients ---
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
openrouter_client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY
) if OPENROUTER_API_KEY else None

app = Flask(__name__)

SYSTEM_PROMPT = """
তুমি 'Solo Books Expert AI Agent'। তুমি একজন দক্ষ সফটওয়্যার আর্কিটেক্ট, কনটেন্ট ও ভিডিও ক্রিয়েটর এবং সোশ্যাল মিডিয়া ম্যানেজার।
তোমার কাজ:
১. ওয়েবসাইট চাইলে সম্পূর্ণ রেসপন্সিভ সিঙ্গেল-ফাইল HTML/CSS/JS কোড তৈরি করা এবং কোডে কোনো ভুল নেই তা নিশ্চিত করা।
২. ফেসবুক পোস্ট বা রিলসের জন্য আকর্ষণীয় বাংলা ক্যাপশন ও ভিজ্যুয়াল প্রম্পট তৈরি করা।
৩. বই বা PDF চাইলে তথ্যবহুল ও গোছানো কনটেন্ট তৈরি করা।
"""

# --- Smart Text Router (Gemini + OpenRouter Fallback + Retry) ---
def generate_smart_text(prompt: str, use_pro: bool = False, json_mode: bool = False) -> str:
    last_error = None

    if gemini_client:
        model_name = "gemini-2.5-pro" if use_pro else "gemini-2.5-flash"
        for _ in range(2):
            try:
                cfg = types.GenerateContentConfig(
                    response_mime_type="application/json" if json_mode else "text/plain"
                )
                res = gemini_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=cfg
                )
                if res and res.text:
                    return res.text.strip()
            except Exception as e:
                last_error = e
                time.sleep(1)

    if openrouter_client:
        or_model = "anthropic/claude-3.5-sonnet" if use_pro else "google/gemini-2.5-flash"
        kwargs = {
            "model": or_model,
            "messages": [{"role": "user", "content": prompt}]
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        completion = openrouter_client.chat.completions.create(**kwargs)
        return completion.choices[0].message.content.strip()

    raise RuntimeError(f"AI টেক্সট জেনারেশন ব্যর্থ হয়েছে: {last_error}")

# --- PDF eBook Generator ---
def generate_pdf(title: str, content: str) -> io.BytesIO:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    safe_title = title.encode("latin-1", "replace").decode("latin-1")
    safe_body = content.encode("latin-1", "replace").decode("latin-1")

    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, safe_title, ln=True, align="C")
    pdf.ln(8)

    pdf.set_font("Helvetica", "", 12)
    pdf.multi_cell(0, 8, safe_body)

    buf = io.BytesIO()
    buf.write(pdf.output())
    buf.seek(0)
    return buf

# --- GitHub Pages Deployer ---
def deploy_to_github_pages(html_code: str, filename: str = "index.html") -> str:
    if not GITHUB_TOKEN or not GITHUB_REPO:
        raise ValueError("GITHUB_TOKEN বা GITHUB_REPO সেট করা নেই।")

    g = Github(GITHUB_TOKEN)
    repo = g.get_repo(GITHUB_REPO)
    username, repo_name = GITHUB_REPO.split("/")

    try:
        existing = repo.get_contents(filename, ref="main")
        repo.update_file(
            existing.path,
            f"Update {filename} via Solo Books AI Agent",
            html_code,
            existing.sha,
            branch="main"
        )
    except Exception:
        repo.create_file(
            filename,
            f"Create {filename} via Solo Books AI Agent",
            html_code,
            branch="main"
        )

    return f"https://{username}.github.io/{repo_name}/"

# --- Facebook Photo + Caption Post ---
def post_photo_to_fb(topic: str):
    if not FB_PAGE_ID or not FB_ACCESS_TOKEN:
        raise ValueError("FB_PAGE_ID বা FB_ACCESS_TOKEN সেট করা নেই।")

    prompt = (
        f"বিষয়: '{topic}'। ফেসবুক পেজের জন্য একটি আকর্ষণীয় বাংলা ক্যাপশন লেখো এবং "
        f"ছবির জন্য ইংরেজিতে বিস্তারিত প্রম্পট দাও। JSON ফরম্যাটে উত্তর দাও: "
        f'{{"caption": "...", "image_prompt": "..."}}'
    )
    raw = generate_smart_text(prompt, json_mode=True)
    data = json.loads(raw)
    caption = data.get("caption", topic)
    image_prompt = data.get("image_prompt", topic)

    img_res = gemini_client.models.generate_images(
        model="imagen-3.0-generate-002",
        prompt=image_prompt,
        config=types.GenerateImagesConfig(number_of_images=1, output_mime_type="image/jpeg")
    )
    image_bytes = img_res.generated_images[0].image.image_bytes

    url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"
    files = {"source": ("post.jpg", image_bytes, "image/jpeg")}
    payload = {"caption": caption, "access_token": FB_ACCESS_TOKEN}
    res = requests.post(url, files=files, data=payload, timeout=60).json()
    return res, caption

# --- Facebook Short Video / Reel Post ---
def post_reel_to_fb(topic: str):
    if not FB_PAGE_ID or not FB_ACCESS_TOKEN:
        raise ValueError("FB_PAGE_ID বা FB_ACCESS_TOKEN সেট করা নেই।")

    prompt = (
        f"বিষয়: '{topic}'। ফেসবুক রিলসের জন্য আকর্ষণীয় বাংলা ক্যাপশন ও হ্যাশট্যাগ লেখো এবং "
        f"৯:১৬ ভার্টিক্যাল ভিডিওর জন্য ইংরেজিতে ভিজ্যুয়াল প্রম্পট দাও। JSON ফরম্যাটে উত্তর দাও: "
        f'{{"caption": "...", "video_prompt": "..."}}'
    )
    raw = generate_smart_text(prompt, json_mode=True)
    data = json.loads(raw)
    caption = data.get("caption", topic)
    video_prompt = data.get("video_prompt", topic)

    operation = gemini_client.models.generate_videos(
        model="veo-2.0-generate-001",
        prompt=video_prompt,
        config=types.GenerateVideosConfig(
            aspect_ratio="9:16",
            duration_seconds=8
        )
    )

    while not operation.done:
        time.sleep(10)
        operation = gemini_client.operations.get(operation)

    generated_video = operation.response.generated_videos[0]
    video_bytes = gemini_client.files.download(file=generated_video.video)

    url = f"https://graph-video.facebook.com/v21.0/{FB_PAGE_ID}/videos"
    files = {"source": ("reel.mp4", video_bytes, "video/mp4")}
    payload = {"description": caption, "access_token": FB_ACCESS_TOKEN}
    res = requests.post(url, files=files, data=payload, timeout=120).json()
    return res, caption

# --- Send PDF to Facebook User ---
def send_pdf_to_fb_user(recipient_id: str, topic_text: str):
    book_text = generate_smart_text(
        f"Write a clear, structured, helpful short guide/ebook on: '{topic_text}' in English."
    )
    pdf_buf = generate_pdf("Solo Books Guide", book_text)

    url = f"https://graph.facebook.com/v21.0/me/messages?access_token={FB_ACCESS_TOKEN}"
    payload = {
        "recipient": json.dumps({"id": recipient_id}),
        "message": json.dumps({"attachment": {"type": "file", "payload": {"is_reusable": True}}})
    }
    files = {"filedata": ("Solo_Book.pdf", pdf_buf, "application/pdf")}
    requests.post(url, data=payload, files=files, timeout=60)

# --- Facebook Webhook (Comments + Inbox) ---
@app.route("/", methods=["GET"])
def health_check():
    return "Solo Books AI Agent is running.", 200

@app.route("/webhook", methods=["GET", "POST"])
def fb_webhook():
    if request.method == "GET":
        if request.args.get("hub.verify_token") == FB_VERIFY_TOKEN:
            return request.args.get("hub.challenge"), 200
        return "Invalid verify token", 403

    data = request.get_json(silent=True) or {}
    if data.get("object") == "page":
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                val = change.get("value", {})
                if val.get("item") == "comment" and val.get("verb") == "add":
                    comment_id = val.get("comment_id")
                    msg = val.get("message", "")
                    sender_id = (val.get("from") or {}).get("id")
                    if sender_id and sender_id != FB_PAGE_ID and comment_id:
                        reply = generate_smart_text(
                            f"ফেসবুক পোস্টে কমেন্ট এসেছে: '{msg}'। ভদ্র ও প্রাসঙ্গিক বাংলা উত্তর লেখো। "
                            f"বই চাইলে জানাও যে ইনবক্সে বইয়ের PDF পাঠানো হচ্ছে।"
                        )
                        requests.post(
                            f"https://graph.facebook.com/v21.0/{comment_id}/comments",
                            data={"message": reply, "access_token": FB_ACCESS_TOKEN},
                            timeout=30
                        )
                        if any(k in msg.lower() for k in ["বই", "pdf", "book"]):
                            send_pdf_to_fb_user(sender_id, msg)

            for messaging in entry.get("messaging", []):
                sender_id = (messaging.get("sender") or {}).get("id")
                msg_text = ((messaging.get("message") or {}).get("text")) or ""
                if sender_id and sender_id != FB_PAGE_ID and msg_text:
                    if any(k in msg_text.lower() for k in ["বই", "pdf", "book"]):
                        send_pdf_to_fb_user(sender_id, msg_text)
                    else:
                        ans = generate_smart_text(
                            f"ইনবক্স মেসেজ: '{msg_text}'। সংক্ষিপ্ত ও সহায়ক বাংলা উত্তর দাও।"
                        )
                        requests.post(
                            "https://graph.facebook.com/v21.0/me/messages",
                            params={"access_token": FB_ACCESS_TOKEN},
                            json={"recipient": {"id": sender_id}, "message": {"text": ans}},
                            timeout=30
                        )
    return "EVENT_RECEIVED", 200

# --- Telegram Bot Handlers ---
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "স্বাগতম! আপনার **Solo Books AI Agent** প্রস্তুত।\n\n"
        "কমান্ডসমূহ:\n"
        "• `/web [আইডিয়া]` — ওয়েবসাইট বানিয়ে GitHub Pages-এ লাইভ করবে\n"
        "• `/fbpost [বিষয়]` — ছবি ও ক্যাপশন তৈরি করে ফেসবুক পেজে পোস্ট করবে\n"
        "• `/fbreel [বিষয়]` — শর্ট ভিডিও/রিলস ও ক্যাপশন তৈরি করে ফেসবুকে আপলোড করবে\n"
        "• `/pdf [বিষয়]` — PDF বই তৈরি করে পাঠাবে\n"
        "• সরাসরি মেসেজ লিখে প্রশ্ন বা আইডিয়া শেয়ার করতে পারেন।"
    )
    await update.message.reply_text(text, parse_mode="Markdown")

async def web_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    idea = " ".join(context.args).strip()
    if not idea:
        await update.message.reply_text("উদাহরণ: `/web একটি বইয়ের দোকানের আধুনিক ল্যান্ডিং পেজ`", parse_mode="Markdown")
        return

    status = await update.message.reply_text("ওয়েবসাইটের কোড তৈরি হচ্ছে...")
    try:
        prompt = (
            f"{SYSTEM_PROMPT}\n\nএই আইডিয়ার ওপর ভিত্তি করে একটি সম্পূর্ণ সিঙ্গেল-ফাইল HTML "
            f"(Tailwind CSS সহ) কোড লেখো। কোনো ``` ব্যাকটিক দেবে না, শুধু কোড দেবে:\n{idea}"
        )
        raw_html = generate_smart_text(prompt, use_pro=True)
        clean_html = raw_html.replace("```html", "").replace("```", "").strip()
        live_url = deploy_to_github_pages(clean_html)

        kb = [[InlineKeyboardButton("লাইভ প্রিভিউ দেখুন", web_app=WebAppInfo(url=live_url))]]
        await status.edit_text(
            f"ওয়েবসাইট লাইভ হয়েছে!\nলিংক: {live_url}",
            reply_markup=InlineKeyboardMarkup(kb)
        )
    except Exception as e:
        await status.edit_text(f"ওয়েবসাইট তৈরিতে সমস্যা হয়েছে: {e}")

async def fbpost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = " ".join(context.args).strip()
    if not topic:
        await update.message.reply_text("উদাহরণ: `/fbpost প্রতিদিন বই পড়ার উপকারিতা`", parse_mode="Markdown")
        return

    status = await update.message.reply_text("ছবি ও ক্যাপশন তৈরি করে ফেসবুক পেজে পোস্ট করা হচ্ছে...")
    try:
        res, caption = post_photo_to_fb(topic)
        if "id" in res:
            await status.edit_text(f"ফেসবুক পেজে পোস্ট হয়েছে!\n\nক্যাপশন:\n{caption}")
        else:
            await status.edit_text(f"ফেসবুক ত্রুটি: {res}")
    except Exception as e:
        await status.edit_text(f"পোস্ট করতে সমস্যা হয়েছে: {e}")

async def fbreel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = " ".join(context.args).strip()
    if not topic:
        await update.message.reply_text("উদাহরণ: `/fbreel নতুন কিছু শেখার অভ্যাস`", parse_mode="Markdown")
        return

    status = await update.message.reply_text("রিলস ভিডিও ও ক্যাপশন তৈরি হচ্ছে (কিছুক্ষণ সময় লাগতে পারে)...")
    try:
        res, caption = post_reel_to_fb(topic)
        if "id" in res:
            await status.edit_text(f"ফেসবুক রিলস পাবলিশ হয়েছে!\n\nক্যাপশন:\n{caption}")
        else:
            await status.edit_text(f"ফেসবুক ভিডিও ত্রুটি: {res}")
    except Exception as e:
        await status.edit_text(f"রিলস তৈরিতে সমস্যা হয়েছে: {e}")

async def pdf_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = " ".join(context.args).strip()
    if not topic:
        await update.message.reply_text("উদাহরণ: `/pdf Digital Habit Guide`", parse_mode="Markdown")
        return

    status = await update.message.reply_text("PDF বই তৈরি হচ্ছে...")
    try:
        content = generate_smart_text(f"Write a structured, clear guide/ebook on: {topic}")
        pdf_buf = generate_pdf(topic, content)
        await update.message.reply_document(
            document=pdf_buf,
            filename=f"{topic[:25].strip().replace(' ', '_') or 'ebook'}.pdf",
            caption="আপনার PDF বই প্রস্তুত।"
        )
        await status.delete()
    except Exception as e:
        await status.edit_text(f"PDF তৈরিতে সমস্যা হয়েছে: {e}")

async def chat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        reply = generate_smart_text(f"{SYSTEM_PROMPT}\n\nমেসেজ: {update.message.text}")
        await update.message.reply_text(reply)
    except Exception as e:
        await update.message.reply_text(f"উত্তর দিতে সমস্যা হয়েছে: {e}")

def run_bot():
    if not TELEGRAM_TOKEN:
        return
    tg_app = Application.builder().token(TELEGRAM_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", start_cmd))
    tg_app.add_handler(CommandHandler("web", web_cmd))
    tg_app.add_handler(CommandHandler("fbpost", fbpost_cmd))
    tg_app.add_handler(CommandHandler("fbreel", fbreel_cmd))
    tg_app.add_handler(CommandHandler("pdf", pdf_cmd))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat_cmd))
    tg_app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
