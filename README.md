# Scout

Scout is a secure, extensible command-line personal AI agent for Windows 11 (with Linux/WSL support on the way). You talk to it in natural language; it plans, calls real tools, inspects the results, and reports honestly what happened.

Scout is **not** a chatbot wrapper. Every capability is a registered tool with a declared input schema, permission level and timeout, executed locally through a policy gate. The language model proposes tool calls; Scout validates and authorizes them.

> **Status: working preview.** Available today: CLI and interactive session, Gemini adapter with token streaming, a **hybrid dual brain** that falls back to a local Ollama model when offline, **category-dispatch tool routing**, async event-driven agent loop with cancellation, bounded tool execution, model-driven plans with a verification pass, read-only system tools, **workspace-confined file writes, edits and deletes**, **protected command execution**, **Git inspection**, **web search and page reading**, **image generation**, desktop control (windows, keyboard, mouse, screenshots, volume), screen perception (active window, region capture and local OCR), app launching, voice commands, **local spoken replies**, **durable SQLite memory** with automatic recall, **markdown skills**, **Google Workspace via an Apps Script bridge**, **WhatsApp Web hand-off**, an opt-in **proactive keyword monitor**, secure approvals, a durable audit ledger, a desktop character, a floating icon, an optional **browser agent** (Playwright: open, click, type, read), and an **offline "Hey Scout" wake word** with hands-free follow-up tasks. See [Roadmap](#roadmap).

## Features

- **Interactive and one-shot CLI** built with Typer and Rich.
- **Hybrid dual brain** — the cloud provider is primary; when `SCOUT_FALLBACK_PROVIDER=ollama` is set, Scout probes connectivity (cached) and switches to the local model while the network is down, switching back automatically. A failed cloud turn falls back immediately; a partially streamed reply is never replayed, so text is never duplicated. No model is downloaded by Scout — configure the name already present in `ollama list`.
- **Category dispatch** — eleven stable tool categories with one dispatcher. The model sees a small core set (including web and system) and calls `use_category` to load the group it needs, instead of sorting through every schema on every turn. Validation and the permission gate are unchanged.
- **Durable two-tier memory** — the live conversation is short-term context; SQLite keeps lasting notes and a bounded transcript. Relevant notes are recalled automatically for each request, and `remember` / `recall` / `forget_memory` are normal permission-gated tools. It works offline; retrieval is keyword/recency scoring, not an external vector database.
- **Markdown skills** — `skills/<name>/SKILL.md` playbooks with name, description and keywords. The prompt lists them; `list_skills` and `read_skill` let the model follow one. Bundled examples cover a daily briefing and inbox triage.
- **Google Workspace bridge** — Gmail, Calendar, Drive, Docs and Sheets through a user-deployed Apps Script web app, so there is no OAuth server, client secret or service account. Reads are `READ`; sending mail, creating or cancelling events and appending to documents require approval. After updating Scout, paste the new script in and deploy a new version.
- **WhatsApp hand-off** — `send_whatsapp` opens the correct WhatsApp Web chat with the message prefilled and the user presses Send. Scout never claims it sent a message it did not send.
- **Spoken replies, local or cloud** — `SCOUT_SPEAK_REPLIES=true` speaks final answers. Without a voice API the OS engine (System.Speech, `say` or `espeak`) is used; a missing engine is reported, never fatal.
- **Optional voice API for listening and speaking** — set `SCOUT_VOICE_API_URL` to an OpenAI-compatible speech service and Scout uses it for both transcription and TTS. If a call fails, Scout logs it and falls back to Groq/Gemini transcription and the OS voice. Routes, models and voice are configurable.
- **Proactive monitor (opt-in)** — `SCOUT_MONITOR_KEYWORDS` watches the focused window title and, optionally, local OCR text. It scores matches deterministically, cools down repeats, skips sensitive windows, never calls a model and never uploads screen text. Alerts appear in the terminal (`scout monitor`) or the tray when the overlay is running.
- **Gemini, Groq and Ollama providers** behind one interface. Groq is an OpenAI-compatible adapter and also provides hosted Whisper transcription, so a Gemini brain can listen through Groq without changing the agent.
- **Flexible speech-to-text** — `SCOUT_STT_PROVIDER=auto` (default) transcribes with Groq when `SCOUT_GROQ_API_KEY` is set, falls back to Gemini if Groq fails, and uses Gemini directly when no Groq key exists. Set it to `gemini` to keep audio on the Gemini account, `groq` to force Groq, or `local` to keep audio on this computer (less accurate). Without internet, Scout uses the local model by itself, so commands like "open Notepad" still work.
- **Async, event-driven core** — each request runs as an asyncio task that emits structured events (thinking, model deltas, tool started/completed, approval required, success, error, cancelled). `Agent.run()` remains a synchronous facade for existing callers.
- **Token streaming** — answers appear in the terminal as the model writes them; piped output and tests keep the single final panel.
- **Cancellation and emergency stop** — a thread-safe token stops a run between model chunks and tool calls, emitting `agent_cancelled` instead of pretending the task finished. Stop is available from the overlay pill/HUD, tray, character menu, approval dialogs, and Ctrl+C in the CLI.
- **Planner and verification** — for multi-step work the model declares a short plan with `update_plan` and keeps each step's status honest. Before accepting a final answer with unfinished or failed steps, Scout runs one verification pass that asks the model to reconcile the plan with real tool results.
- **Bounded agent loop** — capped model/tool round trips, no recursion, no unbounded tool calls.
- **Tool registry** — every tool declares name, description, JSON-schema parameters, permission level, timeout and tags. Arguments are validated locally before execution, never trusted from the model.
- **Workspace confinement** — filesystem paths are resolved (including symlinks and `..`) and must live inside configured workspaces.
- **File writes and edits** — `write_file`, `edit_file` (exact-match replacement), `append_file`, `create_directory`, `move_path` and `delete_path`. Paths are resolved and confined to the approved workspaces, parent folders are created deliberately, and credential locations (`.env`, `.ssh`, `.git`, private keys) are refused. Handle sizes are capped; delete is `HIGH_RISK`, always asks (even with full access) and goes to the Recycle Bin on Windows.
- **Protected command execution** — `run_command` runs one allowlisted program with an argument array. There is no shell string, so pipes, redirection, `&&` and shell builtins are not new capabilities. The working directory stays inside a workspace and secret-looking environment variables are stripped before the program starts.
- **Git inspection** — `git_status`, `git_diff` and `git_log` read a repository inside the workspace without a shell.
- **Web search and page reading** — `web_search` gets facts through Groq's hosted search when a Groq key is set (DuckDuckGo's HTML endpoint otherwise) and `fetch_page` returns the readable text and title of a public page. Both refuse loopback, LAN, cloud-metadata and non-80/443 addresses, re-check every redirect, and cap the response size; the egress allowlist still applies. `open_url`/`search_web` remain the opt-in path for showing a page in the browser.
- **Image generation** — `generate_image` turns a prompt into an image with the Gemini key and saves it under Scout's data directory (`SCOUT_IMAGE_MODEL` names the image-capable model).
- **Desktop control** — list/focus/minimize windows, type text, press hotkeys, click, scroll, take screenshots, set the volume and screen brightness, and open URLs.
- **Screen perception** — inspect the focused window's title, process, pid and bounds; capture the full screen or a rectangular region; read visible text with the local Windows OCR engine. Sensitive focused windows are refused and sensitive background windows are blacked out before an image is saved.
- **Application launching** — a small allowlist for routine apps, plus any installed Start Menu app behind an explicit confirmation.
- **Approval policy, secure by default** — `READ`/`LOW_RISK` run automatically; `WRITE`/`EXECUTE`/`HIGH_RISK` show the exact action and wait for approval. High-risk actions are asked about every time; in the terminal you type `allow`, in the overlay you click or say "yes". Non-interactive runs deny. `SCOUT_FULL_ACCESS` is opt-in, never the default. Hard denies (`SCOUT_DENIED_TOOLS`) cannot be overridden by full access, and `SCOUT_AUTO_APPROVE_TOOLS` skips prompts only for explicitly trusted tools.
- **Durable audit ledger** — every run, approval request/decision, denial and tool result is appended to a redacted JSONL ledger. Inspect it with `scout audit`.
- **Privacy controls** — screenshots are refused when the focused window looks sensitive and old captures are pruned; ambient wake-word audio stays local unless `SCOUT_WAKE_CLOUD_FALLBACK=true`; `SCOUT_EGRESS_ALLOWLIST` can restrict URLs Scout opens; API keys use Windows Credential Manager when available.
- **Voice commands** — push-to-talk recording with silence detection, transcribed by Gemini and run through the same agent.
- **Desktop companion** — Scout himself sits in the corner: fluffy fur, cyan eyes, goggles and an orange scarf. He listens, tilts his head when thinking, works, visibly speaks while a reply is played, celebrates, droops on errors and naps when idle. Click him to summon the assistant; drag him anywhere.
- **Floating icon** — a draggable, always-on-top orb at medium opacity: click to talk, right-click for a typed prompt.
- **Fast defaults** — `gemini-3.5-flash-lite` with the provider's default thinking setting. Measured locally: ~2.4s for a one-line reply and ~5-6s for a tool round trip, including the extra model turn.
- **Structured logging** to a rotating log file, with secret redaction.
- **Doctor command** to check your environment.
- **Tests** covering tool registration, argument validation, path traversal, workspace restriction, allowlisting, timeout/limit behaviour, provider parsing, permissions, audit redaction, planning/verification, screenshot privacy and overlay streaming.

