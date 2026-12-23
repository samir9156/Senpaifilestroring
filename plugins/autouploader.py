# plugins/autouploader.py
import os, re, io, json, time, math, asyncio, tempfile, subprocess, zipfile, traceback, shutil
from pathlib import Path
import requests
from PIL import Image, ImageDraw, ImageFont
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto

from config import (
    API_ID, API_HASH, ADMIN_ID,
    SESSION_STRING, SOURCE_CHANNEL, OUTPUT_CHANNEL,
    MAIN_LINK, LINK_TIMER_MIN, DEFAULT_TITLE,
    TRACE_API_KEY, TRACE_MIN_SIM, TRACE_MATCH, TRACE_ANILIST_ID,
    MIN_EP_SECONDS, PROGRESS_EVERY, MAX_CONCURRENT_TRANSMISSIONS
)
import database as db
from helpers import bold, send_content, BUSY, safe_edit, fmt_size

try:
    from database import U
except Exception:
    def U():
        return getattr(db, "user_data", {}) if hasattr(db, "user_data") else {}

admin_f = filters.user(ADMIN_ID)

# ---------------- globals ----------------
ACTIVE = None
USERBOT = None
BAD_SYMBOLS = "🔴🔵🟥🟦⭕🔘⚪⚫🟢🟡"
HINDI_KEYS = ("hindi", "hin", "हिंदी", "हिन्दी")

def clean_text(t):
    if not t:
        return ""
    for ch in BAD_SYMBOLS:
        t = t.replace(ch, "")
    return re.sub(r"[ \t]{2,}", " ", t).strip()

def _entries():
    for attr in ("entries", "episodes", "data"):
        v = getattr(db, attr, None)
        if isinstance(v, dict):
            if attr == "data" and isinstance(v.get("entries"), dict):
                return v["entries"]
            return v
    return {}

def _aliases():
    return getattr(db, "aliases", {}) or {}

async def _save(bot=None):
    try:
        if hasattr(db, "save"):
            res = db.save(bot) if bot is not None else db.save()
            if asyncio.iscoroutine(res):
                await res
        if hasattr(db, "dirty"):
            db.dirty = False
    except Exception:
        pass

def _set_rename(val):
    try:
        U()["rename"] = val
    except Exception:
        pass

def _get_rename():
    try:
        return U().get("rename")
    except Exception:
        return None

# ---------------- ffprobe / quality / hindi audio ----------------
def probe(path):
    p = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe fail: {p.stderr[-500:]}")
    return json.loads(p.stdout)

def q_from_res(w, h):
    if h >= 1000: return "1080p"
    if h >= 650:  return "720p"
    if h >= 420:  return "480p"
    if h >= 320:  return "360p"
    return f"{h}p"

def has_hindi_audio(info, filename="", caption=""):
    streams = info.get("streams", [])
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        return False, None

    for idx, s in enumerate(audios):
        tags = s.get("tags") or {}
        lang = str(tags.get("language", "")).lower()
        title = str(tags.get("title", "")).lower()
        if lang in ("hin", "hi") or any(k in title for k in HINDI_KEYS):
            return True, f"0:a:{idx}"

    text = f"{filename} {caption}".lower()
    fn_hindi = any(k in text for k in ("hindi", "hin", "multi audio", "multi-audio"))
    if not fn_hindi:
        return False, None

    # filename me Hindi/multi audio hai; internal tags missing ya multi audio hai
    for idx, s in enumerate(audios):
        tags = s.get("tags") or {}
        lang = str(tags.get("language", "")).lower()
        title = str(tags.get("title", "")).lower()
        if lang not in ("jpn", "japanese", "eng", "english") and "japan" not in title and "english" not in title:
            return True, f"0:a:{idx}"
    return True, "0:a:0"

