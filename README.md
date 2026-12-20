# BrickID

Identify LEGO pieces from a mixed pile and narrow the pile down to the sets it came
from. A local web UI — camera capture of one piece at a time, keyword and thumbnail
identification, and a live "likely sets" panel that sharpens with every confirmed
part.

## Status

Stage 0 (the set-inference matcher) and stage 1 (the web UI) are **built and tested**.

| Stage | Scope | State |
| --- | --- | --- |
| 0 | `peel.py` matcher: peeling set identification from a text parts list | done |
| 1 | Web UI: webcam capture, keyword search, confirm, live peeling panel | done |
| 2 | Minifig + printed/sticker filters, theme filter, sweep list | next |
| 3 | CLIP top-N thumbnail suggestions, labelled as suggestions | planned |
| 4 | Containerise for Alshain, HTTPS via NginxProxyManager | Docker files ready |

## Quick start (stage 1 — the workstation)

```
python3 app.py --host 0.0.0.0 --port 8099
```

Then open `http://<host>:8099/`. The engine loads once at startup (~2 s) and
stays resident, so the live peeling panel is instant after the first call.

The UI has two panels:

- **Left — identify a piece.** Open camera, capture one piece, then find it in the
  search box (`2 x 4 brick`, `plate 2x4`, `3001`, `technic bush`). Click a result,
  pick the colour it actually exists in (the list is built from the catalogue, and
  tells you how many sets each colour appears in), set a quantity, add to pile.
  Upload works too and needs no camera permission — use it on plain HTTP.
- **Right — pile & candidate sets.** The pile chips on top, and below them the
  peeling result: each candidate set with its year, theme, piece count, % of the
  remaining pile it covers, % of itself present, rarity, score, and a **Confirm**
  button that subtracts its parts so the next candidate rises.

The camera is a capture tool, not an oracle — you pick the match. See "Known
limits" for why.

Other endpoints: `/api/status`, `/api/search`, `/api/parts/<pn>`, `/api/pile`,
`/api/confirm`, `/api/undo`, `/api/remove`, `/api/pile/import`,
`/api/pile/clear`, `/api/confirm-set`, `/api/peel`.

## Authentication

Every route is behind a session except `/api/status` (kept open for the
Docker healthcheck — it exposes counts only, no user data).

- **First run** — with no admin account, every route redirects to `/setup`.
  Create the admin there. Once one exists, `/setup` returns 409 forever;
  the check is "is there an admin", not "are there any users", so deleting
  a user can never reopen the creation path.
- **Sessions** — `<sid>|<user>|<exp>.<hmac>` signed with a secret in
  `auth.json`. Stateless: restarts don't log anyone out, and deleting a user
  kills their existing cookies immediately. Cookie is `HttpOnly`,
  `SameSite=Lax`, 30-day Max-Age, and `Secure` when `X-Forwarded-Proto: https`
  (i.e. behind Nginx Proxy Manager).
- **Logins** — rate-limited to 10 attempts per 5 minutes per IP. Wrong user
  and wrong password return the same message; a missing user still burns a
  PBKDF2 round so timing doesn't leak account existence.
- **Users** — admin-only: `POST /api/users` (username, password, role),
  `POST /api/users/delete`. You can't delete yourself, and the last admin
  can't be deleted.
- **Storage** — `auth.json` on the volume, mode 0600, PBKDF2-HMAC-SHA256 with
  600k iterations and a per-user salt. It is gitignored and dockerignored.

Endpoints: `POST /api/setup`, `/api/login`, `/api/logout`, `/api/users`,
`/api/users/delete`; `GET /api/me` (current user, plus the user list for
admins), `/api/authstate`.

## Docker (GHCR)

The image is published to GitHub Container Registry by
`.github/workflows/docker-publish.yml` on every push to `main` (and on `v*`
tags), for both `linux/amd64` and `linux/arm64`:

```
ghcr.io/aquillacomputingsystem/lego-id:latest
```

The image is self-contained: it fetches the Rebrickable CSVs and builds
`index.pkl` on first start (~30 s, ~150 MB), then serves on port 8099.

On the Unraid box, just reference the image — no clone needed:

```
docker pull ghcr.io/aquillacomputingsystem/lego-id:latest
docker compose up -d
```

