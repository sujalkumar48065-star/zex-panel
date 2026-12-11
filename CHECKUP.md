# Live checkup — 2026-12-10 / 11

Panel: https://zex-cloud-panel.onrender.com
Code: `sujalkumar48065-star/zex-panel` @ `48b436f`
Service: `srv-dc3i1q2jnfac73aq3to0` (owner chatgpt48064@gmail.com)

## What was deployed
1. `fe7f489` — Verdant UI, A/B session ledger, redacted settings, page routes
2. `ce67980` — refuse a handover when no standby is configured
3. `1322aa7` — Session A status/age from Kaggle + node uptime
4. `2801f15` — read the primary Kaggle status string
5. `48b436f` — read the node's flat health fields and the measured metric sample

## Automated checkup
`python3 verify_live.py` → **47 / 47 PASS**

Covers: health, auth gate, login, cookie flags, pages (`/`, `/project`,
`/classic`, bundles), state, redaction, session ledger, rotate/stop guards,
node health, metrics, project record/stats/files/logs, create-stopped,
file round-trip, traversal refusal, env masking, start/stop, delete,
secret scan of both bundles, login rate limit.

`python3 abtest.py` → **16 / 16 PASS** (A/B lifecycle with fake Kaggle:
one push per handover, never beside a live session, promotion once,
`UNKNOWN` is not death, no push without a standby).

## Persistence
The live panel's GitHub token had been revoked, so state had not been saved
for hours (`lease: none → primary (unclaimed)`). A working token was restored
on the service; boot now logs `render keyed · github keyed`,
`leadership: this origin is primary, lease held by primary`, and
`store saved to repo`. State repo head advances on every settings write.

## Known issue, not caused by this deploy
`zaramusic` exits with code 1 and is restarted by its policy:
`Assistant start failed: Telegram says: [406 AUTH_KEY_DUPLICATED]`.
That is a Telegram session conflict inside the bot, not a panel fault. The
panel reports `EXITED` with `last_exit` truthfully.

## A/B
Session A: live, age/remaining measured. Session B: unset, so the pair is
off with the reason shown, and the single-slot watchdog stays in charge.
Rotate returns 409 until a standby ref is set in A/B settings.

## Rollback
- Old UI: https://zex-cloud-panel.onrender.com/classic (always available)
- Old code: redeploy `d21c9b1` from the Render dashboard, or
  `POST /v1/services/srv-dc3i1q2jnfac73aq3to0/deploys` after reverting `main`.