# ---------------- episode / anime parsing (primary, no trace API dependency) ----------------
def parse_episode_info(name):
    base = os.path.splitext(os.path.basename(name))[0]
    raw = clean_text(base)

    season = paren = abs_ep = None
    m = re.search(r"S(\d{1,2})\s*[-_. ]?\s*E(?:p)?\s*(\d{1,4})", raw, re.I)
    if m:
        season, paren = int(m.group(1)), int(m.group(2))
    if not season:
        m2 = re.search(r"Season\s*(\d{1,2}).*?(?:Episode|Ep|E)?\s*(\d{1,4})\b", raw, re.I)
        if m2:
            season, paren = int(m2.group(1)), int(m2.group(2))
    m3 = re.search(r"(?:Episode|Ep|E)\s*[-_. ]?(\d{1,4})\b", raw, re.I)
    if m3:
        val = int(m3.group(1))
        if val <= 500:
            abs_ep = val
    m4 = re.search(r"\b(\d{1,2})x(\d{2,4})\b", raw, re.I)
    if m4:
        season, paren = int(m4.group(1)), int(m4.group(2))
    if abs_ep is None:
        m5 = re.search(r"(?:^|[\s_\-\[])(\d{3,4})(?:[\s_\-\]]|$)", raw)
        if m5:
            v = int(m5.group(1))
            if 1 <= v <= 2000:
                abs_ep = v

    title = raw
    cut = re.search(r"(S\d{1,2}\s*E|Season\s*\d+|Episode\s*\d+|E\d{2,4}\b|\d{3,4}\s*\[)", raw, re.I)
    if cut:
        title = raw[:cut.start()].strip(" -_.([")
    title = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", title)
    title = re.sub(r"\b(BluRay|WEB-DL|WEBRip|x264|x265|HEVC|AAC|DD2\.0|ESub|Multi Audio|1080p|720p|480p|360p)\b", " ", title, flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" -_.")

    return {
        "title": title or DEFAULT_TITLE,
        "season": season,
        "paren": paren,
        "abs": abs_ep,
        "raw": raw
    }

def resolve_key(parsed):
    aliases = _aliases()
    if parsed["season"] and parsed["paren"]:
        k = f"s{parsed['season']}e{parsed['paren']}"
        if k in aliases:
            return str(aliases[k]), k
    if parsed["abs"]:
        return str(parsed["abs"]), None
    if parsed["paren"]:
        return str(parsed["paren"]), None
    return None, None

def anime_ok(title, filename, caption):
    txt = f"{title} {filename} {caption}".lower()
    if TRACE_MATCH and TRACE_MATCH.lower() in txt:
        return True
    # common Naruto Shippuden detection
    if "naruto" in txt and "shippuden" in txt:
        return True
    return False

# ---------------- trace.moe optional fallback (no key = guest, fail-safe) ----------------
def grab_frame(path):
    try:
        info = probe(path)
        dur = float(info["format"].get("duration", 0) or 0)
        ts = max(5.0, dur * 0.35)
        out = os.path.join(tempfile.gettempdir(), f"trace_{int(time.time()*1000)}.jpg")
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(ts), "-i", path, "-frames:v", "1", "-q:v", "3", out],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return out if os.path.exists(out) and os.path.getsize(out) > 1000 else None
    except Exception:
        return None

def trace_me_fallback(path):
    try:
        frame = grab_frame(path)
        if not frame:
            return None
        headers = {"x-trace-key": TRACE_API_KEY} if TRACE_API_KEY else {}
        params = {}
        if TRACE_ANILIST_ID:
            params["anilist_id"] = TRACE_ANILIST_ID
        with open(frame, "rb") as f:
            r = requests.post("https://api.trace.moe/search", params=params,
                              files={"image": f}, headers=headers, timeout=15)
        try:
            os.remove(frame)
        except Exception:
            pass
        if r.status_code != 200:
            return None
        docs = r.json().get("result") or []
        if not docs:
            return None
        top = docs[0]
        sim = float(top.get("similarity", 0))
        t = f"{top.get('anime','')} {top.get('filename','')}".lower()
        if sim >= TRACE_MIN_SIM and (not TRACE_MATCH or TRACE_MATCH.lower() in t):
            return top
    except Exception:
        pass
    return None

