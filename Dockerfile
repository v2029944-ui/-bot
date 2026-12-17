FROM python:3.12-slim

ARG BOT_UID=1000
ARG BOT_GID=1000
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/app/data APP_DIR=/app BOT_RUNTIME_DIR=/opt/postbot \
    POLL_HEARTBEAT=/opt/postbot/poll PATH="/opt/postbot/current/bin:$PATH"

# Only the image build needs root. The bot owns its environments and bind mount points.
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && test "$BOT_UID" -gt 0 && test "$BOT_GID" -gt 0 \
    && groupadd --gid "$BOT_GID" bot \
    && useradd --uid "$BOT_UID" --gid bot --create-home bot \
    && install -d -o bot -g bot /opt/postbot /app/data /app/code

WORKDIR /app
USER bot
COPY requirements.txt requirements-dev.txt requirements.lock requirements-dev.lock ./
RUN python -m venv /opt/postbot/a \
    && ln -s a /opt/postbot/current \
    && /opt/postbot/a/bin/pip install --no-cache-dir pip==26.3 \
    && /opt/postbot/a/bin/pip install --no-cache-dir --require-hashes -r requirements-dev.lock \
    && /opt/postbot/a/bin/pip check \
    && cat requirements.txt requirements.lock requirements-dev.txt requirements-dev.lock | sha256sum | cut -d' ' -f1 > /opt/postbot/a/requirements.sha

COPY core.py ops.py tg.py max_.py max_queue.py max_actions.py post_footer.py comparison.py spaces.py main.py updater.py entrypoint.sh ./
COPY dialog_state.py resources.py schema.py configuration.py command_context.py editor_rules.py compatibility.json ./
COPY healthcheck.py max_tls.py ./
COPY certs/ ./certs/
COPY services/ ./services/

# база и фото лежат в /app/data — эту папку compose выносит на диск сервера
VOLUME ["/app/data"]

RUN test "$(id -u)" -ne 0 && test -w /app/data && test -w /app/code \
    && python -c "import sys, healthcheck; assert sys.prefix != sys.base_prefix; healthcheck.record_poll(); assert healthcheck.healthy(); healthcheck.reset(); assert not healthcheck.healthy()"

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 CMD ["python", "/app/healthcheck.py"]
CMD ["sh", "/app/entrypoint.sh"]
