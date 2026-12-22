# PROVENANCE

Auditor: cerberus-phase0-auditor (Claude Sonnet 4.6)
Audit date: 2026-06-11

---

## Vendored Repositories

### 1. odysseus (backbone)

| Field | Value |
|-------|-------|
| Source | `https://github.com/pewdiepie-archdaemon/odysseus` |
| Role | Backbone — chat, agent loop, UI, email, calendar, memory |
| Adapted later: per-model settings | `src/model_customization.py` at `49d9072ede19d179e26df57f2d9ecdf6a15fc854` (2026-12-21) → `cerberus/src/model_settings.py` |
| License | AGPL-3.0 |
| Pinned commit SHA | `d5603ee57551c00e59f9a6c7b4b07075fb66ef6f` |
| Tag | `d5603ee` (no release tag; HEAD of default branch) |
| Ideas used later: action log and recovery rules | Harness V2 (`src/agent_runtime/`) at `49d9072ede19d179e26df57f2d9ecdf6a15fc854` (2026-12-21) → `cerberus/src/agent_journal.py`, written for Cerberus |
| Commit date | 2026-06-11 02:17:02 +0300 |
| Clone date | 2026-06-11 |
| Local path | `vendor/odysseus/` |

### 2. hermes-agent (connectivity)

| Field | Value |
|-------|-------|
| Source | `https://github.com/NousResearch/hermes-agent` |
| Role | Connectivity — messaging gateway, cron, platform adapters |
| Ideas used later: task inbox and retries | `cron/inbox.py`, `cron/unreachable_retry.py` at `fc64a5dfb5feefe6da4071de57aaad6597a76502` (2026-12-21) → `cerberus/routes/task_inbox_routes.py`, `cerberus/src/task_retry.py`, written for Cerberus |
| License | MIT |
| Pinned commit SHA | `d1383a6b1450c6c139720b1b01f8b99cc130453f` |
| Tag | `v2026.6.5-572-gd1383a6b1` |
| Ideas used later: prompt caching | `agent/prompt_caching.py`, `agent/prompt_cache_lifecycle` at `fc64a5dfb5feefe6da4071de57aaad6597a76502` (2026-12-21) → `cerberus/src/prompt_cache.py`, written for Cerberus |
| Commit date | 2026-06-10 14:46:21 -0700 |
| Clone date | 2026-06-11 |
| Local path | `vendor/hermes-agent/` |
| Phase 0 scope | Skim only (`gateway/`, `cron/`, platform adapters) |

### 3. OpenSandbox (secure execution)

| Field | Value |
|-------|-------|
| Source | `https://github.com/opensandbox-group/OpenSandbox` |
| Role | Secure execution — sandboxed shell/code, MCP |
| License | Apache-2.0 |
| Pinned commit SHA | `476bb979cb46049e72ad231b25b1fac964ce95d0` |
| Tag | `java/code-interpreter/v1.0.12-22-g476bb979` |
| Commit date | 2026-06-09 23:35:33 +0800 |
| Clone date | 2026-06-11 |
| Local path | `vendor/OpenSandbox/` |
| Phase 0 scope | Skim only (`server/`, Python SDK, code-interpreter, MCP) |

---

## Current submodule pins

The tables above record the commits audited in Phase 0 (June 2026). The
submodule pointers were later moved forward; these are the commits that
`git submodule update --init` checks out today:

| Path | Pinned commit | Commit date |
|------|---------------|-------------|
| `vendor/odysseus/` | `934d23c0be29c9721385f34565c0ae2cbd60da04` | 2026-09-05 |
| `vendor/hermes-agent/` | `45a6101f36576367359c171cd5820ee76a3d047b` | 2026-09-10 |
| `vendor/OpenSandbox/` | `0ffc3cf1b75b88027dd208582366944e7bb0dd2d` (`release-1.3.1`) | 2026-12-14 |

The OpenSandbox pin is the release Cerberus runs: the `opensandbox` package in
`cerberus/requirements.in` and the server, execd and egress image tags in
`cerberus/docker-compose*.yml` are the same version. No NOTICE file is present
at this commit either.

---

## Notes

- All three repos are pinned to the SHAs above as **git submodule commits** under `vendor/`. The `.gitmodules` file at the repository root maps each path to its upstream URL, so the build is reproducible: `git clone --recurse-submodules` (or `git submodule update --init`) checks out exactly these commits.
- The Apache-2.0 NOTICE requirement for OpenSandbox is satisfied: no NOTICE file was present in the OpenSandbox repository at the pinned SHA, so there is nothing to carry forward. This is recorded in `THIRD_PARTY_LICENSES.md`.
- Full license texts for all three upstreams are in `cerberus/THIRD_PARTY_LICENSES.md`.
