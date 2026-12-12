FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# yt-dlp 2025.11+ 需要 JS 运行时执行 YouTube 签名/n 挑战解算脚本（yt-dlp-ejs 提供
# 脚本分布）。slim 基础镜像无 curl/unzip，用 Python 标准库完成下载与解压。
ARG DENO_VERSION=2.9.9
RUN python3 -c "from urllib.request import urlretrieve; urlretrieve('https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip', '/tmp/deno.zip')" \
    && python3 -c "import zipfile; zipfile.ZipFile('/tmp/deno.zip').extractall('/usr/local/bin')" \
    && rm /tmp/deno.zip && chmod +x /usr/local/bin/deno \
    && deno --version | head -1
COPY app ./app
RUN useradd --uid 10001 --create-home appuser
# 预建数据目录并赋属主：named volume 首次挂载时继承此属主，非 root 进程可写。
RUN mkdir -p /data && chown appuser /data
USER appuser
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
