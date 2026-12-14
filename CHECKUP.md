# Live checkup — 2026-12-14

Panel: https://zex-cloud-panel.onrender.com
Code: `sujalkumar48065-star/zex-panel` @ `c138d72` (live)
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
- `fdbf6f9` — one project, one process. `start()` takes a per-project lock
  around check + build + spawn, and `start()`/`stop()` sweep `/proc` for
  processes whose cwd is the project and kill what the process table does not
  know about. The node agent gained `POST /proc {action: instances|sweep}`.
  The panel runs `resume_hosted` once per boot and once per node URL, answers
  an offline node in one step instead of dialling a dead tunnel, and no longer
  re-queues non-GET/HEAD writes when a poll times out (a write may have run).
  Probe lines log transitions only, so a five-hour outage is one line and a
  recovery, not a line every two minutes.
- `c138d72` — a dead node made the bots and managed-project lists warn on
  every poll; a distinct failure now logs once and the recovery logs once.
  The watchdog printed "queued too long 1000000000s" after a panel restart
  when the truth was "no check-in since boot"; it now prints that instead.

## Automated checkup
`python3 verify_live.py` against the live panel @ `c138d72` → **62 / 62 PASS**
(the node-only walk, health and process checks are auto-skipped while the
Kaggle node is away; they passed 74 / 74 in the previous round @ `1711a8e`
with the node online)

Covers (node-online run): health, auth gate, login, cookie flags, pages
(`/`, `/project`, `/classic`, bundles), state, redaction, session ledger,
rotate/stop guards, node health, metrics, project record/stats/files/logs,
log-clock stability, create-stopped, file round-trip, traversal refusal, env
masking, start/stop, delete, operations pages (bots, AI, proxies,
deployments, audit, terminal), session switch verifier, panel log ring, bot
reachability, console controls in the served markup, secret scan of both
bundles, and the login rate limit. The offline run above exercised the same
panel-side checks plus the honest "node offline" answers and the clear
`400 no routable lane` on create, and skipped only the node round-trips.

`python3 /tmp/opencode/duptest.py` → **PASS** (10 concurrent starts on one
project produce one process; start sweeps an orphan; stop sweeps an orphan).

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

The same one-command-many-replies symptom had three panel-side causes, all
fixed in `fdbf6f9`:
- `start()` was not atomic, so resume-on-new-session, the watchdog and a
  person pressing Start could all pass the liveness check together and spawn
  two pollers on one bot token. Now one start per project at a time.
- `stop()` trusted its own process table; an unknown child kept polling after
  the UI said "stopped". Now stop sweeps the project directory and kills
  orphans.
- A poll timeout re-queued the request even when it was a write the node may
  already have executed. Now only GET/HEAD retry; writes fail instead of
  running twice.
The panel itself never sends Telegram replies — every duplicate came from a
second bot process, which is what these three guards remove.

## Kaggle node
Node went away at 18:08 and the notebook is `QUEUED` at Kaggle itself:
`kaggle kernels status hostinghbi83838/runway-node` answers
`KernelWorkerStatus.QUEUED`, so this is Kaggle's scheduler holding the run,
not a panel or agent fault. The watchdog pushed v55 at 19:09 once the queued
run was three hours old; re-pushing sooner would cancel it and lose the queue
position, so the panel waits. The live walk of projects and the new
`instances`/`sweep` actions are not testable until the run starts. The updated `agent.py` (single-instance
sweep, line's own clock) is committed to the state repo and will be picked up
by the next notebook session when the runner clones it. The panel already
stamps log clocks itself, so the current node agent needs no restart.

## Rollback
- Old UI: https://zex-cloud-panel.onrender.com/classic (always available)
- Old code: redeploy an earlier live deploy from `/api/v1/deployments`
  (previous live commit: `e97c54b`), or revert `main` and trigger
  `POST /api/v1/system/deploy {"service":"nexora-cloud"}`.