# ---------------- thumbnail / placeholder ----------------
def make_placeholder(title, ep_key):
    img = Image.new("RGB", (1280, 720), (18, 18, 24))
    d = ImageDraw.Draw(img)
    try:
        font_big = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 72)
        font_sm  = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40)
    except Exception:
        font_big = ImageFont.load_default()
        font_sm = ImageFont.load_default()
    d.text((60, 260), clean_text(title), fill=(255, 165, 0), font=font_big)
    d.text((60, 360), f"Episode {ep_key}", fill=(255, 255, 255), font=font_sm)
    d.text((60, 430), "@SenpaiAnimess", fill=(180, 180, 200), font=font_sm)
    p = os.path.join(tempfile.gettempdir(), f"placeholder_{ep_key}.jpg")
    img.save(p, quality=88)
    return p

def grab_video_thumb(path, ep_key):
    try:
        out = os.path.join(tempfile.gettempdir(), f"vthumb_{ep_key}.jpg")
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "10", "-i", path, "-frames:v", "1", "-q:v", "4", out],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return out if os.path.exists(out) and os.path.getsize(out) > 1000 else None
    except Exception:
        return None

# ---------------- tracker (MB/s, no blue/red symbols) ----------------
def fmt_eta(sec):
    if not sec or sec <= 0 or math.isinf(sec):
        return "--"
    sec = int(sec)
    m, s = divmod(sec, 60)
    return f"{m}m {s}s"

class Tracker:
    def __init__(self, bot, admin_id, name, ep_key, total_bytes=0):
        self.bot = bot
        self.admin_id = admin_id
        self.name = clean_text(name)
        self.ep_key = ep_key
        self.total_bytes = max(total_bytes, 1)
        self.phase = "download"
        self.pct = 0.0
        self.speed_mbs = 0.0
        self.cur = 0
        self.tot = 1
        self.paused = asyncio.Event()
        self.paused.set()
        self.cancelled = False
        self._last_t = time.time()
        self._last_b = 0
        self._last_flush = 0
        self.dm_msg = None
        self.post_msg_id = None

    async def gate(self):
        await self.paused.wait()
        if self.cancelled:
            raise asyncio.CancelledError("cancelled by admin")

    def update(self, current, total):
        now = time.time()
        dt = now - self._last_t
        if dt >= 0.7:
            self.speed_mbs = max(0.0, (current - self._last_b) / (dt * 1024 * 1024))
            self._last_t = now
            self._last_b = current
        self.cur, self.tot = current, max(total, 1)
        frac = min(1.0, max(0.0, current / max(total, 1)))
        self.pct = (frac * 50.0) if self.phase == "download" else (50.0 + frac * 50.0)
        self.total_bytes = max(self.total_bytes, total)

    def bar(self, width=18):
        f = int(width * self.pct / 100.0)
        return "█" * f + "░" * (width - f)

    def status_line(self):
        if self.cancelled:
            return "Cancelled"
        if not self.paused.is_set():
            return "Paused"
        ph = "Downloading" if self.phase == "download" else "Uploading"
        return f"{ph} • {self.pct:.1f}% • {self.speed_mbs:.2f} MB/s"

    def render(self):
        line1 = f"📄 {self.name} [{self.ep_key}]"
        line2 = f"{self.bar()} {self.pct:.1f}%"
        line3 = self.status_line()
        return f"{line1}\n{line2}\n{line3}"

    def ctrl_markup(self):
        if self.cancelled:
            return None
        if self.paused.is_set():
            return InlineKeyboardMarkup([
                [InlineKeyboardButton("⏸ Pause", callback_data="ul:pause"),
                 InlineKeyboardButton("✖ Cancel", callback_data="ul:cancel")]
            ])
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("▶ Resume", callback_data="ul:resume"),
             InlineKeyboardButton("✖ Cancel", callback_data="ul:cancel")]
        ])

    async def flush(self, force=False):
        now = time.time()
        if not force and (now - self._last_flush) < PROGRESS_EVERY:
            return
        self._last_flush = now
        if self.dm_msg:
            try:
                await self.dm_msg.edit_text(self.render(), reply_markup=self.ctrl_markup())
            except Exception:
                pass

