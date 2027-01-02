# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Jobby Search is a full-stack job tracking application with three services:
- **Backend**: Go REST API (port 8080)
- **Frontend**: React SPA (port 5173)
- **MCP Server**: Node.js job search service via JobSpy (port 9423)
- **Daily scrape**: Python LinkedIn/Indeed scraper (JobSpy in-process) run as a k3s CronJob, plus a Seek scrape through a real browser on the Mac (`daily-scrape/`)

> **Important**: Use **bun** for Node.js package management.

## Commands

### Quick start (mise)
```bash
mise install        # toolchain: go, node, bun, python (+ .venv for JobSpy)
mise run setup      # once: submodule init + all dependencies
mise run dev        # backend :8081 + frontend :5173 + MCP :9423, all local processes
```
Individual services: `mise run backend` / `mise run frontend` / `mise run mcp`.
The MCP server lives in the `jobspy-mcp-server/` git submodule; prod still runs the
container images (see Docker section) — `JOBSPY_PYTHON`/`JOBSPY_SCRIPT` env vars point
local dev at the repo venv instead of the container's `/app` layout.

`mise run dev` also works from a secondary jj workspace (after `mise trust` there).
It reads `backend/.env`, `.venv` and the MCP submodule from the default workspace, and
runs on ports shifted by the lowest offset no other live workspace holds (e.g.
:5174 / :8082 / :9424), remembered in a gitignored `.dev-port-offset`. CORS and the
API base follow the offset. See `scripts/dev-workspace.sh`.

### Backend (Go)
```bash
cd backend
go run ./cmd/server/        # start dev server
go build ./...              # build
go test ./...               # run all tests
go test ./internal/...      # run tests in a package
go fmt ./...                # format code
go vet ./...                # static analysis
go mod tidy                 # clean up dependencies
```

### Frontend (React + Vite)
```bash
cd job-tracker-frontend
bun install
bun run dev                 # start dev server
bun run build               # production build
bun run lint
```

### MCP Server (Node.js)
```bash
cd jobspy-mcp-server
bun install
bun start                   # production
bun dev                     # development (nodemon)
bun lint / bun lint:fix
```

### Docker
```bash
docker compose up -d        # start all services (uses cloud-hosted Postgres)
docker compose down         # stop services
```

## Architecture

```
React Frontend → Go Backend API → MCP Server → JobSpy (multi-site job search)
                      ↓
                 PostgreSQL
```

**Data flow for job search**: Frontend form → `POST /api/jobs/search` on backend → backend calls MCP server at `MCP_SERVER_URL/api` → MCP executes JobSpy → results returned to frontend.

### Daily scrape (Python)

`daily-scrape/` searches LinkedIn and Indeed each morning with JobSpy, run in-process
from the `jobspy-mcp-server` fork (pinned by `JOBSPY_REF` in its Dockerfile; bump it with
the submodule), plus a worldwide remote search for niche terms that goes straight to LinkedIn, and POSTs the results to `/api/discovered-jobs`, which surfaces them on the frontend's **Discovered**
page (`/discovered`). It runs as the k3s CronJob `board-scrape` at 09:00 Australia/Melbourne (manifest lives in the
`raspi` repo, `k8s-services/job-tracker/09-cronjob-board-scrape.yaml`); the image is
built by the same `docker.yml` matrix as the other services, as
`ghcr.io/nuttello/job-tracker-scraper`. It sends a Telegram summary of each run (optional; bot token and chat id are fields on the "Job Tracker (prod)" 1Password item, synced into `job-tracker-secret`). It holds no local state — the API upserts on
`(user_id, external_id)` and prunes to a rolling 7-day window. Each posting's description
is stored (not returned by the list endpoint) for the fit sweep below. The same role on several
boards is grouped on read by normalised company + title (`match_key`). See
`daily-scrape/README.md`.

Seek is no longer in the CronJob: since mid-December 2026 Cloudflare 403s Seek's search
to any scripted client, from any IP, while a real browser gets through. `daily-scrape/seek_browser.py`
runs on the Mac at 09:15 Melbourne time (launchd `com.jobbysearch.seekscrape`) in the terminal-browser
in the Rex session `jobby-search`, tab `job-browser` (started there when missing), reads Seek's search pages, takes each posting's
details from Seek's GraphQL `jobDetails` inside the page, and posts them to the same
ingest with the same `seek-` ids and filters. It never answers a Cloudflare challenge.
Chromium can't run in the cluster: on the Pi it never finished launching and thrashed
the node. See `scripts/seekscrape/README.md`.