Or drop this into your Unraid template / compose:

```
services:
  lego-id:
    image: ghcr.io/aquillacomputingsystem/lego-id:latest
    container_name: lego-id
    restart: unless-stopped
    ports:
      - "8099:8099"
    volumes:
      - /mnt/user/appdata/lego-id:/app
    environment:
      - TZ=Australia/Sydney
```

Then open `http://<unraid-ip>:8099/`.

### Camera vs Upload

`getUserMedia` is a secure-context-only API. Browsers expose it on `https://`
and on `http://localhost`, and nowhere else — so on `http://<unraid-ip>:8099/`
`navigator.mediaDevices` is `undefined` and the Open camera button cannot work,
no matter what the server does. That is a browser rule, not a bug you can patch.

Two ways to get a working camera:

1. Put the container behind HTTPS. You already run Nginx Proxy Manager, so add
   a proxy host for `lego-id.<your-domain>` pointing at `<unraid-ip>:8099` with
   a Let's Encrypt cert; the camera then works from any device.
2. Run a browser on the Unraid box itself and open
   `http://localhost:8099/` — localhost counts as secure.

Until then the **Upload** button is the supported path: it takes a phone photo
(`capture="environment"`) or a file and works over plain HTTP.

The compose file mounts `/mnt/user/appdata/lego-id` at `/app` — that volume holds
only persistent state: `data/` (CSVs), `index.pkl`, `pile.json`, `auth.json` and
the `library/` render cache, so your pile survives image updates.

The application code is baked into the image at `/opt/brickid/code`, deliberately
**outside** `/app`. A bind mount replaces the whole target directory, so code kept
under `/app` disappears the moment a volume is attached — that was a real failure
(entrypoint dying with `cp: cannot stat '/app/code/app.py'`). The entrypoint copies
the code from `/opt/brickid/code` into `/app` on every start, so a new image takes
effect without touching `auth.json` or `pile.json`.

Change the host port with `HOST_PORT=8100 docker compose up -d`.

**Permissions.** A bind mount carries the *host* directory's ownership — usually
root:root or an arbitrary Unraid user, not uid 1000. The entrypoint therefore
starts as root, chowns `/app` to uid 1000 (overridable with `APP_UID`/`APP_GID`),
and drops privileges with `setpriv` before running the server, so the app never
runs as root. If you would rather not have a root-owning container, run
`chown -R 1000:1000 /mnt/user/appdata/lego-id` on the host instead and it works
without the chown step.

The package is private by default, so the Unraid box needs a pull token:

```
echo <a GitHub token with read:packages> | docker login ghcr.io -u Aquillacomputingsystem --password-stdin
```

(Or make the package public under the repo's Packages tab, after which pull is
anonymous.)

To build locally instead of pulling, uncomment `build: .` in
`docker-compose.yml` and run `docker compose up -d --build`.

## Quick start (stage 0 — the CLI)

```
python3 peel.py pile.txt --peel 12 --year-from 1980 --year-to 2015
```

`pile.txt`, one part per line, `#` comments:

```
3001 4 40        # part, colour id, qty
3003 red 30      # colour by name works
3001 4           # qty defaults to 1
3001             # colour ignored -> matches any colour of 3001
```

Part numbers are Rebrickable/BrickLink part numbers. Find them by describing the
part at `rebrickable.com/parts/?q=`.

## How it works

Each round, every candidate set is scored on three terms, the best is picked, its
parts are subtracted from the pile, and the round repeats:

| Term | Meaning |
| --- | --- |
| `cov` | share of the *remaining* unexplained pile the set accounts for |
| `full` | share of the set's own inventory present in the pile |
| `rare` | share of matched parts that are catalogue-rare (fingerprints) |

Peeling is what makes a mixed tub work. Plain overlap ranking returns the biggest
modern sets in the catalogue, because every large set contains every generic brick.

## Accuracy

Synthetic tests (random subsets of real sets, so the truth is known):

| pile | recovered | false positives |
| --- | --- | --- |
| 8 sets, 25–35% of parts | 8/8 | 0 |
| 8 sets, 50–75% of parts | 7/8 (+1 set-variant dup) | 0 |
| single set, 30% of parts | ranked #1 | — |

