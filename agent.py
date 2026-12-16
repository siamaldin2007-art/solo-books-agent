import os
import io
import re
import time
import json
import base64
import textwrap
import urllib.parse
import threading
import requests
import numpy as np
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from moviepy.editor import VideoClip
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from flask import Flask

app = Flask(__name__)

# Render বা ব্যাকআপ সার্ভারের Environment Variables থেকে কী (Key) নেওয়া হচ্ছে
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# বর্তমানে ব্যবহৃত মডেলসমূহ
PRIMARY_MODEL = "gemini-4-hydrogen"
BACKUP_MODEL = "gemini-3.8-flash"

# বাংলা ফন্ট ফাইল
FONT_PATH = "NotoSansBengali-Bold.ttf"
FONT_REGULAR_PATH = "NotoSansBengali-Regular.ttf"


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


def call_gemini(contents, system_instruction="তুমি একজন দক্ষ বাংলা কন্টেন্ট, ডিজাইন এবং ওয়েব ডেভেলপমেন্ট অ্যাসিস্ট্যান্ট। সবসময় নির্ভুল ও পরিচ্ছন্ন বাংলায় উত্তর দেবে।"):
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


def ask_gemini_text(user_message):
    try:
        return call_gemini([{"parts": [{"text": user_message}]}])
    except Exception as e:
        return f"দুঃখিত, উত্তর তৈরি করতে সমস্যা হয়েছে: {str(e)}"


def generate_clean_bg_image(prompt, output_path="bg_1x1.png"):
    """১:১ (1080x1080) সাইজের ওয়াটারমার্ক-মুক্ত ছবি তৈরি করে"""
    clean_prompt = f"{prompt}, high resolution, clean composition, no text, no letters, no watermark, no logo, no signature"
    encoded_prompt = urllib.parse.quote(clean_prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded_prompt}?width=1080&height=1080&nologo=true&model=flux"

    res = requests.get(url, timeout=60)
    res.raise_for_status()
    img = Image.open(io.BytesIO(res.content)).convert("RGB")
    img = img.resize((1080, 1080), Image.Resampling.LANCZOS)
    img.save(output_path, format="PNG")
    return output_path


