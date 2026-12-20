# reverseloom (source-verified; not dogfooded on Booking.com)

Local LLM browser agent that reverse-engineers a site and writes a
browser-independent crawler. Python >=3.10, `graphloom` + `patchright` + CDP,
desktop UI or local web UI. Built-in skills: `web-crawl` (get the data) and
`deep-reverse` (trace/reproduce protocol generators).

## Happy path

**Prerequisites:** Chromium-based browser installed (reverseloom drives it; it
does not download Chromium); a model that supports **image input + streaming**.

1. Install and run:
   ```bash
   pip install -e .
   python -m reverseloom --web    # or `python -m reverseloom` for desktop
   # -> http://127.0.0.1:8973
   ```
2. Configure in **Settings -> Model** or `.env`:
   ```dotenv
   MODEL_PROTOCOL=openai/chat   # anthropic | openai/chat | openai/responses
   BASE_URL=https://api.openai.com/v1
   OPENAI_API_KEY=sk-...
   MODEL=gpt-4o
   ```
3. In chat, give the URL and the task:
   - **Extract records:** "Get all rows from <url> as CSV/JSONL."
     Agent loads `web-crawl`, picks the cheapest complete source (ready file >
     internal JSON/XHR > embedded state > DOM), writes bulk data to disk, and
     returns progress, counts, <=20-record sample, and paths.
   - **Break through a signing/token protocol:** "Reverse the API and write a
     crawler that runs without a browser." Agent loads `deep-reverse`:
     `search_in_network_payloads` -> `inspect_network_request` (initiator stack)
     -> `set_line_breakpoint` -> `get_paused_state` / `evaluate_in_call_frame`
     -> static rewrite or sandbox reproduction -> 5/5 cold-start replays ->
     `deliver_artifact`.

**End state:** requested data file, reusable crawler, or verified
browser-independent client; `deep-reverse` requires 5/5 fresh-session replays.

## Limits / traps

- No one-shot CLI extraction; the product is an LLM agent UI. `run_shell`
  executes arbitrary commands.
- Stock Chrome/Edge do not emit the native binding trace (`_native_trace`);
  that path needs kc-browser.
- `deep-reverse` only uses DOM elements by `ocId`; raw XPath/CSS in artifacts is
  rejected by the agent's own contract.
- Source-verified only: quickstart/config/skills were read from commit `2ef5959`;
  not run on Booking.com admin.

## Upstream copies

`upstream/reverseloom/README.md`,
`upstream/reverseloom/skills/web-crawl/SKILL.md` + 3 references,
`upstream/reverseloom/skills/deep-reverse/SKILL.md` + 2 references.
