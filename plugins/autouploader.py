import asyncio
import collections
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import textwrap
import time
import zipfile

import requests
from telethon import TelegramClient as TgClient
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo
from pyrogram import Client, filters, raw, StopTransmission
from pyrogram.handlers import MessageHandler
from pyrogram.enums import ChatMemberStatus
from pyrogram.file_id import FileId
from pyrogram.session import Auth, Session
from pyrogram.errors import FloodWait
from pyrogram.errors import FloodWait, InternalServerError
from pyrogram.types import InputMediaPhoto, InlineKeyboardMarkup, InlineKeyboardButton

import database
from config import API_ID, API_HASH, ADMIN_ID
from database import db
from helpers import admin_f, new_token, buttons_markup, safe, BUSY
from plugins.rename_upload import _make_thumb

# ───────── Settings (sirf env se, store bot ki config.py ko chedna nahi padta) ─────────
# Manual mode: episodes seedha bot ke DM me bhejte ho (/todaynaruto). SESSION_STRING sirf fast download/upload ke liye (optional).
OUTPUT_CHANNEL = int(os.environ.get("OUTPUT_CHANNEL", "-1002527066036"))    # jahan post karna hai
MAIN_LINK = os.environ.get("MAIN_LINK", "https://t.me/SenpaiAnimess").strip()
LINK_TIMER_MIN = int(os.environ.get("LINK_TIMER_MIN", "60"))                # user ko file milne ke baad auto-delete (minutes)
DEFAULT_TITLE = os.environ.get("DEFAULT_TITLE", "Naruto Shippuden").strip()
EP_HEADER_TPL = os.environ.get("EP_HEADER_TPL", "<b>Episode {ep} -</b>")      # har naye episode-post se pehle ye message (link bhi daal sakte ho)

# trace.moe (episode pehchaan)
TRACE_API_KEY = os.environ.get("TRACE_API_KEY", "").strip()                 # optional, quota badhane ke liye
TRACE_MIN_SIM = float(os.environ.get("TRACE_MIN_SIM", "0.88"))              # isse kam similarity par bharosa nahi
TRACE_MATCH = os.environ.get("TRACE_MATCH", "shippu").strip().lower()       # anime title me ye text hona chahiye
TRACE_ANILIST_ID = int(os.environ.get("TRACE_ANILIST_ID", "1735"))          # Naruto Shippuden (anilist)
MIN_EP_SECONDS = int(os.environ.get("MIN_EP_SECONDS", "600"))               # isse chhote video episode nahi maane jate
PROGRESS_EVERY = int(os.environ.get("PROGRESS_EVERY", "12"))                # output post progress edit gap (sec)
MAX_PAR = int(os.environ.get("MAX_CONCURRENT_TRANSMISSIONS", "6"))          # (pyrogram me ye sirf "kitni files ek saath" hai, ek file ki speed nahi badhata)

# speed: string-account se transfer + parallel chunks
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()               # Pyrogram v2 string session (optional)
TELETHON_SESSION = os.environ.get("TELETHON_SESSION", "").strip()            # Telethon StringSession (ALAG format, Pyrogram SESSION_STRING se compatible nahi)
                                                                              # agar set hai to ye hi transfer ke liye use hota hai (parallel + CDN-redirect dono
                                                                              # Telethon ki apni library me already sahi se bane hain) — TRANSFER_MODE/SESSION_STRING se zyada priority
TRANSFER_MODE = os.environ.get("TRANSFER_MODE", "user").strip().lower()      # user = string account se download/upload, bot = sirf bot se

# source channel watch (optional, SESSION_STRING wale account se — event-driven, turant pakadta hai, "polling" nahi lagti)
SOURCE_CHANNEL = int(os.environ.get("SOURCE_CHANNEL", "0") or 0)
SOURCE_INVITE = os.environ.get("SOURCE_INVITE", "").strip()                  # channel ka join link — set ho to ID khud nikal/join leta hai
DL_PARALLEL = int(os.environ.get("DL_PARALLEL", "8"))                       # download: ek saath kitne 1MB chunk requests
UL_WORKERS = int(os.environ.get("UL_WORKERS", "8"))                         # upload: parallel workers (pyrogram default 4)
AUTO_SPEED_SWITCH = os.environ.get("AUTO_SPEED_SWITCH", "1").strip() not in ("0", "false", "False")
MIN_SPEED_MBS = float(os.environ.get("MIN_SPEED_MBS", "1.0"))               # isse kam MB/s lagatar aaye to bot pe switch
SLOW_HITS_BEFORE_SWITCH = int(os.environ.get("SLOW_HITS_BEFORE_SWITCH", "3"))  # kitni baar lagatar slow sample pe switch

# database.json me "uploader" ka data save/load ho, iske liye default register karo (database.py edit nahi)
database.DEFAULT.setdefault("uploader", {"on": True, "caption": None, "rename": None, "eps": {}, "alias": {}, "seen": []})

WORK = os.path.abspath("downloads/autoup")
JOIN_TEXT = "💫 Join Main Channel 💫"

DEFAULT_RENAME = "{title} Season {season} Episode {epfull} [{quality}] [@SenpaiAnimess]"
DEFAULT_CAPTION = (
    "🌀 <b>╔═══════════════════</b>\n"
    "        <b>{title_caps}</b>\n\n"
    "➤ 🎥 Quality ➠ <b>{qualities}</b>\n"
    "➤ 📚 Season ➠ <b>{season}</b>\n"
    "➤ 🎬 Episode ➠ <b>{epfull}</b>\n"
    "➤ 🔊 Audio ➠ Hindi #Official\n\n"
    "━━━━━━━━━━━━━━ ⚡\n"
    "<b>Uploaded By</b> ➠ @SenpaiAnimess\n"
    "━━━━━━━━━━━━━━"
)
CAPTION_HELP = ("📝 Caption bhejo (HTML/bold/italic chalega).\n\nPlaceholders:\n"
                "{title} {title_caps} {season} {ep} {abs} {epfull} {quality} {qualities}\n"
                "({epfull} = 395(02), {title_caps} = BADE AKSHAR)\n\n"
                "Default par wapas jaane ke liye: default\nCancel: /cancel")
RENAME_HELP = ("✏️ Rename format bhejo.\n\nPlaceholders:\n{title} {season} {ep} {abs} {epfull} {quality}\n\n"
               "Example:\n{title} Season {season} Episode {epfull} [{quality}] [@SenpaiAnimess]\n\n"
               "Default par wapas jaane ke liye: default\nCancel: /cancel")


def U():
    u = db.data.setdefault("uploader", {})
    for k, v in (("on", True), ("caption", None), ("rename", None), ("eps", {}), ("alias", {}), ("seen", [])):
        u.setdefault(k, v)
    return u


# ───────────────── pure helpers ─────────────────
def parse_info(text):
    """Episode info nikalta hai: title, season, abs (Episode 380), ep (in-season, bracket wala (08))."""
    t = text or ""
    season = ep = paren = None
    m = re.search(r"season\s*[:\-]?\s*(\d+)", t, re.I) or re.search(r"\bs(\d{1,2})\s*e\d", t, re.I)
    if m:
        season = int(m.group(1))
    m = (re.search(r"episode\s*[:\-]?\s*(\d+)\s*(?:\(\s*(\d+)\s*\))?", t, re.I)
         or re.search(r"\bs\d{1,2}\s*e(\d{1,4})", t, re.I)
         or re.search(r"\bep?\.?\s*[:\-]?\s*(\d{1,4})", t, re.I))
    if m:
        ep = int(m.group(1))
        if m.re.groups >= 2 and m.group(2):
            paren = int(m.group(2))
    title = None
    t_clean = re.sub(r"^\s*(\[[^\]]*\]\s*)+", "", t)
    m = re.match(r"\s*(.+?)\s+(?:season|s\d{1,2}\s*e|episode|ep\b)", t_clean, re.I)
    if m:
        title = re.sub(r"[\[\]_]+", " ", m.group(1)).strip(" -")
    return {"title": title or DEFAULT_TITLE, "season": season, "abs": ep, "paren": paren}


def parse_source(text):
    """Source post ka naam. 'S19E02' wale naam me 02 season ke andar ka number hai (absolute nahi),
    isliye wahan abs=None aur paren=02 rakhte hain; absolute number alias ya trace.moe se aayega."""
    info = parse_info(text)
    t = text or ""
    m = re.search(r"\bs(\d{1,2})\s*e(\d{1,4})\b", t, re.I)
    if m and not re.search(r"episode\s*[:\-]?\s*\d", t, re.I):
        info["season"] = int(m.group(1))
        info["paren"] = int(m.group(2))
        info["abs"] = None
    return info


