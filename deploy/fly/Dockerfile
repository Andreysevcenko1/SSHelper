FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
COPY deploy/fly/start.sh /app/start.sh
COPY deploy/fly/supervisor.py /app/supervisor.py

ADD https://codeload.github.com/Andreysevcenko1/grambot/tar.gz/13f25f0623f1aab9d9164be0ccd7a82630991893 /tmp/grambot.tar.gz
RUN echo "f8bcd25864acff43e79dddbbf1f39f13b9063afccd8d0f76e17148e7e0078d10  /tmp/grambot.tar.gz" | sha256sum -c - \
    && mkdir /opt/grambot \
    && tar -xzf /tmp/grambot.tar.gz --strip-components=1 -C /opt/grambot \
    && python -m venv /opt/grambot-venv \
    && /opt/grambot-venv/bin/pip install --no-cache-dir -r /opt/grambot/requirements.txt \
    && rm /tmp/grambot.tar.gz

CMD ["sh", "/app/start.sh"]
