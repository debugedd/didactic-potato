import asyncio
import glob
import html
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import defaultdict

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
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

MAX_SIZE = 50 * 1024 * 1024            # лимит Telegram на отправку от бота: 50 МБ
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024   # лимит Telegram на скачивание файлов ботом: 20 МБ
URL_RE = re.compile(r"https?://(?:[\w-]+\.)?tiktok\.com/\S+")

CACHE_DIR = "cache"   # временные файлы (видео, фото, GIF)
CACHE_TTL = 60 * 60   # через час файлы из кэша удаляются

GIF_SECONDS = (3, 6, 10)  # варианты длины GIF из видео (с начала)
# (длинная сторона в пикселях, кадров в секунду) — если GIF > 50 МБ, пробуем следующий вариант
GIF_PRESETS = ((640, 15), (480, 12), (400, 10), (320, 10))
SLIDE_PRESETS = ((640, 10), (480, 10), (400, 8), (320, 8))
PHOTO_LIMIT = 30          # максимум фото в одном слайд-шоу

BOT_DESCRIPTION = (
    "🎵 Скачиваю видео из TikTok — быстро и бесплатно.\n\n"
    "📎 Отправь ссылку на видео — пришлю его прямо в чат.\n\n"
    "🎞 Делаю GIF из видео и фото — файлом, без сжатия Telegram.\n\n"
    "✅ Без регистрации и подписок\n\n"
    "Нажми «Начать» 👇"
)
BOT_SHORT_DESCRIPTION = "Скачиваю видео из TikTok и делаю GIF из видео и фото 🎞"

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

# Фото, которые пользователь прислал для слайд-шоу: user_id -> {"files": [...], "msg": Message}
photo_sessions: dict = {}
user_locks = defaultdict(asyncio.Lock)


# ---------- Тексты и клавиатуры ----------
def start_text(name: str) -> str:
    return (
        f"👋 <b>Привет, {html.escape(name)}!</b>\n\n"
        "Я умею две вещи:\n\n"
        "📥 <b>Скачивать видео из TikTok</b>\n"
        "Отправь ссылку — пришлю видео в хорошем качестве.\n\n"
        "🎞 <b>Делать GIF</b>\n"
        "Из видео (mp4) или из нескольких фото. Отправляю файлом — Telegram его не сжимает.\n\n"
        "Выбери, что нужно, или просто отправь ссылку, видео или фото 👇"
    )


HOW_TEXT = (
    "📖 <b>Как это работает</b>\n\n"
    "📥 <b>Скачать видео</b>\n"
    "Открой видео в TikTok → «Поделиться» → «Копировать ссылку» → отправь сюда.\n\n"
    "🎞 <b>GIF из видео</b>\n"
    "Отправь мне mp4-файл или нажми «GIF» под скачанным видео.\n\n"
    "🖼 <b>GIF из фото</b>\n"
    "Отправь несколько фото (можно файлами, чтобы сохранить качество) и выбери скорость.\n\n"
    "<i>Лимиты Telegram: файлы от тебя — до 20 МБ, от меня — до 50 МБ.</i>"
)

EXAMPLE_TEXT = (
    "🔗 <b>Примеры ссылок</b>\n\n"
    "<code>https://www.tiktok.com/@user/video/1234567890</code>\n"
    "<code>https://vm.tiktok.com/AbCdEf/</code>\n\n"
    "Подойдёт любая из них — просто отправь её мне."
)

MODE_DL_TEXT = (
    "📥 <b>Скачать видео</b>\n\n"
    "Отправь мне ссылку на видео из TikTok 👇"
)

MODE_GIF_TEXT = (
    "🎞 <b>Сделать GIF</b>\n\n"
    "Отправь мне:\n"
    "🎬 <b>видео</b> (mp4, до 20 МБ) — сделаю GIF из первых секунд\n"
    f"🖼 <b>несколько фото</b> (до {PHOTO_LIMIT}) — соберу слайд-шоу\n\n"
    "<i>Фото лучше отправлять как файл — так качество не потеряется.</i>"
)

FFMPEG_TEXT = (
    "⚙️ <b>Для GIF нужен ffmpeg</b>\n"
    "Он не установлен на компьютере, где запущен бот. Установи его и перезапусти бота."
)

TOO_BIG_TEXT = (
    "📦 <b>Файл слишком большой</b>\n"
    "Telegram разрешает ботам скачивать файлы только до 20 МБ. Пришли файл поменьше."
)

