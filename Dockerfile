FROM python:3.11-slim

# 试跑台是无状态的毫秒级仿真 + 页面服务，单 worker 即可（每次请求独立计算）。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 只拷贝运行所需的应用包。
COPY app ./app

EXPOSE 8000

# 用标准库做健康检查，slim 镜像里不需要 curl。
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status==200 else 1)"

CMD ["gunicorn", "-w", "1", "-b", "0.0.0.0:8000", "--timeout", "30", "--access-logfile", "-", "--error-logfile", "-", "app.web:app"]