## Requirements

- Python 3.11 or newer (3.13 recommended)
- Windows 11 (primary) or Linux
- A Gemini API key for the Gemini brain (or a Groq key with `SCOUT_PROVIDER=groq`; an existing local Ollama model is enough for offline-only use)
- Optional: a Groq API key for hosted Whisper transcription and/or the Groq brain
- Optional: Ollama running locally, for the offline fallback

## Installation

**Windows, simplest way:** install [Python 3.11+](https://www.python.org/downloads/),
download this repository, and double-click `install.bat`. It installs Scout into its own
`.venv`, asks for your API key, and offers the offline wake-word model and start at sign-in.

**By hand:**

```bash
git clone https://github.com/Vedavyasa21/Scout.git
cd Scout

python -m venv .venv
# Windows (cmd.exe)
.venv\Scripts\activate.bat       # use this in cmd.exe, not `source`
# PowerShell
.venv\Scripts\Activate.ps1        # PowerShell: .venv\Scripts\Activate.ps1
# Linux / WSL
source .venv/bin/activate

pip install -e ".[dev]"
```

**Browser agent (optional).** Lets Scout open pages, click, type and finish web
tasks itself. It runs in its own Chromium window with a separate profile:

```powershell
pip install -e ".[browser]"
playwright install chromium
```

Set `SCOUT_BROWSER_HEADLESS=true` to hide the window. Buying, sending, deleting
and form submits ask for approval; passwords and card numbers are never typed.

## Configuration

Copy the example file and add your key:

```bash
cp .env.example .env
```

```dotenv
SCOUT_PROVIDER=gemini
SCOUT_API_KEY=your-key-here
SCOUT_MODEL=gemini-3.5-flash-lite
SCOUT_THINKING_LEVEL=
SCOUT_WORKSPACES=C:\Users\you\Projects,C:\Users\you\Documents
```

`.env` is git-ignored. Keys are never logged, printed in full, stored in the database or sent anywhere except the configured provider.

### First-time setup with your own key

Scout is open source, so each user provides their own Gemini API key. Run:

```bash
scout init
```

You will be prompted to paste your key (it is stored locally only, never sent anywhere except Google). On Windows it is saved in Credential Manager; on other systems it falls back to the per-user config file at `global_env_file()`. Never paste a key into a project `.env` that you might commit.

If you already have a key saved, running `scout init` again lets you keep or replace it. After `scout init`, you can run:

```bash
scout
```

or

```bash
scout ask "open notepad"
```

### Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `SCOUT_PROVIDER` | `gemini` | Primary provider adapter (`gemini`, `groq` or `ollama`) |
| `SCOUT_GROQ_API_KEY` | — | Groq key; enables Groq Whisper transcription and `SCOUT_PROVIDER=groq` |
| `SCOUT_GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq chat model when Groq is the brain |
| `SCOUT_GROQ_STT_MODEL` | `whisper-large-v3` | Groq transcription model |
| `SCOUT_STT_LANGUAGE` | `en` | Language you speak to Scout; empty detects it on every request |
| `SCOUT_GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | Groq API base URL |
| `SCOUT_STT_PROVIDER` | `auto` | Speech-to-text engine: `auto`, `groq`, `gemini` or `local` |
| `SCOUT_API_KEY` | — | Gemini API key (not needed for Groq or local-only Ollama) |
| `SCOUT_MODEL` | `gemini-3.5-flash-lite` | Model name (function calling; audio input for voice) |
| `SCOUT_FALLBACK_PROVIDER` | — | `ollama` for an offline fallback, or `gemini`/`groq` as a cloud backup |
| `SCOUT_OLLAMA_URL` | `http://localhost:11434` | Local Ollama endpoint |
| `SCOUT_OLLAMA_MODEL` | first installed | Model already pulled locally; empty auto-selects from `ollama list` (Scout never downloads models) |
| `SCOUT_CONNECTIVITY_CHECK_SECONDS` | `30` | Cache window for the connectivity probe |
| `SCOUT_CONNECTIVITY_HOST` / `_PORT` | Google API / `443` | Host and port probed for online/offline |
| `SCOUT_CATEGORY_ROUTING` | `true` | Send one small tool group per turn; `use_category` loads more |
| `SCOUT_MEMORY_ENABLED` | `true` | Durable notes and conversation recall |
| `SCOUT_MEMORY_FILE` | data dir | Override the SQLite memory path |
| `SCOUT_MEMORY_RECALL_LIMIT` | `4` | Relevant notes injected per request (0 disables) |
| `SCOUT_SKILLS_ENABLED` | `true` | Load markdown skills |
| `SCOUT_SKILLS_DIR` | bundled `skills/` | Skills directory override |
| `SCOUT_GOOGLE_SCRIPT_URL` | — | Apps Script web app URL (`https://` only) |
| `SCOUT_GOOGLE_SCRIPT_TOKEN` | — | Shared secret for the bridge (required by the script) |
| `SCOUT_SHELL_ALLOWED_COMMANDS` | built-in developer set | Comma-separated programs `run_command` may run; `*` allows any program on `PATH` |
| `SCOUT_SHELL_TIMEOUT` | `120` | Default `run_command` timeout in seconds (max 600) |
| `SCOUT_IMAGE_MODEL` | `gemini-2.5-flash-image` | Image-capable Gemini model used by `generate_image` |
| `SCOUT_SPEAK_REPLIES` | `false` | Speak final answers (voice API or OS engine) |
| `SCOUT_SPEECH_RATE` | `0` | OS speech rate adjustment (-10 to 10) |
| `SCOUT_VOICE_API_URL` | — | Base URL of an OpenAI-compatible voice API; empty keeps Gemini + OS voice |
| `SCOUT_VOICE_API_KEY` | — | Sent as `Authorization: Bearer <key>`; never logged or displayed |
| `SCOUT_VOICE_API_VOICE` | — | Voice id/name for speech |
| `SCOUT_VOICE_API_TTS_MODEL` / `_STT_MODEL` | — | Optional model names for speech and transcription |
| `SCOUT_VOICE_API_STT_PATH` | `/audio/transcriptions` | Transcription route |
| `SCOUT_VOICE_API_TTS_PATH` | `/audio/speech` | Speech route |
| `SCOUT_VOICE_API_TIMEOUT` | `30` | Voice API request timeout in seconds |
| `SCOUT_MONITOR_ENABLED` | `false` | Start the proactive watcher with the overlay |
| `SCOUT_MONITOR_INTERVAL` | `30` | Seconds between monitor samples |
| `SCOUT_MONITOR_KEYWORDS` | — | Comma-separated watched terms |
| `SCOUT_MONITOR_THRESHOLD` | `8` | Minimum importance (1-10) before an alert |
| `SCOUT_MONITOR_OCR` | `true` | Read local screen text in addition to window titles |
| `SCOUT_THINKING_LEVEL` | empty | Provider default (fastest here); or `minimal`/`low`/`medium`/`high` |
| `SCOUT_THINKING_BUDGET` | `-1` | Numeric thinking budget; overrides the level when >= 0 |
| `SCOUT_VOICE_MAX_SECONDS` | `15` | Max length of one spoken request |
| `SCOUT_VOICE_SILENCE_SECONDS` | `0.9` | Pause that ends a spoken request; raise it if Scout cuts you off |
| `SCOUT_OVERLAY_OPACITY` | `0.65` | Floating icon opacity |
| `SCOUT_OVERLAY_LABEL` | `scout` | Custom label shown on the floating overlay |
| `SCOUT_MAX_TOOL_STEPS` | `8` | Max model↔tool round trips per request |
| `SCOUT_FULL_ACCESS` | `false` | Skip approval prompts, except for deleting, overwriting, running commands and sending |
| `SCOUT_DENIED_TOOLS` | — | Comma-separated tools that can never run, even with full access |
| `SCOUT_AUTO_APPROVE_TOOLS` | — | Comma-separated tools that skip the prompt (still audited) |
| `SCOUT_EGRESS_ALLOWLIST` | — | Comma-separated hosts Scout may open; empty allows any http(s) host |
| `SCOUT_AUDIT_ENABLED` | `true` | Write the durable approval/tool ledger |
| `SCOUT_AUDIT_FILE` | data dir | Override the audit ledger path |
| `SCOUT_SCREENSHOT_BLOCKED_TITLES` | privacy set | Window-title fragments that refuse screenshots |
| `SCOUT_SCREENSHOT_RETENTION_DAYS` | `7` | Delete screenshots older than this (0 keeps them) |
| `SCOUT_SCREENSHOT_MAX_FILES` | `50` | Keep at most this many screenshots (0 disables the cap) |
| `SCOUT_WAKE_CLOUD_FALLBACK` | `false` | Allow cloud recognition of wake audio; local/hotkey is the default |
| `SCOUT_WAKE_WORDS` | `hey scout, hey scott, hey claude, …` | Comma-separated wake phrases for the offline engines (one list for both) |
| `SCOUT_MIC_DEVICE` | empty | Microphone index or part of its name (`scout wake-test --list`); empty is the Windows default |
| `SCOUT_TOOL_TIMEOUT` | `60` | Per-tool timeout (seconds) |
| `SCOUT_REQUEST_TIMEOUT` | `120` | Provider request timeout (seconds) |
| `SCOUT_MAX_RETRIES` | `2` | Retries for transient provider failures |
| `SCOUT_WORKSPACES` | user home | Comma-separated allowed directories |
| `SCOUT_ALLOWED_APPS` | safe default set | Comma-separated app names or absolute paths |
| `SCOUT_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` |
| `SCOUT_LOG_FILE` | platform log dir | Log file path |

### Offline fallback

Scout never downloads a model. If Ollama is already installed:

```bash
ollama list                    # see what is available
export SCOUT_FALLBACK_PROVIDER=ollama   # Windows: setx SCOUT_FALLBACK_PROVIDER ollama
```

Leave `SCOUT_OLLAMA_MODEL` empty to use the first installed model, or set it to
an exact name from `ollama list`. `scout doctor` reports whether the local
endpoint is reachable, and `scout doctor --check-api` verifies both brains.

### Google Workspace bridge

1. Open [script.google.com](https://script.google.com) and create a project.
2. Paste the contents of `apps_script/workspace_bridge.gs`.
3. Set `TOKEN` in the script to the value of `SCOUT_GOOGLE_SCRIPT_TOKEN` in
   your `.env`, then Deploy → New deployment → Web app. Execute as: **Me**;
   access: **Anyone**. Authorize it. "Anyone" is required because Scout calls
   the bridge server-side without a Google session; the token is the lock.
4. Copy the deployment URL into `SCOUT_GOOGLE_SCRIPT_URL` (must be `https://`)
   and the same secret into `SCOUT_GOOGLE_SCRIPT_TOKEN`.
5. Run `scout workspace` to confirm the bridge is reachable.

The token is required: the script refuses every request until `TOKEN` is set. After
changing the script, use Deploy → Manage deployments → Edit → New version.

### Memory and skills

Memory lives in `memory.db` under Scout's data directory and is private to this
machine. `scout memory`, `scout remember` and `scout recall` manage it directly.
Add a skill by creating `skills/<name>/SKILL.md` (or set `SCOUT_SKILLS_DIR`); see
the two bundled examples. Skills and memory are local text, never uploaded
except as part of the prompt when relevant.

## Usage

```bash
scout                                  # interactive session
scout ask "Check my system performance"
scout ask "Find my gem5 project"
scout ask "Open VS Code"
scout voice                            # push-to-talk loop
scout overlay                          # assistant panel, waiting for "Hey Scout"
scout autostart on                     # run from this folder: start at every sign-in
scout tools                            # list registered tools
scout audit                            # recent approval/tool ledger
scout status                           # provider, fallback, memory, skills
scout config                           # resolved config (key masked)
scout doctor                           # environment diagnostics
scout doctor --check-api               # also verify the provider connection
scout memory                           # memory stats and recent notes
scout remember "prefers dark mode"     # save a durable note
scout recall "dark mode"               # search notes and past conversations
scout skills                           # list installed markdown skills
scout workspace                        # test the Google Workspace bridge
scout monitor                          # watch screen keywords, print alerts
```

Interactive commands: `/exit`, `/clear`, `/tools`, `/help`.

### Voice and the floating icon

```bash
scout voice      # terminal loop: speak, Scout transcribes and runs it
scout overlay    # companion + small always-on-top strip that opens into the panel
scout overlay --no-companion   # no character
```

- **Click Scout** (the character) to bring up the assistant and start listening; drag him to move him; right-click him to stop, hide or quit.
- **Click** the orb to talk; it stops after a pause and shows the answer in a bubble.
- **Drag** it anywhere; the position is remembered.
- **Right-click** for a typed prompt, Stop Scout, or to quit.
- **Stop** with the red ■ button in the pill/HUD, the tray menu, the character's right-click menu, or the button inside an approval dialog. Ctrl+C stops the CLI.
- Actions that change the machine open a confirmation dialog; high-risk actions ask you to type `allow`. The dialog offers Allow once, Allow for session, Deny and Stop Scout.
- Say "exit", "quit" or "stop listening" to end `scout voice`.
- Microphone access is required. If capture fails, Scout shows the reason instead of guessing.
- **Hey Scout, hands-free.** Run `scout wake-setup` once (downloads the ~40 MB offline Vosk model), check it with `scout wake-test`, then start `scout overlay` (waits for the phrase) or `scout enable` (listens at once). `scout doctor` shows which wake engine is active; the tray tooltip says so too, and Scout warns when none can work. Without the Vosk model it falls back to the Windows speech engine; `Ctrl+Alt+S` always works.
- **Conversation mode.** After "Hey Scout" the microphone stays open: every sentence is a task, you can say it in one breath ("Hey Scout, open notepad"), and tasks said while Scout works queue up (5 at most, shown in the HUD). Say "stop" or "cancel" to stop the current task and clear the queue, and "go to sleep", "close", "goodbye" or "that's all" to hide Scout until the next "Hey Scout"; after 30 s with nothing to do it folds away by itself. Websites and videos open only when the words ask for one ("open", "play", "search", "show"), so overheard speech rarely opens a page. Speech is ignored while Scout reads a reply aloud, so it doesn't hear itself; turn on `SCOUT_SPEAK_REPLIES=true` for spoken answers.
- **Reminders and timers.** "Remind me to drink water in 20 minutes", "set a 10 minute timer", "what are my reminders?". A reminder stays on screen until you click OK. If the laptop was off, it appears when Scout next starts. It can repeat ("every day at 8 am", weekdays, weekly or hourly); Scout must be running to ring, but may be switched off.
- **On/off switch.** The power button, *Scout is on* in the tray or right-click menu, or saying "turn off Scout" closes the microphone and hides Scout, also after a restart. Turn it on with a click on the tray icon or `Ctrl+Alt+S`; "Hey Scout" cannot, because nothing is listening.
- **Always on.** `scout autostart on` starts Scout at sign-in. Hiding the panel keeps the wake phrase listening; only *Quit Scout* in the tray or right-click menu ends it. Starting Scout twice opens the running copy. After sleep or a microphone change the wake engine reopens the microphone by itself.
- **Groq free tier.** Limits count per model, so a rate-limited request moves to the next Groq model before the configured fallback provider is used. Speech works the same way (about 10 transcriptions a minute per Whisper model), so a TV or video near the microphone during a conversation uses the allowance up; overheard speech does not keep the conversation open.
- **What leaves the computer.** Wake-phrase audio stays local (Vosk or Windows speech) unless `SCOUT_WAKE_CLOUD_FALLBACK=true`. Each spoken *request* is sent to the transcription provider (Groq or Gemini, see `scout doctor`) and its text to the model provider. There is no local speech-to-text yet.
- Answer an approval question by saying a clear "yes" or "no", or by clicking. Other speech is ignored while it is open, and no answer in two minutes means no. Another voice nearby saying "yes" also counts, so turn Scout off around videos and meetings.
- Change the icon opacity with `SCOUT_OVERLAY_OPACITY` (0.3–1.0).

### Cloud voice API

Listening and speaking can run through your own HTTP voice service instead of
Gemini and the OS engine. Set the base URL and key, and optionally the voice
and model names:

```dotenv
SCOUT_VOICE_API_URL=https://voice.example.com/v1
SCOUT_VOICE_API_KEY=your-key
SCOUT_VOICE_API_VOICE=scout
SCOUT_VOICE_API_TTS_MODEL=tts-1
SCOUT_VOICE_API_STT_MODEL=whisper-1
```

The default contract is the OpenAI-compatible one:

| Request | Body | Response |
| --- | --- | --- |
| `POST {url}/audio/transcriptions` | multipart `file` (audio.wav), `model`, `response_format=json` | `{"text": "..."}` or plain text |
| `POST {url}/audio/speech` | JSON `input`, `voice`, `model`, `response_format=wav` | WAV/MP3 bytes, or JSON with base64 `audio` |

`SCOUT_VOICE_API_STT_PATH` and `SCOUT_VOICE_API_TTS_PATH` override the routes,
and `SCOUT_VOICE_API_KEY` is sent as `Authorization: Bearer <key>`. WAV is
requested so Windows can play it directly; other formats go through `afplay`,
`paplay`, `aplay` or `ffplay`. If the API is unreachable, Scout logs the
failure and falls back to Groq/Gemini transcription and the OS voice. `scout
doctor` reports whether the API is configured, and the key never appears in
logs, errors or `scout config`.

Example session:

```text
$ scout ask "Find my research folder and list its contents"

 scouting  gemini-3.5-flash-lite
  step 1  search_files(query='research', include_directories=True)
  ok      1 match in 1.2s
  step 2  list_directory(path='C:\Users\you\Documents\research')
  ok      6 entries in 0.1s

The research folder is C:\Users\you\Documents\research and contains:
- papers/ (directory)
- results/ (directory)
- notes.md (12.4 KB)
...
```

## Safety model

| Level | Meaning | Current policy |
| --- | --- | --- |
| `READ` | Inspect information | Allowed; file reads stay inside workspaces |
| `LOW_RISK` | Allowlisted apps, screenshots, screen OCR, volume, URLs | Allowed; sensitive windows are refused or masked |
| `WRITE` | Create, edit, append or move files | Confirmation required |
| `EXECUTE` | Launch any app, type, click, window changes, run an allowlisted program | Confirmation required |
| `HIGH_RISK` | Delete a path, screen lock and similar | Type `allow` to confirm |

Guarantees in this build:

- No `eval`/`exec` of model output; no shell strings.
- Subprocesses use argument arrays with `shell=False`; `run_command` additionally requires a program on the configured allowlist and strips secret-looking environment variables.
- Filesystem access is resolved and confined to approved workspaces; writes refuse credential paths such as `.env`, `.ssh`, `.git` and private keys.
- Scout's own web fetches refuse loopback, LAN, link-local and cloud-metadata addresses, non-80/443 ports, embedded credentials and unsafe redirects.
- Routine launches are restricted to an explicit allowlist; arbitrary app launches and all desktop input require approval.
- Approval panels show the tool, permission level and exact arguments; denial is final for that call.
- In a non-interactive process every approval request is denied.
- The agent only reports success when a tool returned a successful result.

## Architecture

```text
src/scout/
├── cli/           Typer commands + Rich rendering
├── agent/         Async loop, plans, turn types, system prompt
├── events/        Structured event types + in-process bus
├── providers/     Provider interface, capabilities + Gemini/Groq/Ollama adapters
├── tools/         Registry, validation, system/filesystem/editing/apps/desktop
│                  planning, routing (category dispatch), memory, skills,
│                  workspace, WhatsApp, shell, Git, web search/fetch, media
├── providers/     Gemini, Ollama and the hybrid fallback router
├── integrations/  Google Workspace Apps Script bridge
├── memory/        SQLite durable notes and conversation recall
├── skills.py      Markdown skill loader and matcher
├── monitor.py     Opt-in proactive keyword monitor
├── connectivity.py Cached online/offline probe
├── security/      Workspace checks, permission policy, audit, egress, credentials
├── perception.py  Active window, region capture, privacy masks, local OCR
├── voice/         Recording, transcription and local TTS
├── desktop/       Assistant panel, tray and character
├── config/        Pydantic settings
├── logging/       Structured logging + redaction
└── main.py        Entry point
```

The agent never talks to a vendor SDK directly: it consumes a `ModelProvider` and a `ToolRegistry`. Provider-specific tool-call formats are translated inside the adapter.

See [docs/architecture.md](docs/architecture.md) for the design details.

## Development

```bash
pytest              # tests
ruff check .        # lint
ruff format .       # format
```

## Known limitations

- Gemini, Groq and Ollama are the provider adapters; the hybrid router falls back on connectivity and on a failed cloud turn, not on a per-token basis.
- Groq is a cloud service: it receives your messages, and your audio when it transcribes. Use `SCOUT_STT_PROVIDER=gemini` to keep voice audio on the Gemini account, or omit the Groq key entirely for a Gemini-only setup. Groq model names change between releases; both are configurable.
- Groq chat replies arrive as one complete chunk, so `SCOUT_PROVIDER=groq` does not stream tokens to the terminal the way Gemini does. It is still bounded and cancellable between tool calls.
- Memory retrieval is keyword/recency scoring over SQLite, not embeddings. It is private and offline, but it will miss pure synonyms.
- Category routing hides schemas from the model; a tool called by name still executes because the registry is the authorization boundary. The description teaches discovery, not hard isolation.
- WhatsApp opens the chat and prefills the message; it does not press Send or read incoming messages.
- The Google Workspace bridge requires the user to deploy the provided Apps Script web app; Scout cannot create that deployment for them.
- The proactive monitor is deterministic (configured keywords, window title and optional OCR). It is not a model that decides what matters on its own.
- Scout's character is a procedural 2.5D mascot (no rigged GLB/Blender model yet), so his expressions are drawn rather than skeleton-animated.
- The CLI consumes the event bus and streams tokens; the overlay renders streamed deltas in the HUD through a queued Qt signal.
- The planner is model-driven: it is only as good as the model's `update_plan` calls, and verification is one extra bounded turn, not a formal proof.
- Stop is cooperative: it cancels between model chunks and before the next tool call, but a tool already running in a thread is not killed.
- Overlay approvals are modal dialogs on the GUI thread; they time out to denial after 120 seconds.
- Wake detection is local (Vosk small English model, Windows speech fallback); only phrases whose words are in the model's vocabulary work ("Malvi" is not, hence the "mulvey" alias). Accuracy depends on your microphone and room; check with `scout wake-test`.
- Spoken requests are transcribed in the cloud (Groq or Gemini). The offline model is less accurate, and without internet only direct commands work (open or close an app, play, search, volume, brightness, the time and date, timers and plainly worded reminders); anything that needs the AI model does not.
- Audit records redact obvious secret keys and truncate values, but they are local files: protect the data directory accordingly.
- Screen OCR uses the installed Windows OCR language and runs through PowerShell; it is Windows-only and capped at 20,000 characters. UI automation still acts on screen coordinates rather than accessibility elements.
- `run_command` has no shell: no pipes, redirection, `&&`, environment assignment or shell builtins, and only allowlisted programs run. Deletion is a separate, always-confirmed tool. Mouse clicks at bare screen coordinates cannot be checked for risk, so they do not ask with full access.
- Without a Groq key, web search uses DuckDuckGo's HTML endpoint, which often answers with a CAPTCHA and then fails; `fetch_page` does not execute JavaScript, so script-rendered pages can look empty.
- The browser agent is optional (`pip install -e ".[browser]"` plus `playwright install chromium`); it refuses password and card fields and asks before buying, sending or deleting.
- Image generation needs the Gemini provider and an image-capable `SCOUT_IMAGE_MODEL`; the model name may need updating when Google changes releases.
- Spoken replies are sequential: Scout synthesizes and plays the final answer after the model finishes; speech is not streamed sentence by sentence.
- The voice API adapter assumes the OpenAI-compatible routes and payloads above. A service with a different contract needs a small mapping change. Audio playback needs WAV or one of `afplay`/`paplay`/`aplay`/`ffplay`.
- Typing is ASCII-only; non-ASCII text is rejected with an explanation.
- Voice capture was tested with synthesized audio, not on every microphone; if none is available Scout reports it.
- Tool timeouts cannot kill an already-running thread; they only stop Scout waiting.
- Desktop automation acts on the focused window; check before typing or pressing keys.
- Windows-focused; Linux support is structural and GUI/voice tools need extra setup there.

## Roadmap

1. **Milestone 1** — CLI, config, provider, bounded loop, registry, read-only tools. ✅
2. **Milestone 2** — approval policy and interactive confirmations ✅; secure-by-default access, overlay approval dialogs, emergency stop, audit ledger and plans/verification ✅; SQLite memory and transcript recall ✅.
3. **Milestone 3** — filesystem writes ✅, protected command execution ✅, developer/Git tools ✅.
4. **Milestone 4** — web search and page reading ✅, image generation ✅, browser automation ✅; document processing still to come.
5. **Milestone 5** — voice input and floating icon ✅; local spoken replies ✅; offline wake word and hands-free conversation mode ✅; offline speech-to-text and spoken approvals ✅.
6. **Upgrade Phase 1** — async event pipeline, streaming, cancellation, regression fixes ✅.
7. **Upgrade Phase 2** — secure defaults, permission manager, planner/verifier, audit ledger, overlay token streaming, credential storage and privacy controls ✅.
8. **Upgrade Phase 3** — active-window/screen-region perception, local OCR and privacy masks ✅.
9. **Upgrade Phase 4** — SQLite memory ✅, local TTS ✅, markdown skills ✅, Google Workspace ✅, WhatsApp hand-off ✅, proactive monitor ✅, hybrid offline brain ✅.
10. **Upgrade Phase 5+** — developer tools (file writes ✅, protected shell ✅, Git ✅), web research ✅, image generation ✅; browser automation ✅, local wake word ✅; document processing, multi-agent workflows and release engineering are still to come.
11. **Milestone 6** — plugin SDK, packaging, public release.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: [SECURITY.md](SECURITY.md).

## License

MIT — see [LICENSE](LICENSE).
