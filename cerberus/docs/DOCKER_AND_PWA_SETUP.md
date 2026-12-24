# Installing Cerberus & connecting Docker features

This guide covers **installing Cerberus as an app** (PWA) and **connecting the
Docker-backed features** — sandboxed code execution (OpenSandbox), vector
memory/RAG (ChromaDB), and web search (SearXNG) — including the **ChromeOS**
case.

## How it fits together (read this first)

Cerberus is two things:

- **The app + web UI** — a Python server that serves the interface you install
  as a PWA.
- **Docker-backed features** — OpenSandbox, ChromaDB and SearXNG, which run as
  containers.

The app talks to those services **over HTTP, by URL** — it never needs the
Docker socket itself. So "connecting Docker" always comes down to giving the app
three URLs in **Settings → Sandbox**:

| Setting | Env var | Points at | Example |
|---|---|---|---|
| Sandbox server URL | `SANDBOX_URL` | OpenSandbox server | `http://localhost:8090` |
| Vector store URL | `CHROMA_URL` | ChromaDB | `http://localhost:8100` |
| SearXNG URL | `SEARCH_SEARXNG_INSTANCE` | SearXNG | `http://localhost:8080` |

> **Off by default.** With those unset/unreachable, Cerberus runs fine — the UI
> and non-Docker features work; code execution simply **fails closed** (it never
> runs on the host). The Settings → Sandbox banner shows the live state.

Pick the setup that matches you:

