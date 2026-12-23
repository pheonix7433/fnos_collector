# 基础镜像用 Docker Hub 官方源：GitHub Actions 服务器在国外，用国内加速源会 TLS 超时。
# 镜像构建好后推到 GHCR，飞牛从 GHCR 拉现成镜像，不经过 Docker Hub，国内使用不受影响。
# 若你在飞牛本地自行 build（非 GHCR），可把下行临时改成 docker.m.daocloud.io/library/python:3.12-alpine。
# v0.2.7 实时性/温度版：CPU瞬时值(去平滑) + CPU温度实体 + 排除vol00-02系统卷 + 网络总流量固定创建 + 内存双口径 + HMAC签名防重放 + 退避重试
# 采集脚本改为独立文件 COPY 进镜像：
#   原 base64 内联方案在 v0.2.5 因脚本增大后单行超过 65535 字节，被 buildx 直接拒绝
#   （dockerfile line greater than max allowed size of 65535），构建阶段 6 秒即失败。
#   COPY 方案同时免去每次改脚本都要重新生成 base64 的步骤，也不会再出现 base64 与脚本失配。
FROM python:3.12-alpine

RUN apk add --no-cache smartmontools hdparm

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    HA_URL=http://127.0.0.1:8123 \
    INTERVAL_STATE=1.0 \
    INTERVAL_TEMP=10 \
    INTERVAL_SYS=10

COPY nas_fan_collector.py /app/nas_fan_collector.py

CMD ["python", "/app/nas_fan_collector.py"]
