FROM python:3.12-slim-bookworm

# Install system dependencies (matching install.sh). FFmpeg is used by the player and by yt-dlp.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    p7zip-full \
    libasound2 \
    ca-certificates \
    ffmpeg \
    procps \
    unzip \
    && ARCH=$(dpkg --print-architecture) \
    && if [ "$ARCH" = "arm64" ] || [ "$ARCH" = "armhf" ]; then \
        apt-get install -y --no-install-recommends libportaudio2; \
       fi \
    && rm -rf /var/lib/apt/lists/*

# Create user
RUN useradd -ms /bin/bash ttbot

# Set working directory
WORKDIR /home/ttbot/TTMediaBot

# Add current directory to LD_LIBRARY_PATH so libTeamTalk5.so is found
ENV LD_LIBRARY_PATH=/home/ttbot/TTMediaBot:/home/ttbot/TTMediaBot/TeamTalk_DLL:$LD_LIBRARY_PATH

# Copy requirements
COPY requirements.txt .

# Build argument to bust the cache: a new value reinstalls the dependencies at their newest allowed
# versions (yt-dlp must follow YouTube's changes).
ARG CACHEBUST=1

# requirements.txt is the only source of the Python dependencies, "httpx[http2]" and "deno" included.
# "deno" is the JavaScript runtime yt-dlp uses to solve YouTube's player challenges; the PyPI
# package installs the executable next to python.
RUN pip install --no-cache-dir -U pip setuptools wheel \
    && pip install --no-cache-dir -U -r requirements.txt

# Copy project files
COPY . .

# Make entrypoint executable
RUN chmod +x entrypoint.sh

# Adjust permissions (matching install.sh)
RUN chown -R ttbot:ttbot /home/ttbot/TTMediaBot \
    && chmod -R 775 .

# Switch to user
USER ttbot

RUN python tools/compile_locales.py

# Command to run the bot via entrypoint
ENTRYPOINT ["./entrypoint.sh"]
CMD ["./TTMediaBot.sh", "-c", "data/config.json", "--cache", "data/TTMediaBotCache.dat", "--log", "data/TTMediaBot.log"]
