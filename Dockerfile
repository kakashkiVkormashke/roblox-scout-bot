FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/app/data
WORKDIR /app
RUN useradd --create-home bot && mkdir -p /app/data && chown bot:bot /app/data
COPY bot.py ./
USER bot
CMD ["python", "-u", "bot.py"]
