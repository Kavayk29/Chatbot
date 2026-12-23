# One image for both programs. The API is the default command; the worker runs it with
# "python -m app.worker", or inside the API when RUN_WORKER_IN_API=true (the free demo).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# Packages first: this layer is reused until requirements.txt changes, so code changes build fast.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

# Never run as root inside the container.
RUN useradd --create-home --uid 10001 gateway
USER gateway

EXPOSE 8000
# Render sets PORT. --proxy-headers: the app sits behind Render's HTTPS proxy.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 3"]