async def dl_progress(current, total, tr: Tracker):
    tr.phase = "download"
    tr.update(current, total)
    await tr.gate()
    await tr.flush()

async def ul_progress(current, total, tr: Tracker):
    tr.phase = "upload"
    tr.update(current, total)
    await tr.gate()
    await tr.flush()

# ---------------- caption / buttons ----------------
def build_rows(ep):
    quals = ep.get("qualities") or {}
    row = []
    for q in ("480p", "720p", "1080p"):
        if q in quals and quals[q]:
            url = quals[q] if isinstance(quals[q], str) else quals[q].get("link")
            if url:
                row.append(InlineKeyboardButton(f"{bold(q)} - {bold('Link')}", url=url))
    rows = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(bold("Join Main Channel"), url=MAIN_LINK)])
    return InlineKeyboardMarkup(rows)

def default_caption(ep, key):
    title = clean_text(ep.get("title") or DEFAULT_TITLE)
    season = ep.get("season") or ""
    paren = ep.get("paren") or ""
    label = f"Season {season} Episode {key}" if season else f"Episode {key}"
    if paren:
        label += f"({int(paren):02d})"
    base = clean_text(ep.get("tpl") or f"{title} {label} [@SenpaiAnimess]")
    quals = ep.get("qualities") or {}
    lines = [f"<b>{base}</b>"]
    if quals:
        for q in ("480p", "720p", "1080p"):
            if q in quals:
                lines.append(f"• {bold(q)} : Ready")
    else:
        lines.append("Coming soon...")
    return "\n".join(lines)

# ---------------- compulsory post + thumb fallback ----------------
async def ensure_post(bot, key, ep, tr: Tracker):
    if ep.get("post"):
        tr.post_msg_id = ep["post"]
        return ep["post"]

    thumb = ep.get("thumb") or None
    temp_thumb = None
    if not thumb:
        src = ep.get("_local_path")
        if src:
            temp_thumb = grab_video_thumb(src, key)
            thumb = temp_thumb
    if not thumb:
        thumb = make_placeholder(ep.get("title") or DEFAULT_TITLE, key)

    cap = default_caption(ep, key) + "\n\n⏳ Coming soon..."
    m = await bot.send_photo(OUTPUT_CHANNEL, thumb, caption=cap, reply_markup=build_rows(ep))
    ep["post"] = m.id
    tr.post_msg_id = m.id
    await _save(bot)

    if temp_thumb:
        try: os.remove(temp_thumb)
        except Exception: pass
    return m.id

async def refresh_post_photo(bot, key):
    ep = _entries().get(key)
    if not ep or not ep.get("post") or not ep.get("thumb"):
        return
    try:
        cap = default_caption(ep, key)
        await bot.edit_message_media(
            OUTPUT_CHANNEL, ep["post"],
            InputMediaPhoto(ep["thumb"], caption=cap)
        )
    except Exception:
        pass

