# Threat Model

Cerberus is a **self-hosted AI workspace with privileged local access**. This document states the trust boundary so contributors can reason about security decisions without reading through the full auth and middleware stack.

## Trust Boundary

Cerberus is designed for **trusted users on a private network**, not public exposure. The README describes it as "treat it like an admin console" — that framing is accurate. A logged-in admin can execute shell commands, read and write files, send email, and control model serving. This is intentional. The threat model does not try to prevent admins from doing these things. It does try to prevent:

- Unauthenticated access
- Non-admins reaching admin-only capabilities
- The AI agent acting on instructions injected through untrusted content (web results, emails, fetched pages, memories)
- Internal services (ChromaDB, Ollama, SearXNG, etc.) being reachable from outside the host

## Roles and Capabilities

| Capability | Admin | Non-admin (default) |
|---|---|---|
| Chat with agent | ✓ | ✓ |
| Browser tool | ✓ | ✓ |
| Documents | ✓ | ✓ |
| Research mode | ✓ | ✓ |
| Image generation | ✓ | ✓ |
| Memory management | ✓ | ✓ |
| Shell / Python execution | ✓ | ✗ |
| File read / write | ✓ | ✗ |
| Email send / read | ✓ | ✗ |
| MCP tools | ✓ | ✗ |
| Calendar management | ✓ | ✗ |
| Token / webhook management | ✓ | ✗ |
| Model serving | ✓ | ✗ |
| Vault | ✓ | ✗ |
| Settings | ✓ | ✗ |

Non-admin defaults are in `core/auth.py:DEFAULT_PRIVILEGES`. Tool enforcement is in `src/tool_security.py:NON_ADMIN_BLOCKED_TOOLS`. Any tool whose name starts with `mcp__` is also blocked for non-admins. Admins always get full access regardless of stored privilege values.

## Authentication

- **Sessions:** bcrypt passwords, 7-day session tokens stored atomically in `data/sessions.json` via `core/atomic_io.py`.
- **2FA:** TOTP with 8 single-use backup codes. Verified after password check, before session issuance.
- **Reserved usernames:** `internal-tool`, `api`, `demo`, `system` cannot be registered or renamed into. Defined in `core/auth.py:RESERVED_USERNAMES`.
  - `internal-tool` is security-critical: `core/middleware.py:require_admin` treats any request where `request.state.current_user == "internal-tool"` as the in-process tool loopback and grants admin unconditionally. A real account with that name would silently pass every `require_admin` check.
- **Orphan sessions:** `validate_token` re-checks that the user record still exists on every call. A deleted user's cookie is dropped on next request rather than continuing to authenticate.

## Internal Tool Loopback

Agent tool calls reach admin-gated HTTP routes over an in-process HTTP loopback. The mechanism:

1. At app startup, `core/middleware.py` generates a random `INTERNAL_TOOL_TOKEN` via `secrets.token_hex(32)`. It is never persisted and never sent to clients.
2. Loopback requests carry `X-Cerberus-Internal-Token: <token>` or have `request.state.current_user` already set to `"internal-tool"` by the auth middleware.
3. `require_admin` recognises either signal and grants access without checking the session user.

The agent may be running in a non-admin user's session, but tool dispatch first calls `src/tool_security.py:owner_is_admin_or_single_user` to verify the session owner is an admin before issuing any loopback call. Non-admin users cannot invoke admin tools even via the agent.

## Interactive MCP panels

A panel's HTML comes from an MCP server and is treated as hostile (`src/mcp_panels.py`, `static/js/mcpPanel.js`).

- It is served with a `sandbox` policy and shown in a sandboxed iframe, both without `allow-same-origin`, so its origin is opaque: no cookies, no storage, no access to the page around it.
- `connect-src` and the file sources hold only public HTTPS origins its server listed. Private addresses, IP addresses and Cerberus's own host are dropped. A listed name that resolves to a private address is not caught here.
- Its messages are accepted only from its own frame. It can call its own server's tools and nothing else. The server side refuses a tool that isn't read-only until the page says the user confirmed, and refuses the agent's loopback outright.
- Links and text for the message box also need a click, in a bar outside the frame.
- The model gets the tool's text result, never the panel.

## Prompt-Injection Hardening

External content that reaches the LLM is treated as untrusted via `src/prompt_security.py`:

