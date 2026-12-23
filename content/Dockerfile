FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/content \
    CLANKER_CONTAINER_BUILD=1

WORKDIR /app/content

COPY . /app/content/

# python:3.12-slim ships no git, so every git invocation would fail with
# FileNotFoundError inside the image. Unpinned: no version constraint is
# currently justified.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir ruamel.yaml

EXPOSE 8787

CMD ["python", "clank-server.py"]