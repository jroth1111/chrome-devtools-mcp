# breakinggood (source-verified; not dogfooded on Booking.com)

Node >=20 CLI + MCP server built on `playwright-core` (uses installed
Chrome/Edge, no bundled Chromium). Site mode captures screenshots, DOM, design
tokens, semantic outline, links, images, and every XHR/fetch call with its JSON
body. With an AI key it rebuilds the page as a Vite + React + Tailwind project
plus a dependency-free mock server replaying the captured API responses. Repo
mode clones/scans/installs/runs a git repo.

## Happy path

**Data capture only (no AI key needed):**

```bash
npx breakinggood https://example.com --capture-only
# -> <dir>/.breakinggood/capture.json + desktop-N.jpg / mobile-N.jpg
```

`capture.json` contains `requests[]` with `{method, url, path, status,
contentType, body?}` (`body` is JSON, truncated to 6,000 chars), plus `html`,
`tokens`, `outline`, `links`, `images`, `fingerprints`.

**Full page rebuild + run (needs a model key):**

```bash
export ANTHROPIC_API_KEY=...   # or OPENAI/GROQ/OPENROUTER/GEMINI/OLLAMA
npx breakinggood https://example.com -d ./clone --no-open
```

Writes generated project files + `.breakinggood/PROVENANCE.md`, runs
`npm install`, starts the Vite app (5173) and the captured-API mock server
(8787).

**Repo mode:** `npx breakinggood https://github.com/owner/repo --scan-only`
(clone + safety scan, no install) or without `--scan-only` to install/run.
`--no-ai` uses heuristics only; `--no-services` skips Docker services.

**MCP:** `npx -y breakinggood mcp` exposes `capture_site(url)`,
`scan_repo(target)`, `clone_and_prepare(url, dir?, force?)`. `capture_site`
writes `/tmp/breakinggood/<name>/capture.json` + screenshots and returns the
capture JSON (HTML truncated to 20,000 chars).

**End state:** `.breakinggood/capture.json` + screenshots, a running rebuilt
site with mock API, or a prepared repo.

## Limits / traps

- Site mode needs Chrome or Edge installed, `npx playwright install chromium`,
  or `BREAKINGGOOD_BROWSER=/path/to/chrome`.
- Bot challenges (HTTP 403/503 or Cloudflare-style markup) abort capture; pages
  behind login or mostly canvas/WebGL capture poorly.
- Request JSON bodies are truncated at 6,000 chars (6k per request); MCP
  `capture_site` HTML at 20,000 chars. Not a full-fidelity bulk extractor for
  large payloads.
- Full rebuild needs a model; vision-capable models do better. Repo mode runs
  untrusted code after a heuristic scan (not a sandbox).
- Source-verified only: CLI/MCP/capture source at commit `5bcc239`; not run on
  Booking.com admin.

## Upstream copies

`upstream/breakinggood/README.md`.
