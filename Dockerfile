# Official Python 3.9 slim image
FROM python:3.9-slim

WORKDIR /app

# Install FFmpeg and fonts required by the animation watermark filter
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    git \
    ffmpeg \
    fontconfig \
    fonts-dejavu-core \
    && ffmpeg -version \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user
RUN useradd -m myuser

# Copy requirements
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade -r requirements.txt

# Copy application files
COPY --chown=myuser:myuser . .

# Switch to non-root user
USER myuser

# Start bot
CMD ["python", "bot.py"]
