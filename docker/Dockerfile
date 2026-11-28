# 用 3.12 而非本机的 3.14：与原项目环境一致，第三方轮子兼容性最好
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY sql/ ./sql/
COPY tools/ ./tools/
COPY fetch.py manage.py nickname_text.py backup.py ./

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

CMD ["python", "-c", "print('指定 command 后再启动')"]
