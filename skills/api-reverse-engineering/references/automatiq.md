# AutomatiQ (source-verified; not dogfooded on Booking.com)

MCP stdio recorder. Opens a visible Brave window (managed download on first
run) with CDP instrumentation; records the user's browsing, network requests,
WebSockets, actions, and video, then compiles a ground-truth session folder for
the agent to write a script from. Python 3.11+.

## Happy path

1. Install and register the MCP server:
   ```bash
   pip install automatiq
   ```
   ```json
   {"mcpServers":{"automatiq":{"command":"automatiq"}}}
   ```
   Restart the client; 5 tools should be live.
2. `start_recording(url, session_name?, proxy?, include_video?)` -> returns
   `session_id` immediately; a visible Brave window opens.
3. Browse the target normally (log in, filter, paginate). Recording also ends
   when the last browser window closes, or call `stop_recording(session_id)`.
4. Poll `wait_for_completion(session_id?, timeout_s?)` until terminal.
5. Read `readme_path` first, then use the session artifacts under
   `./automatiq_sessions/<session_name>/` (relative to the MCP server cwd):
   `README.md`, `SUMMARY.json`, `timeline.json`, `requests/`, `websockets/`,
   action clips / `full_record.mp4`. Write the HTTP/automation script from that
   ground truth.
6. Optional: `get_status(session_id?)` for state; `annotate_user_interactions`
   re-runs vision analysis (poll `wait_for_completion` again).

**End state:** compiled session dump + agent-authored script.

## Vision / config

`~/.automatiq/config.toml` (created on first run):

```toml
[models]
recorder = "gemini/gemini-3.1-flash-lite"
recorder_api_key = ""
base_url = ""   # OpenAI-compatible local endpoint; model prefix openai/
```

- A key is read from this file only, at the start of each recording.
  `include_video=true` (default) cuts MP4 clips for vision analysis; pass
  `include_video=false` for a faster capture and annotate later.
- Model changes need an MCP server restart; key edits apply on the next
  recording.
- Precedence: tool parameter > `AUTOMATIQ_*` env var > config.toml > defaults.

## Limits / traps

- **Recordings are unredacted:** request/response bodies, cookies, credentials,
  and typed passwords are stored verbatim. Treat every session folder as a
  secret; never commit or share it.
- First run can sit in `initializing` for ~1 minute while Brave downloads;
  macOS asks for screen-recording permission.
- Crashed sessions still save the recording plus `crash_report.txt`.
- Source-verified only: tool signatures/README/AGENTS at commit `af16de4`; not
  run on Booking.com admin.

## Upstream copies

`upstream/automatiq/AGENTS.md`, `upstream/automatiq/README.md`.
