import os, asyncio, sqlite3, tempfile, subprocess, json
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
AUDD_TOKEN = os.getenv("AUDD_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", "tm_play.sqlite3")
MAX_DOWNLOAD = 18 * 1024 * 1024

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
pending_search = {}

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, language TEXT DEFAULT 'fa',
            joined_at TEXT, searches INTEGER DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS history(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            title TEXT, artist TEXT, created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS favorites(
            user_id INTEGER, title TEXT, artist TEXT,
            UNIQUE(user_id,title,artist))""")

def lang(uid):
    with db() as c:
        r = c.execute("SELECT language FROM users WHERE user_id=?", (uid,)).fetchone()
    return r["language"] if r else "fa"

def tr(uid, fa, en):
    return fa if lang(uid) == "fa" else en

def touch(uid):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(user_id,joined_at) VALUES(?,?)",
                  (uid, datetime.now(timezone.utc).isoformat()))

def menu(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr(uid,"🎤 تشخیص آهنگ","🎤 Identify song"), callback_data="identify"),
         InlineKeyboardButton(text=tr(uid,"🔎 جستجو","🔎 Search"), callback_data="search")],
        [InlineKeyboardButton(text=tr(uid,"📝 متن آهنگ","📝 Lyrics"), callback_data="lyrics"),
         InlineKeyboardButton(text=tr(uid,"⭐ علاقه‌مندی‌ها","⭐ Favorites"), callback_data="favorites")],
        [InlineKeyboardButton(text=tr(uid,"🕘 تاریخچه","🕘 History"), callback_data="history"),
         InlineKeyboardButton(text=tr(uid,"👤 پروفایل","👤 Profile"), callback_data="profile")],
        [InlineKeyboardButton(text=tr(uid,"🌐 English / فارسی","🌐 Language"), callback_data="language")]
    ])

def back(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr(uid,"⬅️ منوی اصلی","⬅️ Main menu"), callback_data="home")]
    ])

async def audd_recognize(path: str):
    if not AUDD_TOKEN:
        return None, "AUDD_TOKEN is not configured"
    timeout = aiohttp.ClientTimeout(total=50)
    data = aiohttp.FormData()
    data.add_field("api_token", AUDD_TOKEN)
    data.add_field("return", "apple_music,spotify")
    with open(path, "rb") as f:
        data.add_field("file", f, filename=Path(path).name, content_type="application/octet-stream")
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post("https://api.audd.io/", data=data) as resp:
                payload = await resp.json(content_type=None)
    if payload.get("status") != "success":
        return None, payload.get("error", {}).get("error_message", "Recognition failed")
    return payload.get("result"), None

async def download_telegram_file(message: Message, file_id: str, suffix: str):
    f = await bot.get_file(file_id)
    if f.file_size and f.file_size > MAX_DOWNLOAD:
        raise ValueError("File is too large (maximum 18 MB).")
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    await bot.download_file(f.file_path, destination=path)
    return path

async def send_track_result(message: Message, result):
    if not result:
        await message.answer("متأسفانه آهنگ شناسایی نشد. / I couldn't identify that track.")
        return
    title = result.get("title") or "Unknown title"
    artist = result.get("artist") or "Unknown artist"
    album = result.get("album")
    release = result.get("release_date")
    lines = [f"🎵 <b>{title}</b>", f"🎤 {artist}"]
    if album: lines.append(f"💿 {album}")
    if release: lines.append(f"📅 {release}")
    links = []
    for key, label in [("song_link","Open track"),("spotify","Spotify"),("apple_music","Apple Music")]:
        value = result.get(key)
        if isinstance(value, dict): value = value.get("url")
        if value and str(value).startswith("http"):
            links.append(InlineKeyboardButton(text=label, url=value))
    kb = InlineKeyboardMarkup(inline_keyboard=[links]) if links else None
    await message.answer("\n".join(lines), reply_markup=kb)
    uid = message.from_user.id
    with db() as c:
        c.execute("UPDATE users SET searches=searches+1 WHERE user_id=?", (uid,))
        c.execute("INSERT INTO history(user_id,title,artist,created_at) VALUES(?,?,?,?)",
                  (uid,title,artist,datetime.now(timezone.utc).isoformat()))

async def recognize_message(message: Message, file_id: str, suffix: str, is_video=False):
    status = await message.answer(tr(message.from_user.id, "🔍 دارم آهنگ رو بررسی می‌کنم…", "🔍 Identifying the track…"))
    path = None
    audio_path = None
    try:
        path = await download_telegram_file(message, file_id, suffix)
        if is_video:
            audio_path = path + ".mp3"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", path, "-vn", "-ac", "2", "-ar", "44100",
                "-t", "90", audio_path,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await proc.communicate()
            if proc.returncode != 0 or not os.path.exists(audio_path):
                raise ValueError("Couldn't extract audio from this video.")
        else:
            audio_path = path
        result, error = await audd_recognize(audio_path)
        await status.delete()
        if error:
            await message.answer("سرویس تشخیص پاسخ مناسبی نداد. کمی بعد دوباره امتحان کن.")
        else:
            await send_track_result(message, result)
    except Exception as e:
        await status.edit_text(f"⚠️ {str(e)[:250]}")
    finally:
        for p in (path, audio_path):
            if p and os.path.exists(p):
                try: os.remove(p)
                except OSError: pass

@dp.message(CommandStart())
async def start(message: Message):
    touch(message.from_user.id)
    await message.answer(
        "🎧 <b>TM PLAY</b>\nYour music, one search away.\n\n"
        "یک ویس، فایل صوتی یا ویدیو بفرست تا آهنگش رو شناسایی کنم.\n"
        "Send a voice note, audio file, or video to identify its music.",
        reply_markup=menu(message.from_user.id))

@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer("برای شناسایی، ویس/صوت/ویدیو بفرست. برای جستجو از دکمه Search استفاده کن.")

@dp.message(F.voice)
async def voice_handler(message: Message):
    touch(message.from_user.id)
    await recognize_message(message, message.voice.file_id, ".ogg")

@dp.message(F.audio | F.document)
async def audio_handler(message: Message):
    touch(message.from_user.id)
    obj = message.audio or message.document
    mime = (getattr(obj, "mime_type", "") or "")
    name = getattr(obj, "file_name", "") or ""
    if message.document and not (mime.startswith("audio/") or name.lower().endswith((".mp3",".m4a",".wav",".ogg",".flac"))):
        await message.answer("لطفاً فایل صوتی معتبر بفرست.")
        return
    suffix = Path(name).suffix or ".audio"
    await recognize_message(message, obj.file_id, suffix)

@dp.message(F.video)
async def video_handler(message: Message):
    touch(message.from_user.id)
    await recognize_message(message, message.video.file_id, ".mp4", is_video=True)

@dp.message(F.text)
async def text_handler(message: Message):
    uid = message.from_user.id
    touch(uid)
    query = message.text.strip()
    if query.startswith("/"): return
    mode = pending_search.pop(uid, None)
    if not mode:
        await message.answer("برای جستجو از دکمه Search استفاده کن یا یک ویس/فایل صوتی بفرست.", reply_markup=menu(uid))
        return
    if mode == "lyrics":
        await message.answer("برای جستجوی دقیق متن، نام خواننده و عنوان آهنگ رو با هم بفرست. / Send artist and track title.")
        return
    await music_search(message, query)

async def music_search(message: Message, query: str):
    url = "https://itunes.apple.com/search"
    params = {"term": query, "entity": "song", "limit": 5}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params) as resp:
            data = await resp.json()
    items = data.get("results", [])
    if not items:
        await message.answer("چیزی پیدا نکردم. عبارت دیگه‌ای امتحان کن.")
        return
    uid = message.from_user.id
    rows = []
    for i, item in enumerate(items):
        title = item.get("trackName","Unknown")
        artist = item.get("artistName","Unknown")
        rows.append([InlineKeyboardButton(text=f"🎵 {title} — {artist}"[:60], callback_data=f"pick:{i}")])
    pending_search[uid] = items
    await message.answer("نتایج جستجو / Search results:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@dp.callback_query(F.data.startswith("pick:"))
async def pick_result(call: CallbackQuery):
    items = pending_search.get(call.from_user.id)
    if not isinstance(items, list): 
        await call.answer("Search expired", show_alert=True); return
    try: item = items[int(call.data.split(":")[1])]
    except Exception:
        await call.answer(); return
    title, artist = item.get("trackName","Unknown"), item.get("artistName","Unknown")
    with db() as c:
        c.execute("INSERT INTO history(user_id,title,artist,created_at) VALUES(?,?,?,?)",
                  (call.from_user.id,title,artist,datetime.now(timezone.utc).isoformat()))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Add to favorites", callback_data=f"fav:{title[:50]}|{artist[:50]}")],
        [InlineKeyboardButton(text="▶️ Preview", url=item["previewUrl"])] if item.get("previewUrl") else []
    ])
    await call.message.answer(f"🎵 <b>{title}</b>\n🎤 {artist}\n💿 {item.get('collectionName','')}", reply_markup=kb)
    await call.answer()

@dp.callback_query(F.data.startswith("fav:"))
async def favorite(call: CallbackQuery):
    try:
        title, artist = call.data[4:].split("|",1)
        with db() as c:
            c.execute("INSERT OR IGNORE INTO favorites(user_id,title,artist) VALUES(?,?,?)",
                      (call.from_user.id,title,artist))
        await call.answer("Saved ⭐")
    except Exception:
        await call.answer("Could not save", show_alert=True)

@dp.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    await call.message.answer("🎧 <b>TM PLAY</b>", reply_markup=menu(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "identify")
async def identify(call: CallbackQuery):
    await call.message.answer(tr(call.from_user.id,"یک ویس، فایل صوتی یا ویدیو بفرست.","Send a voice note, audio file, or video."), reply_markup=back(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "search")
async def search(call: CallbackQuery):
    pending_search[call.from_user.id] = "search"
    await call.message.answer(tr(call.from_user.id,"نام آهنگ یا خواننده رو بفرست:","Send a song title or artist name:"))
    await call.answer()

@dp.callback_query(F.data == "lyrics")
async def lyrics(call: CallbackQuery):
    await call.message.answer(tr(call.from_user.id,"جستجوی متن آهنگ در حال توسعه است؛ فعلاً نام آهنگ یا خواننده رو با Search جستجو کن.","Lyrics search is being prepared. Use Search for now."), reply_markup=back(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "favorites")
async def favorites(call: CallbackQuery):
    with db() as c:
        rows = c.execute("SELECT title,artist FROM favorites WHERE user_id=? ORDER BY rowid DESC LIMIT 20",(call.from_user.id,)).fetchall()
    text = "\n".join(f"⭐ {r['title']} — {r['artist']}" for r in rows) or "هنوز آهنگی ذخیره نکردی."
    await call.message.answer(text, reply_markup=back(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "history")
async def history(call: CallbackQuery):
    with db() as c:
        rows = c.execute("SELECT title,artist FROM history WHERE user_id=? ORDER BY id DESC LIMIT 10",(call.from_user.id,)).fetchall()
    text = "\n".join(f"🎵 {r['title']} — {r['artist']}" for r in rows) or "تاریخچه خالی است."
    await call.message.answer(text, reply_markup=back(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    with db() as c:
        row = c.execute("SELECT searches,joined_at FROM users WHERE user_id=?",(call.from_user.id,)).fetchone()
    await call.message.answer(f"👤 User ID: <code>{call.from_user.id}</code>\n🔎 Searches: {row['searches'] if row else 0}", reply_markup=back(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "language")
async def language(call: CallbackQuery):
    new = "en" if lang(call.from_user.id) == "fa" else "fa"
    with db() as c:
        c.execute("UPDATE users SET language=? WHERE user_id=?",(new,call.from_user.id))
    await call.message.answer("Language updated.", reply_markup=menu(call.from_user.id))
    await call.answer()

@dp.message(Command("admin"))
async def admin(message: Message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        searches = c.execute("SELECT COUNT(*) n FROM history").fetchone()["n"]
    await message.answer(f"👑 <b>TM PLAY Admin</b>\nUsers: {users}\nRecognitions/searches: {searches}")

async def main():
    init_db()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
  
