# The sandbox for the Claude subscription's agent mode: a shell, common tools and
# a browser. Build it once, and again after an update:
#
#   docker build -t cerberus/agent-sandbox:1 docker/agent-sandbox
#
# Nothing personal goes in here. It holds no login, no browser profile and no
# files of yours, and every task starts from a clean copy.
FROM node:22-bookworm-slim

# Debian's own Chromium, because it exists for arm64 (Apple Silicon) too.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates chromium curl fonts-liberation fonts-noto-color-emoji git jq \
        python3 python3-pip python3-venv ripgrep unzip \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g agent-browser@0.45.1 \
    && npm cache clean --force

ENV AGENT_BROWSER_EXECUTABLE_PATH=/usr/bin/chromium \
    # Chromium's own sandbox needs kernel rights this container is not given. The
    # container is the wall here.
    AGENT_BROWSER_ARGS=--no-sandbox,--disable-dev-shm-usage \
    # Don't let pages offer tools to the model.
    AGENT_BROWSER_NO_WEBMCP=1 \
    AGENT_BROWSER_NO_VERSION_CHECK=1 \
    # Lets `pip install` work without a virtual environment in this throwaway box.
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_USER=1 \
    PATH=/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN usermod -l agent -d /home/agent -m node && groupmod -n agent node \
    && mkdir -p /workspace && chown agent:agent /workspace

USER agent
WORKDIR /workspace
CMD ["tail", "-f", "/dev/null"]
