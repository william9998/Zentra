FROM python:3.12-slim
WORKDIR /app
COPY main.py /app/main.py
# 平台一律用 uid 65534、唯讀根目錄執行；能寫的只有 /tmp 與硬碟 /data。
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65534:65534
EXPOSE 8080
CMD ["python", "main.py"]