# ---------------- main pipeline ----------------
async def process_file(client, message):
    global ACTIVE
    fname = getattr(message, "file_name", None) or f"{message.id}.mp4"
    cap_text = message.caption or ""
    parsed = parse_episode_info(fname + " " + cap_text)

    key, alias_key = resolve_key(parsed)
    if not key and parsed["abs"]:
        key = str(parsed["abs"])

    tmpdir = tempfile.mkdtemp(prefix="ul_")
    src_path = os.path.join(tmpdir, fname)

    tr = Tracker(None, ADMIN_ID, fname, key or "?")
    ACTIVE = tr

    bot = None
    try:
        # download using userbot
        await client.download_media(message, file_name=src_path,
                                    progress=dl_progress, progress_args=(tr,))
        if not os.path.exists(src_path):
            raise RuntimeError("Download fail")

        info = probe(src_path)
        dur = float(info["format"].get("duration", 0) or 0)
        if dur < MIN_EP_SECONDS:
            return

        vstream = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
        if not vstream:
            return

        hindi_ok, audio_map = has_hindi_audio(info, fname, cap_text)
        if not hindi_ok:
            # skip non-Hindi
            return

        if not key:
            top = trace_me_fallback(src_path)
            if top and top.get("episode"):
                key = str(int(top["episode"]))
            else:
                return

        if not anime_ok(parsed["title"], fname, cap_text):
            return

        entries = _entries()
        ep = entries.get(key)
        if not ep:
            ep = {
                "title": parsed["title"] or DEFAULT_TITLE,
                "season": parsed["season"],
                "paren": parsed["paren"],
                "qualities": {},
                "thumb": None,
                "post": None,
                "tpl": _get_rename()
            }
            entries[key] = ep
        ep["_local_path"] = src_path

        real_q = q_from_res(vstream.get("width", 0), vstream.get("height", 0))

        # bot client from main
        import main as main_mod
        bot = main_mod.app
        if bot is None:
            bot = client

        tr.bot = bot
        tr.ep_key = key

        # Admin DM control panel
        try:
            dm = await bot.send_message(ADMIN_ID, tr.render(), reply_markup=tr.ctrl_markup())
            tr.dm_msg = dm
        except Exception:
            tr.dm_msg = None

        # Compulsory post
        post_id = await ensure_post(bot, key, ep, tr)

        # rename
        tpl = ep.get("tpl") or _get_rename() or "{title} Season {season} Episode {ep}({paren:02d}) [{q}] [@SenpaiAnimess].mp4"
        new_name = tpl.format(
            title=clean_text(ep.get("title") or DEFAULT_TITLE),
            season=ep.get("season") or "",
            ep=key,
            paren=int(ep.get("paren") or 0),
            q=real_q
        )
        new_name = re.sub(r"\s+", " ", new_name).strip()
        out_path = os.path.join(tmpdir, new_name)
        shutil.move(src_path, out_path)

        # upload to storage channel with progress
        storage_chat = getattr(db, "sid", None)
        if storage_chat is None:
            raise RuntimeError("db.sid storage channel set nahi hai")

        up_msg = await bot.send_video(
            storage_chat, out_path,
            caption=f"{clean_text(ep.get('title') or DEFAULT_TITLE)} Episode {key} [{real_q}]",
            progress=ul_progress, progress_args=(tr,)
        )

        # genlink1 style link (non-secure, 60 min timer)
        link = None
        try:
            link = await send_content(bot, up_msg, secure=False, timer=LINK_TIMER_MIN * 60)
            if isinstance(link, dict):
                link = link.get("url") or link.get("link")
        except Exception:
            link = None

        if not link and hasattr(up_msg, "link"):
            link = up_msg.link

        # update entry qualities
        ep.setdefault("qualities", {})[real_q] = {"link": link, "file_id": up_msg.video.file_id if up_msg.video else None}
        ep["thumb"] = ep.get("thumb") or None
        ep.pop("_local_path", None)
        await _save(bot)

        # final edit output post caption & buttons
        cap = default_caption(ep, key)
        try:
            await bot.edit_message_caption(OUTPUT_CHANNEL, post_id, caption=cap, reply_markup=build_rows(ep))
        except Exception:
            pass

        tr.phase = "upload"
        tr.pct = 100.0
        await tr.flush(force=True)
        if tr.dm_msg:
            try:
                await tr.dm_msg.edit_text("✅ Done.", reply_markup=None)
            except Exception:
                pass

    except asyncio.CancelledError:
        # rollback blank post if pehla quality cancel hua
        if bot and tr.post_msg_id:
            ep = _entries().get(key or "")
            if ep and not (ep.get("qualities") or {}):
                try:
                    await bot.delete_messages(OUTPUT_CHANNEL, [tr.post_msg_id])
                    ep["post"] = None
                    await _save(bot)
                except Exception:
                    pass
        if tr.dm_msg:
            try: await tr.dm_msg.edit_text("❌ Cancelled.", reply_markup=None)
            except Exception: pass
    except Exception as e:
        try:
            if bot and tr.dm_msg:
                await tr.dm_msg.edit_text(f"❌ Error: {str(e)[:300]}", reply_markup=None)
        except Exception:
            pass
    finally:
        ACTIVE = None
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass

