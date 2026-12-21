import os
import re
import gc
import json
import time
import asyncio
import shutil
import subprocess
import urllib.parse
from io import BytesIO
import requests
from PIL import Image, ImageDraw, ImageFont

try:
    import edge_tts
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False

FONT_BOLD = "NotoSansBengali-Bold.ttf"
FONT_REG = "NotoSansBengali-Regular.ttf"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

YT_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
YT_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
YT_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
YT_CHANNELS_JSON = os.environ.get("YT_CHANNELS_JSON", "").strip()

DEFAULT_VOICE_BN = os.environ.get("YT_VOICE_BN", "bn-BD-PradeepNeural").strip()


def tg_send_msg(text):
    if not (TELEGRAM_TOKEN and ADMIN_CHAT_ID and text):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": ADMIN_CHAT_ID, "text": str(text)[:3900]},
            timeout=25,
        )
    except Exception:
        pass


def tg_send_video(video_path, caption=""):
    if not (TELEGRAM_TOKEN and ADMIN_CHAT_ID and os.path.exists(video_path)):
        return
    try:
        with open(video_path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo",
                data={"chat_id": ADMIN_CHAT_ID, "caption": (caption or "")[:1000]},
                files={"video": f},
                timeout=240,
            )
    except Exception:
        pass


def ensure_fonts():
    urls = {
        FONT_BOLD: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Bold.ttf",
        FONT_REG: "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf",
    }
    for path, url in urls.items():
        if not os.path.exists(path) or os.path.getsize(path) < 10000:
            try:
                r = requests.get(url, timeout=45)
                if r.status_code == 200 and len(r.content) > 10000:
                    with open(path, "wb") as f:
                        f.write(r.content)
            except Exception:
                pass


def load_font(path, size):
    ensure_fonts()
    if os.path.exists(path):
        try:
            return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def load_payload():
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path and os.path.exists(event_path):
        try:
            with open(event_path, "r", encoding="utf-8") as f:
                ev = json.load(f)
            cp = ev.get("client_payload") or {}
            if isinstance(cp, dict) and (cp.get("topic") or cp.get("scenes")):
                return cp
        except Exception:
            pass

    raw_env = os.environ.get("CLIENT_PAYLOAD", "").strip()
    if raw_env:
        try:
            return json.loads(raw_env)
        except Exception:
            pass

    topic = os.environ.get("VIDEO_TOPIC", "Solo Books — আত্মউন্নয়ন ও স্মার্ট অভ্যাস").strip()
    return {
        "topic": topic,
        "scenes": [
            {
                "title": "আজকের মূল বিষয়",
                "badge": "SCENE 1",
                "narration": f"{topic} নিয়ে আজকের সংক্ষিপ্ত গাইডে স্বাগতম। ছোট অভ্যাসেই বড় পরিবর্তন আসে।",
                "visual_prompt": "warm sunlit library desk with notebook and coffee, cinematic wide shot, no text",
            },
            {
                "title": "সহজ কার্যকরী ধাপ",
                "badge": "SCENE 2",
                "narration": "প্রতিদিন মাত্র দশ মিনিট সময় দিয়ে একটি কাজ শেষ করুন। ধারাবাহিকতা সাফল্যের চাবিকাঠি।",
                "visual_prompt": "young Bangladeshi reader writing notes calmly by window light, no text",
            },
            {
                "title": "পরবর্তী আপডেট",
                "badge": "SCENE 3",
                "narration": "নতুন ই-বুক ও গাইডের জন্য Solo Books চ্যানেল সাবস্ক্রাইব করে পাশে থাকুন।",
                "visual_prompt": "clean modern bookshelf with warm golden lighting, no text",
            },
        ],
    }


