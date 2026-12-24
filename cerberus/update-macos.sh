#!/bin/bash
# Cerberus: install, or back up and update, then start it on a Mac.
#
#   ./update-macos.sh [branch]
#
# Works for both ways of running Cerberus: ./start-macos.sh and Docker. It never
# discards your changes: it stops if there are any, copies your data to a dated
# folder first, and only ever moves the code forward. Safe to run again. If there
# is no Cerberus on this Mac, it downloads it to ~/Cerberus.
#
# Written for the bash 3.2 that macOS ships.
set -u

BRANCH="${1:-cerberus}"
CLAUDE_VERSION="2.1.354"   # keep in step with MIN_CLAUDE_VERSION in src/claude_agent.py
URL="https://github.com/ItsEliias/Cerberus.git"
BACKUP=""
STOPPED=no
FRESH=no

say()  { printf '\n▶ %s\n' "$*"; }
note() { printf '  %s\n' "$*"; }
stop() {
    printf '\n✗ %s\n' "$*"
    [ -n "$BACKUP" ] && printf '  Your data is safe. The copy is in %s\n' "$BACKUP"
    [ "$STOPPED" = yes ] && printf '  Cerberus is stopped. To start it as it is now: cd "%s" && docker compose up -d\n' "$REPO"
    printf '  You can run this again. If it stops at the same place, send Claude what this window shows.\n\n'
    exit 1
}
ask() { printf '\n%s ' "$1"; IFS= read -r REPLY || stop "There was no answer."; }
have() { command -v "$1" >/dev/null 2>&1; }

# ── The Cerberus folder ──────────────────────────────────────────────────────

FOLDERS=()
FOUND=0
is_cerberus() { [ -f "$1/start-macos.sh" ] && [ -f "$1/docker-compose.yml" ] && [ -f "$1/app.py" ]; }

# Remember a folder if it, or the cerberus folder inside it, is Cerberus.
consider() {
    local dir i
    for dir in "$1" "$1/cerberus"; do
        [ -n "$1" ] && is_cerberus "$dir" || continue
        dir="$(cd "$dir" 2>/dev/null && pwd -P)" || continue
        i=0
        while [ "$i" -lt "$FOUND" ]; do
            [ "$dir" -ef "${FOLDERS[$i]}" ] && return 0
            i=$((i + 1))
        done
        FOLDERS[$FOUND]="$dir"
        FOUND=$((FOUND + 1))
        return 0
    done
}

cwd_of() { lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p'; }
app_containers() { docker ps -a --filter label=com.docker.compose.service=cerberus --format "$1" 2>/dev/null; }

find_folder() {
    local line name dir pid
    consider "$PWD"
    if have docker; then
        while IFS= read -r line; do consider "$line"; done <<EOF
$(app_containers '{{.Label "com.docker.compose.project.working_dir"}}')
EOF
    fi
    for pid in $(pgrep -f 'uvicorn app:app' 2>/dev/null); do
        consider "$(cwd_of "$pid")"
    done
    # Spotlight, so macOS doesn't ask about every folder a search would open.
    if have mdfind; then
        while IFS= read -r line; do [ -n "$line" ] && consider "$(dirname "$line")"; done <<EOF
$(mdfind 'kMDItemFSName == "start-macos.sh"' 2>/dev/null)
EOF
    fi
    if [ "$FOUND" -eq 0 ]; then
        for dir in "" /Projects /projects /Developer /code /Code /dev /src /git /GitHub /Documents /Documents/GitHub /Desktop /Downloads; do
            for name in Cerberus cerberus; do consider "$HOME$dir/$name"; done
        done
    fi
}

# On a new Mac, git is only a prompt to install Apple's command line tools.
git --version >/dev/null 2>&1 \
    || stop "Git isn't installed yet. If a window asks to install the command line developer tools, press Install, wait until it's done, then run this again. If there's no window, run xcode-select --install."

say "Looking for Cerberus"
find_folder
if [ "$FOUND" -eq 0 ]; then
    printf "\nI couldn't find Cerberus on this Mac.\n"
    printf '  To install it in %s, press Return.\n' "$HOME/Cerberus"
    printf '  If you already have it, drag its folder from Finder into this window, then press Return: '
    # Without -r, read undoes the backslashes that dragging adds.
    # shellcheck disable=SC2162
    IFS= read dragged || stop "There was no answer."
    dragged="$(printf '%s' "$dragged" | sed -e "s/[[:space:]]*\$//" -e "s/^['\"]//" -e "s/['\"]\$//")"
    if [ -z "$dragged" ]; then
        dragged="$HOME/Cerberus"
        [ ! -e "$dragged" ] || stop "$dragged is already there, but it isn't a complete Cerberus. Move or rename it, then run this again."
        say "Downloading Cerberus"
        git clone --quiet --branch "$BRANCH" "$URL" "$dragged" \
            || stop "Cerberus couldn't be downloaded. Check your internet connection, then run this again."
        FRESH=yes
    fi
    consider "$dragged"
    [ "$FOUND" -gt 0 ] || stop "That folder isn't Cerberus. It should have start-macos.sh in it."
fi
pick=1
if [ "$FOUND" -gt 1 ]; then
    printf '\nThere is more than one copy of Cerberus:\n'
    i=0
    while [ "$i" -lt "$FOUND" ]; do
        printf '  %s) %s\n' "$((i + 1))" "${FOLDERS[$i]}"
        i=$((i + 1))
    done
    ask "Which one do you use? Type its number:"
    pick="$REPLY"
    case "$pick" in ''|*[!0-9]*) stop "That isn't one of the numbers." ;; esac
    [ "$pick" -ge 1 ] && [ "$pick" -le "$FOUND" ] || stop "That isn't one of the numbers."
