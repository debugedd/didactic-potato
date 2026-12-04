FROM python:3.12-slim

# ffmpeg нужен для создания GIF
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

# При каждом запуске обновляем yt-dlp: TikTok часто ломает старые версии
CMD ["sh", "-c", "pip install --no-cache-dir -U yt-dlp && python bot.py"]
