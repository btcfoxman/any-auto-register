#!/bin/bash
set -e

# 启动虚拟显示
mkdir -p /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix
rm -f /tmp/.X11-unix/X99 /tmp/.X99-lock
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp -ac &
export DISPLAY=:99

# 等待 Xvfb 就绪
sleep 1

# VNC 不再共享裸开：每个 Google profile 浏览器自带独立 Xvfb+x11vnc
# （127.0.0.1 随机端口+随机密码，core/google_desktop.py），经已鉴权的
# 同源 noVNC 网关 /api/google-browser/* 查看（vid2api 同款）。

# 启动 FastAPI 后端
exec uvicorn main:app --host 0.0.0.0 --port 8000