fi
REPO="${FOLDERS[$((pick - 1))]}"
cd "$REPO" || stop "$REPO can't be opened."
note "$REPO"

# ── Is it safe to update? ────────────────────────────────────────────────────

git rev-parse --git-dir >/dev/null 2>&1 \
    || stop "This copy of Cerberus wasn't downloaded with git, so it can't be updated in place."
REMOTE="$(git config --get-regexp '^remote\..*\.url$' \
    | grep -iE 'github\.com[:/]ItsEliias/Cerberus(\.git)?/?$' | head -n 1 | sed -E 's/^remote\.(.*)\.url .*/\1/')"
[ -n "$REMOTE" ] || stop "This copy of Cerberus isn't linked to ItsEliias/Cerberus on GitHub."

# Skills you edited in the app are data: they're backed up, and git keeps them.
# The vendor folders are other projects' code and aren't used to run Cerberus.
changes="$(git status --porcelain --untracked-files=no --ignore-submodules=all -- "$(git rev-parse --show-toplevel)" \
    | grep -vE '^.. "?cerberus/data/skills/')"
if [ -n "$changes" ]; then
    printf '\n%s\n' "$changes"
    stop "You have changes to the files above that aren't committed. I haven't touched anything."
fi
BEFORE="$(git symbolic-ref -q --short HEAD)" || BEFORE=""
if [ -z "$BEFORE" ]; then
    BEFORE="$(git rev-parse --short HEAD)"
    [ -n "$(git branch -r --contains HEAD 2>/dev/null)" ] \
        || stop "This copy has commits that aren't on any branch. I haven't touched anything."
fi

# A setting from .env, without its comment, quotes or spaces.
setting() {
    [ -f .env ] || return 0
    sed -n "s/^[[:space:]]*$1=//p" .env | tail -n 1 | sed -e 's/[[:space:]]*#.*//' -e 's/[[:space:]]*$//' -e "s/^[\"']//" -e "s/[\"']\$//"
}
DATA="$(setting CERBERUS_DATA_DIR)"
DATA="${DATA:-$REPO/data}"
case "$(setting DATABASE_URL)" in
    ''|sqlite:///./data/*|sqlite:///data/*|"sqlite:///$DATA/"*) ;;
    *) stop "Your .env keeps the database outside the data folder, so I can't back it up. I haven't touched anything." ;;
esac

# ── Docker, and how Cerberus runs here ───────────────────────────────────────

DOCKER=no
if have docker; then
    if ! docker info >/dev/null 2>&1; then
        say "Starting Docker"
        open -a Docker 2>/dev/null || note "Please open Docker Desktop."
        tries=0
        until docker info >/dev/null 2>&1; do
            tries=$((tries + 1))
            [ "$tries" -le 60 ] || stop "Docker didn't start. Open Docker Desktop, wait until it says it's running, then run this again."
            sleep 3
        done
    fi
    DOCKER=yes
fi

