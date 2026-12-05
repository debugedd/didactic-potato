import asyncio
import glob
import html
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import defaultdict
from urllib.parse import urlparse

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ====== НАСТРОЙКИ ======
# В облаке токен берётся из переменной окружения BOT_TOKEN.
# Для запуска на своём компьютере можно вписать токен вместо текста в кавычках.
TOKEN = os.getenv("BOT_TOKEN") or "ВСТАВЬ_ТОКЕН_ОТ_BOTFATHER"
# =======================

MB = 1024 * 1024

# Если задан LOCAL_API_URL — бот работает через собственный сервер Telegram Bot API
# (его запускает start.sh в Docker, когда заданы TELEGRAM_API_ID и TELEGRAM_API_HASH).
# Тогда лимиты намного выше: до 2000 МБ в обе стороны.
LOCAL_API_URL = os.getenv("LOCAL_API_URL")
if LOCAL_API_URL:
    # Ограничить размер отправки можно переменной MAX_FILE_MB (например, 500), чтобы экономить трафик
    MAX_FILE_MB = max(1, min(int(os.getenv("MAX_FILE_MB", "2000")), 2000))
    TG_DOWNLOAD_MB = 2000
else:
    MAX_FILE_MB = 50
    TG_DOWNLOAD_MB = 20

MAX_SIZE = MAX_FILE_MB * MB            # максимум, который бот отправляет в чат
FIT_SIZE = int(MAX_SIZE * 0.95)        # размеры у сайтов приблизительные, оставляем запас
TG_DOWNLOAD_LIMIT = TG_DOWNLOAD_MB * MB  # максимум файла, который бот может принять от пользователя
GIF_MAX_SIZE = 50 * MB                 # GIF делаем не тяжелее 50 МБ
BIG_FILE = 200 * MB                    # такие файлы удаляем сразу после отправки (без кнопок GIF)
URL_RE = re.compile(r"https?://\S+")

CACHE_DIR = "cache"   # временные файлы (видео, фото, GIF)
CACHE_TTL = 60 * 60   # через час файлы из кэша удаляются
PENDING_TTL = 30 * 60  # столько живёт меню выбора качества
MAX_PARALLEL_DOWNLOADS = 3  # сколько скачиваний одновременно (чтобы не перегрузить сервер)
MAX_QUALITY_BUTTONS = 8     # максимум кнопок с качеством

# Среда выполнения JavaScript для YouTube. По умолчанию yt-dlp использует Deno.
# В Alpine-образе мы ставим Node и задаём JS_RUNTIME=node.
JS_RUNTIME = os.getenv("JS_RUNTIME")

# Формат по умолчанию: H.264 до 720p (хорошо играет в Telegram), иначе что есть
DEFAULT_FORMAT = (
    "bv*[vcodec^=avc1][height<=720]+ba[ext=m4a]"
    "/b[ext=mp4][height<=720]"
    "/bv*[height<=720]+ba"
    "/b[height<=720]"
    "/b"
)

GIF_SECONDS = (3, 6, 10)  # варианты длины GIF из видео (с начала)
# (длинная сторона в пикселях, кадров в секунду) — если GIF слишком тяжёлая, пробуем следующий вариант
GIF_PRESETS = ((640, 15), (480, 12), (400, 10), (320, 10))
SLIDE_PRESETS = ((640, 10), (480, 10), (400, 8), (320, 8))
PHOTO_LIMIT = 30          # максимум фото в одном слайд-шоу

BOT_DESCRIPTION = (
    "📥 Скачиваю видео из TikTok, YouTube, Instagram, Pinterest и других соцсетей — "
    "просто отправь ссылку.\n\n"
    "🎞 Делаю GIF из видео и фото — файлом, без сжатия Telegram.\n\n"
    "✅ Без регистрации и подписок\n\n"
    "Нажми «Начать» 👇"
)
BOT_SHORT_DESCRIPTION = "Скачиваю видео из TikTok, YouTube, Instagram и не только. Делаю GIF 🎞"

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

download_semaphore = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)

# Фото, которые пользователь прислал для слайд-шоу: user_id -> {"files": [...], "msg": Message}
photo_sessions: dict = {}
user_locks = defaultdict(asyncio.Lock)