def create_bangla_preview_card(sample_image_bytes, user_instruction, output_path="preview_card_1x1.png"):
    """স্যাম্পল প্রিভিউ কার্ডের ডিজাইন বিশ্লেষণ করে বাংলা লেখাসহ নতুন কার্ড তৈরি করে"""
    b64_sample = base64.b64encode(sample_image_bytes).decode("utf-8")

    analysis_prompt = (
        f"এই ছবিটি একটি প্রিভিউ কার্ডের স্যাম্পল। ইউজারের নতুন নির্দেশনা হলো: '{user_instruction}'।\n"
        "১. স্যাম্পল কার্ডটির ডিজাইন, কালার থিম ও লেআউট দেখে নতুন কার্ডের জন্য একটি ইউনিক ব্যাকগ্রাউন্ডের ইংরেজি ইমেজ প্রম্পট দাও (ব্যাকগ্রাউন্ডে কোনো লেখা থাকবে না)।\n"
        "২. কার্ডের ওপরে বসানোর জন্য বাংলা শিরোনাম (title) এবং সংক্ষিপ্ত মূল লেখা (body) তৈরি করো।\n"
        "৩. লেখার জন্য উপযুক্ত টেক্সট কালার (hex) এবং কার্ড বক্সের ব্যাকগ্রাউন্ড কালার (hex) দাও।\n"
        "শুধুমাত্র নিচের JSON ফরম্যাটে উত্তর দাও:\n"
        '{"bg_prompt": "...", "title": "...", "body": "...", "text_color": "#FFFFFF", "overlay_color": "#000000"}'
    )

    contents = [{
        "parts": [
            {"text": analysis_prompt},
            {"inline_data": {"mime_type": "image/jpeg", "data": b64_sample}}
        ]
    }]

    raw_reply = call_gemini(contents)
    json_match = re.search(r"\{.*\}", raw_reply, re.DOTALL)
    design_data = json.loads(json_match.group(0)) if json_match else {
        "bg_prompt": "modern minimal aesthetic card background, soft lighting, clean border",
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
    wrapped_title = textwrap.fill(design_data.get("title", ""), width=24)
    draw.multiline_text((130, 200), wrapped_title, font=title_font, fill=text_color, spacing=14)

    wrapped_body = textwrap.fill(design_data.get("body", ""), width=34)
    draw.multiline_text((130, 380), wrapped_body, font=body_font, fill=text_color, spacing=16)

    img.save(output_path, format="PNG")
    return output_path


def extract_pdf_style(pdf_path):
    """স্যাম্পল PDF থেকে লেখার প্রধান কালার ও টেক্সট স্যাম্পল বের করে"""
    doc = fitz.open(pdf_path)
    sample_text = ""
    dominant_color = (0.1, 0.1, 0.1)

    for page in doc[:2]:
        sample_text += page.get_text("text")[:1500]
        blocks = page.get_text("dict").get("blocks", [])
        for b in blocks:
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    c = s.get("color", 0)
                    if c != 0 and c != 16777215:
                        r = (c >> 16) & 255
                        g = (c >> 8) & 255
                        b_col = c & 255
                        dominant_color = (r / 255.0, g / 255.0, b_col / 255.0)
                        break
    doc.close()
    return sample_text, dominant_color


def create_styled_bangla_pdf(sample_pdf_path, user_prompt, output_pdf="generated_bangla.pdf"):
    """স্যাম্পল PDF-এর ফরম্যাট ও কালার অনুযায়ী বাংলা লেখা ও ছবিসহ নতুন PDF তৈরি করে"""
    sample_text, text_rgb = extract_pdf_style(sample_pdf_path)

    prompt = (
        f"নিচে একটি স্যাম্পল PDF-এর লেখার ধরন দেওয়া হলো:\n---\n{sample_text[:1000]}\n---\n"
        f"এই স্টাইল ও ফরম্যাট অনুসরণ করে ইউজারের নির্দেশনা অনুযায়ী সম্পূর্ণ বাংলায় নতুন PDF-এর কন্টেন্ট লেখো: '{user_prompt}'।\n"
        "উত্তরটি নিচের JSON ফরম্যাটে দাও:\n"
        '{"title": "প্রধান শিরোনাম", "image_prompt": "ইংরেজিতে ছবির বর্ণনা", "paragraphs": ["অনুচ্ছেদ ১", "অনুচ্ছেদ ২", "অনুচ্ছেদ ৩"]}'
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
        lines = textwrap.wrap(para, width=68)
        for line in lines:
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


def generate_1x1_video_file(prompt, video_path="fb_reel_1x1.mp4"):
    """১:১ (1080x1080) রেশিওতে ওয়াটারমার্ক-মুক্ত MP4 ভিডিও তৈরি করে"""
    saved_img = generate_clean_bg_image(prompt, "temp_vid_frame.png")
    duration = 6
    base_img = Image.open(saved_img).convert("RGB")

    def make_frame(t):
        scale = 1.0 + 0.12 * (t / duration)
        new_size = int(1080 * scale)
        resized = base_img.resize((new_size, new_size), Image.Resampling.BILINEAR)
        left = (new_size - 1080) // 2
        top = (new_size - 1080) // 2
        return np.array(resized.crop((left, top, left + 1080, top + 1080)))

    clip = VideoClip(make_frame, duration=duration)
    clip.write_videofile(video_path, fps=24, codec="libx264", audio=False, logger=None)
    clip.close()
    return video_path


def clean_html_code(raw_text):
    """কোড ব্লক থেকে বিশুদ্ধ HTML কোড আলাদা করে"""
    code_match = re.search(r"```(?:html)?\s*(.*?)```", raw_text, re.DOTALL | re.IGNORECASE)
    return code_match.group(1).strip() if code_match else raw_text.strip()


def generate_verified_website_file(business_info, output_html="generated_website.html"):
    """
    ব্যবসার তথ্য থেকে সিঙ্গেল-ফাইল HTML/CSS ওয়েবসাইট তৈরি করে এবং ৩ ধাপে যাচাই ও বাগ ফিক্স করে।
    """
    # ধাপ ১: প্রাথমিক ওয়েবসাইট কোড তৈরি
    draft_prompt = (
        f"নিচের তথ্য অনুযায়ী একটি পরিচ্ছন্ন, রেসপন্সিভ সিঙ্গেল-ফাইল HTML ও CSS ওয়েবসাইট কোড লেখো (ইনলাইন CSS সহ):\n"
        f"তথ্য: {business_info}\n"
        "শুধুমাত্র পূর্ণাঙ্গ HTML কোড দাও।"
    )
    html_code = clean_html_code(call_gemini([{"parts": [{"text": draft_prompt}]}]))

    # ধাপ ২ ও ৩: পরপর ২ বার কোড যাচাইকরণ এবং ত্রুটি/বাগ সংশোধন
    for pass_num in range(2, 4):
        review_prompt = (
            f"এটি ওয়েবসাইট কোডের যাচাইকরণ ধাপ #{pass_num}। "
            "কোডটিতে কোনো HTML ট্যাগ ভাঙা আছে কি না, CSS লেআউট বা রেসপন্সিভনেসে কোনো বাগ/ত্রুটি আছে কি না তা যাচাই করো এবং সব ভুল ঠিক করে সম্পূর্ণ নির্ভুল HTML কোড দাও:\n\n"
            f"{html_code}"
        )
        html_code = clean_html_code(call_gemini([{"parts": [{"text": review_prompt}]}]))

    with open(output_html, "w", encoding="utf-8") as f:
        f.write(html_code)

    return output_html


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
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto", data={"chat_id": chat_id, "caption": caption}, files={"photo": f}, timeout=30)


def send_telegram_document(chat_id, doc_path, caption=""):
    with open(doc_path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument", data={"chat_id": chat_id, "caption": caption}, files={"document": f}, timeout=45)


def send_telegram_video(chat_id, video_path, caption=""):
    with open(video_path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo", data={"chat_id": chat_id, "caption": caption}, files={"video": f}, timeout=60)


def telegram_polling():
    if not TELEGRAM_TOKEN:
        print("ত্রুটি: TELEGRAM_TOKEN পাওয়া যায়নি!")
        return

    requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteWebhook")
    offset = None
    print("টেলিগ্রাম বট চালু হয়েছে...")

    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            response = requests.get(url, params={"timeout": 30, "offset": offset}, timeout=35).json()

            if response.get("ok"):
                for update in response.get("result", []):
                    offset = update["update_id"] + 1
                    message = update.get("message")
                    if not message:
                        continue

                    chat_id = message["chat"]["id"]

                    if "photo" in message:
                        caption = message.get("caption", "এই ডিজাইনে একটি নতুন বাংলা প্রিভিউ কার্ড তৈরি করো")
                        send_telegram_message(chat_id, "স্যাম্পল কার্ডের ডিজাইন বিশ্লেষণ করে বাংলা লেখায় নতুন প্রিভিউ কার্ড তৈরি হচ্ছে...")
                        try:
                            file_id = message["photo"][-1]["file_id"]
                            img_bytes = download_telegram_file(file_id, "sample_card.jpg")
                            new_card = create_bangla_preview_card(img_bytes, caption)
                            send_telegram_photo(chat_id, new_card, caption="নতুন বাংলা প্রিভিউ কার্ড (১:১, Watermark-Free)")
                        except Exception as e:
                            send_telegram_message(chat_id, f"কার্ড তৈরি করতে সমস্যা হয়েছে: {str(e)}")
                        continue

                    if "document" in message:
                        doc = message["document"]
                        if doc.get("mime_type") == "application/pdf":
                            caption = message.get("caption", "এই PDF-এর স্টাইলে একটি নতুন বাংলা PDF তৈরি করো")
                            send_telegram_message(chat_id, "স্যাম্পল PDF-এর কালার ও স্টাইল কপি করে নতুন বাংলা PDF তৈরি হচ্ছে...")
                            try:
                                download_telegram_file(doc["file_id"], "sample_input.pdf")
                                new_pdf = create_styled_bangla_pdf("sample_input.pdf", caption)
                                send_telegram_document(chat_id, new_pdf, caption="আপনার দেওয়া স্টাইলে তৈরি নতুন বাংলা PDF")
                            except Exception as e:
                                send_telegram_message(chat_id, f"PDF তৈরি করতে সমস্যা হয়েছে: {str(e)}")
                            continue

                    if "text" not in message:
                        continue

                    user_text = message["text"].strip()

                    if user_text == "/start":
                        welcome = (
                            "আসসালামু আলাইকুম! আমি আপনার AI বট।\n\n"
                            "১. সাধারণ প্রশ্ন করতে সরাসরি মেসেজ লিখুন।\n"
                            "২. ১:১ ছবি বানাতে: /image ছবির বর্ণনা\n"
                            "৩. ১:১ ভিডিও বানাতে: /video ভিডিওর বর্ণনা\n"
                            "৪. প্রিভিউ কার্ড বানাতে: স্যাম্পল কার্ডের ছবি পাঠিয়ে ক্যাপশনে বাংলা লেখা লিখুন।\n"
                            "৫. PDF বানাতে: স্যাম্পল PDF পাঠিয়ে ক্যাপশনে নতুন বিষয় লিখুন।\n"
                            "৬. ওয়েবসাইট ফাইল বানাতে (৩ ধাপে যাচাইকৃত): /website ব্যবসার নাম ও তথ্য"
                        )
                        send_telegram_message(chat_id, welcome)

                    elif user_text.startswith("/image "):
                        prompt = user_text.replace("/image ", "", 1).strip()
                        send_telegram_message(chat_id, "১:১ ওয়াটারমার্ক-মুক্ত ছবি তৈরি হচ্ছে...")
                        try:
                            img_file = generate_clean_bg_image(prompt, "output_1x1.png")
                            send_telegram_photo(chat_id, img_file, caption="১:১ (1080x1080) ওয়াটারমার্ক-মুক্ত ছবি")
                        except Exception as e:
                            send_telegram_message(chat_id, f"সমস্যা হয়েছে: {str(e)}")

                    elif user_text.startswith("/video ") or user_text.startswith("/reel "):
                        prompt = user_text.split(" ", 1)[1].strip()
                        send_telegram_message(chat_id, "১:১ ওয়াটারমার্ক-মুক্ত ভিডিও তৈরি হচ্ছে...")
                        try:
                            vid_file = generate_1x1_video_file(prompt)
                            send_telegram_video(chat_id, vid_file, caption="১:১ (1080x1080) ভিডিও")
                        except Exception as e:
                            send_telegram_message(chat_id, f"সমস্যা হয়েছে: {str(e)}")

                    elif user_text.startswith("/website "):
                        biz_info = user_text.replace("/website ", "", 1).strip()
                        send_telegram_message(chat_id, "ওয়েবসাইট কোড তৈরি ও ৩ ধাপে যাচাইকরণ চলছে, একটু অপেক্ষা করুন...")
                        try:
                            html_file = generate_verified_website_file(biz_info)
                            send_telegram_document(chat_id, html_file, caption="৩ ধাপে যাচাইকৃত HTML ওয়েবসাইট ফাইল")
                        except Exception as e:
                            send_telegram_message(chat_id, f"ওয়েবসাইট ফাইল তৈরি করতে সমস্যা হয়েছে: {str(e)}")

                    else:
                        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
                        reply = ask_gemini_text(user_text)
                        send_telegram_message(chat_id, reply)

        except Exception as e:
            print(f"Polling ত্রুটি: {e}")
            time.sleep(5)


threading.Thread(target=telegram_polling, daemon=True).start()


@app.route("/")
def home():
    return "টেলিগ্রাম AI বট সচল আছে!"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

