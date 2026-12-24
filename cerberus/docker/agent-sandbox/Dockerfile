# The sandbox for the Claude subscription's agent mode: the browser that every
# agent in Cerberus uses (src/agent_tools/sandbox_browser.py) plus a shell with
# common tools. Build it once, and again after an update:
#
#   docker build -t cerberus/agent-sandbox:1 docker/agent-sandbox
#
# Nothing personal goes in here. It holds no login, no browser profile and no
# files of yours, and every task starts from a clean copy.
#
# Keep this tag the same as SANDBOX_BROWSER_IMAGE in sandbox_browser.py.
FROM mcr.microsoft.com/playwright/mcp:v0.0.88

USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq procps python3 python3-pip python3-venv ripgrep unzip \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /workspace && chown node:node /workspace

ENV NODE_ENV=development \
    # Lets `pip install` work without a virtual environment in this throwaway box.
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_USER=1 \
    PATH=/home/node/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

USER node
WORKDIR /workspace
ENTRYPOINT []
CMD ["tail", "-f", "/dev/null"]