# ---------------- userbot ----------------
async def start_userbot():
    global USERBOT
    if not SESSION_STRING:
        print("[UPLOADER] SESSION_STRING nahi hai")
        return None
    USERBOT = Client(
        "auto_uploader",
        api_id=API_ID, api_hash=API_HASH,
        session_string=SESSION_STRING,
        max_concurrent_transmissions=MAX_CONCURRENT_TRANSMISSIONS
    )

    @USERBOT.on_message(filters.chat(SOURCE_CHANNEL) & (filters.video | filters.document))
    async def _on_src(c, m):
        await process_file(c, m)

    await USERBOT.start()
    print("[UPLOADER] userbot started")
    return USERBOT

# ---------------- command helpers ----------------
async def _ask_text(c, m, prompt):
    await m.reply_text(prompt)
    try:
        return await c.listen(m.chat.id, filters.text & ~filters.command([]), timeout=300)
    except Exception:
        return None

RENAME_HELP = (
    "Rename format bhejo. Available: {title} {season} {ep} {paren} {q}\n"
    "Default wapas chahiye to `default` likho."
)

@Client.on_message(filters.command("setrenameformat") & filters.private & admin_f)
async def setrename(c, m):
    r = await _ask_text(c, m, RENAME_HELP)
    if not r:
        return
    val = r.text.strip()
    _set_rename(None if val.lower() == "default" else val)
    if hasattr(db, "dirty"):
        db.dirty = True
    await _save(c)
    await m.reply_text("✅ Rename format set ho gaya.")

# ---------------- /addautothumb ----------------
@Client.on_message(filters.command("addautothumb") & filters.private & admin_f)
async def addautothumb_cmd(c, m):
    BUSY[m.chat.id] = time.time() + 300
    await m.reply_text("Thumbnail photo bhejo (ya /cancel).")
    try:
        photo_msg = await c.listen(m.chat.id, filters.photo, timeout=300)
    except Exception:
        BUSY.pop(m.chat.id, None)
        await m.reply_text("Timeout: photo nahi mili.")
        return

    await m.reply_text("Ab us photo ke reply me episode ka naam likho:\n"
                       "Naruto Shippuden Season 19 Episode 397(04) [480p] [@SenpaiAnimess]")
    try:
        txt_msg = await c.listen(m.chat.id, filters.text & ~filters.command([]), timeout=300)
    except Exception:
        BUSY.pop(m.chat.id, None)
        await m.reply_text("Timeout: naam nahi mila.")
        return

    name = txt_msg.text.strip()
    parsed = parse_episode_info(name)
    key, _ = resolve_key(parsed)
    if not key:
        key = str(parsed["paren"] or parsed["abs"] or "")
    if not key:
        BUSY.pop(m.chat.id, None)
        await m.reply_text("❌ Episode number samajh nahi aaya.")
        return

    # save photo in storage channel to get permanent file_id
    sent = await c.send_photo(db.sid, photo_msg.photo.file_id,
                              caption=f"Thumb {key} | {name}")
    file_id = sent.photo.file_id

    info = {
        "title": parsed["title"] or DEFAULT_TITLE,
        "season": parsed["season"],
        "paren": parsed["paren"],
        "thumb": file_id
    }
    set_entry(info, tpl=name, thumb=file_id)
    await _save(c)
    await refresh_post_photo(c, key)
    BUSY.pop(m.chat.id, None)
    await m.reply_text(f"✅ Thumb save ho gaya: {key}\nFile ID: {file_id[:24]}...")

