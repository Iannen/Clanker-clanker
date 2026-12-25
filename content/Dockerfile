FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/content \
    CLANKER_CONTAINER_BUILD=1

WORKDIR /app/content

# python:3.12-slim ships no git, so every git invocation would fail with
# FileNotFoundError inside the image. Unpinned: no version constraint is
# currently justified.
# Both layers sit above the COPY on purpose: they depend only on the base
# image and their own commands, so a source edit does not force the
# downloads again. Both require root, so neither may move below USER.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir ruamel.yaml

COPY . /app/content/

# The projects tree is bind-mounted at /repos and bind mounts preserve host
# ownership, so git's post-2.35.2 ownership check (CVE-2022-24765) refuses it
# for a root process. Matching the uid makes the mount readable, and keeps
# files the app writes owned by the same user on the host rather than root.
# 1000 is the default uid on Debian-family hosts; override with --build-arg
# elsewhere.
ARG UID=1000
ARG GID=1000
RUN groupadd --gid "$GID" app \
    && useradd --uid "$UID" --gid "$GID" --create-home app \
    && chown -R "$UID:$GID" /app

USER app

EXPOSE 8787

CMD ["python", "clank-server.py"]