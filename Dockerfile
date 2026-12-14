FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system aihub && useradd --system --gid aihub --home-dir /app aihub

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chown -R aihub:aihub /app

USER aihub

EXPOSE 8000
CMD ["sh", "./docker-entrypoint.sh"]