### Fit sweep (Mac)

Each discovered posting gets a 1–5 fit score, summary, strengths, gaps and flags,
judged against the free-text fit profile on the frontend's **Profile** page
(`/profile`, `GET/PUT /api/profile`). Scoring runs the Claude Code CLI (`claude -p`)
on the user's Claude subscription, **on the user's Mac**, not in the cluster: one
run peaks around 300 MB, against the backend pod's 96Mi limit on a node near its
memory ceiling. `backend/cmd/fitsweep` runs from the launchd agent
`com.jobbysearch.fitsweep` at 10:00 Melbourne time, an hour after the board scrape and
once the Seek scrape has finished. Both Mac jobs keep Melbourne time wherever the Mac
is: launchd wakes them every 15 minutes and `scripts/lib/schedule.sh` decides when a
day's run is due (launchd's own calendar follows the Mac's timezone, and a launchd
started before a timezone change keeps the old one). A Mac asleep at the slot runs it
on waking, up to 12 hours late. It takes
`GET /api/discovered-jobs/unscored`, scores each role once, stores the scores with
`PUT /api/discovered-jobs/:id/fit`, and sends a Telegram "top fits" message. A posting
scored without a description (the scorer then judges the title, company and location, and
is asked, not forced, to score no higher than 3, so one can still reach the top fits) has
its fit cleared when a later scrape brings the description without a fit of its own (one
that carries a fit stores it), which makes it eligible for a later sweep to score from the
text, unless it has been dismissed; a sweep can still stop before it (FIT_MAX_PER_RUN, or
three failures in a row). See `scripts/fitsweep/README.md`.

The scorer lives in `backend/internal/fit/`, so it can move into the cluster once the
hardware allows. `POST /api/fit-check` (score one posting by `url` and/or fields)
already uses it. It works under `mise run dev`, where `claude` is on PATH, and answers
503 in prod, whose image has no Claude Code.

### Backend Structure (Go)

Layered architecture: **Handler → Service → Repository → Database**

```
backend/
├── cmd/server/         # main entry point
├── internal/
│   ├── domain/         # GORM models (Job, Attachment)
│   ├── handler/        # HTTP handlers (chi router)
│   ├── service/        # business logic
│   └── repository/     # GORM data access
└── pkg/
    ├── errors/         # custom error types
    └── response/       # standardized JSON responses
```

- GORM with PostgreSQL; auto-migration on startup
- UUID primary keys via `BeforeCreate` hooks
- Chi router with CORS middleware (all origins allowed)
- File attachments stored as BYTEA directly in PostgreSQL

### Frontend Structure (React)

Single-page app with React hooks for state management. No Redux — state lives in `App.jsx`. Axios service layer in `src/services/api.js`. Uses inline CSS-in-JS styling throughout (no CSS files/modules).

```
job-tracker-frontend/src/
├── App.jsx             # root state, tab/filter logic
├── services/api.js     # all Axios API calls
└── components/         # JobSearch, JobList, JobModal, StatusBadge
```

### MCP Server Structure (Node.js)

```
src/
├── index.js            # entry point, Express + SSE setup
├── tools/              # MCP tool implementations (job search)
├── prompts/            # AI prompt templates
└── schemas/            # Zod validation schemas
```

Supports SSE and Stdio transports. SSE enabled by default (`ENABLE_SSE=1`).

## API Endpoints

