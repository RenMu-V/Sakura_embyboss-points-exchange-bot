# 官方 Python 3.11 轻量镜像
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 非 root 运行用户(UID 10001)
RUN useradd --system --uid 10001 --home-dir /app app

COPY *.py ./
COPY start.sh ./

RUN chmod +x start.sh \
    && mkdir -p /app/data /app/logs \
    && chown -R app:app /app

USER app
CMD ["./start.sh"]