START_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="📥 Скачать видео", callback_data="mode_dl"),
            InlineKeyboardButton(text="🎞 Сделать GIF", callback_data="mode_gif"),
        ],
        [
            InlineKeyboardButton(text="📖 Как это работает", callback_data="how"),
            InlineKeyboardButton(text="🔗 Пример ссылки", callback_data="example"),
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


def photos_text(n: int) -> str:
    return (
        f"🖼 <b>Фото: {n}</b>\n\n"
        "Отправь ещё или выбери, сколько секунд показывать каждое фото 👇\n"
        "<i>Нужно минимум 2 фото</i>"
    )


def fmt_duration(seconds) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def friendly_error(err: Exception) -> str:
    text = str(err).lower()
    if "private" in text or "login" in text:
        return "🔒 <b>Видео приватное</b>\nЯ не могу скачать закрытые видео."
    if any(w in text for w in ("unavailable", "removed", "not found", "404", "deleted")):
        return "😕 <b>Видео недоступно</b>\nВозможно, его удалили или ссылка неверная."
    if "larger than" in text or "max-filesize" in text:
        return "📦 <b>Видео слишком большое</b>\nTelegram не разрешает ботам отправлять файлы больше 50 МБ."
    if "unexpected response" in text or "blocked" in text or "403" in text:
        return "⚠️ <b>TikTok сейчас не отдаёт видео</b>\nПопробуй ещё раз через пару минут."
    return "❌ <b>Не получилось скачать видео</b>\nПроверь ссылку и попробуй ещё раз."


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


# ---------- Скачивание и GIF ----------
def download_video(url: str):
    os.makedirs(CACHE_DIR, exist_ok=True)
    cleanup_cache()

    opts = {
        "outtmpl": os.path.join(CACHE_DIR, "%(id)s.%(ext)s"),
        "format": "mp4/best",
        "noplaylist": True,
        "quiet": True,
        "no_color": True,
        "max_filesize": MAX_SIZE,
    }
    if os.path.exists("cookies.txt"):
        opts["cookiefile"] = "cookies.txt"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return ydl.prepare_filename(info), info


def make_gif(src: str, dst: str, seconds: int) -> bool:
    """GIF из видео через ffmpeg. Если файл больше 50 МБ — уменьшает размер и пробует снова."""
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
        if os.path.getsize(dst) <= MAX_SIZE:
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
        if os.path.getsize(dst) <= MAX_SIZE:
            return True
    return False


async def send_gif_file(target: Message, bot: Bot, dst: str, label: str):
    me = await bot.me()
    size_mb = os.path.getsize(dst) / (1024 * 1024)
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


# ---------- Скачивание из TikTok ----------
@dp.message(F.text.regexp(URL_RE))
async def handle_link(message: Message, bot: Bot):
    url = URL_RE.search(message.text).group(0)
    status = await message.answer("⬇️ <b>Скачиваю…</b>\n<i>Обычно это занимает пару секунд</i>")
    await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)

    try:
        path, info = await asyncio.to_thread(download_video, url)

        if not os.path.exists(path) or os.path.getsize(path) > MAX_SIZE:
            await status.edit_text(friendly_error(Exception("larger than max-filesize")))
            return

        await status.edit_text("📤 <b>Отправляю…</b>")
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)

        me = await bot.me()
        title = html.escape((info.get("title") or "Видео из TikTok")[:150])
        author = info.get("uploader") or info.get("creator")
        duration = info.get("duration")

        lines = ["✅ <b>Готово!</b>", "", f"🎬 {title}"]
        if author:
            lines.append(f"👤 {html.escape(author)}")
        if duration:
            lines.append(f"⏱ {fmt_duration(duration)}")
        lines += ["", f"🤖 @{me.username}"]

        await message.reply_video(
            FSInputFile(path),
            caption="\n".join(lines),
            duration=int(duration) if duration else None,
            width=info.get("width"),
            height=info.get("height"),
            supports_streaming=True,
            reply_markup=gif_keyboard(info["id"]),
        )
        await status.delete()
    except Exception as e:
        logging.exception("Download failed")
        await status.edit_text(friendly_error(e))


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
        await bot.download(media, destination=path)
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
            await bot.download(media, destination=path)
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


# ---------- Всё остальное ----------
@dp.message()
async def other(message: Message):
    await message.answer(
        "🤔 Не совсем понял.\n\n"
        "Отправь <b>ссылку на TikTok</b>, <b>видео</b> или <b>фото</b> — или выбери действие ниже 👇",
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


async def main():
    if TOKEN.startswith("ВСТАВЬ"):
        raise SystemExit("Токен не задан: добавь переменную BOT_TOKEN или впиши токен в bot.py")
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await setup_profile(bot)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
