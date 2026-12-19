FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --uid 1000 pilot \
    && mkdir -p /app/data \
    && chown -R pilot:pilot /app

COPY --chown=pilot:pilot bot.py sync_commands.py ./

USER pilot

CMD ["python", "bot.py"]
