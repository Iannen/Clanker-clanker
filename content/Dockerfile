FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/content \
    CLANKER_CONTAINER_BUILD=1

WORKDIR /app/content

# python:3.12-slim ships no git, so every git invocation would fail with
# FileNotFoundError inside the image. Unpinned: no version constraint is
# currently justified.
# All three dependency layers sit above the COPY on purpose: they depend only
# on the base image and their own commands, so a source edit does not force the
# downloads again. All require root, so none may move below USER.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir ruamel.yaml

# python-mcp backs the hello_world tool channel. Its absence is survivable at
# runtime — clank-server logs a stated reason and boots on with the outbound box
# body sent unmodified, since availability gates on the server handle and never
# on registry contents, and TOOL_SCHEMAS is module-level data that is never
# empty — but shipping it in the image is what makes the channel present by
# default.
#
# Pinned to 2.x, unlike the ruamel layer above. Both bounds are load-bearing:
# the floor stops the next rebuild or cache clear landing on the next major and
# reintroducing a symbol mismatch against build_server(); the cap keeps a move
# to 3.x a decision rather than a rebuild, since the v1 to v2 rename was a 2.x
# event and 3.x is uncharted.
# Verified against mcp 2.4.1: mcp.server.mcpserver.MCPServer, tool() as a
# decorator factory, streamable_http_app(), and run(transport=...).
RUN pip install --no-cache-dir "mcp>=2,<3"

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