FROM python:3.12-slim
WORKDIR /app
COPY main.py /app/main.py
# 平台一律用 uid 65534、唯讀根目錄執行；不寫 .pyc，避免啟動時嘗試寫檔。
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
CMD ["python", "/app/main.py"]
