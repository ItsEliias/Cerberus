# Sandbox agent

Claude, on your own Claude Pro or Max subscription, working inside a private
sandbox with a shell, files and a browser. You use it from a normal Cerberus
chat and watch each step as it happens.

It's off by default, works for one account only, and does one task at a time.

## Turn it on

Run these from `cerberus/` on the computer that runs Cerberus.

1. Install or update Claude Code, then sign in with your subscription. It needs
   2.1.354 or newer.

   ```bash
   npm install -g @anthropic-ai/claude-code@2.1.354
   claude auth login
   ```

   If Cerberus runs in Docker, Claude Code is already in the image. Sign in there
   instead. The login is kept in its own Docker volume, `claude-login`:

   ```bash
   docker compose exec -u "${PUID:-1000}" cerberus claude auth login
   ```

2. Build the sandbox image. It's about 2 GB.

   ```bash
   docker pull mcr.microsoft.com/playwright/mcp:v0.0.88
   docker build -t cerberus/agent-sandbox:1 docker/agent-sandbox
   ```

3. Start the sandbox server:

   ```bash
   docker compose up -d opensandbox-server
   ```

4. In Cerberus, open **Settings → Add Models**. Turn on **Claude
   (Subscription)** if you haven't, then use the **Sandbox agent** card: press
   **Test the sandbox**, tick the switch and save.

5. In a chat, pick a Claude (Subscription) model and Agent mode.

The test starts the sandboxes for real. It opens a public page in each, tries to
reach your computer and home network, and passes only if nothing there answers. It
also checks that other devices on your network can't reach the sandbox.
To add an address of your own, such as your router's:

```bash
python scripts/check_sandbox_browser.py 192.168.1.1
```

## How it works

| Part | Where it runs |
|------|---------------|
| Claude Code, unmodified, with your login | Next to Cerberus |
| Tool server (`mcp_servers/agent_sandbox_server.py`) | Next to Cerberus, started by Claude Code |
| Commands, files, browser | In the sandbox |

Claude Code starts with its own tools switched off. The only tools it gets are
`run`, `read`, `write` and the browser's, and each of them acts in the sandbox.
Before the first step Cerberus reads Claude Code's start-up report, and stops the
task if it lists any other tool or an API key.

A chat keeps its sandbox for 10 minutes after an answer, so you can follow up.
Stop, an error, the time limit, turning the switch off, or closing Cerberus ends
Claude Code and deletes the sandbox.

Code: `src/claude_agent.py` runs a task, `src/agent_tools/agent_sandbox.py` owns
the sandbox and its rules, and `src/agent_tools/sandbox_browser.py` is the
browser that other agents use too.

## The walls

- **Your login** stays outside. Cerberus never reads, copies or stores it, and it
  isn't in the sandbox.
- **Your Claude Code settings** aren't loaded: no hooks, memory, plugins, tool
  servers or claude.ai connectors. A web page can't reach your mail through them.
- **Your network** is blocked at packet level: private, link-local and cloud
  metadata addresses, all of IPv6, and the mail ports. The rules are read back
  from the server before each task. The task doesn't start if they aren't in force.
- **Other devices.** A sandbox's control port has no login, so it mustn't be open
  to your network. `start-macos.sh` closes it by putting
  `SANDBOX_PUBLISH_HOST=127.0.0.1` in `.env`. On Linux, or if you run Cerberus in
  Docker, set it yourself as `.env.example` explains.
- **No host fallback.** With no sandbox, there is no task.
- **Only you.** An admin turns it on in their own browser session, for their own
  account. API tokens, gateway chats (Discord, Telegram, Slack), scheduled jobs,
  other users and Cerberus's own agents can't use it.
- **No surprise bill.** API keys are kept from Claude Code, and the task stops if
  your plan's limit runs out and Claude moves on to paid extra usage.
- **Later actions wait.** Once Claude has read the web in a chat, risky actions
  by any other model in that chat need your OK, as they do after a web search.

## Limits to know about

- Everything in the chat so far goes to Claude, and it has the open web. A hostile
  page could trick it into sending that text somewhere. Start a new chat for tasks
  that visit sites you don't trust.
- Your home connection's public address isn't blocked, because it looks like any
  other. If your router's admin page answers there, turn that off on the router.
- Files are deleted with the sandbox. Ask for anything you want to keep in the
  reply.
- Cerberus's memories, documents, email and accounts aren't shared with it.
- Text only for now: pictures and files attached to a message aren't passed on.
- It isn't available in the packaged desktop app.
- It uses the same plan limits as your other Claude use, and long tasks use a lot.

## Using your subscription here

Anthropic lets you use your own subscription through Claude Code, signed in with
Claude Code's own sign-in. It doesn't let a product offer Claude login to other
people or send their requests through one person's plan. That's why this works for
one account. Read Anthropic's
[legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance)
before changing that, or before giving other people a Cerberus with it turned on.

## Tests

`tests/test_claude_agent.py` runs everywhere, with stand-ins.
`tests/test_agent_sandbox_live.py` uses the real Claude Code and a real sandbox,
with a stand-in model that obeys a hostile page. GitHub runs it when these files
change. To run it yourself:

```bash
CERBERUS_SANDBOX_LIVE=1 python -m pytest tests/test_agent_sandbox_live.py
```