def alias_keys(info):
    ks = []
    if info["season"] and info["paren"]:
        ks.append("s%de%d" % (info["season"], info["paren"]))
    return ks


def lookup_key(info):
    """Source ke post se hamare episode ka canonical key (abs number wale naam ke liye)."""
    cfg = U()
    cands = []
    if info["season"] and info["abs"] is not None:
        cands.append("s%de%d" % (info["season"], info["abs"]))
    if info["abs"] is not None:
        cands.append(str(info["abs"]))
    for k in cands:
        if k in cfg["alias"]:
            return cfg["alias"][k]
        if k in cfg["eps"]:
            return k
    return str(info["abs"]) if info["abs"] is not None else None


def pre_resolve(info):
    """Download se pehle sirf naam se andaza (alias / abs). None = pata nahi."""
    cfg = U()
    if info["season"] and info["paren"]:
        k = cfg["alias"].get("s%de%d" % (info["season"], info["paren"]))
        if k:
            return k
    if info["abs"] is not None:
        return lookup_key(info)
    return None


def q_from_size(h, w=0):
    if h >= 1800 or w >= 3000:
        return "2160p"
    if h >= 900 or w >= 1800:
        return "1080p"
    if h >= 600 or w >= 1200:
        return "720p"
    if h >= 400 or w >= 800:
        return "480p"
    return "360p"


def render(tpl, vals):
    return re.sub(r"\{(\w+)\}", lambda m: str(vals.get(m.group(1).lower(), m.group(0))), tpl)


# Mathematical Bold Unicode — button labels isi font me jaate hain: 480p -> 𝟒𝟖𝟎𝐩, Join Main Channel -> 𝐉𝐨𝐢𝐧 𝐌𝐚𝐢𝐧 𝐂𝐡𝐚𝐧𝐧𝐞𝐥
_BOLD = {}
for _i in range(26):
    _BOLD[chr(ord("A") + _i)] = chr(0x1D400 + _i)
    _BOLD[chr(ord("a") + _i)] = chr(0x1D41A + _i)
for _i in range(10):
    _BOLD[chr(ord("0") + _i)] = chr(0x1D7CE + _i)


def bold(s):
    return "".join(_BOLD.get(ch, ch) for ch in s)


_QLABEL = {"2160p": "4K"}


def qlabel(q):
    return _QLABEL.get(q, q)


def link_url(v):
    """entry['links'][q] purane db entries me plain URL string ho sakta hai, nayi entries me
    metadata dict (url/size/duration/...) — dono support karo."""
    return v["url"] if isinstance(v, dict) else v


def build_rows(links):
    order = sorted(links, key=lambda q: int(q[:-1]))
    btns = [[bold(qlabel(q)), link_url(links[q])] for q in order]
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    join = [bold(JOIN_TEXT), MAIN_LINK]
    if rows and len(rows[-1]) == 1:
        rows[-1].append(join)
    else:
        rows.append([join])
    return rows, order


def safe_name(s):
    return re.sub(r"[\\/:*?\"<>|\r\n]+", " ", s).strip()


def set_entry(info, tpl=None, thumb=None):
    cfg = U()
    key = str(info["abs"])
    e = cfg["eps"].setdefault(key, {"thumb": None, "tpl": None, "post": None, "links": {}})
    if thumb:
        e["thumb"] = thumb
    if tpl:
        e["tpl"] = tpl
    e["title"] = info["title"]
    e["season"] = info["season"]
    e["paren"] = info["paren"]
    for k in alias_keys(info):
        cfg["alias"][k] = key
    db.dirty = True
    return key


def fix_tpl(tpl):
    """Template me {Quality} hona zaroori hai."""
    if "{quality}" in tpl.lower():
        return tpl
    t2 = re.sub(r"\[\s*\d{3,4}p\s*\]", "[{Quality}]", tpl, flags=re.I)
    if t2 != tpl:
        return t2
    return tpl + " [{Quality}]"


def vals_for(entry, key, quality="", qualities=""):
    title = entry.get("title") or DEFAULT_TITLE
    season = entry.get("season") or ""
    paren = entry.get("paren")
    ep = "%02d" % int(paren) if paren else ""
    return {"title": title, "title_caps": title.upper(), "season": season, "abs": key, "ep": ep,
            "epfull": ("%s(%s)" % (key, ep)) if ep else key,
            "quality": quality, "qualities": qualities or quality}


def post_text(entry, key, status=None):
    order = sorted(entry["links"], key=lambda q: int(q[:-1]))
    vals = vals_for(entry, key, qlabel(order[-1]) if order else "",
                     ", ".join(qlabel(q) for q in order) or "Coming soon")
    cap = render(U().get("caption") or DEFAULT_CAPTION, vals)
    if status:
        cap += "\n\n" + status
    return cap[:1024]


def post_markup(entry):
    return buttons_markup(build_rows(entry["links"])[0])


def fmt_time(sec):
    sec = int(max(sec, 0))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return ("%dh %dm" % (h, m)) if h else ("%dm %ds" % (m, s))


def bar(pct, n=10):
    f = max(0, min(n, int(pct * n / 100)))
    return "▰" * f + "▱" * (n - f)


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
        n /= 1024.0


def status_line(quality, pct, start, phase="download", mbs=0.0, cur_bytes=0, tot_bytes=0):
    pct = max(0, min(100, pct))
    el = time.time() - start
    eta = (" • ⏱ %s baaki" % fmt_time(el * (100 - pct) / pct)) if pct >= 3 else ""
    verb = "Server se download" if phase == "download" else "Channel pe upload"
    spd = (" • 🚀 %.1f MB/s" % mbs) if mbs > 0 else ""
    size = (" • 📦 %s / %s" % (fmt_size(cur_bytes), fmt_size(tot_bytes))) if tot_bytes else ""
    return "⏳ <b>%s</b> %s ho raha hai...\n%s <b>%d%%</b>%s%s%s" % (quality or "Naya quality", verb, bar(pct),
                                                                      int(pct), size, spd, eta)


# ───────────────── ffmpeg ─────────────────
def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                       capture_output=True, text=True)
    d = json.loads(r.stdout or "{}")
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    dur = float(d.get("format", {}).get("duration") or v.get("duration") or 0)
    return {"w": int(v.get("width") or 0), "h": int(v.get("height") or 0), "dur": dur,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def is_silent(path, dur):
    start = max(0, dur * 0.25)
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", str(start), "-t", "90", "-i", path,
                        "-vn", "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf)\s*dB", r.stderr)
    if not m:
        return False
    return m.group(1) == "-inf" or float(m.group(1)) < -60


def grab_frame(path, out, dur):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(min(30, dur / 3 if dur else 5)), "-i", path,
                    "-frames:v", "1", out], capture_output=True)
    return os.path.exists(out)