### Backend REST API (Port 8080)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/jobs` | List jobs, paginated (`?status=applied&q=text&page=1&page_size=25`) |
| POST | `/api/jobs` | Add job manually |
| GET | `/api/jobs/:id` | Get job by ID |
| PUT | `/api/jobs/:id` | Update job |
| DELETE | `/api/jobs/:id` | Delete job |
| PATCH | `/api/jobs/:id/status` | Update job status |
| POST | `/api/jobs/search` | Search via MCP and save |
| POST | `/api/jobs/:id/attachments` | Upload attachment |
| GET | `/api/jobs/:id/attachments` | List attachments |
| GET | `/api/jobs/:id/attachments/:id/download` | Download attachment |
| DELETE | `/api/jobs/:id/attachments/:id` | Delete attachment |
| GET | `/api/discovered-jobs` | List scraped postings, last 7 days, with a cross-board `match_key` (`?include_dismissed=true`) |
| POST | `/api/discovered-jobs` | Batch ingest from a scraper (upserts, then prunes) |
| PATCH | `/api/discovered-jobs/:id/dismiss` | Hide a discovered posting |
| GET | `/api/discovered-jobs/unscored` | Postings due a fit score, with descriptions (for the fit sweep) |
| PUT | `/api/discovered-jobs/:id/fit` | Store a fit (`{score, summary, strengths, gaps, flags, model}`) |
| GET | `/api/profile` | The user's fit profile (`{fit_profile, updated_at}`) |
| PUT | `/api/profile` | Save the fit profile (at most 20,000 characters) |
| POST | `/api/fit-check` | Score one posting against the fit profile (local dev only for now; see Fit sweep) |
| GET | `/api/auth/{google,github}/start` | Begin OAuth sign-in (browser navigation, not XHR) |
| GET | `/api/auth/{google,github}/callback` | Provider redirects here; redirects on to `FRONTEND_URL/auth/callback#token=<jwt>` |
| GET | `/api/auth/me` | Current user (`{id, email}`) |
| POST | `/api/auth/passkey/login/{begin,finish}` | Passkey sign-in (public); finish returns `{token, user}` |
| GET | `/api/auth/passkeys` | The signed-in user's passkeys |
| POST | `/api/auth/passkeys/register/{begin,finish}` | Add a passkey (signed in) |
| DELETE | `/api/auth/passkeys/:id` | Remove a passkey |
| GET | `/health` | Health check |

Sign-in is OAuth only (Google, GitHub); there are no passwords. A successful sign-in
ends in the same HS256 JWT (`user_id`, `email`) as before, so anything that mints its
own token from `JWT_SECRET` (the board scrape, the job-search sweeps) is unaffected.
The board scrape, the Seek browser scrape and the fit sweep mint theirs with
`scope: scraper` and no `iat`: the middleware then lets them call only
`GET /api/auth/me`, `POST /api/discovered-jobs`, `GET /api/discovered-jobs/unscored`,
`PUT /api/discovered-jobs/:id/fit` and `GET /api/profile`, and with no issue time they
never count as a recent sign-in, so they can't register a passkey. The job-search
sweeps mint unscoped tokens, as they update job statuses. A refresh of a discovered
posting only applies if no later complete refresh (one with the posting's description)
has written it; `refreshed_at` holds the arrival time of the last complete one, so a
request that finishes late can't undo a newer one (it only fills in a description,
posted date, location or company the row still lacks), while a card-only refresh never
blocks a complete one. A backend from before `refreshed_at` writes without updating it,
so after running one against the database (a rollback), clear the marker before
relying on the order again: stop every old backend and let in-flight ingests finish
(no scrape running), run `UPDATE discovered_jobs SET refreshed_at = NULL;`, then
start the current backend and resume the scrapes.
A provider's verified emails (GitHub: all of them, primary first) are checked against
`ALLOWED_EMAILS` and matched to an existing user by email. Gmail aliases fold into the
base inbox first (`nuttello+dev@gmail.com` → `nuttello@gmail.com`).

Passkeys (WebAuthn, `go-webauthn`) are the other way in. They are added on the Profile
page while signed in, so they never create users, then sign in on their own from the
login page (discoverable credentials, user verification required). Each passkey sign-in
re-checks `ALLOWED_EMAILS`, so taking an email off the list locks its passkeys out too.
Adding a passkey needs a session issued in the last 10 minutes (the JWT's `iat`); an
older one gets 403 `reauth_required` and the Profile page sends the user to sign in
again, then back. A passkey outlives the session that adds it, so a stolen token must
not be enough to plant one.
Anyone holding `JWT_SECRET` can mint a fresh token and so add a passkey, which outlives
rotating the secret: after a suspected leak, rotate it and review Profile → Passkeys.
The relying party is `FRONTEND_URL`'s host (prod: the `job-tracker` tailnet hostname;
dev: `localhost`, so not `DEV_HOST`). A passkey only works on that hostname: moving the
frontend to another orphans every passkey. Begun ceremonies are held in memory for five
minutes (one backend pod; a restart only cancels sign-ins mid-way).