# Запросы, ожидающие выбора качества: token -> {"url", "message", "labels", "time", "busy"}
pending: dict = {}


# ---------- Тексты и клавиатуры ----------
def start_text(name: str) -> str:
    return (
        f"👋 <b>Привет, {html.escape(name)}!</b>\n\n"
        "Я скачиваю видео из соцсетей и делаю GIF.\n\n"
        "📥 <b>Скачать видео</b>\n"
        "Отправь ссылку — TikTok, YouTube, Instagram, Pinterest и сотни других сайтов. "
        "Если есть варианты качества, я предложу выбрать.\n\n"
        "🎞 <b>Сделать GIF</b>\n"
        "Из видео (mp4) или из нескольких фото. Отправляю файлом — Telegram его не сжимает.\n\n"
        "Выбери, что нужно, или просто отправь ссылку, видео или фото 👇"
    )


HOW_TEXT = (
    "📖 <b>Как это работает</b>\n\n"
    "📥 <b>Скачать видео</b>\n"
    "Скопируй ссылку на видео в приложении или на сайте и отправь сюда. "
    "Работает с TikTok, YouTube, Instagram, Pinterest и многими другими сайтами.\n\n"
    "🏆 <b>Качество</b>\n"
    "Если у видео несколько вариантов качества, появятся кнопки с размерами. "
    "Самое высокое из тех, что помещаются в лимит, помечено кубком.\n\n"
    "🎞 <b>GIF из видео</b>\n"
    "Отправь мне mp4-файл или нажми «GIF» под скачанным видео.\n\n"
    "🖼 <b>GIF из фото</b>\n"
    "Отправь несколько фото (можно файлами, чтобы сохранить качество) и выбери скорость.\n\n"
    f"<i>Лимиты: файлы от тебя — до {TG_DOWNLOAD_MB} МБ, от меня — до {MAX_FILE_MB} МБ.</i>"
)

EXAMPLE_TEXT = (
    "🔗 <b>Примеры ссылок</b>\n\n"
    "<code>https://vm.tiktok.com/AbCdEf/</code>\n"
    "<code>https://www.youtube.com/watch?v=dQw4w9WgXcQ</code>\n"
    "<code>https://youtube.com/shorts/AbCdEfGhIjK</code>\n"
    "<code>https://www.instagram.com/reel/AbCdEfGhIjK/</code>\n"
    "<code>https://pin.it/AbCdEf</code>\n\n"
    "Подойдёт любая ссылка на видео — просто отправь её мне."
)

MODE_DL_TEXT = (
    "📥 <b>Скачать видео</b>\n\n"
    "Отправь мне ссылку на видео: TikTok, YouTube, Instagram, Pinterest и другие 👇"
)

MODE_GIF_TEXT = (
    "🎞 <b>Сделать GIF</b>\n\n"
    "Отправь мне:\n"
    f"🎬 <b>видео</b> (mp4, до {TG_DOWNLOAD_MB} МБ) — сделаю GIF из первых секунд\n"
    f"🖼 <b>несколько фото</b> (до {PHOTO_LIMIT}) — соберу слайд-шоу\n\n"
    "<i>Фото лучше отправлять как файл — так качество не потеряется.</i>"
)

FFMPEG_TEXT = (
    "⚙️ <b>Для GIF нужен ffmpeg</b>\n"
    "Он не установлен на компьютере, где запущен бот. Установи его и перезапусти бота."
)

TOO_BIG_TEXT = (
    "📦 <b>Файл слишком большой</b>\n"
    f"Бот может принять файлы только до {TG_DOWNLOAD_MB} МБ. Пришли файл поменьше."
)

START_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="📥 Скачать видео", callback_data="mode_dl"),
            InlineKeyboardButton(text="🎞 Сделать GIF", callback_data="mode_gif"),
        ],
        [
            InlineKeyboardButton(text="📖 Как это работает", callback_data="how"),
            InlineKeyboardButton(text="🔗 Примеры ссылок", callback_data="example"),
        ],
    ]
)

MENU_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="📥 Скачать видео", callback_data="mode_dl"),
            InlineKeyboardButton(text="🎞 Сделать GIF", callback_data="mode_gif"),
        ]
    ]
)