- **[Setup 1 — Remote Docker server + PWA client](#setup-1)** *(recommended)*
- **[Setup 2 — All-in-one on ChromeOS (Crostini)](#setup-2)**
- **[Setup 3 — Sandbox-only in Crostini](#setup-3)**

---

<a name="setup-1"></a>
## Setup 1 — Remote Docker server + PWA client (recommended)

Run the Docker stack on a capable Linux box; use your Chromebook/laptop/phone as
a thin installed-app client. Native Docker (no VM nesting), best performance, and
one server serves every device.

### 1. Stand up the server (on the Linux machine)

```bash
git clone https://github.com/ItsEliias/Cerberus.git
cd Cerberus/cerberus
cp .env.example .env            # then edit secrets (see below)
docker compose up -d            # starts cerberus + opensandbox + chromadb + searxng
```

### 2. The sandbox API key (server)

The server makes a random key on first start and keeps it in
`data/sandbox_api_key`. To choose your own instead, set it in `.env`:

```bash
OPENSANDBOX_API_KEY=<a long random secret>
```

Restart: `docker compose up -d`. The same key goes in the client's
Settings → Sandbox (step 6).

### 3. Confirm the server is reachable

```bash
curl http://<server-ip>:7000/api/health     # -> {"status":"ok"}
```

Note the server's LAN IP (e.g. `192.168.1.50`). For access outside the LAN, see
[Secure remote access with Tailscale](#tailscale).

### 4. Open Cerberus on the client

In Chrome on the Chromebook/laptop, go to `http://<server-ip>:7000` and log in
(first launch: create your admin account).

### 5. Install it as an app (PWA)

- **Chrome / ChromeOS:** click the **install icon** in the address bar (a
  monitor with a ↓), **or** ⋮ menu → **Cast, save & share → Install page as
  app…** → **Install**.
- It opens in its own window with the Cerberus icon and pins to the shelf/taskbar.

### 6. Point the app at the Docker services

In the app: **Settings → Sandbox** (admin only) →

1. Tick **Enable sandboxed code execution**.
2. **Sandbox server URL** → `http://<server-ip>:8090`
3. **API key** → the key from step 2.
4. *(optional)* **Vector store URL** → `http://<server-ip>:8100`,
   **SearXNG URL** → `http://<server-ip>:8080`.
5. **Save**, then **restart** Cerberus (settings apply on next launch).

> The server's compose file already wires the containers to each other; from the
> client you only point at the **server**, not at individual containers.

### 7. Verify

Re-open **Settings → Sandbox**. The banner should read **✅ Connected to the
Docker sandbox** and run a code snippet without error.

---

<a name="setup-2"></a>
## Setup 2 — All-in-one on ChromeOS (Crostini)

Everything on the Chromebook. Works, but heavier: OpenSandbox spawns its own
containers, so you get containers-inside-Docker-inside the Crostini VM. Best on a
Chromebook with **≥ 8 GB RAM**.

### 1. Enable Linux (Crostini)

**Settings → Advanced → Developers → Linux development environment → Turn on.**
Give it a few GB of disk.

### 2. Install Docker inside Crostini

In the Linux **Terminal**:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-plugin
sudo usermod -aG docker $USER      # then log out/in of the Linux container
```

### 3. Run the whole stack

```bash
git clone https://github.com/ItsEliias/Cerberus.git
cd Cerberus/cerberus
cp .env.example .env
docker compose up -d
```

The containers reach each other by service name automatically
(`opensandbox-server:8090`, `chromadb:8100`, …) — nothing to configure in the
app for that.

### 4. Expose the web port to ChromeOS

ChromeOS runs Crostini in a VM, so tell it to forward the port:

**Settings → Advanced → Developers → Linux → Port forwarding → add TCP `7000`.**

### 5. Open + install

In Chrome, go to **`http://localhost:7000`** (or `http://penguin.linux.test:7000`)
→ log in → **Install as app** (as in Setup 1, step 5).

### 6. Sandbox settings

Because the app and its Docker services are in the same Crostini network, the
defaults usually work. If the banner shows unreachable, set
**Settings → Sandbox → Sandbox server URL** to `http://opensandbox-server:8090`,
save, restart.

---

<a name="setup-3"></a>
## Setup 3 — Sandbox-only in Crostini

You run Cerberus elsewhere (or as a light instance) but want the **sandbox** on
the Chromebook's Docker.

1. In Crostini, run just the sandbox and publish its port:
   ```bash
   docker run -d -p 8090:8090 -e OPENSANDBOX_SERVER_API_KEY=<key> \
     -v /var/run/docker.sock:/var/run/docker.sock opensandbox/server:release-1.3.1
   ```
2. Forward TCP `8090` to ChromeOS (Setup 2, step 4).
3. In **Settings → Sandbox**: set **Sandbox server URL** to
   `http://localhost:8090` (or `http://penguin.linux.test:8090`) + the API key →
   Save → restart.

---

<a name="tailscale"></a>
## Secure remote access with Tailscale (phone app)

This is the way to use Cerberus as an app on your phone, from anywhere,
without opening a single port. `tailscale serve` gives the server a private
HTTPS address on your tailnet. HTTPS matters: without it the phone can't
install Cerberus properly (no service worker), voice input is blocked, and
session cookies can't be marked secure.

1. Install Tailscale on the **server** and your **phone**
   (`https://tailscale.com/download`), signed in to the same tailnet.
2. On the server, keep Cerberus on loopback (the default `APP_BIND=127.0.0.1`)
   and turn on secure cookies in `.env`:

   ```bash
   SECURE_COOKIES=true
   ```

   Restart: `docker compose up -d`.
3. Share it on the tailnet:

   ```bash
   sudo tailscale serve --bg --https=443 7000
   ```

   If another app on the same machine already uses 443 (for example Cipher),
   pick one of Tailscale's other HTTPS ports instead:

   ```bash
   sudo tailscale serve --bg --https=8443 7000
   ```

   `tailscale serve status` prints the address, e.g.
   `https://homelab.your-tailnet.ts.net` (add `:8443` if you used that port).
4. On the phone, open that address and log in, then:
   - **Android (Chrome):** menu > *Install app* (or *Add to Home screen*).
   - **iPhone (Safari):** Share > *Add to Home Screen*.

Requests that arrive through `tailscale serve` are always treated as remote:
they must log in, and they never get the loopback trust a direct local
connection has. Everything stays inside your tailnet: no port-forwarding, no
public exposure. Do not use `tailscale funnel`, which publishes to the
internet.

To stop sharing: `sudo tailscale serve --https=443 off` (or `=8443`).

---

## Sandbox credentials

**Settings → Sandbox → Sandbox credentials** lets agent code call an API without
seeing the key. Give it a name, one host such as `api.github.com`, and the key.
Agent code gets a placeholder, and the real key is added to matching HTTPS
requests on their way out of the sandbox.

- New credentials are off, and allow `GET` only, until you change that.
- Every agent that runs code can use an enabled credential, so prefer a
  read-only key.
- It needs the server settings in this repo's `docker-compose.yml`
  (`[egress] mode = "dns+nft"`). A bare `docker run` server doesn't have them.
- While a credential is enabled, HTTPS from the sandbox is decrypted by the
  egress container beside it, so tools that pin certificates won't connect.

## Upgrading from OpenSandbox 0.x

Pull and recreate the containers so the client and server match:

```bash
docker compose pull opensandbox-server
docker compose up -d --build
```

The first sandbox after that is slower while Docker downloads the new images.

---

## Verifying & troubleshooting

- **Settings → Sandbox banner:**
  - ⚠️ *OFF* — enable the toggle, set the URL, save, restart.
  - ✅ *Connected* — you're good.
  - ⛔ *Enabled but can't reach `<url>`* — the URL/port is wrong or the server is
    down (see below).
- **"Couldn't reach the server":** confirm `curl http://<host>:8090/health`
  succeeds from the client. On ChromeOS, check the Crostini **port forwarding**
  entry exists.
- **Windows firewall / LAN:** allow inbound `7000`/`8090` on the server, and make
  sure the client is on the same network (or tailnet).
- **API key mismatch:** the client's Settings → Sandbox key must equal the
  server's `OPENSANDBOX_API_KEY`, or `data/sandbox_api_key` on the server if
  that isn't set.
- **Settings didn't take effect:** they apply on the **next launch** — fully quit
  and reopen Cerberus.

> Security: the sandbox **fails closed**. If it can't reach a configured server,
> code execution errors out — it never silently runs on the host.

---

## The agent's browser

Playwright MCP and Chromium run in their own sandbox, one per chat, and never on
your computer. Without a working sandbox server the agent has no browser.

1. Download the image once on the machine that runs the sandbox server (it's
   large, so the first use would otherwise time out):

   ```bash
   docker pull mcr.microsoft.com/playwright/mcp:v0.0.88
   ```

2. Build the Claude sandbox agent's image, which the check also covers:

   ```bash
   docker build -t cerberus/agent-sandbox:1 docker/agent-sandbox
   ```

3. Check that they work and that your network is out of reach. Run this from
   `cerberus/`, with your router's address added at the end. **Test the sandbox**
   in Settings → Add Models does the same without the extra address:

   ```bash
   python scripts/check_sandbox_browser.py 192.168.1.1
   ```

Pages on the public web open normally. Private, home-network and link-local
addresses are dropped by packet filter, so a page can't reach them by any name.
This needs `[egress] mode = "dns+nft"`, which the bundled compose files set.
Cerberus checks it each time and refuses to start the browser without it.

Your network's own public address is still public. If your router's admin page
answers there, turn that off on the router.

A sandbox's own control port has no login. Set `SANDBOX_PUBLISH_HOST` in `.env` so
other devices on your network can't reach it: `127.0.0.1` with Docker Desktop, or
Docker's bridge address, usually `172.17.0.1`, on Linux. Then restart the server:

```bash
docker compose up -d --force-recreate opensandbox-server
```

`start-macos.sh` does both for you.

---

## Your Claude login in Docker

Claude Code is in the Cerberus image, and its login has its own Docker volume,
`claude-login`. Sign in once:

```bash
docker compose exec -u "${PUID:-1000}" cerberus claude auth login
```

See [CLAUDE_AGENT_MODE.md](CLAUDE_AGENT_MODE.md) for the sandbox agent that uses it.
