# Changelog

All notable changes to Cerberus. Pairs with the CC changelog panel (PR #81).

## [Unreleased]

### Upgrade notes: security fixes from odysseus

Check these before updating. Your data is upgraded in place.

- **Back up `data/.app_key` together with `data/`.** More saved secrets are now encrypted with it. Without it the app starts, but saves no new passwords or keys until you restore it or set `CERBERUS_ACCEPT_LOST_APP_KEY=1`.
- **Mail servers with a self-signed certificate** need `EMAIL_CA_BUNDLE` (preferred) or `EMAIL_TLS_INSECURE_HOSTS`. A mail bridge on the same machine keeps working without either.
- **API tokens open only the paths of their scope.** A chat client needs the `chat` scope.
- **Admin only from now on:** Codex cookbook actions, starting desktop apps, gateway schedules, and the finance, goals and projects panels.
- **From chat, the agent can no longer** add MCP servers that run a command (allow some with `CERBERUS_MCP_ALLOWED_COMMANDS`, or add them in Settings) or turn tools back on.
- **Files the agent keeps live in `data/agent_workspace`.** Move files it saved directly in `data/` there if it should open them again.
- **"Nobody" chats are kept in memory only.** Old chats with that name that still hold messages show up in the sidebar, so delete the ones you don't want.
- **The code sandbox now makes its own key** instead of using one shared by every install. Run `docker compose up -d` once so the server and Cerberus both pick it up. If Cerberus runs on another machine than the server and you never set a key, copy `data/sandbox_api_key` from the server to Settings → Sandbox.
- **The search tool (SearXNG) moves to its 24 October 2026 release**, which stops trusting certificates from a certificate authority whose keys leaked that month. Run `docker compose up -d` to get it. Your search settings are kept.
- **Document search data in Docker now survives an update.** It used to sit inside the ChromaDB container, so replacing that container emptied it. A plain `docker compose up -d` copies it to where it is kept. Don't add `--remove-orphans` that first time: it deletes the old container before the copy. Afterwards the old container stays behind, stopped, and Compose calls it an orphan. Once document search works you can remove it with `docker compose up -d --remove-orphans`. The service is now called `chroma`. `./start-macos.sh` always kept its data and is unchanged.
- **RMBG-1.4 background removal** needs a pinned model version in `CERBERUS_RMBG_REVISION`.

### Changed
- The agent's browser now runs in an OpenSandbox container, one per chat, and can't reach your computer or home network. It no longer runs on the host, so it needs the sandbox server
- Docker: the Claude login now lives in its own volume instead of your home folder's `~/.claude`. Sign in once with `docker compose exec -u "${PUID:-1000}" cerberus claude auth login`
- Fixed: `start-macos.sh` replaced pinned packages with newer ones, which turned off document and memory search
- `update-macos.sh` — one command that installs Cerberus on a Mac, or backs up your data, updates it and starts it again
- Sandbox ports are kept off your network when you start Cerberus with `start-macos.sh`. In Docker or on Linux, set `SANDBOX_PUBLISH_HOST` as `.env.example` explains
- Claude (Subscription) uses the model you pick, checks your login with Claude Code itself, and refuses logins billed per token. Only an admin can add it

### Added

#### Security
- Removed the ChromaDB Python package and the orjson library it brought in; Cerberus now talks to ChromaDB with its own client. On macOS, `start-macos.sh` downloads a checksum-verified ChromaDB server
- Prompt-injection guard: outside content is always marked as untrusted, risky actions wait for your OK, and a local detector flags likely attacks
- Approve/Reject cards in chats, also listed in the GATEWAY tab
- Private wake word: an optional switch that listens for "Hey Jarvis" on your own computer, so waiting for the wake word sends no audio to the browser's speech service

#### Sandbox
- Sandbox agent — Claude on your own subscription, working in a private sandbox with a shell, files and a browser. Off by default, one account only (Settings → Add Models, `docs/CLAUDE_AGENT_MODE.md`)
- Test the sandbox — one button that starts the sandboxes and checks they can't reach your home network
- Sandbox credentials — agent code can call one HTTPS host with a key it never sees (Settings → Sandbox)

#### Documents
- Scanned PDFs are now readable and searchable. Text recognition runs on your machine, in a process with no access to your files or network

#### Command Center
- Council presets — save/load named agent routing configurations
- Changelog panel in the COUNCIL tab — in-app release notes (PR #81)
- i18n foundation — locale switching (EN/ES), `setLocale()` in `i18n.js` (PR #81)
- Memory Timeline sub-panel in the ASSISTANT tab
- Interactive panels: MCP servers that support MCP Apps can show a chart, form or board in the chat, in a locked-down frame ([docs](docs/MCP_PANELS.md))
- Custom-persona badge on agent cards
- Wake-word activation — configurable phrase, `cerberus.wake_word_enabled` pref
- Agent skill assignment from the CC AGENTS tab
- Agent health monitor — per-agent up/down status strip with auto-recovery reset endpoint
- DOCUMENTS sub-panel in the ASSISTANT tab — list, view, import, new, delete
- NOTES sub-panel in the ASSISTANT tab — search, pin, Markdown preview, word count
- CONTACTS sub-panel in the ASSISTANT tab
- CC RESEARCH sub-panel — saved searches + history
- COMPARE tab — fan one prompt to up to 4 agents in parallel, blind-score
- OBSERVE tab — per-agent / per-model token breakdown, sparklines, session history
- Action log — every tool call an agent makes, written down before it runs (Command Center → Observe, kept for 30 days)
- Carry on after a restart — a turn that a restart cut off says what was finished and what is unclear, and continues only when you ask
- Clearer approvals — cards say what the action would do, agent requests can be answered in the agent's own chat, and waiting requests survive a restart
- System diagnostics strip in the OBSERVE tab (CPU, memory, uptime)
- GATEWAY tab — approval cards for high-risk agent tool calls
- Email composer panel in the CC GATEWAY tab
- Webhook manager panel in the CC WORKSPACE tab
- Scheduled-task manager panel in the CC WORKSPACE tab
- COMMAND tab — replaced placeholder mocks with live task + model data
- Inbox for scheduled tasks — results wait in Tasks → Inbox until you read them, with an unread count in the sidebar
- Scheduled tasks try again after 5, 15 and 30 minutes when the model can't be reached, unless a tool had already run or an action is waiting for your approval
- A scheduled task that got an error from the model is no longer saved as a successful run
- Keyboard shortcuts overlay (`?`) + quick-search overlay
- Expanded keyboard shortcuts: `r`, `t`, `p`, `g`, `Shift+R`, `Cmd+Enter`, `Cmd+/`
- Browser notifications for agent and room completion events
- Per-agent invocation-count chip (telemetry) on agent cards
- Memory viewer with search, count, and fallback in the AGENTS tab
- Prompt-testing panel on agent cards — history, diff, export
- Activity heatmap — last 30 days of agent invocations + streak chips on the dashboard
- Gateway status endpoint + CC HUD panel + GATEWAY tab badge

#### Voice
- Kokoro TTS offline neural voice engine
- Wake-word hands-free activation
- Transcript auto-save as note
- Recent-sessions strip in the VOICE panel

#### Gateway
- Discord platform adapter
- Per-platform tool tiers (scoped allowlists)
- Approval gate queue — high-risk actions require operator sign-off
- Email allowlisting — inbound gateway users filtered by domain/address

#### Documents & Research
- MarkItDown import: `.docx`, `.xlsx`, `.pptx`, `.pdf`, YouTube URLs
- Deep Research multi-step gather + synthesise → visual report

#### Agents
- 16 V4 tool-using agents: ARCHITECT, CODER, TESTER, RESEARCHER, REVIEWER, SECURITY, ORCHESTRATOR, DEVOPS, DATA-ANALYST, SCRIBE, DESIGNER, DEBUGGER, PLANNER, LIBRARIAN, OPTIMIZER, PROMPTSMITH
- Per-model settings — reasoning effort, context size and native tool calling for each model on an endpoint (Settings → Add Models)
- Per-agent invocation telemetry (`invocation_count`)
- Git change summariser — auto-summarises commits on push
- Thread summariser — condenses long agent threads on demand
- Long chats reuse what the model has already read — tools stay the same from one message to the next, and Claude stores the conversation as well as the system prompt
- Message Stats shows how many input tokens were reused, and the cost counts them at their lower price

#### Mobile
- `GET /api/mobile` — session summary, thread list, paginated thread messages
- Push-token registration for browser + mobile notifications

#### Profile & Onboarding
- Operator profile — name, preferred model, notification prefs
- First-login onboarding wizard

#### Cyber Apps (native app panel)
- CyberLab Companion
- NetLab — packet/protocol playground
- NetworkMap — force-directed network topology visualiser
- ReconDesk — recon dashboard
- VaultCore
- CredVault
- GhostVault
- Dashboard — activity widgets
- ReportForge
- PlaybookStudio
- SignalBoard
- TerminalLink — Python PTY WebSocket bridge

#### Infrastructure
- OpenSandbox integration — every agent shell/code action isolated from host, fails closed
- Messaging gateway and cron scheduler (Phase 3)
- Claude Subscription subprocess provider
- Contacts API and CC panel

### Fixed

- Sandboxed Python containing quotes no longer breaks before it runs
- The sandbox works when Cerberus runs outside Docker (`start-macos.sh`), where creating one used to time out
- A sandbox without a network policy is refused instead of started with open egress
- Opening Home in a new browser no longer erases calendar events, goals and personal finance entries
- Renamed `docs/odysseus.jpg` → `docs/cerberus.jpg`; updated all README references
- Calendar changes from the gateway can no longer skip approval by using a short action name, a wrapper or a batch
- Revert/re-apply PlaybookStudio migration (clean consolidation)
- Claude 5 and Opus 4.7+ over the API no longer fail with HTTP 400, because temperature is left out for them

### Changed

- OpenSandbox 0.1.16 → 1.3.1, with client, server, execd and egress pinned to one release
- Sandbox egress is enforced at packet level (`dns+nft`), so bare IPs are blocked too
- Rebrand: odysseus → Cerberus; C3/H2/H3 hardening applied (Phase 1)
- Security audit Phase 0: `AUTH_ENABLED` hardcoded, `LOCALHOST_BYPASS` removed, internal token unpredictable, `shlex.quote()` on tmux `cmd`
- Vendor pins locked in `PROVENANCE.md`
- `dashboard.css` split to keep files under 500 lines
- Wave-1 cyber-app consolidation — all native apps ported to unified panel pattern