## Rules for a real pile

- **40+ distinct part-colour keys minimum.** A handful of generic bricks identifies
  nothing, and the tool correctly returns zero sets.
- **Include the weird stuff** — printed/sticker pieces, minifig parts, Technic,
  unusual moulded shapes, odd colours. Rare parts do the work; 2x4s are noise.
- **Filter by era** with `--year-from` / `--year-to` when you know the decade.
- **Confirm a candidate** by opening its Rebrickable part list and checking for 3–5
  parts only that set has; then subtract and re-run.
- **Minifigs** are the strongest single clue but are not scored
  (`inventory_minifigs.csv`). A minifig's Rebrickable page usually lists the few
  sets it came in.

## Known limits

- Automatic photo recognition is **not** the primary path. Tested against real part
  photos, silhouette matching scored 0.007 margin and CLIP 0.006–0.013 on 18
  candidates — far too thin for 63,000 parts. The camera is a hint; a human confirms.
- Recogniser model: **ViT-L-14** (laion2b_s32b_b82k). Against a 1095-part
  render pool it ranks the correct brick 1st on one of two real photos
  (3001, 0.771 — only 0.006 ahead of 3011) and misses the other completely
  (3003: 3003a 5th, 2357 false positive at 0.802). Its predecessor ViT-B-32
  had 3001 6th and 3003 unranked. The scores are raw cosine similarity, not
  probabilities, and the UI says so; the pipeline re-embeds the whole library
  with the new model (338 s on CPU), so a model swap is not free.
- Suggestion thumbnails are colour-matched where possible: the photo's dominant
  saturated colour is mapped to the nearest catalogue colour (near-ties broken
  by prevalence — a handheld red 2x4 resolves to Red, not the 1963 Modulex Red),
  and the hit's render is requested in that colour via /render/. Fallback is the
  neutral library render when the CDN has no render in that colour or the photo
  is too grey to guess (3003).
- Colour is chosen explicitly — old vs new greys are genuinely hard to tell apart.
- Spare/extra parts are not distinguished.
- Sets sharing a mould come out as a family; year and part count separate them.

## Layout

```
app.py           stage 1 web UI backend (stdlib http.server, no deps)
auth.py          users, PBKDF2 hashing, stateless signed sessions, rate limit
auth.json        users + session secret (volume, 0600, gitignored — NEVER commit)
static/          the single-page front end (index.html, app.js, style.css)
                 plus login.html and setup.html for the auth gate
pile.json        the confirmed pile, persisted as you go
peel.py          the matcher
match.py         index loader + plain overlap ranking
index.pkl        prebuilt index, ~1.8 s to load into the app
data/            Rebrickable free CSVs — 148 MB
refs/            LDraw part renders used for probes
photos/          test photos used for the recognition experiments
Dockerfile       image: python:3.12-slim, stdlib only, code at /opt/brickid/code
docker-compose.yml  Unraid service: /mnt/user/appdata/lego-id -> /app,
                    image ghcr.io/aquillacomputingsystem/lego-id:latest
.github/workflows/docker-publish.yml  builds+pushes image to GHCR on push
docker-entrypoint.sh  seeds code into the volume, builds index on first run
.dockerignore    keeps data/, index.pkl and photos out of the build context
setup.sh         fetches the CSVs and builds index.pkl
README.md        this file
```

## Accuracy

Synthetic ground-truth tests through the live `/api/peel` endpoint (random
subsets of real sets, so the truth is known):

| test | result |
| --- | --- |
| 5 sets, 30% of parts each, single-set piles | 5/5 ranked #1 |
| 8 sets, 25–35% of parts, mixed pile | 8/8 recovered, 0 false positives |
| UI end-to-end: 75 parts of 10220-1 | identified as card 1, 75/75 keys explained |

Stage 1 additions: dimension-aware search (`2x4` finds `2 x 4`), and colour
options built from real inventory data rather than a full colour list.

## Data

Rebrickable free catalogue CSVs from `cdn.rebrickable.com/media/downloads/`.
No API key, no rate limit, works offline. 28,948 sets, 37,664 inventories,
1,577,577 inventory-part rows.

## Licence

TODO — decide before publishing. Rebrickable data is published under their own
terms; the code is the author's.
