# ---------- 构建阶段：国内清华源，装依赖 ----------
FROM python:3.12-alpine AS builder

# Alpine 软件源换清华（apk add 走国内）
RUN sed -i 's#https\?://dl-cdn.alpinelinux.org/alpine#https://mirrors.tuna.tsinghua.edu.cn/alpine#g' \
        /etc/apk/repositories

# pip 换清华源
ENV PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn

# 本服务零第三方依赖，这里只装运行时需要的系统包（时区数据、CA 证书）
RUN apk add --no-cache ca-certificates tzdata

# ---------- 运行阶段：体积最小 ----------
FROM python:3.12-alpine

RUN sed -i 's#https\?://dl-cdn.alpinelinux.org/alpine#https://mirrors.tuna.tsinghua.edu.cn/alpine#g' \
        /etc/apk/repositories

# tzdata 提供时区数据；TZ 环境变量在 compose 里设为 Asia/Shanghai
RUN apk add --no-cache ca-certificates tzdata && \
    cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo "Asia/Shanghai" > /etc/timezone

WORKDIR /app
COPY app.py .
EXPOSE 8767

HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8767/fs/status',timeout=8)"

CMD ["python3", "-u", "app.py"]