def generate_scene_image(prompt_en, title, badge, narration, out_path):
    w, h = 1280, 720
    img = None
    try:
        q = urllib.parse.quote(f"{prompt_en}, cinematic 16:9, sharp focus, no text, no watermark")
        url = f"https://image.pollinations.ai/prompt/{q}?width=1024&height=576&nologo=true&seed={abs(hash(prompt_en)) % 99999}"
        r = requests.get(url, timeout=75)
        if r.status_code == 200 and len(r.content) > 10000:
            img = Image.open(BytesIO(r.content)).convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
    except Exception:
        img = None

    if img is None:
        img = Image.new("RGB", (w, h), (15, 23, 42))
        draw = ImageDraw.Draw(img)
        f_badge = load_font(FONT_BOLD, 28)
        f_title = load_font(FONT_BOLD, 54)
        draw.rounded_rectangle([60, 50, 260, 105], radius=14, fill=(245, 208, 97))
        draw.text((82, 60), (badge or "SCENE")[:16], font=f_badge, fill=(15, 23, 42))
        y = 210
        for line in re.findall(r".{1,28}(?:\s+|$)", (title or "Solo Books").strip())[:3]:
            draw.text((65, y), line.strip(), font=f_title, fill=(255, 255, 255))
            y += 76

    # সাবটাইটেল ব্যান্ড
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    f_sub = load_font(FONT_BOLD, 34)
    f_brand = load_font(FONT_BOLD, 24)
    od.rounded_rectangle([w - 230, 26, w - 32, 74], radius=12, fill=(15, 23, 42, 210))
    od.text((w - 210, 35), "Solo Books", font=f_brand, fill=(245, 208, 97, 255))

    sub_lines = re.findall(r".{1,42}(?:\s+|$)", (narration or "").strip())[:2]
    if sub_lines:
        box_h = len(sub_lines) * 48 + 28
        y0 = h - box_h - 34
        od.rounded_rectangle([70, y0, w - 70, h - 34], radius=18, fill=(10, 15, 25, 215), outline=(245, 208, 97, 190), width=2)
        cy = y0 + 14
        for line in sub_lines:
            txt = line.strip()
            bbox = od.textbbox((0, 0), txt, font=f_sub)
            tw = bbox[2] - bbox[0]
            od.text(((w - tw) // 2, cy), txt, font=f_sub, fill=(255, 255, 255, 255))
            cy += 46

    Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB").save(out_path, "PNG", optimize=True)


async def _save_tts(text, voice, out_path):
    await edge_tts.Communicate(text, voice).save(out_path)


def generate_audio(text, out_path, voice=DEFAULT_VOICE_BN):
    clean_text = (text or "Solo Books").strip()[:450]
    if HAS_EDGE_TTS:
        try:
            asyncio.run(_save_tts(clean_text, voice, out_path))
            if os.path.exists(out_path) and os.path.getsize(out_path) > 800:
                return out_path
        except Exception:
            pass
    # ফলব্যাক: নীরব অডিও যাতে FFmpeg আটকে না যায়
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "5", "-c:a", "aac", out_path],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_path


def get_audio_duration(audio_path):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", audio_path],
            text=True,
            timeout=15,
        ).strip()
        dur = float(out)
        return max(3.5, min(dur + 0.4, 90.0))
    except Exception:
        return 6.0


def render_clip(img_path, aud_path, out_mp4, idx=0):
    dur = get_audio_duration(aud_path)
    fps = 24
    frames = int(dur * fps)
    zoom_expr = "min(zoom+0.0008,1.10)" if idx % 2 == 0 else "if(eq(on,1),1.10,max(zoom-0.0008,1.0))"
    vf = f"scale=1360:765,zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1280x720:fps={fps}"
    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", img_path,
        "-i", aud_path,
        "-vf", vf,
        "-t", str(dur),
        "-c:v", "libx264", "-preset", "veryfast", "-threads", "4",
        "-c:a", "aac", "-b:a", "128k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        out_mp4,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_mp4


def concat_clips(clips, out_mp4):
    list_path = "concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for c in clips:
            f.write(f"file '{os.path.abspath(c)}'\n")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", out_mp4],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        if os.path.exists(list_path):
            os.remove(list_path)