def make_placeholder(out, title, key):
    """Koi thumb na ho aur frame bhi na nikle (corrupt/odd video) tab bhi post COMPULSORY banta hai —
    iske liye local banner generate karta hai, bina kisi network/API ke."""
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 720), (16, 16, 22))
    d = ImageDraw.Draw(im)
    for y in range(720):   # halka gradient, taaki flat-black na dikhe
        d.line([(0, y), (1280, y)], fill=(16 + y // 24, 16, 22 + y // 18))
    try:
        f1 = ImageFont.truetype("DejaVuSans-Bold.ttf", 72)
        f2 = ImageFont.truetype("DejaVuSans-Bold.ttf", 46)
    except Exception:
        f1 = f2 = ImageFont.load_default()
    d.text((70, 260), (title or DEFAULT_TITLE).upper()[:28], font=f1, fill=(255, 90, 90))
    d.text((70, 370), "Episode %s" % key, font=f2, fill=(235, 235, 235))
    im.save(out, "JPEG", quality=92)
    return out


def grab_frame_at(path, out, sec):
    """trace.moe ke liye chhota (640px) frame, sec par."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(max(0, sec)), "-i", path,
                    "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "3", out], capture_output=True)
    return os.path.exists(out) and os.path.getsize(out) > 0


def to_mp4(src, dst):
    """mkv -> mp4 (sirf copy, quality same). Fail ho to False, tab mkv hi use hota hai."""
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v:0", "-map", "0:a", "-sn",
                        "-c", "copy", "-movflags", "+faststart", dst], capture_output=True, text=True)
    return r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0


# ───────────────── trace.moe ─────────────────
def _trace_sync(jpg):
    headers = {"x-trace-key": TRACE_API_KEY} if TRACE_API_KEY else {}
    with open(jpg, "rb") as f:
        r = requests.post("https://api.trace.moe/search", params={"anilistInfo": "1", "cutBorders": "1"},
                          files={"image": f}, headers=headers, timeout=60)
    try:
        d = r.json()
    except Exception:
        raise RuntimeError("trace.moe HTTP %s" % r.status_code)
    if r.status_code != 200 or d.get("error"):
        raise RuntimeError("trace.moe: %s" % (d.get("error") or r.status_code))
    return d.get("result") or []


def _title_ok(a):
    if isinstance(a, dict):
        names = " ".join(str(v) for v in (a.get("title") or {}).values() if v)
        names += " " + " ".join(str(x) for x in (a.get("synonyms") or []))
        return TRACE_MATCH in names.lower()
    return a == TRACE_ANILIST_ID


def _ep_int(v):
    try:
        return int(v)
    except Exception:
        return None


async def trace_episode(path, dur, work):
    """Episode ke beech ke scene (intro/outro se door) ka frame trace.moe ko bhejta hai.
    Return: (episode, similarity, error)"""
    base = dur if dur and dur > 0 else 600
    err = None
    for i, frac in enumerate((0.5, 0.35)):
        jpg = os.path.join(work, "trace%d.jpg" % i)
        if not await asyncio.to_thread(grab_frame_at, path, jpg, base * frac):
            continue
        try:
            res = await asyncio.to_thread(_trace_sync, jpg)
        except Exception as e:
            return None, None, str(e)
        for r in res:
            # docs.md ke mutabiq 'episode' aksar null hota hai (filename-parse ka result) —
            # 'episode_start'/'episode_end' hamesha reliable hote hain (dono same hote hain single-ep file ke liye)
            ep = _ep_int(r.get("episode"))
            if ep is None:
                ep = _ep_int(r.get("episode_start"))
            if ep is None:
                ep = _ep_int(r.get("episode_end"))
            sim = float(r.get("similarity") or 0)
            if ep and sim >= TRACE_MIN_SIM and _title_ok(r.get("anilist")):
                return ep, sim, None
        err = "trace.moe se pakka match nahi mila"
    return None, None, err


# ───────────────── output channel post + progress ─────────────────
LAST_EDIT_ERR = ""


async def edit_post(bot, entry, key, status=None, quick=False):
    global LAST_EDIT_ERR
    cap = post_text(entry, key, status)
    for _ in range(2):
        try:
            await bot.edit_message_caption(OUTPUT_CHANNEL, entry["post"], cap, reply_markup=post_markup(entry))
            return True
        except FloodWait as e:
            if quick:
                return False
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" in str(e).upper():
                return True
            print("[UPLOADER] post edit failed:", repr(e))
            LAST_EDIT_ERR = str(e)
            return False
    return False


async def ensure_post_valid(bot, entry, key):
    """Entry me saved post-id kya SAHI channel ka asli post hai? Trial->real channel switch ya delete hue post ke
    baad purana id galat message edit kar deta tha / link kahin dikhta nahi tha. Galat ho to fresh post banega."""
    pid = entry.get("post")
    if not pid:
        return
    chat = entry.get("post_chat")
    ok, m = False, None
    if chat is None or chat == OUTPUT_CHANNEL:
        try:
            m = await bot.get_messages(OUTPUT_CHANNEL, pid)
        except Exception as e:
            print("[UPLOADER] post check fail:", repr(e))
        if m is not None and not getattr(m, "empty", False):
            # purani (post_chat-tag ke bina) entry: id collision se bachne ke liye photo + caption me episode number dekho
            ok = chat == OUTPUT_CHANNEL or bool(m.photo and str(key) in (m.caption or ""))
    if ok:
        if chat is None:
            entry["post_chat"] = OUTPUT_CHANNEL
            db.dirty = True
        return
    keep_links = chat == OUTPUT_CHANNEL      # isi channel ka post delete hua -> links (files) rakho, post dobara bana do
    entry["post"] = None
    entry["header"] = None
    entry["frame_thumb"] = False
    if not keep_links:
        entry["links"] = {}
    db.dirty = True
    await notify(bot, "ℹ️ Episode %s ka purana post is channel me nahi mila (%s) — fresh post bana raha hoon." %
                 (key, "links bhi naye se" if not keep_links else "purane links rakhe"))


async def refresh_post_photo(bot, key):
    """Episode ka post pehle video-frame se bana tha, ab asli thumbnail aa gaya -> post ki photo badal do."""
    entry = U()["eps"].get(key)
    if not entry or not entry.get("post") or not entry.get("frame_thumb") or not entry.get("thumb"):
        return
    try:
        await bot.edit_message_media(OUTPUT_CHANNEL, entry["post"],
                                     InputMediaPhoto(entry["thumb"], caption=post_text(entry, key)),
                                     reply_markup=post_markup(entry))
        entry["frame_thumb"] = False
        db.dirty = True
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e).upper():
            print("[UPLOADER] post photo refresh failed:", repr(e))


def ctrl_markup(tr):
    """Admin DM control panel ke buttons — pause state ke hisaab se label badalta hai."""
    toggle = InlineKeyboardButton("⏸ Pause", callback_data="ul:pause") if tr.paused.is_set() \
        else InlineKeyboardButton("▶️ Resume", callback_data="ul:resume")
    return InlineKeyboardMarkup([[toggle, InlineKeyboardButton("⛔ Cancel", callback_data="ul:cancel")]])


class Tracker:
    """Download (0-50%) + upload (50-100%) ka ek hi progress bar output post ke caption me,
    aur admin ke DM me bhi (pause/resume/cancel control ke saath) — chahe output post bana ho ya nahi."""

    def __init__(self, bot):
        self.bot = bot
        self.key = None
        self.quality = ""
        self.start = time.time()
        self.last = 0.0
        self.touched = set()
        self.created = None
        self.ctrl_id = None
        self.cancelled = False
        self.paused = asyncio.Event()
        self.paused.set()   # set = chal raha hai, clear = paused
        self._prev = {}     # phase -> (bytes_so_far, timestamp) — speed (Mbps) nikalne ke liye
        self.slow_hits = 0
        self.switch_requested = False
        self.speed_switch_active = False   # process() set karta hai: True = is leg me string account use ho raha hai

    async def start_ctrl(self, label):
        try:
            line = status_line("", 0, self.start, "download", 0.0)
            m = await self.bot.send_message(ADMIN_ID, "⏳ <b>%s</b>\n%s" % (label, line),
                                            reply_markup=ctrl_markup(self))
            self.ctrl_id = m.id
        except Exception as e:
            print("[UPLOADER] ctrl msg failed:", repr(e))

    async def _push(self, pct, phase, cur_bytes, tot_bytes):
        try:
            now = time.time()
            if now - self.last < PROGRESS_EVERY:
                return
            mbs = 0.0
            prev = self._prev.get(phase)
            if prev:
                pb, pt = prev
                dt = now - pt
                if dt > 0:
                    mbs = (cur_bytes - pb) / dt / (1024 * 1024)   # bytes -> MB/sec
            self._prev[phase] = (cur_bytes, now)
            self.last = now
            if AUTO_SPEED_SWITCH and self.speed_switch_active and mbs > 0:
                if mbs < MIN_SPEED_MBS:
                    self.slow_hits += 1
                    if self.slow_hits >= SLOW_HITS_BEFORE_SWITCH:
                        self.switch_requested = True
                        raise StopTransmission
                else:
                    self.slow_hits = 0
            line = status_line(self.quality, pct, self.start, phase, mbs, cur_bytes, tot_bytes)
            entry = U()["eps"].get(self.key) if self.key else None
            if entry and entry.get("post"):
                self.touched.add(self.key)
                await edit_post(self.bot, entry, self.key, line, quick=True)
            if self.ctrl_id:
                try:
                    await self.bot.edit_message_text(ADMIN_ID, self.ctrl_id, line, reply_markup=ctrl_markup(self))
                except Exception as e:
                    if "MESSAGE_NOT_MODIFIED" not in str(e).upper():
                        print("[UPLOADER] ctrl edit failed:", repr(e))
        except StopTransmission:
            raise
        except Exception as e:
            print("[UPLOADER] progress error:", repr(e))

    async def _gate(self):
        """Har progress tick pe cancel/pause check. StopTransmission raise karne se pyrogram
        download/upload turant aur cleanly ruk jata hai (crash nahi), aur None return karta hai."""
        if self.cancelled:
            raise StopTransmission
        await self.paused.wait()
        if self.cancelled:
            raise StopTransmission

    async def on_download(self, cur, tot):
        await self._gate()
        if tot:
            await self._push(cur * 50 / tot, "download", cur, tot)

    async def on_upload(self, cur, tot):
        await self._gate()
        if tot:
            await self._push(50 + cur * 50 / tot, "upload", cur, tot)

    async def clear(self):
        """Progress line hata do (auto-delete) aur post ko final buttons ke saath chhod do."""
        for k in list(self.touched):
            entry = U()["eps"].get(k)
            if entry and entry.get("post"):
                if not await edit_post(self.bot, entry, k, None):
                    await notify(self.bot, "⚠️ Episode %s ka post edit nahi hua (post id %s): %s\n"
                                           "Post delete ho gaya ho ya galat channel ka ho to /resetposts yes chalao." %
                                 (k, entry.get("post"), LAST_EDIT_ERR or "unknown"))
        self.touched.clear()
        if self.ctrl_id:
            try:
                await self.bot.edit_message_text(ADMIN_ID, self.ctrl_id,
                                                  "⛔ Cancel ho gaya." if self.cancelled else "✅ Done.",
                                                  reply_markup=None)   # Pause/Cancel buttons hata do, warna agle job pe bhi dikhte rahenge
            except Exception:
                pass
            self.ctrl_id = None

    async def rollback(self):
        """Upload fail/cancel ho gaya aur post me koi quality nahi hai -> khali post delete."""
        k, self.created = self.created, None
        entry = U()["eps"].get(k) if k else None
        if entry and entry.get("post") and not entry["links"]:
            try:
                await self.bot.delete_messages(OUTPUT_CHANNEL, [x for x in (entry["post"], entry.get("header")) if x])
            except Exception as e:
                print("[UPLOADER] rollback delete failed:", repr(e))
            entry["post"] = None
            entry["header"] = None
            entry["frame_thumb"] = False
            db.dirty = True


# ───────────────── main flow ─────────────────
QUEUE = None
ACTIVE = None   # current Tracker — single worker hai, isliye ek waqt me ek hi job active hoti hai


async def notify(bot, text):
    try:
        await bot.send_message(ADMIN_ID, text, disable_web_page_preview=True)
    except Exception as e:
        print("[UPLOADER] notify failed:", repr(e))


# ───────────────── fast transfer ─────────────────
USER = None      # string-account client (pyrogram)
XFER_OK = False  # True = ye account storage channel me admin hai, fast-transfer kar sakta hai
TG_CLIENT = None # Telethon client (optional) — set ho to transfer isi se, sabse pehle try hota hai


def patch_upload_workers():
    """Pyrogram 2.0.106 ka save_file 4 parallel workers se upload karta hai (hard-coded). Usi function ki asli
    source me sirf ye number badal ke (UL_WORKERS) Client.save_file replace karte hain; kuch na mile to skip."""
    try:
        from pyrogram.methods.advanced import save_file as sf
        src = textwrap.dedent(inspect.getsource(sf.SaveFile.save_file))
        old = "workers_count = 4 if is_big else 1"
        if old not in src:
            print("[UPLOADER] upload patch skip: pyrogram source badla hua hai")
            return
        ns = dict(vars(sf))
        exec(compile(src.replace(old, "workers_count = %d if is_big else 1" % UL_WORKERS), "<fast_save_file>", "exec"), ns)
        Client.save_file = ns["save_file"]
        print("[UPLOADER] upload workers: 4 ->", UL_WORKERS)
    except Exception as e:
        print("[UPLOADER] upload patch skip:", repr(e))


patch_upload_workers()


async def _windowed_write(fp, fetch, total, size, par, progress):
    """Chunks ko order me likhta hai, par ek saath `par` requests udaan me rakhta hai (bounded memory:
    pause/cancel par naye requests nahi nikalte). Return bytes written."""
    window = collections.deque()
    nxt = got = 0
    try:
        for _ in range(total):
            while nxt < total and len(window) < par:
                window.append(asyncio.create_task(fetch(nxt)))
                nxt += 1
            data = await window.popleft()
            fp.write(data)
            got += len(data)
            if progress:
                await progress(min(got, size), size)
        return got
    finally:
        for t in window:
            t.cancel()
        await asyncio.gather(*window, return_exceptions=True)


async def fast_download(client, media, dest, progress=None, par=None):
    """Pyrogram ka get_file ek-ek 1MB chunk serial mangta hai (speed = 1MB / ping). Yahan wahi GetFile requests
    parallel bheji jati hain. Cancel par None, fail par Exception (caller default download par fallback karta hai)."""
    par = par or DL_PARALLEL
    fid = FileId.decode(media.file_id)
    size = int(getattr(media, "file_size", 0) or 0)
    if size <= 0:
        raise RuntimeError("file size unknown")
    location = raw.types.InputDocumentFileLocation(id=fid.media_id, access_hash=fid.access_hash,
                                                   file_reference=fid.file_reference, thumb_size=fid.thumbnail_size)
    test_mode = await client.storage.test_mode()
    home_dc = await client.storage.dc_id()
    session = Session(client, fid.dc_id,
                      await Auth(client, fid.dc_id, test_mode).create() if fid.dc_id != home_dc
                      else await client.storage.auth_key(),
                      test_mode, is_media=True)
    chunk = 1024 * 1024

    async def fetch(i):
        r = await session.invoke(raw.functions.upload.GetFile(location=location, offset=i * chunk, limit=chunk),
                                 sleep_threshold=30)
        if not isinstance(r, raw.types.upload.File):
            raise RuntimeError("CDN redirect — fast path nahi")
        return r.bytes

    started = False
    try:
        await session.start()
        started = True
        if fid.dc_id != home_dc:
            exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=fid.dc_id))
            await session.invoke(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        with open(dest, "wb") as fp:
            got = await _windowed_write(fp, fetch, math.ceil(size / chunk), size, par, progress)
        if got != size:
            raise RuntimeError("size mismatch %d/%d" % (got, size))
        return dest
    except StopTransmission:
        if os.path.exists(dest):
            os.remove(dest)
        return None
    finally:
        if started:
            try:
                await session.stop()
            except Exception:
                pass


async def leech_retry(fn, *args, **kwargs):
    """KPSML-X leech jaisa retry: FloodWait par Telegram ka bataya time ruk kar, network/server
    error par 4-8 sec ruk kar, max 3 koshish. Baaki error turant upar jata hai."""
    for attempt in range(1, 4):
        try:
            return await fn(*args, **kwargs)
        except FloodWait as e:
            if attempt == 3:
                raise
            print("[LEECH] FloodWait %ss, ruk raha hoon" % e.value)
            await asyncio.sleep(e.value + 1)
        except (OSError, asyncio.TimeoutError, InternalServerError) as e:
            if attempt == 3:
                raise
            print("[LEECH] retry %d/3: %r" % (attempt, e))
            await asyncio.sleep(4 * attempt)


async def fetch_file(bot, xfer, msg, dest, progress, tr):
    """Admin ne jo file bot ko DM me bheji use download karo. Telethon configured ho to pehle wahi try hota
    hai (parallel + CDN-safe, library ka apna); fail/cancel ho to neeche wala purana (pyrogram) tareeka chalta hai. xfer = string account ho to: bot pehle usse storage
    channel me server-side copy karta hai (koi upload nahi, turant), string account wahan se download karta hai,
    phir temp copy delete. fast_download fail ho (CDN-redirect wali files pe aisa hota hai — bade/kuch files
    alag datacenter se CDN ke zariye aati hain, jinka parallel-chunk tarika is code me nahi bana hai) to pyrogram
    ke apne (sahi, par ek-chunk-ek-waqt) tareeke se download, aur isi wajah se speed bahut kam (~0.1-0.5 MB/s)
    reh sakti hai — AUTO_SPEED_SWITCH ispe bot pe switch kar deta hai."""
    if TG_CLIENT is not None:
        tr.speed_switch_active = True
        try:
            result = await telethon_download(bot, msg, dest, progress)
            if result is not None or tr.cancelled:
                return result   # mil gaya, ya admin ne sach me Cancel dabaya — dono me aage kuch mat karo
            if tr.switch_requested:
                await notify(bot, "🐢 Download speed %.1f MB/s se kam lagatar aayi — doosre tareeke se switch kar raha hoon "
                                  "(poora download dobara shuru hoga)." % MIN_SPEED_MBS)
            # switch_requested True ho ya None kisi aur wajah se mila ho — dono me neeche purane tareeke se try karo
        except Exception as e:
            print("[UPLOADER] telethon download fail -> purana tareeka:", repr(e))
            await notify(bot, "⚠️ Telethon download fail (%s) — doosre tareeke se try kar raha hoon." % e)
        tr.switch_requested = False
        tr.slow_hits = 0

    src_client, src_media, target, tmp = bot, (msg.video or msg.document), msg, None
    try:
        if xfer is not bot:
            try:
                tmp = await bot.copy_message(db.sid, msg.chat.id, msg.id)
                um = await xfer.get_messages(db.sid, tmp.id)
                src_client, src_media, target = xfer, (um.video or um.document), um
            except Exception as e:
                print("[UPLOADER] string-account download setup fail, bot se kar raha hoon:", repr(e))

        result = None
        try:
            result = await leech_retry(fast_download, src_client, src_media, dest, progress)
        except Exception as e:
            print("[UPLOADER] fast download fail -> pyrogram default (slow):", repr(e))
            if src_client is not bot:
                await notify(bot, "🐌 Fast download nahi chala (%s) — dheeme (par sahi) tareeke se download kar raha hoon." % e)
            result = await src_client.download_media(target, file_name=dest, progress=progress)

        if result is None and tr.switch_requested and not tr.cancelled and xfer is not bot:
            tr.switch_requested = False
            tr.slow_hits = 0
            tr.speed_switch_active = False
            await notify(bot, "🐢 Download speed %.1f MB/s se kam lagatar aayi — bot account se switch kar raha hoon "
                              "(poora download dobara shuru hoga)." % MIN_SPEED_MBS)
            result = await bot.download_media(msg, file_name=dest, progress=progress)
        return result
    finally:
        if tmp is not None:
            try:
                await bot.delete_messages(db.sid, tmp.id)
            except Exception as e:
                print("[UPLOADER] temp copy delete fail:", repr(e))


async def start_telethon(bot):
    """Telethon ka apna download/upload engine pyrogram se alag hai — bade/CDN-redirected files bhi
    (jinpe hamara custom fast_download fail ho jata hai) parallel-chunks me sahi se handle karta hai.
    SESSION_STRING (pyrogram) se bilkul alag format hai, isliye TELETHON_SESSION naya variable chahiye."""
    global TG_CLIENT
    if not TELETHON_SESSION:
        print("[UPLOADER] TELETHON_SESSION nahi hai — Telethon fast-path off.")
        return
    try:
        tg = TgClient(StringSession(TELETHON_SESSION), API_ID, API_HASH)
        await tg.connect()
        if not await tg.is_user_authorized():
            print("[UPLOADER] Telethon session authorized nahi hai.")
            return await notify(bot, "⚠️ TELETHON_SESSION authorized/valid nahi hai — Telethon fast-path off, purana tareeka chalega.")
        async for _ in tg.iter_dialogs():   # peers warm-up, pyrogram wale get_dialogs() jaisa hi
            pass
    except Exception as e:
        print("[UPLOADER] Telethon start fail:", repr(e))
        return await notify(bot, "⚠️ Telethon start nahi hua (%s) — purana tareeka chalega." % e)
    TG_CLIENT = tg
    await notify(bot, "🚀 Telethon fast-path ready — ab download/upload isi se (parallel + CDN-safe).")


async def telethon_download(bot, msg, dest, progress):
    """Bot pehle storage channel me server-side copy karta hai (turant, koi upload nahi), Telethon wahan se
    download karta hai, phir temp copy delete. StopTransmission (cancel/speed-switch) None se return hota hai,
    jaisa pyrogram ka convention hai — baaki code ko dono libraries ek jaisi dikhti hain."""
    tmp = await bot.copy_message(db.sid, msg.chat.id, msg.id)
    try:
        entity = await TG_CLIENT.get_entity(db.sid)
        tmsg = await TG_CLIENT.get_messages(entity, ids=tmp.id)
        if tmsg is None or not tmsg.media:
            raise RuntimeError("telethon ko storage channel me copy nahi mili")
        try:
            return await TG_CLIENT.download_media(tmsg, file=dest, progress_callback=progress)
        except StopTransmission:
            return None
    finally:
        try:
            await bot.delete_messages(db.sid, tmp.id)
        except Exception as e:
            print("[UPLOADER] telethon temp copy delete fail:", repr(e))


async def telethon_upload(chat_id, file_path, name, caption, thumb, duration, w, h, progress):
    attrs = [DocumentAttributeVideo(duration=duration, w=w, h=h, supports_streaming=True),
             DocumentAttributeFilename(file_name=name)]
    try:
        return await TG_CLIENT.send_file(chat_id, file_path, caption=caption, thumb=thumb, attributes=attrs,
                                         supports_streaming=True, progress_callback=progress)
    except StopTransmission:
        return None


async def resolve_source_from_invite(user, bot):
    """SOURCE_INVITE (join link) se channel ID khud nikalta hai; member nahi hai to khud join bhi kar leta hai."""
    global SOURCE_CHANNEL
    if not SOURCE_INVITE:
        return
    chat = None
    try:
        chat = await user.get_chat(SOURCE_INVITE)
    except Exception as e:
        print("[UPLOADER] invite get_chat:", repr(e))
    if chat is None or not hasattr(chat, "id"):
        try:
            chat = await user.join_chat(SOURCE_INVITE)
        except Exception as e:
            print("[UPLOADER] invite join failed:", repr(e))
            await notify(bot, "❌ SOURCE_INVITE se channel join/resolve nahi hua: %s" % e)
            return
    SOURCE_CHANNEL = chat.id
    print("[UPLOADER] SOURCE_INVITE se source mila:", chat.title, chat.id)


async def start_user(bot):
    """String account (optional) — do alag kaam, dono independent:
    1) fast transfer (storage channel me admin chahiye)
    2) source channel watch (sirf member hona kaafi hai) — event-driven, MTProto push se turant pata chalta hai,
       "har second check" jaisi koi poll loop nahi chalani padti aur na hi kisi waqt tak limited hai."""
    global USER, XFER_OK
    if not SESSION_STRING:
        print("[UPLOADER] SESSION_STRING nahi hai — channel-watch aur fast-transfer dono off, sirf /todaynaruto (manual DM) chalega.")
        return
    try:
        user = Client("uploader_user", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING, in_memory=True)
        await user.start()
        async for _ in user.get_dialogs():
            pass
    except Exception as e:
        print("[UPLOADER] string account start fail:", repr(e))
        return await notify(bot, "⚠️ String account start nahi hua (%s) — sirf /todaynaruto (manual) chalega." % e)
    USER = user

    if TRANSFER_MODE == "user":
        try:
            me = await user.get_chat_member(db.sid, "me")
            XFER_OK = me.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
        except Exception as e:
            print("[UPLOADER] storage-admin check fail:", repr(e))
        if not XFER_OK:
            await notify(bot, "⚠️ String account storage channel me admin nahi hai — transfer bot se hoga (slow). "
                              "Account ko storage channel me admin bana do.")

    await resolve_source_from_invite(user, bot)
    if SOURCE_CHANNEL:
        try:
            chat = await user.get_chat(SOURCE_CHANNEL)
            src_f = filters.create(lambda _, __, m: bool(m.chat) and m.chat.id == SOURCE_CHANNEL) & (filters.video | filters.document)

            async def on_channel_file(_, m):
                print("[UPLOADER] source channel se file: id=%s on=%s" % (m.id, U()["on"]))
                if U()["on"] and QUEUE is not None:
                    QUEUE.put_nowait(m)

            user.add_handler(MessageHandler(on_channel_file, src_f))
            await notify(bot, "👀 Source channel watch ON: <b>%s</b> — ab yahan aane wala har episode turant khud queue hoga "
                              "(24x7, koi time-window nahi)." % chat.title)
        except Exception as e:
            print("[UPLOADER] source watch setup fail:", repr(e))
            await notify(bot, "⚠️ Source channel watch set nahi hua: %s\n(string account us channel ka member hai? ID/invite sahi hai?)\n"
                              "Filhal sirf /todaynaruto (manual) se chalega." % e)

    bits = []
    if XFER_OK:
        bits.append("transfer 🚀 (dl %d / ul %d)" % (DL_PARALLEL, UL_WORKERS))
    if SOURCE_CHANNEL:
        bits.append("channel-watch 👀")
    if bits:
        await notify(bot, "✅ String account ready: " + ", ".join(bits))


async def process(bot, user, msg):
    global ACTIVE
    cfg = U()
    media = msg.video or msg.document
    if media is None:
        return
    fname = getattr(media, "file_name", None) or ""
    if msg.document:
        mime = msg.document.mime_type or ""
        if not (mime.startswith("video/") or fname.lower().endswith((".mp4", ".mkv"))):
            return
    if media.file_unique_id in cfg["seen"]:
        print("[UPLOADER] skip (seen): msg", msg.id, fname)
        return await notify(bot, "ℹ️ Ye file pehle process ho chuki hai (seen list), skip kiya: %s\n"
                                  "Dobara process karna ho to /clearseen chalao." % (fname[:80] or msg.id))

    src_text = msg.caption if (msg.caption and fname and fname in msg.caption) else " ".join(x for x in (msg.caption, fname) if x)
    info = parse_source(src_text)
    pre_key = pre_resolve(info)

    tr = Tracker(bot)
    ACTIVE = tr
    h0 = getattr(media, "height", 0) or 0
    if h0:
        tr.quality = q_from_size(h0, getattr(media, "width", 0) or 0)
    # NOTE: pehle yahan "quality already post me hai to download hi mat karo" wala early-skip tha.
    # hata diya — ab agar koi episode dobara upload ho (fixed/updated re-upload), usko REPLACE karna hai,
    # ignore nahi. Final decision (naya vs update) precise key+quality resolve hone ke baad niche hoti hai.
    if pre_key and cfg["eps"].get(pre_key):
        await ensure_post_valid(bot, cfg["eps"][pre_key], pre_key)
    tr.key = pre_key

    work = os.path.join(WORK, str(msg.id))
    os.makedirs(work, exist_ok=True)
    try:
        await tr.start_ctrl(src_text[:80] or fname or "video")   # admin DM control panel — pehle hi tick se live
        tr.speed_switch_active = (user is not bot)
        path = await fetch_file(bot, user, msg, os.path.join(work, "src_" + (fname or "video.mp4")), tr.on_download, tr)
        if path is None:
            if tr.cancelled:
                await notify(bot, "⛔ Cancel kiya gaya (download stage): %s" % (src_text[:80] or "video"))
            else:
                # switch ke baad bhi None aaya — iska matlab bot-account se bhi download nahi hua (admin cancel nahi tha)
                await notify(bot, "❓ Download stop ho gaya, par admin ne Cancel nahi dabaya tha (bot-account se retry bhi "
                                  "kuch wajah se ruk gaya): %s" % (src_text[:80] or "video"))
            return await tr.rollback()
        p = await asyncio.to_thread(probe, path)
        quality = q_from_size(p["h"], p["w"])      # asli quality file ki resolution se, naam me kuch bhi likha ho
        tr.quality = quality
        if p["dur"] and p["dur"] < MIN_EP_SECONDS:
            return await notify(bot, "ℹ️ Video chhota hai (%s), episode nahi lagta, skip kiya." % fmt_time(p["dur"]))
        if not p["audio"]:
            return await notify(bot, "🔇 %s me audio hai hi nahi, skip kiya." % (src_text[:60] or "Video"))
        if await asyncio.to_thread(is_silent, path, p["dur"]):
            return await notify(bot, "🔇 %s %s mute/silent hai, skip kiya. Source se fixed aayega to utha lunga." % (src_text[:60], quality))

        # ── episode pehchaan: trace.moe (beech ka scene), nahi to naam se ──
        t_ep, sim, terr = await trace_episode(path, p["dur"], work)
        if t_ep:
            key = str(t_ep)
            await notify(bot, "🔎 trace.moe: Episode %s (%d%% match)" % (key, round(sim * 100)))
            if pre_key and pre_key != key:
                await notify(bot, "⚠️ Naam se Episode %s lag raha tha par trace.moe Episode %s bol raha hai. trace.moe ka use kiya." % (pre_key, key))
        else:
            key = pre_key
            if terr:
                await notify(bot, "⚠️ %s%s" % (terr, (" → naam se kaam chala raha hoon (Episode %s)" % key) if key else ""))
        if key is None:
            return await notify(bot, "⚠️ Episode pehchana nahi gaya, skip kiya:\n%s" % (src_text[:200] or "(no caption)"))

        entry = cfg["eps"].get(key)
        if entry is None:
            set_entry({"title": info["title"], "season": info["season"], "abs": int(key), "paren": info["paren"]})
            entry = cfg["eps"][key]
        else:
            if not entry.get("season") and info["season"]:
                entry["season"] = info["season"]
            if not entry.get("paren") and info["paren"]:
                entry["paren"] = info["paren"]
            if info["season"] and info["paren"]:
                cfg["alias"].setdefault("s%de%d" % (info["season"], info["paren"]), key)
            db.dirty = True
        if t_ep:   # trace.moe ka pura match-data database.json me store — kabhi bhi review kar sako
            entry["trace"] = {"episode": t_ep, "similarity": round(sim, 4), "matched_at": int(time.time())}
            db.dirty = True
        await ensure_post_valid(bot, entry, key)
        tr.key = key
        old_link = entry["links"].get(quality)   # agar ye quality pehle se post me hai -> ye ek UPDATE/re-upload hai
        is_update = old_link is not None

        # ── rename (thumb wale naam ka template) ──
        vals = vals_for(entry, key, quality)
        tpl = entry.get("tpl") or cfg.get("rename") or DEFAULT_RENAME
        ext = os.path.splitext(fname)[1].lower() or ".mp4"
        base = safe_name(render(tpl, vals))
        final = os.path.join(work, base + ext)
        if ext == ".mkv":
            mp4 = os.path.join(work, base + ".mp4")
            if await asyncio.to_thread(to_mp4, path, mp4):
                final, ext = mp4, ".mp4"
                os.remove(path)
            else:
                os.replace(path, final)
        else:
            os.replace(path, final)
        name = base + ext

        # ── thumbnail: database (storage channel) se, nahi to video ka frame, nahi to local banner ──
        # teen tier hai taaki pehli verified quality par post COMPULSORY bane — kabhi raise/skip nahi hota
        thumb_jpg = os.path.join(work, "thumb.jpg")
        use_thumb = False
        if entry.get("thumb"):
            try:
                raw = os.path.join(work, "thumb_raw.jpg")
                await bot.download_media(entry["thumb"], file_name=raw)
                await asyncio.to_thread(_make_thumb, raw, thumb_jpg)
                use_thumb = True
            except Exception as e:
                print("[UPLOADER] db thumb failed:", repr(e))
        frame_jpg = None
        placeholder = False
        if not use_thumb:
            frame_jpg = os.path.join(work, "frame.jpg")
            if await asyncio.to_thread(grab_frame, final, frame_jpg, p["dur"]):
                await asyncio.to_thread(_make_thumb, frame_jpg, thumb_jpg)
            else:
                frame_jpg = os.path.join(work, "placeholder.jpg")
                await asyncio.to_thread(make_placeholder, frame_jpg, entry.get("title"), key)
                placeholder = True
            await notify(bot, "⚠️ Episode %s ka thumbnail database me nahi hai, %s laga raha hoon. "
                              "/addautothumb se thumb daloge to post ki photo apne aap badal jayegi."
                              % (key, "banner (placeholder)" if placeholder else "video ka frame"))

        # ── output post: pehli verified quality par naya post COMPULSORY banta hai (progress ke saath) ──
        had_post = bool(entry.get("post"))
        if not had_post:
            photo = entry["thumb"] if use_thumb else frame_jpg   # yahan photo kabhi None nahi hota
            hdr = None
            try:   # post se pehle "Episode 406 -" (bold) wala message
                hdr = await bot.send_message(OUTPUT_CHANNEL, EP_HEADER_TPL.replace("{ep}", str(key)))
            except Exception as e:
                print("[UPLOADER] header msg fail:", repr(e))
            post = await bot.send_photo(OUTPUT_CHANNEL, photo,
                                        caption=post_text(entry, key, status_line(quality, 50, tr.start, "upload", 0.0)),
                                        reply_markup=post_markup(entry))
            entry["post"] = post.id
            entry["post_chat"] = OUTPUT_CHANNEL
            entry["header"] = hdr.id if hdr else None
            entry["frame_thumb"] = not use_thumb
            tr.created = key
            tr.touched.add(key)
            db.dirty = True

        # ── storage me upload (isi se genlink banta hai) ──
        await notify(bot, "⬆️ Upload: %s" % name)
        cap_file = render(cfg.get("caption") or DEFAULT_CAPTION, vals_for(entry, key, quality, quality))
        up_thumb = thumb_jpg if (use_thumb and os.path.exists(thumb_jpg)) else None   # admin-thumb nahi to FILE ka thumb skip; POST photo alag hai aur hamesha banti hai
        up_kwargs = dict(caption=cap_file, file_name=name, thumb=up_thumb,
                         duration=int(p["dur"]), width=p["w"], height=p["h"], supports_streaming=True,
                         progress=tr.on_upload)
        tr.slow_hits = 0
        sent = None
        if TG_CLIENT is not None:
            tr.speed_switch_active = True
            if tr.switch_requested:   # pichhle leg (download) ka switch yahan carry na ho
                await notify(bot, "🐢 Upload speed %.1f MB/s se kam lagatar aayi — doosre tareeke se switch kar raha hoon "
                                  "(poora upload dobara shuru hoga)." % MIN_SPEED_MBS)
            try:
                sent = await telethon_upload(db.sid, final, name, cap_file, up_thumb, int(p["dur"]), p["w"], p["h"], tr.on_upload)
            except Exception as e:
                print("[UPLOADER] telethon upload fail -> purana tareeka:", repr(e))
                await notify(bot, "⚠️ Telethon upload fail (%s) — doosre tareeke se try kar raha hoon." % e)
            tr.switch_requested = False   # is leg ka faisla ho chuka (telethon se mila ya nahi), carry-over band
            tr.slow_hits = 0

        if sent is None and not tr.cancelled:
            tr.speed_switch_active = (user is not bot)
            try:
                sent = await leech_retry(user.send_video, db.sid, final, **up_kwargs)
            except Exception as e:
                if user is bot:
                    raise
                print("[UPLOADER] string account upload fail, bot se retry:", repr(e))
                await notify(bot, "⚠️ String account se upload fail (%s) — bot se kar raha hoon." % e)
                sent = await leech_retry(bot.send_video, db.sid, final, **up_kwargs)

        if sent is None and tr.switch_requested and not tr.cancelled and user is not bot:
            tr.switch_requested = False
            tr.slow_hits = 0
            tr.speed_switch_active = False
            await notify(bot, "🐢 Upload speed %.1f MB/s se kam lagatar aayi — bot account se switch kar raha hoon "
                              "(poora upload dobara shuru hoga)." % MIN_SPEED_MBS)
            sent = await leech_retry(bot.send_video, db.sid, final, **up_kwargs)

        if sent is None:
            if tr.cancelled:
                await notify(bot, "⛔ Cancel kiya gaya (upload stage): %s" % name)
            else:
                await notify(bot, "❓ Upload stop ho gaya, par admin ne Cancel nahi dabaya tha (bot-account se retry bhi "
                                  "kuch wajah se ruk gaya — shayad server se Telegram tak ki speed hi bahut kam hai, "
                                  "dono account iससे affect honge): %s" % name)
            return await tr.rollback()

        old_token = old_link.get("token") if isinstance(old_link, dict) else None
        if is_update and old_token and old_token in db.data["links"]:
            # UPDATE: same token/URL reuse — button/link bilkul nahi badalta, sirf peeche ka content badalta hai
            old_ids = db.data["links"][old_token].get("ids") or []
            db.data["links"][old_token]["ids"] = [sent.id]
            db.data["links"][old_token]["time"] = int(time.time())
            token = old_token
            if old_ids:   # purani (ab-stale) file storage channel se hata do
                try:
                    await bot.delete_messages(db.sid, old_ids)
                except Exception as e:
                    print("[UPLOADER] old file cleanup failed:", repr(e))
        else:
            token = new_token()
            db.data["links"][token] = {"ids": [sent.id], "secure": False, "timer": LINK_TIMER_MIN * 60, "time": int(time.time())}

        # sirf URL nahi — size/duration/resolution/naam/time sab database.json me store, baad me kabhi bhi kaam aa sakta hai
        entry["links"][quality] = {
            "url": "https://t.me/%s?start=%s" % (bot.me.username, token),
            "token": token,
            "size": getattr(getattr(sent, "video", None), "file_size", None) or os.path.getsize(final),
            "duration": int(p["dur"]),
            "width": p["w"],
            "height": p["h"],
            "name": name,
            "uploaded_at": int(time.time()),
        }
        cfg["seen"] = (cfg["seen"] + [media.file_unique_id])[-500:]
        tr.created = None
        tr.touched.add(key)
        db.dirty = True
        await db.save(bot)

        if is_update and entry.get("thumb") and entry.get("post"):   # episode update -> thumbnail database se dobara fresh laga do
            try:
                await bot.edit_message_media(OUTPUT_CHANNEL, entry["post"],
                                             InputMediaPhoto(entry["thumb"], caption=post_text(entry, key)),
                                             reply_markup=post_markup(entry))
                entry["frame_thumb"] = False
                db.dirty = True
            except Exception as e:
                if "MESSAGE_NOT_MODIFIED" not in str(e).upper():
                    print("[UPLOADER] update thumb refresh failed:", repr(e))

        await tr.clear()     # progress line hat gayi, button lag gaya
        if is_update:
            await notify(bot, "🔄 Episode %s %s UPDATE ho gaya (re-upload tha) — link same hai, content replace ho gaya." % (key, quality))
        else:
            if had_post:
                await notify(bot, "➕ Episode %s %s ka link pehle wale post me jod diya. Ab qualities: %s" %
                             (key, quality, ", ".join(qlabel(q) for q in sorted(entry["links"], key=lambda q: int(q[:-1])))))
            else:
                await notify(bot, "✅ Episode %s %s — naya post ban gaya." % (key, quality))
    except Exception:
        await tr.rollback()
        raise
    finally:
        await tr.clear()
        shutil.rmtree(work, ignore_errors=True)
        if ACTIVE is tr:
            ACTIVE = None


async def worker(bot, user):
    while True:
        msg = await QUEUE.get()
        try:
            await process(bot, USER if (USER and XFER_OK) else user, msg)
        except Exception as e:
            print("[UPLOADER] error:", repr(e))
            await notify(bot, "❌ Auto upload error: %s" % e)
        finally:
            QUEUE.task_done()


def start_uploader(bot):
    """Sirf queue + worker. Download bhi bot khud karta hai (admin ne DM me jo file bheji), userbot nahi."""
    global QUEUE
    if QUEUE is None:
        QUEUE = asyncio.Queue()
        asyncio.create_task(worker(bot, bot))
        print("[UPLOADER] manual mode ready — /todaynaruto")


def _is_video_msg(m):
    if m.video:
        return True
    d = m.document
    if not d:
        return False
    return (d.mime_type or "").startswith("video/") or (d.file_name or "").lower().endswith((".mp4", ".mkv"))


@Client.on_message(filters.command("todaynaruto") & filters.private & admin_f)
async def todaynaruto(c, m):
    arg = m.command[1].lower() if len(m.command) > 1 else "on"
    U()["today"] = arg != "off"
    db.dirty = True
    if U()["today"]:
        await m.reply("📥 <b>Today mode ON</b>\nAb episode files (480p/720p/1080p, jo bhi) seedha yahan bhejo — "
                      "ek-ek karke queue hongi, process hoke output channel pe post/links bante jayenge.\n"
                      "Band karne ke liye: /todaynaruto off")
    else:
        await m.reply("⛔ Today mode OFF.")


# group=-1 + stop_propagation: today mode me bheji gayi video ko store-bot ke baaki handlers na chhedein
@Client.on_message(filters.private & admin_f & (filters.video | filters.document), group=-1)
async def today_intake(c, m):
    if not U().get("today") or QUEUE is None or BUSY.get(m.chat.id) or not _is_video_msg(m):
        return
    if not U()["on"]:
        return await m.reply("⛔ Uploader OFF hai (/uploader on).")
    QUEUE.put_nowait(m)
    await m.reply("📥 Queue me add (#%d)" % QUEUE.qsize(), quote=True)
    m.stop_propagation()


# ───────────────── admin commands ─────────────────
async def _ask_text(c, m, help_text):
    r = m.reply_to_message
    if r and r.text:
        return r
    await m.reply(help_text)
    try:
        r = await c.listen(m.chat.id, timeout=300)
    except Exception:
        await m.reply("⏰ Time out ho gaya.")
        return None
    if not r.text or r.text.strip().lower().startswith("/cancel"):
        await m.reply("❌ Cancel ho gaya.")
        return None
    return r


@Client.on_message(filters.command("setcaption") & filters.private & admin_f)
async def setcaption(c, m):
    r = await _ask_text(c, m, CAPTION_HELP)
    if not r:
        return
    U()["caption"] = None if r.text.strip().lower() == "default" else r.text.html
    db.dirty = True
    await m.reply("✅ Caption set ho gaya.")


@Client.on_message(filters.command("setrenameformat") & filters.private & admin_f)
async def setrename(c, m):
    r = await _ask_text(c, m, RENAME_HELP)
    if not r:
        return
    U()["rename"] = None if r.text.strip().lower() == "default" else r.text.strip()
    db.dirty = True
    await m.reply("✅ Rename format set ho gaya.")


@Client.on_message(filters.command("uploader") & filters.private & admin_f)
async def uploader_toggle(c, m):
    cfg = U()
    arg = m.command[1].lower() if len(m.command) > 1 else ""
    if arg in ("on", "off"):
        cfg["on"] = arg == "on"
        db.dirty = True
    if arg == "check":
        lines = ["🔎 <b>Uploader check</b>",
                "Transfer: %s" % ("Telethon 🚀" if TG_CLIENT else ("string account 🚀" if XFER_OK else "bot")),
                "Source watch: %s" % ("ON 👀 (%s)" % SOURCE_CHANNEL if SOURCE_CHANNEL else "OFF (SOURCE_CHANNEL/SOURCE_INVITE set nahi)")]
        try:
            chat = await c.get_chat(OUTPUT_CHANNEL)
            me = await c.get_chat_member(OUTPUT_CHANNEL, "me")
            lines.append("✅ Output: <b>%s</b> (%s) — bot status: %s" % (chat.title, OUTPUT_CHANNEL, me.status.name))
        except Exception as e:
            lines.append("❌ Output %s bot se nahi khul raha: %s" % (OUTPUT_CHANNEL, e))
        return await m.reply("\n".join(lines))
    await m.reply("🤖 Auto uploader: %s | Today mode: %s\nOutput: %s\nEpisodes saved: %d | seen files: %d | queue: %d\n\n"
                  "/todaynaruto (on) | /todaynaruto off\n/uploader on | off | check\n/clearseen\n/resetposts yes" %
                  ("ON ✅" if cfg["on"] else "OFF ⛔", "ON 📥" if cfg.get("today") else "OFF",
                   OUTPUT_CHANNEL, len(cfg["eps"]), len(cfg["seen"]), QUEUE.qsize() if QUEUE else 0))


async def _reset_posts_and_seen():
    """Har episode ka post-id/quality-links bhula do (thumb, naam-template, title, season, alias safe rehte hain)
    + seen-list saaf. Storage ki files delete nahi hoti. Return: kitne episodes reset hue."""
    n = 0
    for e in U()["eps"].values():
        e["post"] = None
        e["header"] = None
        e.pop("post_chat", None)
        e["links"] = {}
        e["frame_thumb"] = False
        e.pop("trace", None)
        n += 1
    U()["seen"] = []
    db.dirty = True
    return n


@Client.on_message(filters.command("clearseen") & filters.private & admin_f)
async def clearseen(c, m):
    """NOTE: ab ye sirf seen-list clear nahi karta — har episode ke post-id/quality-links bhi reset karta hai
    (purana /resetposts wala kaam bhi), taaki stale post kabhi edit na ho. Thumb/naam-template/alias safe rehte hain."""
    n = await _reset_posts_and_seen()
    await db.save(c)
    await m.reply("🧹 Seen-list saaf + %d episodes ke post/links reset. Sab files dobara process hongi, "
                 "naye post banenge." % n)


@Client.on_message(filters.command("resetposts") & filters.private & admin_f)
async def resetposts(c, m):
    """/clearseen jaisa hi (alias) — purana naam abhi bhi kaam kare isliye rakha hai."""
    if len(m.command) < 2 or m.command[1].lower() != "yes":
        return await m.reply("⚠️ Ye har episode ke purane post-id aur quality-links bhula dega (thumb/template/alias nahi).\n"
                             "(/clearseen bhi ab yahi karta hai, bina confirm ke.) Pakka ho to: /resetposts yes")
    n = await _reset_posts_and_seen()
    await db.save(c)
    await m.reply("✅ %d episodes ke post/links reset + seen list saaf." % n)


@Client.on_message(filters.command("addautothumb") & filters.private & admin_f)
async def addautothumb(c, m):
    BUSY[m.chat.id] = time.time() + 600     # is dauran bheji photo "personal thumbnail" na ban jaye
    await m.reply(
        "🖼 Episode ka thumbnail (banner) photo bhejo.\n"
        "Phir us <b>photo ke reply</b> me naam likho, jaise:\n\n"
        "<code>Naruto Shippuden Season 19 Episode 395(02) [{Quality}] [@SenpaiAnimess]</code>\n\n"
        "Bas, us episode ka thumb + naam database me save ho jayega. Ek ke baad dusre episode ke liye dobara /addautothumb.")


@Client.on_message(filters.command("addbulkthumbs") & filters.private & admin_f)
async def bulk_thumbs(c, m):
    await m.reply("🗂 Thumbnails ki ZIP bhejo.\nZip ke andar har image ka naam episode ke naam jaisa ho, e.g.\n"
                  "Naruto Shippuden Season 18 Episode 380(08) [{Quality}] [@SenpaiAnimess].jpg\n\nCancel: /cancel")
    try:
        r = await c.listen(m.chat.id, timeout=300)
    except Exception:
        return await m.reply("⏰ Time out ho gaya.")
    if not r.document or not (r.document.file_name or "").lower().endswith(".zip"):
        return await m.reply("❌ ZIP file chahiye. Dobara /addbulkthumbs do.")
    work = os.path.join(WORK, "bulk_%s" % m.id)
    os.makedirs(work, exist_ok=True)
    st = await m.reply("⏳ Zip download ho rahi hai...")
    ok, bad = 0, []
    try:
        zpath = await c.download_media(r, file_name=os.path.join(work, "t.zip"))
        from PIL import Image
        with zipfile.ZipFile(zpath) as z:
            names = [n for n in z.namelist() if not n.endswith("/") and "__MACOSX" not in n
                     and n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
            for n in names:
                stem = os.path.splitext(os.path.basename(n))[0]
                info = parse_info(stem)
                if info["abs"] is None:
                    bad.append(stem)
                    continue
                try:
                    jpg = os.path.join(work, "i.jpg")
                    im = Image.open(z.open(n)).convert("RGB")
                    im.thumbnail((1280, 1280))
                    im.save(jpg, "JPEG", quality=90)
                    sent = await safe(c.send_photo, db.sid, jpg)
                    if not sent:
                        bad.append(stem)
                        continue
                    key = set_entry(info, tpl=fix_tpl(stem), thumb=sent.photo.file_id)
                    await refresh_post_photo(c, key)
                    ok += 1
                except Exception as e:
                    print("[BULK] failed", n, repr(e))
                    bad.append(stem)
        await db.save(c)
        txt = "✅ %d thumbnails save ho gaye." % ok
        if bad:
            txt += "\n\n❌ Ye match nahi hue (naam me 'Episode <number>' hona chahiye):\n" + "\n".join(bad[:20])
        await st.edit_text(txt)
    except Exception as e:
        await st.edit_text("❌ Error: %s" % e)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# single thumbnail: photo bhejo (/addautothumb ke baad ya seedha), phir uske reply me naam likho
@Client.on_message(filters.text & filters.reply & filters.private & admin_f & ~filters.regex(r"^/"), group=2)
async def thumb_name(c, m):
    r = m.reply_to_message
    if not r or not r.photo:
        return
    info = parse_info(m.text)
    if info["abs"] is None:
        return await m.reply("⚠️ Naam me 'Episode <number>' hona chahiye.\nExample: Naruto Shippuden Season 19 Episode 395(02) [{Quality}] [@SenpaiAnimess]")
    # photo ko storage/database channel pe backup kar ke uska file_id use karo — original chat/message
    # delete ho jaye to bhi thumbnail zinda rahe aur post photo isi se refresh/reuse hoti rahe
    sent = await safe(c.send_photo, db.sid, r.photo.file_id)
    if not sent:
        return await m.reply("❌ Thumbnail database/storage channel pe save nahi ho paya, dobara try karo.")
    key = set_entry(info, tpl=fix_tpl(m.text.strip()), thumb=sent.photo.file_id)
    BUSY.pop(m.chat.id, None)
    await db.save(c)
    await m.reply("✅ Episode %s ka thumbnail (database channel pe stored) + naam save ho gaya." % key)
    await refresh_post_photo(c, key)


# ───────── Admin DM control panel: Pause / Resume / Cancel (live job) ─────────
@Client.on_callback_query(filters.regex(r"^ul:(pause|resume|cancel)$") & admin_f)
async def ul_ctrl(c, cq):
    tr = ACTIVE
    if not tr:
        return await cq.answer("Koi active job nahi hai.", show_alert=True)
    action = cq.data.split(":")[1]
    if action == "pause":
        tr.paused.clear()
        await cq.answer("⏸ Paused")
    elif action == "resume":
        tr.paused.set()
        await cq.answer("▶️ Resume")
    else:
        tr.cancelled = True
        tr.paused.set()   # paused tha to pehle unblock karo taaki StopTransmission turant fire ho
        await cq.answer("⛔ Cancel ho raha hai...")
    try:
        await cq.message.edit_reply_markup(ctrl_markup(tr))
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e).upper():
            print("[UPLOADER] ctrl button refresh failed:", repr(e))


# ───────── Auto start (main.py edit nahi): db.load ke baad queue+worker chalu ─────────
_orig_load = db.load


async def _load_then_start(c):
    await _orig_load(c)
    start_uploader(c)
    asyncio.create_task(start_user(c))
    asyncio.create_task(start_telethon(c))


db.load = _load_then_start
