# Live checkup — 2026-12-14

Panel: https://zex-cloud-panel.onrender.com
Code: `sujalkumar48065-star/zex-panel` @ `1711a8e` (live)
Service: `srv-dc3i1q2jnfac73aq3to0` (owner chatgpt48064@gmail.com)
Node: Kaggle `hostinghbi83838/runway-node`, agent on `c45de0b41906`

## What changed in this round
- `ecadc9e` — Verdant consoles became live: 2 s tail, follow/pause, copy,
  clear-view, download, filter, honest offline state for projects and bots.
- `8aeadc0` — fixed the project table's extra `<td>` and moved the verify mock
  ahead of the real fetch.
- `a0bfbf6` — the runtime console now reads the clock the log line was written
  with instead of stamping every fetched line with "now", so a whole
  `runtime.log` no longer shows one identical, frozen-looking time. The Logs
  page also opens on a running project instead of the near-empty panel ring.
- `8abbb2a` — console copy says 2 seconds, matching the actual poll interval.
- `8442a97` — live check that an unchanged log line keeps its own clock.
- `e97c54b` — a line with no clock of its own is shown without one; the panel
  never invents a time for it.
- `1711a8e` — SSE (`/api/v1/logs/stream`) sends `Cache-Control: no-transform`,
  `X-Accel-Buffering: no` and an immediate `: connected` frame, so Render and
  Cloudflare stop buffering the stream. The panel log now arrives live instead
  of only after the socket closes.

## Automated checkup
`python3 verify_live.py` against the live panel @ `1711a8e` → **74 / 74 PASS**

Covers: health, auth gate, login, cookie flags, pages (`/`, `/project`,
`/classic`, bundles), state, redaction, session ledger, rotate/stop guards,
node health, metrics, project record/stats/files/logs, log-clock stability,
create-stopped, file round-trip, traversal refusal, env masking, start/stop,
delete, operations pages (bots, AI, proxies, deployments, audit, terminal),
session switch verifier, panel log ring, bot reachability, console controls
in the served markup, secret scan of both bundles, and the login rate limit.

`python3 abtest.py` → **PASS** (A/B lifecycle: one push per handover, never
beside a live session, promotion once, `UNKNOWN` is not death, no push
without a standby).

`node domtest.js` → **OK** (234 Verdant ids, 41 project-page ids).

## zaramusic duplicate replies (root cause fixed)
The bot was crashing every ~2 minutes on
`[406 AUTH_KEY_DUPLICATED]` and the panel restarted it. Pyrogram starts with
no update offset after a restart, so Telegram replayed the pending `/start`
and button updates and every restart answered them again.
`ZaraMusic/__main__.py` now keeps the bot online without the assistant
(warning instead of `sys.exit(1)`), skips PyTgCalls in that case, and arms a
small persisted duplicate-replay guard (`data/seen-updates.json`) for messages
and callback queries. Live log confirms `ZaraMusic is running` and no crash
loop after the change. Voice playback stays off until the duplicated
`STRING_SESSION` is replaced — that is a Telegram-side credential issue, not
a panel fault, and the panel reports it truthfully.

## Kaggle node
The panel stamps log clocks itself, so the current node agent needs no
restart. The updated `agent.py` (same rule: keep the line's own clock) is in
the repo and will be picked up by the next notebook session when the runner
clones it.

## Rollback
- Old UI: https://zex-cloud-panel.onrender.com/classic (always available)
- Old code: redeploy an earlier live deploy from `/api/v1/deployments`
  (previous live commit: `e97c54b`), or revert `main` and trigger
  `POST /api/v1/system/deploy {"service":"nexora-cloud"}`.