native_running() {
    local pid
    for pid in $(pgrep -f 'uvicorn app:app' 2>/dev/null); do
        [ "$(cwd_of "$pid")" -ef "$REPO" ] && return 0
    done
    return 1
}
MODE=""
container=no; container_up=no; native=no
if [ "$DOCKER" = yes ]; then
    while IFS='|' read -r dir state; do
        [ -n "$dir" ] && [ "$dir" -ef "$REPO" ] || continue
        container=yes
        [ "$state" = running ] && container_up=yes
    done <<EOF
$(app_containers '{{.Label "com.docker.compose.project.working_dir"}}|{{.State}}')
EOF
fi
[ -x venv/bin/python3 ] && native=yes
if [ "$container_up" = yes ]; then MODE=docker      # the one running now wins
elif native_running && [ "$native" = yes ]; then MODE=native
elif [ "$container" = yes ] && [ "$native" = no ]; then MODE=docker
elif [ "$native" = yes ] && [ "$container" = no ]; then MODE=native
elif [ "$DOCKER" = no ]; then MODE=native
elif [ "$native$container" = nono ] && [ ! -e "$DATA/app.db" ]; then MODE=native   # never started yet
else
    printf '\nHow do you start Cerberus?\n  1) ./start-macos.sh\n  2) Docker\n'
    ask "Type 1 or 2:"
    case "$REPLY" in 1) MODE=native ;; 2) MODE=docker ;; *) stop "Please answer 1 or 2." ;; esac
fi
if [ "$MODE" = docker ]; then note "Runs in Docker."; else note "Runs with ./start-macos.sh."; fi
if [ "$MODE" = native ] && ! have brew; then
    stop "Homebrew isn't installed, and Cerberus needs it. Install it from https://brew.sh, open a new Terminal window, then run this again."
fi
[ "$DOCKER" = yes ] || note "Docker isn't installed, so I'll leave out the Claude sandbox. To add it, install Docker Desktop, then run this again."

# ── Check for the update before stopping anything ────────────────────────────

say "Downloading the update ($BRANCH)"
git fetch --no-recurse-submodules "$REMOTE" "+refs/heads/$BRANCH:refs/remotes/$REMOTE/$BRANCH" \
    || stop "The update couldn't be downloaded. Check your internet connection. Nothing has changed."
NEW="refs/remotes/$REMOTE/$BRANCH"
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
    git merge-base --is-ancestor "$BRANCH" "$NEW" \
        || stop "Your copy of $BRANCH has commits that aren't on GitHub. Nothing has changed."
fi

# ── Stop Cerberus and copy the data ──────────────────────────────────────────

if [ "$MODE" = docker ]; then
    say "Stopping Cerberus"
    docker compose stop cerberus cerberus-gateway || stop "Cerberus couldn't be stopped."
    STOPPED=yes
fi
while native_running; do
    ask "Cerberus is running. Press Ctrl+C in its window to stop it, then press Return here."
done

if [ -d "$DATA" ] && [ "$FRESH" = no ]; then
    say "Copying your data"
    folder="$HOME/cerberus-backups/$(date +%Y-%m-%d-%H%M%S)"
    while [ -e "$folder" ]; do folder="$folder-again"; done
    (umask 077; mkdir -p "$folder") || stop "The backup folder couldn't be made. Nothing has changed."
    # A clone is instant and takes no space, where the disk supports it.
    if ! cp -cRp "$DATA" "$folder/data" 2>/dev/null; then
        need="$(du -sk "$DATA" | cut -f1)"
        free="$(df -Pk "$folder" | awk 'NR==2 {print $4}')"
        [ "$free" -gt "$need" ] || stop "There isn't enough disk space to copy your data. Nothing has changed."
        mkdir "$folder/copy" && cp -Rp "$DATA" "$folder/copy/data" \
            || stop "Your data couldn't be copied, so I stopped. Nothing has changed."
        if [ -e "$folder/data" ]; then mv "$folder/data" "$folder/unfinished-first-try"; fi
        mv "$folder/copy/data" "$folder/data" && rmdir "$folder/copy" || stop "Your data couldn't be copied. Nothing has changed."
    fi
    if [ "$(find "$DATA" | wc -l)" -ne "$(find "$folder/data" | wc -l)" ]; then
        stop "The copy of your data isn't complete, so I stopped. Nothing has changed."
    fi
    if [ -f .env ]; then cp -p .env "$folder/env" || stop "Your .env couldn't be copied. Nothing has changed."; fi
    BACKUP="$folder"
    note "$BACKUP"
fi

# ── Update ───────────────────────────────────────────────────────────────────

