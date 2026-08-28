FROM python:3.11-slim

# 禁止Python生成.pyc文件 & 开启缓冲，方便日志查看
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 1. 安装Python依赖（使用国内镜像加速）
COPY code/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt -i https://mirrors.aliyun.com/pypi/simple/

# 2. 复制项目代码到容器
COPY code/ /app/

# 3. 创建非root用户（UID 10001）
RUN useradd --create-home --uid 10001 appuser

# 4. 【关键】将/app目录的所有权交给appuser（此时仍是root权限，可以操作）
RUN chown -R appuser /app

# 5. 【关键】给启动脚本添加执行权限（必须在切换用户前执行）
RUN chmod +x /app/start.sh

# 6. 切换到非root用户运行后续命令及容器进程
USER appuser

# 7. Web服务健康检查（仅Web使用，Worker已在compose中禁用）
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:5000/health')" || exit 1

WORKDIR /app/backend
# 8. 统一启动入口，根据SERVICE_TYPE自动选择启动web还是worker
CMD ["/app/start.sh"]