def get_yt_channels():
    channels = []
    if YT_CHANNELS_JSON:
        try:
            parsed = json.loads(YT_CHANNELS_JSON)
            if isinstance(parsed, list):
                for c in parsed:
                    rt = (c.get("refresh_token") or "").strip()
                    cid = (c.get("client_id") or YT_CLIENT_ID).strip()
                    csec = (c.get("client_secret") or YT_CLIENT_SECRET).strip()
                    if rt and cid and csec:
                        channels.append({"name": c.get("name") or "YT Channel", "client_id": cid, "client_secret": csec, "refresh_token": rt})
        except Exception:
            pass
    if not channels and YT_CLIENT_ID and YT_CLIENT_SECRET and YT_REFRESH_TOKEN:
        channels.append({"name": "Default YT Channel", "client_id": YT_CLIENT_ID, "client_secret": YT_CLIENT_SECRET, "refresh_token": YT_REFRESH_TOKEN})
    return channels


def upload_to_youtube(video_path, title, description):
    channels = get_yt_channels()
    if not channels:
        return []
    links = []
    for ch in channels:
        try:
            tok_res = requests.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": ch["client_id"],
                    "client_secret": ch["client_secret"],
                    "refresh_token": ch["refresh_token"],
                    "grant_type": "refresh_token",
                },
                timeout=25,
            ).json()
            access_token = tok_res.get("access_token")
            if not access_token:
                continue
            meta = {
                "snippet": {"title": title[:95], "description": description[:4500], "categoryId": "22"},
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            }
            size = os.path.getsize(video_path)
            init = requests.post(
                "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Type": "video/mp4",
                    "X-Upload-Content-Length": str(size),
                },
                json=meta,
                timeout=35,
            )
            init.raise_for_status()
            upload_url = init.headers["Location"]
            with open(video_path, "rb") as vf:
                up = requests.put(upload_url, headers={"Content-Type": "video/mp4"}, data=vf, timeout=300)
            up.raise_for_status()
            vid = up.json().get("id")
            if vid:
                links.append(f"{ch['name']}: https://youtu.be/{vid}")
        except Exception as e:
            links.append(f"{ch['name']}: ত্রুটি ({e})")
    return links


def main():
    payload = load_payload()
    topic = (payload.get("topic") or "Solo Books Video").strip()
    scenes = payload.get("scenes") or []
    if not scenes:
        scenes = [{"title": topic, "badge": "SCENE 1", "narration": topic, "visual_prompt": "books and study desk, no text"}]

    tg_send_msg(f"⚙️ GitHub Actions (`yt_worker.py`) রেন্ডারিং শুরু করেছে: {topic}")

    clips = []
    temps = []
    final_mp4 = f"final_yt_{int(time.time())}.mp4"
    try:
        for idx, sc in enumerate(scenes[:8]):
            img_p = f"sc_{idx}.png"
            aud_p = f"sc_{idx}.mp3"
            clp_p = f"sc_{idx}.mp4"
            temps.extend([img_p, aud_p, clp_p])
            generate_scene_image(
                sc.get("visual_prompt") or sc.get("title") or topic,
                sc.get("title") or topic,
                sc.get("badge") or f"SCENE {idx+1}",
                sc.get("narration") or "",
                img_p,
            )
            generate_audio(sc.get("narration") or topic, aud_p)
            render_clip(img_p, aud_p, clp_p, idx=idx)
            clips.append(clp_p)
            gc.collect()

        concat_clips(clips, final_mp4)
        caption = f"🎬 {topic}\n\n#SoloBooks #BanglaVideo #SelfGrowth"
        tg_send_video(final_mp4, caption=caption)

        links = upload_to_youtube(final_mp4, f"{topic} | Solo Books", caption)
        if links:
            tg_send_msg("✅ YouTube আপলোড সম্পন্ন:\n" + "\n".join(links))
        else:
            tg_send_msg("⚠️ ভিডিও তৈরি হয়ে টেলিগ্রামে পাঠানো হয়েছে (YouTube Secret সেট না থাকায় সরাসরি আপলোড হয়নি)।")
    except Exception as e:
        tg_send_msg(f"❌ `yt_worker.py` ত্রুটি: {e}")
        raise
    finally:
        for p in temps + [final_mp4]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


if __name__ == "__main__":
    main()
