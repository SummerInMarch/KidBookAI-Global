#!/bin/sh
set -e

# 根据环境变量决定启动web还是worker
if [ "$SERVICE_TYPE" = "worker" ]; then
    echo "Starting RQ worker..."
    exec python /app/worker.py
else
    echo "Starting Gunicorn web server..."
    exec gunicorn --config /app/backend/gunicorn.conf.py --workers 2 --threads 4 --timeout 120 --bind 0.0.0.0:5001 app:app
fi
