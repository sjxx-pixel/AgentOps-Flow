FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/agent
COPY requirements.txt .
RUN --mount=type=bind,source=.,target=/build \
    if [ -d /build/wheelhouse ]; then \
        python -m pip install --no-cache-dir --no-index --find-links=/build/wheelhouse -r requirements.txt; \
    else \
        python -m pip install --no-cache-dir -r requirements.txt; \
    fi \
    && groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid agent --no-create-home agent \
    && install -d -o agent -g agent /var/lib/order-support
COPY app ./app
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/health', timeout=2).close()"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