def gif_keyboard(video_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"🎞 GIF {s} сек", callback_data=f"gif:{video_id}:{s}")
                for s in GIF_SECONDS
            ]
        ]
    )


def slideshow_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚡ 0.5 сек", callback_data="slide:0.5"),
                InlineKeyboardButton(text="🕐 1 сек", callback_data="slide:1"),
                InlineKeyboardButton(text="🐢 2 сек", callback_data="slide:2"),
            ],
            [InlineKeyboardButton(text="🗑 Сбросить", callback_data="slide_reset")],
        ]
    )


def quality_keyboard(token: str, fitting: list) -> InlineKeyboardMarkup:
    """Кнопки качества: от лучшего к худшему, по две в ряд. Лучший вариант помечен кубком."""
    shown = fitting[:MAX_QUALITY_BUTTONS]
    buttons = []
    for i, opt in enumerate(shown):
        if opt["size"]:
            size_mb = opt["size"] / MB
            size = f"~{size_mb / 1024:.1f} ГБ" if size_mb >= 1024 else f"~{size_mb:.0f} МБ"
        else:
            size = "размер ?"
        prefix = "🏆 " if i == 0 else ""
        buttons.append(
            InlineKeyboardButton(
                text=f"{prefix}{opt['label']} · {size}",
                callback_data=f"q:{token}:{opt['height']}",
            )
        )
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def photos_text(n: int) -> str:
    return (
        f"🖼 <b>Фото: {n}</b>\n\n"
        "Отправь ещё или выбери, сколько секунд показывать каждое фото 👇\n"
        "<i>Нужно минимум 2 фото</i>"
    )


def fmt_duration(seconds) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def friendly_error(err: Exception) -> str:
    text = str(err).lower()
    if "not a bot" in text:
        return (
            "⚠️ <b>Сайт просит подтвердить, что я не бот</b>\n"
            "С серверов такое бывает. Попробуй другое видео или повтори позже."
        )
    if any(w in text for w in ("login", "log in", "sign in", "private", "cookies", "age-restricted")):
        return (
            "🔒 <b>Нужен вход в аккаунт</b>\n"
            "Видео приватное, с ограничением по возрасту или сайт не отдаёт его без авторизации."
        )
    if "unsupported url" in text or "no video" in text:
        return "🤷 <b>Не нашёл видео по этой ссылке</b>\nСайт не поддерживается или на странице нет видео."
    if any(w in text for w in ("unavailable", "removed", "not found", "404", "deleted")):
        return "😕 <b>Видео недоступно</b>\nВозможно, его удалили или ссылка неверная."
    if "larger than" in text or "max-filesize" in text:
        return (
            "📦 <b>Видео слишком большое</b>\n"
            f"Бот отправляет файлы до {MAX_FILE_MB} МБ. Попробуй выбрать качество пониже."
        )
    if "unexpected response" in text or "blocked" in text or "403" in text:
        return "⚠️ <b>Сайт сейчас не отдаёт видео</b>\nПопробуй ещё раз через пару минут."
    return "❌ <b>Не получилось скачать видео</b>\nПроверь ссылку и попробуй ещё раз."


# ---------- Ссылки ----------
def is_public_url(url: str) -> bool:
    """Отсеивает локальные адреса и IP-адреса, чтобы бот не лез во внутреннюю сеть сервера."""
    host = (urlparse(url).hostname or "").lower()
    if not host or "." not in host:
        return False
    if host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


# ---------- Кэш ----------
def new_id() -> str:
    return uuid.uuid4().hex[:12]


def cleanup_cache():
    now = time.time()
    for f in glob.glob(os.path.join(CACHE_DIR, "*")):
        try:
            if now - os.path.getmtime(f) > CACHE_TTL:
                os.remove(f)
        except OSError:
            pass


def cleanup_pending():
    now = time.time()
    for token in [t for t, r in pending.items() if now - r["time"] > PENDING_TTL]:
        pending.pop(token, None)


def find_cached(video_id: str):
    if not re.fullmatch(r"\w+", video_id):
        return None
    for f in glob.glob(os.path.join(CACHE_DIR, f"{video_id}.*")):
        if not f.endswith(".gif"):
            return f
    return None