### MCP Server API (Port 9423)

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api` | Search jobs via JobSpy |
| GET | `/health` | Health check |
| GET | `/sse` | SSE transport |
| POST | `/messages` | SSE message handling |

## Environment Variables

**Backend** (defaults shown):
```
SERVER_PORT=8080
DB_HOST=<your-db-host>
DB_PORT=<your-db-port>
DB_USER=jobuser
DB_PASSWORD=jobpass
DB_NAME=jobtracker
MCP_SERVER_URL=http://localhost:9423
JWT_SECRET=<required>
GOOGLE_CLIENT_ID= / GOOGLE_CLIENT_SECRET=   # a provider is offered only if its ID is set
GITHUB_CLIENT_ID= / GITHUB_CLIENT_SECRET=
PUBLIC_BASE_URL=http://localhost:8080       # OAuth callbacks are <this>/api/auth/<provider>/callback
FRONTEND_URL=http://localhost:5173          # where the browser lands after sign-in
ALLOWED_EMAILS=<comma-separated>
```

**Frontend**:
- `.env.development`: `VITE_API_BASE=http://localhost:8081`
- Dev proxy in `vite.config.js` routes to `http://localhost:8080`

**MCP Server**:
```
JOBSPY_PORT=9423
JOBSPY_HOST=0.0.0.0
ENABLE_SSE=1
```

## Database

### Backup & Restore
```bash
# Backup (BYTEA columns included)
pg_dump -h localhost -U jobuser -d jobtracker -Fc -f jobtracker_backup.dump

# Restore
pg_restore -h localhost -U jobuser -d jobtracker -c jobtracker_backup.dump

# Or use scripts
./scripts/backup.sh
./scripts/restore.sh backups/jobtracker_20240220.dump
# Passkeys are sign-in grants, so a restore needs care with them. It brings back
# passkeys removed since the dump: check Profile → Passkeys afterwards and remove any
# that should stay gone. And `-c` only drops tables the dump contains, so restoring a
# dump taken before passkeys existed leaves the current ones in place: restore into a
# fresh database, or `TRUNCATE passkeys` first.

# Docker (if pg_dump not installed)
docker exec -it job-tracker-db pg_dump -U jobuser -d jobtracker -Fc -f /tmp/backup.dump
docker cp job-tracker-db:/tmp/backup.dump ./
```

## Code Style

### Go Backend

| Aspect | Rule |
|--------|------|
| **Indentation** | Tabs |
| **Imports** | stdlib → third-party → project |
| **Packages** | lowercase (`service`, `repository`) |
| **Types/Functions** | PascalCase (`JobService`), camelCase (`createJob`) |
| **DB Columns** | snake_case in tags, PascalCase in structs |
| **Error Handling** | Return errors last; use `fmt.Errorf("context: %w", err)` |
| **GORM** | Use `*gorm.DB` in `BeforeCreate` hook for UUIDs |

### React Frontend (JavaScript/JSX)

| Aspect | Rule |
|--------|------|
| **Indentation** | 2 spaces |
| **Quotes/Semicolons** | Single quotes, required |
| **Components** | PascalCase files (`.jsx`), camelCase functions |
| **Constants** | UPPER_SNAKE_CASE |
| **API** | Use axios, service modules in `src/services/` |

### MCP Server (Node.js)

| Aspect | Rule |
|--------|------|
| **Indentation** | 2 spaces |
| **Quotes/Semicolons** | Single quotes, required |
| **Modules** | ES6 `import`/`export` (no CommonJS) |
| **Validation** | Zod schemas in `src/schemas/` |
| **Errors** | Return error objects, never throw |
| **Logging** | Use winston logger |

**Job status values**: `new`, `viewed`, `applied`, `rejected`, `shortlisted`, `interview`, `archived`
(`archived` retires an application that never got an answer — `GET /api/jobs` hides it
unless `?status=archived` asks for it. `applied_at` is stamped the first time a job
reaches `applied`, and the weekly sweep in the job-search workflow archives anything
still `applied` after six months. `rejected_at` is stamped when a job becomes `rejected`
and cleared if it leaves that status; the Discovered page shows it for the company's
most recent application.)

**Attachment file types**: `resume`, `cover_letter`, `cover_letter_typed`, `question_responses`, `interview_prep`
(allowlist in `backend/internal/service/job.go`, mirrored in
`job-tracker-frontend/src/constants/attachments.js`). Accepted formats: PDF, DOC, DOCX, TXT, MD, HTML.
