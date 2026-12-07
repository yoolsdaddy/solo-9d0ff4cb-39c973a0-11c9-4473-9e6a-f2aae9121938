FROM python:3.12-slim

# 运行时目录（工位磁盘/暂存/子进程日志）
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CI_STATION_RUNTIME=/app/runtime \
    CI_CHECK_FAST_SECONDS=1.2 \
    CI_CHECK_SLOW_SECONDS=8.0

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与子进程脚本
COPY app ./app

RUN mkdir -p /app/runtime

EXPOSE 8000

# 单 worker：引擎在进程内维护两个工位线程与派单器；线程并发由引擎自身管理
CMD ["gunicorn", "-w", "1", "--threads", "16", "--bind", "0.0.0.0:8000", \
     "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", \
     "app.server:app"]

HEALTHCHECK --interval=5s --timeout=3s --start-period=3s --retries=6 \
  CMD python -I -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status==200 else 1)"