def remove_files(paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


async def save_media(bot: Bot, media, dest: str):
    """Скачивает файл, который прислал пользователь, в dest."""
    file = await bot.get_file(media.file_id)
    await bot.download_file(file.file_path, destination=dest)
    # Локальный сервер хранит свою копию на диске — удаляем её, чтобы не копились гигабайты
    if LOCAL_API_URL and file.file_path and os.path.isabs(file.file_path):
        remove_files([file.file_path])


# ---------- Варианты качества ----------
def build_options(info: dict) -> list:
    """Из списка форматов делает варианты качества: [{"height", "label", "size"}], от лучшего к худшему.

    size — примерный размер файла (видео + звук) в байтах или None, если сайт его не сообщает.
    """
    formats = info.get("formats") or []

    # Размер лучшей отдельной звуковой дорожки (её нужно добавить к видео без звука)
    audio_size, best_abr = 0, -1
    for f in formats:
        if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none"):
            size = f.get("filesize") or f.get("filesize_approx") or 0
            abr = f.get("abr") or 0
            if size and abr >= best_abr:
                best_abr, audio_size = abr, size

    by_height: dict = {}
    for f in formats:
        height, vcodec = f.get("height"), f.get("vcodec")
        if not height or height < 144 or vcodec in (None, "none"):
            continue

        size = f.get("filesize") or f.get("filesize_approx")
        has_audio = f.get("acodec") not in (None, "none")
        total = None if size is None else size + (0 if has_audio else audio_size)

        width = f.get("width")
        label = f"{min(width, height)}p" if width else f"{height}p"

        # Среди форматов одной высоты предпочитаем H.264, затем с большим битрейтом
        score = (str(vcodec).startswith("avc1"), f.get("tbr") or 0)
        current = by_height.get(height)
        if current is None or score > current["score"]:
            by_height[height] = {"height": height, "label": label, "size": total, "score": score}

    options = sorted(by_height.values(), key=lambda o: o["height"], reverse=True)
    for o in options:
        o.pop("score")
    return options


def fits(option: dict) -> bool:
    return option["size"] is None or option["size"] <= FIT_SIZE


def format_for_height(height):
    if not height:
        return DEFAULT_FORMAT if shutil.which("ffmpeg") else "b[ext=mp4]/b"
    if not shutil.which("ffmpeg"):
        return f"b[height<={height}]/b"
    return (
        f"bv*[height={height}][vcodec^=avc1]+ba[ext=m4a]"
        f"/bv*[height={height}]+ba"
        f"/b[height={height}]"
        f"/b[height<={height}]"
        "/b"
    )


# ---------- Скачивание и GIF ----------
def ydl_base_opts() -> dict:
    opts = {
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "socket_timeout": 20,
        "retries": 3,
    }
    if JS_RUNTIME:
        opts["js_runtimes"] = {JS_RUNTIME: {}}
    if os.path.exists("cookies.txt"):
        opts["cookiefile"] = "cookies.txt"
    return opts


def first_entry(info: dict) -> dict:
    if info and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if entries:
            return entries[0]
    return info


def fetch_info(url: str) -> dict:
    """Получает информацию о видео без скачивания."""
    with yt_dlp.YoutubeDL(ydl_base_opts()) as ydl:
        return first_entry(ydl.extract_info(url, download=False))


def download_video(url: str, video_id: str, height=None):
    os.makedirs(CACHE_DIR, exist_ok=True)
    cleanup_cache()

    opts = ydl_base_opts()
    opts.update(
        {
            "outtmpl": os.path.join(CACHE_DIR, f"{video_id}.%(ext)s"),
            "format": format_for_height(height),
            "merge_output_format": "mp4",
            "max_filesize": MAX_SIZE,
        }
    )

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = first_entry(ydl.extract_info(url, download=True))

        path = None
        downloads = info.get("requested_downloads") or []
        if downloads:
            path = downloads[0].get("filepath")
        if not path:
            path = ydl.prepare_filename(info)
        return path, info


def make_gif(src: str, dst: str, seconds: int) -> bool:
    """GIF из видео через ffmpeg. Если файл слишком тяжёлый — уменьшает размер и пробует снова."""
    for size, fps in GIF_PRESETS:
        vf = (
            f"fps={fps},"
            f"scale='if(gt(iw,ih),{size},-2)':'if(gt(iw,ih),-2,{size})':flags=lanczos,"
            "split[s0][s1];[s0]palettegen=stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-t", str(seconds), "-i", src,
            "-vf", vf, "-loop", "0", dst,
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        if os.path.getsize(dst) <= min(GIF_MAX_SIZE, MAX_SIZE):
            return True
    return False


def probe_size(path: str):
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", path,
        ],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def make_slideshow_gif(files: list, dst: str, per_photo: float) -> bool:
    """GIF-слайдшоу из фото. Размер кадра берётся по первому фото."""
    iw, ih = probe_size(files[0])
    n = len(files)

    for size, fps in SLIDE_PRESETS:
        if iw >= ih:
            w, h = size, size * ih / iw
        else:
            w, h = size * iw / ih, size
        w, h = max(2, int(w) // 2 * 2), max(2, int(h) // 2 * 2)

        inputs, chains = [], []
        for i, f in enumerate(files):
            inputs += ["-loop", "1", "-t", str(per_photo), "-i", f]
            chains.append(
                f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps}[v{i}]"
            )
        concat = (
            "".join(f"[v{i}]" for i in range(n))
            + f"concat=n={n}:v=1:a=0,split[s0][s1];[s0]palettegen[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "error", *inputs,
            "-filter_complex", ";".join(chains + [concat]),
            "-loop", "0", dst,
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        if os.path.getsize(dst) <= min(GIF_MAX_SIZE, MAX_SIZE):
            return True
    return False


async def send_gif_file(target: Message, bot: Bot, dst: str, label: str):
    me = await bot.me()
    size_mb = os.path.getsize(dst) / MB
    await target.reply_document(
        FSInputFile(dst, filename=f"gif by {me.username}.gif"),
        caption=f"🎞 <b>GIF готова!</b>\n📦 {size_mb:.1f} МБ · {label}\n\n🤖 @{me.username}",
        disable_content_type_detection=True,
    )


# ---------- Команды и меню ----------
@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(start_text(message.from_user.first_name), reply_markup=START_KB)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(HOW_TEXT, reply_markup=MENU_KB)


@dp.callback_query(F.data == "how")
async def cb_how(call: CallbackQuery):
    await call.message.answer(HOW_TEXT, reply_markup=MENU_KB)
    await call.answer()


@dp.callback_query(F.data == "example")
async def cb_example(call: CallbackQuery):
    await call.message.answer(EXAMPLE_TEXT)
    await call.answer()


@dp.callback_query(F.data == "mode_dl")
async def cb_mode_dl(call: CallbackQuery):
    await call.message.answer(MODE_DL_TEXT)
    await call.answer()


@dp.callback_query(F.data == "mode_gif")
async def cb_mode_gif(call: CallbackQuery):
    await call.message.answer(MODE_GIF_TEXT)
    await call.answer()


# ---------- Скачивание по ссылке ----------
async def deliver(original: Message, status: Message, bot: Bot, url: str, height=None, label=None):
    """Скачивает видео в выбранном качестве и отправляет его в чат."""
    quality_note = f" в {label}" if label else ""
    await status.edit_text(f"⬇️ <b>Скачиваю{quality_note}…</b>\n<i>Чем выше качество, тем дольше ждать</i>")
    await bot.send_chat_action(original.chat.id, ChatAction.UPLOAD_VIDEO)

    video_id = new_id()
    path = None
    try:
        async with download_semaphore:
            path, info = await asyncio.to_thread(download_video, url, video_id, height)

        if not path or not os.path.exists(path) or os.path.getsize(path) > MAX_SIZE:
            await status.edit_text(friendly_error(Exception("larger than max-filesize")))
            return

        file_size = os.path.getsize(path)
        is_big = file_size > BIG_FILE
        await status.edit_text(
            "📤 <b>Отправляю…</b>"
            + (f"\n<i>Файл {file_size / MB:.0f} МБ — это может занять несколько минут</i>" if is_big else "")
        )
        await bot.send_chat_action(original.chat.id, ChatAction.UPLOAD_VIDEO)

        me = await bot.me()
        title = html.escape((info.get("title") or "Видео")[:150])
        author = info.get("uploader") or info.get("creator") or info.get("channel")
        duration = info.get("duration")
        source = info.get("extractor_key") or ""
        width, vheight = info.get("width"), info.get("height")

        lines = ["✅ <b>Готово!</b>", "", f"🎬 {title}"]
        if author:
            lines.append(f"👤 {html.escape(str(author))}")
        if source and source.lower() != "generic":
            lines.append(f"🌐 {html.escape(source)}")
        if vheight:
            lines.append(f"📺 {min(width, vheight) if width else vheight}p")
        if duration:
            lines.append(f"⏱ {fmt_duration(duration)}")
        lines.append(f"📦 {file_size / MB:.0f} МБ")
        lines += ["", f"🤖 @{me.username}"]

        await original.reply_video(
            FSInputFile(path),
            caption="\n".join(lines),
            duration=int(duration) if duration else None,
            width=width,
            height=vheight,
            supports_streaming=True,
            # У очень больших файлов кнопок GIF нет: мы сразу удаляем их с сервера
            reply_markup=None if is_big else gif_keyboard(video_id),
        )
        await status.delete()
        if is_big:
            remove_files([path])
    except Exception as e:
        logging.exception("Download failed")
        await status.edit_text(friendly_error(e))
        if path:
            remove_files([path])


@dp.message(F.text)
async def handle_text(message: Message, bot: Bot):
    match = URL_RE.search(message.text)
    if not match:
        await message.answer(
            "🤔 Не совсем понял.\n\n"
            "Отправь <b>ссылку на видео</b>, <b>видео</b> или <b>фото</b> — или выбери действие ниже 👇",
            reply_markup=MENU_KB,
        )
        return

    url = match.group(0).rstrip(".,;)>]")
    if not is_public_url(url):
        await message.answer("🤔 Эта ссылка не похожа на ссылку на видео из интернета.")
        return

    status = await message.answer("🔍 <b>Смотрю, что можно скачать…</b>")
    await bot.send_chat_action(message.chat.id, ChatAction.TYPING)

    try:
        async with download_semaphore:
            info = await asyncio.to_thread(fetch_info, url)
    except Exception as e:
        logging.exception("Info fetch failed")
        await status.edit_text(friendly_error(e))
        return

    options = build_options(info)
    fitting = [o for o in options if fits(o)]
    too_big = [o for o in options if not fits(o)]

    # Нет данных о качестве (например, одно готовое видео) — качаем как есть
    if not options:
        await deliver(message, status, bot, url)
        return

    # Всё слишком большое для отправки
    if not fitting:
        smallest = options[-1]
        size_mb = smallest["size"] / MB
        await status.edit_text(
            "📦 <b>Видео слишком большое</b>\n"
            f"Даже в самом низком качестве ({smallest['label']}) оно весит около {size_mb:.0f} МБ, "
            f"а бот отправляет файлы до {MAX_FILE_MB} МБ."
        )
        return

    # Один подходящий вариант — выбирать не из чего
    if len(fitting) == 1:
        opt = fitting[0]
        await deliver(message, status, bot, url, opt["height"], opt["label"])
        return

    # Несколько вариантов — показываем меню
    cleanup_pending()
    token = new_id()
    pending[token] = {
        "url": url,
        "message": message,
        "labels": {str(o["height"]): o["label"] for o in fitting},
        "time": time.time(),
        "busy": False,
    }

    title = html.escape((info.get("title") or "Видео")[:120])
    lines = [f"🎬 <b>{title}</b>"]
    if info.get("duration"):
        lines.append(f"⏱ {fmt_duration(info['duration'])}")
    lines += ["", "Выбери качество 👇", f"<i>Размеры примерные. Лимит отправки — {MAX_FILE_MB} МБ.</i>"]
    if too_big:
        labels = ", ".join(o["label"] for o in too_big[:4])
        lines += ["", f"⚠️ Есть ещё {labels}, но эти варианты не помещаются в {MAX_FILE_MB} МБ."]

    await status.edit_text("\n".join(lines), reply_markup=quality_keyboard(token, fitting))


@dp.callback_query(F.data.startswith("q:"))
async def cb_quality(call: CallbackQuery, bot: Bot):
    _, token, height = call.data.split(":")
    req = pending.get(token)
    if not req:
        await call.answer("Запрос устарел. Отправь ссылку заново 🔗", show_alert=True)
        return
    if req["busy"]:
        await call.answer("Уже скачиваю…")
        return

    req["busy"] = True
    await call.answer()
    try:
        await deliver(
            req["message"], call.message, bot, req["url"],
            int(height), req["labels"].get(height),
        )
    finally:
        pending.pop(token, None)


# ---------- GIF из видео (скачанного или присланного) ----------
@dp.message(F.video | F.animation | (F.document & F.document.mime_type.startswith("video/")))
async def handle_video_upload(message: Message, bot: Bot):
    media = message.video or message.animation or message.document
    if media.file_size and media.file_size > TG_DOWNLOAD_LIMIT:
        await message.answer(TOO_BIG_TEXT)
        return

    status = await message.answer("📥 <b>Принимаю видео…</b>")
    os.makedirs(CACHE_DIR, exist_ok=True)
    cleanup_cache()

    video_id = new_id()
    path = os.path.join(CACHE_DIR, f"{video_id}.mp4")
    try:
        await save_media(bot, media, path)
    except Exception:
        logging.exception("Video download failed")
        await status.edit_text(TOO_BIG_TEXT)
        return

    await status.edit_text(
        "🎞 <b>Видео получено!</b>\nСколько секунд взять для GIF? Отсчёт идёт с начала видео 👇",
        reply_markup=gif_keyboard(video_id),
    )


@dp.callback_query(F.data.startswith("gif:"))
async def cb_gif(call: CallbackQuery, bot: Bot):
    _, video_id, seconds = call.data.split(":")
    seconds = int(seconds)

    src = find_cached(video_id)
    if not src:
        await call.answer("Видео устарело. Отправь его заново 🔁", show_alert=True)
        return
    if not shutil.which("ffmpeg"):
        await call.message.answer(FFMPEG_TEXT)
        await call.answer()
        return

    await call.answer("Делаю GIF…")
    status = await call.message.answer("🎞 <b>Делаю GIF…</b>\n<i>Это может занять до минуты</i>")
    await bot.send_chat_action(call.message.chat.id, ChatAction.UPLOAD_DOCUMENT)

    dst = os.path.join(CACHE_DIR, f"{video_id}_{seconds}.gif")
    try:
        ok = await asyncio.to_thread(make_gif, src, dst, seconds)
        if not ok:
            await status.edit_text(
                "📦 <b>GIF получилась слишком тяжёлой</b>\nПопробуй выбрать длину поменьше."
            )
            return
        await send_gif_file(call.message, bot, dst, f"{seconds} сек")
        await status.delete()
    except Exception:
        logging.exception("GIF failed")
        await status.edit_text("❌ <b>Не получилось сделать GIF</b>\nПопробуй ещё раз чуть позже.")
    finally:
        remove_files([dst])


# ---------- GIF из фото ----------
IMAGE_EXT = {"image/png": ".png", "image/webp": ".webp", "image/jpeg": ".jpg"}


@dp.message(F.photo | (F.document & F.document.mime_type.startswith("image/")))
async def handle_photo(message: Message, bot: Bot):
    uid = message.from_user.id

    if message.photo:
        media, ext = message.photo[-1], ".jpg"
    else:
        media = message.document
        ext = IMAGE_EXT.get(media.mime_type, ".jpg")
        if media.file_size and media.file_size > TG_DOWNLOAD_LIMIT:
            await message.answer(TOO_BIG_TEXT)
            return

    async with user_locks[uid]:
        session = photo_sessions.setdefault(uid, {"files": [], "msg": None})
        if len(session["files"]) >= PHOTO_LIMIT:
            await message.answer(f"🖼 Максимум {PHOTO_LIMIT} фото. Выбери скорость и собери GIF 👆")
            return

        os.makedirs(CACHE_DIR, exist_ok=True)
        cleanup_cache()
        path = os.path.join(CACHE_DIR, f"p{new_id()}{ext}")
        try:
            await save_media(bot, media, path)
        except Exception:
            logging.exception("Photo download failed")
            await message.answer(TOO_BIG_TEXT)
            return

        session["files"].append(path)
        text = photos_text(len(session["files"]))
        try:
            if session["msg"]:
                await session["msg"].edit_text(text, reply_markup=slideshow_keyboard())
            else:
                session["msg"] = await message.answer(text, reply_markup=slideshow_keyboard())
        except Exception:
            session["msg"] = await message.answer(text, reply_markup=slideshow_keyboard())


@dp.callback_query(F.data == "slide_reset")
async def cb_slide_reset(call: CallbackQuery):
    session = photo_sessions.pop(call.from_user.id, None)
    if session:
        remove_files(session["files"])
    await call.message.edit_text("🗑 <b>Сброшено.</b>\nОтправь новые фото, когда будешь готов.")
    await call.answer()


@dp.callback_query(F.data.startswith("slide:"))
async def cb_slide(call: CallbackQuery, bot: Bot):
    uid = call.from_user.id
    session = photo_sessions.get(uid)
    files = [f for f in (session or {}).get("files", []) if os.path.exists(f)]

    if len(files) < 2:
        await call.answer("Нужно минимум 2 фото 🖼", show_alert=True)
        return
    if not shutil.which("ffmpeg"):
        await call.message.answer(FFMPEG_TEXT)
        await call.answer()
        return

    per_photo = float(call.data.split(":")[1])
    await call.answer("Собираю GIF…")
    await call.message.edit_text(f"🎞 <b>Собираю GIF из {len(files)} фото…</b>\n<i>Это может занять до минуты</i>")
    await bot.send_chat_action(call.message.chat.id, ChatAction.UPLOAD_DOCUMENT)

    dst = os.path.join(CACHE_DIR, f"slide_{new_id()}.gif")
    try:
        ok = await asyncio.to_thread(make_slideshow_gif, files, dst, per_photo)
        if not ok:
            await call.message.edit_text(
                "📦 <b>GIF получилась слишком тяжёлой</b>\nПопробуй меньше фото или скорость побыстрее.",
                reply_markup=slideshow_keyboard(),
            )
            return
        await send_gif_file(call.message, bot, dst, f"{len(files)} фото")
        await call.message.delete()
        photo_sessions.pop(uid, None)
        remove_files(files)
    except Exception:
        logging.exception("Slideshow failed")
        await call.message.edit_text(
            "❌ <b>Не получилось собрать GIF</b>\nПопробуй ещё раз.",
            reply_markup=slideshow_keyboard(),
        )
    finally:
        remove_files([dst])


# ---------- Всё остальное (стикеры, голосовые и т.п.) ----------
@dp.message()
async def other(message: Message):
    await message.answer(
        "🤔 Не совсем понял.\n\n"
        "Отправь <b>ссылку на видео</b>, <b>видео</b> или <b>фото</b> — или выбери действие ниже 👇",
        reply_markup=MENU_KB,
    )


# ---------- Оформление профиля бота ----------
async def setup_profile(bot: Bot):
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать"),
                BotCommand(command="help", description="Как пользоваться"),
            ]
        )
        await bot.set_my_description(BOT_DESCRIPTION)
        await bot.set_my_short_description(BOT_SHORT_DESCRIPTION)
    except Exception:
        logging.warning("Не удалось обновить профиль бота", exc_info=True)


def make_bot() -> Bot:
    defaults = DefaultBotProperties(parse_mode=ParseMode.HTML)
    if LOCAL_API_URL:
        logging.info("Работаю через локальный Bot API: %s (лимит отправки %s МБ)", LOCAL_API_URL, MAX_FILE_MB)
        # Большие файлы грузятся долго, поэтому таймаут запросов — час
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(LOCAL_API_URL, is_local=True),
            timeout=3600,
        )
        return Bot(TOKEN, session=session, default=defaults)
    return Bot(TOKEN, default=defaults)


async def main():
    if TOKEN.startswith("ВСТАВЬ"):
        raise SystemExit("Токен не задан: добавь переменную BOT_TOKEN или впиши токен в bot.py")

    # Cookies можно передать переменной окружения COOKIES_TXT (содержимое файла cookies.txt)
    cookies_env = os.getenv("COOKIES_TXT")
    if cookies_env:
        with open("cookies.txt", "w", encoding="utf-8") as f:
            f.write(cookies_env)

    bot = make_bot()
    await setup_profile(bot)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