say "Updating"
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
    git switch --quiet "$BRANCH" && git merge --quiet --ff-only "$NEW"
else
    git switch --quiet --create "$BRANCH" --track "$REMOTE/$BRANCH"
fi || stop "Git couldn't switch to the update, for the reason above. Your files are as they were."
note "Now on $BRANCH, $(git log -1 --format='%h from %cd' --date=format:'%b %d')."
[ "$BEFORE" = "$BRANCH" ] || note "You were on $BEFORE."

# ── The Claude sandbox ───────────────────────────────────────────────────────

if [ "$DOCKER" = yes ] && [ -f docker/agent-sandbox/Dockerfile ]; then
    say "Preparing the Claude sandbox (a big download the first time)"
    image="$(sed -n 's/^FROM //p' docker/agent-sandbox/Dockerfile | head -n 1)"
    docker pull "$image" || stop "The sandbox's browser couldn't be downloaded."
    docker build -t cerberus/agent-sandbox:1 docker/agent-sandbox || stop "The sandbox couldn't be built."
    # A sandbox's ports have no login, so keep them off your network. For Docker
    # it has to be in .env. start-macos.sh adds it there itself.
    port_host="$(setting SANDBOX_PUBLISH_HOST)"
    if [ -z "$port_host" ]; then
        port_host=127.0.0.1
        if [ "$MODE" = docker ]; then
            printf '\n# Keeps sandbox ports off your network.\nSANDBOX_PUBLISH_HOST=127.0.0.1\n' >> .env \
                || stop "The sandbox setting couldn't be saved in .env."
        fi
    fi
    SANDBOX_PUBLISH_HOST="$port_host" docker compose up -d --force-recreate opensandbox-server \
        || stop "The sandbox server couldn't start."
fi

# Runs Claude Code where Cerberus will. API keys are left out, as Cerberus does.
claude_code() {
    if [ "$MODE" = docker ]; then
        local uid; uid="$(setting PUID)"
        docker compose exec -u "${uid:-1000}" cerberus claude "$@"
    else
        env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN claude "$@"
    fi
}
signed_in() { claude_code auth status --json </dev/null 2>/dev/null | grep -qE '"subscriptionType": *"[a-z]|"authMethod": *"(claude\.ai|oauth_token)"'; }
sign_in() {
    if signed_in; then note "Claude Code is signed in."; return 0; fi
    printf '\n  Your step: sign in to Claude with your Pro account.\n\n'
    claude_code auth login
    signed_in || note "Claude isn't signed in to a subscription, so its sandbox won't work yet. The rest of Cerberus will."
}

# True for 2.1.354 and newer.
new_enough() {
    claude --version 2>/dev/null | awk -v want="$CLAUDE_VERSION" '
        { split($1, a, "."); split(want, b, ".")
          for (i = 1; i <= 3; i++) if (a[i] + 0 != b[i] + 0) { ok = (a[i] + 0 > b[i] + 0); exit }
          ok = 1; exit }
        END { exit ok ? 0 : 1 }'
}

if [ "$MODE" = native ]; then
    if [ "$DOCKER" = yes ]; then
        say "Checking Claude Code"
        PATH="$PATH:$HOME/.local/bin"
        if ! have claude; then
            curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE_VERSION" || stop "Claude Code couldn't be installed."
            hash -r
        elif ! new_enough; then
            claude update
            if ! new_enough && have brew && brew list --cask claude-code >/dev/null 2>&1; then
                brew upgrade --cask claude-code
            fi
        fi
        new_enough || stop "Claude Code needs to be version $CLAUDE_VERSION or newer, and it couldn't be updated."
        sign_in
    fi
    say "Starting Cerberus. Leave this window open, and press Ctrl+C here to stop it."
    [ -n "$BACKUP" ] && note "Your data was copied to $BACKUP"
    exec ./start-macos.sh
fi

say "Building and starting Cerberus (this can take several minutes)"
docker compose build || stop "Cerberus couldn't be built."
docker compose up -d || stop "Cerberus couldn't start."
STOPPED=no
port="$(setting APP_PORT)"
url="http://localhost:${port:-7000}"
tries=0
until curl -fs "$url/api/health" >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -le 90 ] || stop "Cerberus was started but doesn't answer at $url."
    sleep 2
done
say "Checking Claude Code"
sign_in
say "Cerberus is running at $url"
[ -n "$BACKUP" ] && note "Your data was copied to $BACKUP"
open "$url" 2>/dev/null || true