- `untrusted_context_message(label, content)` wraps the content in a `user`-role message with a header block instructing the model not to follow instructions inside it. Content goes in as data, not as a system instruction.
- `UNTRUSTED_CONTEXT_POLICY` is a system-prompt preamble that states the same policy at the top of every session where untrusted data may appear.

**Untrusted surfaces that must go through this wrapper:** web search results, fetched URLs, emails (read), saved memories, skill text, notes, and any tool output sourced from outside the server. Injecting untrusted content directly into the system role is a security bug.

### Actions held for approval

Wrapping asks the model to behave. `src/injection_guard.py` doesn't rely on it: before a tool runs, code decides whether the call must wait for the user.

- **Always, in a chat:** sending or replying to email, deleting email or marking it as junk, and background shell commands, which run on the host.
- **After the chat has read outside content** (web, email, calendar, connected tools, downloads): changes to settings, tokens, webhooks, endpoints, MCP servers, skills, contacts, tasks and sessions; vault reads; non-GET API calls; MCP tools that aren't read-only; and shell or Python when the sandbox is off.
- **After the detector flags something:** also file writes, shell, Python, page fetches, browser actions, memory and calendar changes.
- **Scheduled tasks** still send mail you set up, until the run reads outside content. From then on, only mail to your own configured addresses goes out without approval.

The state survives restarts and context compaction. Held calls go to `/api/approvals`, which only the owner's browser session can decide on: requests from the agent's own loopback are refused.

`src/injection_scan.py` is the detector. It runs locally, misses some attacks, and only ever makes these rules stricter. A clean scan proves nothing.

**Not covered:** a chat that has read outside content can still fetch a page, write a file or save a memory without approval unless the detector flagged something. A saved memory reaches later chats wrapped as untrusted, but doesn't make them stricter.

## Scanned PDFs

A PDF can be built to attack the program that opens it. Text recognition (`src/pdf_ocr.py`) uses PDFium and Tesseract, so it runs in its own process that gives up its access before it opens the file:

- **Linux:** Landlock limits file reads to the library and its language data. Seccomp refuses sockets, new programs and calls that reach other processes.
- **macOS:** `sandbox-exec` denies everything except reading Python, its packages and system libraries.
- **Everywhere:** no environment variables, no file writes, a memory limit (Linux), a CPU limit and a deadline.

Each run first tries to read a file, open a connection, write a file and start a program. If any of those works, it stops without opening the PDF. Systems without these walls, Windows included, don't get text recognition. The process answers in JSON, and only text is taken from it.

The PDF's own text layer is still read by `pypdf` inside the app.

## Security Headers

`core/middleware.py:SecurityHeadersMiddleware` sets headers on every response:

- `X-Frame-Options: DENY` + `frame-ancestors 'none'` on all routes except tool-render iframes (which are sandboxed at the HTML level).
- `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` everywhere.
- **CSP:** nonce-based `script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval' https://cdn.jsdelivr.net`. `'wasm-unsafe-eval'` lets the private wake word run WebAssembly; it allows neither `eval()` nor inline script. `style-src 'unsafe-inline'` is intentionally kept — `static/index.html` ships inline `<style>` blocks and JS modules set `style=""` attributes at runtime. Inline styles do not execute script so the risk is visual-only. Removing this requires templating the HTML files and auditing all JS-set style attributes.

## Known Gaps

These are open, acknowledged, and contributor help is welcome:

1. **No shell/filesystem sandbox.** The agent `bash` and `read_file`/`write_file` tools run as the app process user with no network egress filtering or filesystem confinement. A successful prompt-injection reaching a shell-enabled admin session can make outbound requests to internal services. See #1058 for the sandbox proposal.

2. **SSRF via `/api/v1/chat` `base_url` parameter.** A chat-scoped API token can supply an arbitrary `base_url`; the server forwards the LLM request to that host without validating the scheme or address. PR #1039 fixes this.

3. **`src/search/` partial consolidation.** `src.search.core` and `src.search.providers` correctly alias `services.search` via `sys.modules` replacement. `analytics`, `cache`, `content`, `query`, and `ranking` are still independent copies that can drift. The SSRF regression tests in `tests/test_webhook_ssrf_resilience.py` test `src.webhook_manager` directly (separate from search), so the safety net there is intact. See #1058.

4. **Token scopes are coarse.** There is no way to grant a session a subset of the owning user's privileges. Companion/mobile tokens carry either `chat` or `admin` scope with no per-capability granularity.
