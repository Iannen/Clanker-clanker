FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/content \
    CLANKER_CONTAINER_BUILD=1

WORKDIR /app/content

COPY . /app/content/

RUN pip install --no-cache-dir ruamel.yaml

EXPOSE 8787

CMD ["python", "clank-server.py"]