# ---------------- /addbulkthumbs ----------------
@Client.on_message(filters.command("addbulkthumbs") & filters.private & admin_f)
async def addbulkthumbs_cmd(c, m):
    BUSY[m.chat.id] = time.time() + 600
    await m.reply_text("ZIP file bhejo jisme images ke naam episode format me hon.")
    try:
        doc_msg = await c.listen(m.chat.id, filters.document, timeout=600)
    except Exception:
        BUSY.pop(m.chat.id, None)
        return
    zpath = await c.download_media(doc_msg)
    count = 0
    try:
        with zipfile.ZipFile(zpath, "r") as z:
            for name in z.namelist():
                if not name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    continue
                base = os.path.splitext(os.path.basename(name))[0]
                parsed = parse_episode_info(base)
                key, _ = resolve_key(parsed)
                if not key:
                    key = str(parsed["paren"] or parsed["abs"] or "")
                if not key:
                    continue
                data = z.read(name)
                tmp_img = os.path.join(tempfile.gettempdir(), os.path.basename(name))
                with open(tmp_img, "wb") as f:
                    f.write(data)
                sent = await c.send_photo(db.sid, tmp_img, caption=f"Thumb {key} | {base}")
                file_id = sent.photo.file_id
                set_entry({
                    "title": parsed["title"] or DEFAULT_TITLE,
                    "season": parsed["season"],
                    "paren": parsed["paren"],
                    "thumb": file_id
                }, tpl=base, thumb=file_id)
                await refresh_post_photo(c, key)
                count += 1
                try: os.remove(tmp_img)
                except Exception: pass
        await _save(c)
        await m.reply_text(f"✅ {count} thumbs save ho gaye.")
    except Exception as e:
        await m.reply_text(f"❌ ZIP error: {e}")
    finally:
        BUSY.pop(m.chat.id, None)
        try: os.remove(zpath)
        except Exception: pass

# ---------------- pause/resume/cancel callback ----------------
@Client.on_callback_query(filters.regex(r"^ul:(pause|resume|cancel)$"))
async def ul_cb(c, q):
    global ACTIVE
    if q.from_user.id != ADMIN_ID:
        return await q.answer("Sirf admin.", show_alert=True)
    if not ACTIVE:
        return await q.answer("Koi active job nahi.", show_alert=True)
    tr = ACTIVE
    act = q.data.split(":")[1]
    if act == "pause":
        tr.paused.clear()
    elif act == "resume":
        tr.paused.set()
    elif act == "cancel":
        tr.cancelled = True
        tr.paused.set()
    try:
        await q.message.edit_reply_markup(tr.ctrl_markup())
    except Exception:
        pass
    await q.answer("Done")

# helper stub agar set_entry repo me helpers/database se aata ho
try:
    from database import set_entry
except Exception:
    def set_entry(info, tpl=None, thumb=None):
        entries = _entries()
        parsed = parse_episode_info(tpl or info.get("title", ""))
        key, _ = resolve_key(parsed)
        key = key or str(parsed["paren"] or parsed["abs"] or "")
        if not key:
            return
        ep = entries.setdefault(key, {})
        ep.update({k: v for k, v in info.items() if v is not None})
        if tpl:
            ep["tpl"] = tpl
        if thumb:
            ep["thumb"] = thumb
        return ep
