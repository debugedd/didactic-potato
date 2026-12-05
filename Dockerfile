FROM python:3.12-slim

# ffmpeg нужен для GIF и для склейки видео и звука
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Deno нужен yt-dlp для YouTube (решает JavaScript-проверки сайта)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

# При каждом запуске обновляем yt-dlp: сайты часто ломают старые версии
CMD ["sh", "-c", "pip install --no-cache-dir -U yt-dlp && python bot.py"]
