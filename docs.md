# 𝐑ᴜɴ 𝐖ᴀʏ — control plane manual

This panel runs the control plane. Render holds the URL, state and logs; the
Kaggle node runs projects and shell commands; GitHub stores the durable state.

## Sign in

Open the panel URL and enter the admin password. The session is kept in an
HttpOnly cookie, with a localStorage bearer fallback for browsers that block
cookies. A device token can mint a fresh session after the cookie expires.

## Layout

- **Dashboard** — node health, CPU/RAM/disk, lanes, recent projects.
- **Projects** — create, start, stop, restart, inspect files and logs.
- **Files** — browse the node workspace or a project directory, read, write,
  upload and download files.
- **Backends** — running processes and managed project runtimes.
- **API & keys** — every route, plus project-scoped API keys.
- **Bots** — supervised worker/python projects and webhook actions.
- **AI models** — provider catalogue and key status.
- **Proxies** — proxy pool status and refresh controls.
- **Kaggle node** — lane state, node stats, session controls.
- **Terminal** — a root shell on the node. The working directory persists.
- **Panel** — CPU, memory, disk and throttling for the Render instance.
- **Monitoring** — probes, uptime and resource history.
- **Audit log** — logins, changes and privileged actions.
- **Logs** — panel log ring.
- **Settings** — notifications, maintenance, 2FA, sessions.
- **Manual** — this document.
- **About** — version, commit, host and raw runtime details.

## Projects

A project has an id, a runtime (`worker`, `python`, `static`), an optional
start command, environment variables and files. Managed projects are forwarded
to the node agent. `autostart` lets the supervisor keep a worker alive.

Useful actions:

- start / stop / restart / kill
- read and write files
- upload a zip and unpack it
- open logs and runtime tail
- mint a scoped API key
- delete a project and its files

## Node and lanes

The Kaggle lane is the primary compute host. It checks in through a tunnel or
the outbound poll channel. The panel can push a new notebook version, restart
the node session, repair the agent, or pull the node's own state repo.

`POST /api/v1/node/poll` is the reverse channel used by nodes without an
inbound port. Node requests use `X-Panel-Token`.

## API

All panel routes live under `/api/v1`. Browser requests use the session cookie
or `Authorization: Bearer <session>`. Master keys start with `nx_`; project
keys are scoped to one project.

Examples:

```bash
curl -s https://YOUR-PANEL/api/v1/health
curl -s -H "Authorization: Bearer $RUNWAY_KEY" https://YOUR-PANEL/api/v1/projects
curl -s -H "Authorization: Bearer $RUNWAY_KEY" https://YOUR-PANEL/api/v1/state
```

The raw version of this file is available at `/api/v1/docs/raw`.

## Failure modes

- **Panel cold start** — free Render sleeps; the first request can take a few
  seconds. Keep the status page or edge worker warm.
- **Node offline** — files remain in the state repo, but running processes stop.
  Repair the lane, push a node version, or wait for the next session.
- **Session cookie blocked** — the UI stores a bearer fallback in localStorage.
  If that is cleared, sign in again.
- **Kaggle session cap** — the account limits concurrent CPU sessions. Stop an
  old session before pushing another node version.
- **Render deploy stuck** — a restart normally applies the current environment;
  a fresh deploy applies new code.

## Safety

The terminal is root on the node. Do not paste secrets into project files.
Project API keys are scoped; master keys are not. Rotate the admin password,
node token and GitHub PAT if they are exposed.
