# Scout architecture

Scout is split into layers with one rule: **the model proposes, Scout disposes.**
No model output reaches the OS without passing local validation and the policy gate.

```text
┌─────────────────────────────────────────────────────────────┐
│ cli/            Typer commands · Rich rendering · REPL      │
├─────────────────────────────────────────────────────────────┤
│ events/         structured events · in-process bus          │
├─────────────────────────────────────────────────────────────┤
│ agent/          async loop · plans · verification · cancel  │
├──────────────────────────────┬──────────────────────────────┤
│ providers/                   │ tools/                       │
│  base.py  Turn/ToolCall      │  base.py  registry, schema,  │
│  gemini.py  SDK translation  │           policy, execution  │
│  ollama.py  local HTTP       │  routing.py  category dispatch│
│  hybrid.py  online/offline   │  editing · shell · dev · web │
│  groq.py  chat + Whisper     │                              │
│                              │  media · memory_tools        │
│                              │  skill_tools · workspace     │
│                              │  communication               │
├──────────────────────────────┴──────────────────────────────┤
│ security/       policy · audit · egress · credentials       │
│                 net.py · SSRF-safe fetch                    │
│ memory/         SQLite notes · transcript recall            │
│ skills.py       markdown playbooks · keyword matching        │
│ connectivity.py cached online/offline probe                 │
│ monitor.py      opt-in proactive keyword watcher            │
│ integrations/   Google Workspace Apps Script bridge         │
│ perception.py   active window · region capture · local OCR  │
│ control.py      process-wide emergency stop for active runs │
│ voice/          recording · cloud voice API · local TTS     │
│ desktop/        floating icon and approval dialogs          │
│ config/         Pydantic settings · .env                    │
│ logging/        JSON file logs · secret filtering           │
└─────────────────────────────────────────────────────────────┘
```

## Request lifecycle

1. The CLI loads validated `Settings` and builds the registry.
2. `Agent.run_async(message, history, bus=..., cancel=...)` appends a `UserTurn`
   and enters the loop as one asyncio task. `Agent.run()` is a synchronous
   facade used by the overlay worker thread and old callers.
3. The agent creates a per-run `PlanTracker` and a `ToolContext` carrying the
   task id, audit ledger and plan, then publishes `agent_started`,
   `agent_thinking` and `model_started`.
4. `provider.stream(...)` yields text deltas (`model_chunk`), tool calls and the
   raw provider payload; the agent accumulates the reply, forwards deltas to the
   `on_model_chunk` hook, and emits `model_completed`.
5. If the reply has tool calls, the registry validates arguments, asks the
   central permission manager for AUTO/ASK/DENY, consults the approver when
   needed, executes in a worker thread with a timeout, and returns a
   `ToolResult`. Every request/decision/result is written to the audit ledger;
   the agent emits `tool_started` / `tool_completed` (and `approval_required`
   first when the policy will ask).
6. The result is appended as a `ToolTurn`; the model sees it on the next call.
   If the model updated its plan, `plan_updated` is emitted.
7. When the model replies without tool calls, an unfinished or failed plan
   triggers one `verification_started` turn that asks the model to reconcile it
   with tool results. On the next final reply the text becomes the answer and
   `agent_success` / `verification_completed` are emitted. Provider failures emit
   `agent_error`; cancellation emits `agent_cancelled`.

The loop is capped by `SCOUT_MAX_TOOL_STEPS`; one reply may request at most
`MAX_CALLS_PER_ROUND` (6) calls. Calls beyond the cap are answered with a failed
`ToolTurn` telling the model to continue in another step, so a large batch is
never dropped silently. Hitting the step cap returns
`completed=False, limit_reached=True` and emits `agent_limit` instead of
pretending success.

Cancellation is cooperative: a `CancellationToken` is checked between model
chunks and before each tool call. Every active run registers its token with
`control.EMERGENCY_STOP`, so a UI button or Ctrl+C can stop all runs without a
reference to the agent. A running tool thread cannot be killed, so it finishes
in the background while no further work starts.

## Provider abstraction

`ModelProvider` exposes `capabilities`, `complete()` and `stream()`. Turns are
vendor-neutral. The default `stream()` runs `complete()` off the event loop and
yields a single chunk, so every provider works without streaming. Gemini
overrides it with the native async SDK stream and declares streaming/audio
capabilities.

| Turn | Meaning |
| --- | --- |
| `UserTurn` | user message |
| `AssistantTurn` | model text / tool calls, plus the raw provider payload |
| `ToolTurn` | the result of one tool call |

The Gemini adapter translates turns to `google.genai` contents. `AssistantTurn.raw`
replays the exact model content so thought signatures and call ids survive — this
is required by thinking models and is why the raw payload is stored. The
streaming path accumulates the actual chunk parts into the raw content for the
same reason.

`GroqProvider` speaks the OpenAI-compatible chat-completions shape with
`urllib`, so it needs no extra SDK. It rebuilds assistant and tool messages from
Scout's turns (Groq does not need Gemini's thought-signature replay), maps tool
calls to `ToolCall` and keeps call ids stable across the following `ToolTurn`s.
The same adapter uploads WAV audio to Groq's `/audio/transcriptions` endpoint,
which is how Scout can listen with hosted Whisper while Gemini remains the
brain. A separate Groq key is required; Scout never reuses the Gemini key for a
different vendor.

Adding a provider:

1. Implement `ModelProvider` in `src/scout/providers/<name>.py`.
2. Translate `Turn` objects to the vendor format and parse tool calls back.
3. Map vendor errors to `ProviderError` with secret-redacted messages.
4. Register the name in `SUPPORTED_PROVIDERS` and `create_provider`.

### Hybrid dual brain

`OllamaProvider` speaks the local `/api/chat` HTTP API with the standard library
and translates turns/tools to Ollama's format. `HybridProvider` wraps a primary
and a fallback:

- `ConnectivityMonitor.is_online()` caches a TCP probe for
  `SCOUT_CONNECTIVITY_CHECK_SECONDS`, so a turn does not pay a network check.
- When online, the primary (Gemini or Groq) is used. When offline, the fallback is used
  directly. If the primary raises `ProviderError`, the monitor is marked offline
  and the same turn is retried on the fallback.
- Streaming falls back only before any delta was emitted. After partial output
  the error is re-raised; replaying the whole answer would duplicate text.
- Transcription stays on the primary, because the local chat model does not do
  audio. A cloud-only capability therefore reports a clear error offline.

Scout never downloads a model. `SCOUT_OLLAMA_MODEL` must already exist in
`ollama list`.

## Category dispatch

Every tool has an effective category: an explicit `category`, else its first
`tag`, else `general`. `ToolRegistry.categories()` groups names; `specs()`
accepts a category set. `CategoryRouting` is created **per run** and starts with
`planning`, `memory`, `skills`, `routing` and `system` unlocked. The agent sends
`routing.visible_specs()` to the provider on each step, so the tool list stays
small.

`use_category` is a normal `READ` tool: it validates the name against the
registry, unlocks the group and returns the tool names/descriptions. On the next
step the provider receives those full schemas. The dispatcher changes discovery
only; the registry still validates arguments and the policy gate still
authorizes execution. Calling a known hidden tool by name is permitted (the
authorization boundary is not the schema list), which keeps a confused model
from dead-ending while the prompt teaches the intended order.

## Memory and skills

`memory/store.py` is a SQLite store with two tables: `memories` (durable notes)
and `exchanges` (a transcript bounded to the newest 5,000 rows). Search ranks
keyword overlap, phrase matches and recency, then updates `last_used`. The agent
injects at most `SCOUT_MEMORY_RECALL_LIMIT` matching notes as an explicit
`<memory>` block marked untrusted, and records the exchange only after a
successful answer. Every operation opens its own connection, so tool threads are
safe.

`skills.py` loads `SKILL.md` (or any `.md`) up to 100 files / 32 KB each. A tiny
frontmatter parser reads `name`, `description` and `keywords` without a YAML
dependency. The prompt lists names and descriptions; `read_skill` returns the
body (capped at 12,000 characters). Skills are untrusted text and cannot bypass
the policy gate.

## Google Workspace, WhatsApp and speech

`integrations/google/apps_script.py` POSTs JSON `{action, token?, ...}` to a
user-deployed Apps Script web app and normalizes `{ok, result}` responses. It
requires `https://`, applies the egress allowlist when configured and never
includes the deployment URL or token in an error. Workspace tools map one-to-one
to actions; sending, creating and appending are `EXECUTE`/`WRITE` and need
approval. `apps_script/workspace_bridge.gs` is the matching deployable script.

`send_whatsapp` validates 7-15 digits, applies egress, and opens
`https://wa.me/<digits>?text=...`. It reports that the chat was opened and
prefilled, never that a message was sent.

`voice/tts.py` prefers System.Speech through PowerShell on Windows, then `say`
or `espeak`. Speech runs in a background thread in the overlay and synchronously
in one-shot CLI mode; a missing engine returns `False` and never breaks a reply.

## Proactive monitor

`monitor.py` is deterministic and opt-in. A daemon thread samples the focused
window (`active_window_info`), skips titles in
`SCOUT_SCREENSHOT_BLOCKED_TITLES`, and optionally OCRs a temporary screenshot
that is deleted immediately after reading. Title matches score 9, screen-text
matches 8; alerts below `SCOUT_MONITOR_THRESHOLD` are ignored and repeats of the
same keyword/window are cooled down for five minutes. It calls no model and
uploads nothing. The terminal command prints alerts; the overlay forwards them
through a queued Qt signal to the tray notification.

## Tool contract

Every tool declares name, description, JSON-schema parameters, permission level,
handler, optional timeout and tags. The registry:

- rejects duplicate or malformed names;
- validates arguments against the schema subset **before** execution;
- asks the policy gate for authorization;
- runs the handler in a worker thread with a timeout;
- converts exceptions and timeouts into failed `ToolResult`s.

Validation is intentionally strict: unknown arguments are rejected, numeric
bounds and enums are enforced, and `true` is not accepted for an integer field.

### Approval policy

`PolicyEngine` is the central permission manager. It evaluates every call to
`AUTO`, `ASK` or a hard `DENY`:

- `SCOUT_DENIED_TOOLS` is checked first and blocks a tool even with full access;
- `SCOUT_AUTO_APPROVE_TOOLS` and session grants skip the prompt but are audited;
- `READ`/`LOW_RISK` are automatic; `WRITE`/`EXECUTE`/`HIGH_RISK` require an
  `Approver` unless full access is explicitly enabled;
- calls that delete, overwrite, run or send something (`is_risky` in
  `tools/base.py`) ask every time, even with full access or a session grant.

The interactive approvers are:

- the CLI renders a Rich panel with the tool, permission and exact arguments;
- the overlay shows a PyQt dialog on the GUI thread while the worker waits
  (`OverlayApprover`); a clear spoken yes or no also answers it, and each
  dialog has a Stop Scout button;
- without an interactive approver the call is denied, so piped/CI runs cannot
  approve themselves;
- `ALLOW_SESSION` remembers that tool for the rest of the session;
- `SCOUT_FULL_ACCESS` defaults to `false`; turning it on is an explicit opt-in.

The registry re-times execution after approval, so prompt deliberation is not
reported as tool latency. Exceptions inside an approver are treated as denial.

## Planning and verification

`update_plan` is a model-visible tool backed by `agent/plan.py`. It stores 1–8
steps with `pending`, `active`, `done`, `failed` or `skipped` status. The tool is
`READ` level because it only changes local task metadata. The agent emits the
full plan on `plan_updated` and includes it in `AgentResult.plan`.

Before accepting an answer while steps are still pending/active or failed, the
agent performs exactly one verification pass. It appends a user turn listing the
unfinished steps and asks the model to mark them done, fix them, or state the
blocker. This is a bounded consistency check, not a formal verifier; it cannot
prove an action happened beyond the tool result.

## Audit, egress and credentials

`security/audit.py` appends redacted JSON Lines to `settings.resolved_audit_file`
with size rotation. Records cover run start/finish/cancel, approval request,
decision, denial and tool result. Values longer than 400 characters are
truncated, lists/objects are bounded, and keys containing password/secret/token/
api-key/cookie/credential are replaced with `***`. `scout audit` reads the newest
records. Audit I/O failures never break a run.

`security/egress.py` is an optional host allowlist. `open_url` and `search_web`
call it before launching a browser; an empty `SCOUT_EGRESS_ALLOWLIST` preserves
the old behavior. Provider traffic is not routed through this policy.

`security/credentials.py` stores the provider key in Windows Credential Manager
(DPAPI, per-user) and reports failure on other platforms; `save_api_key` then
falls back to the per-user `.env` with best-effort permissions. `load_settings`
reads Credential Manager only when no key is present in env/.env.

## Privacy controls

- **Screenshots:** the tool checks the focused window title against
  `SCOUT_SCREENSHOT_BLOCKED_TITLES` and refuses the capture rather than trying to
  blur it. Old captures are pruned by age and count after each successful shot.
- **Wake audio:** `WakeWordListener` is local-only by default. Custom detectors
  still run; Google/Gemini recognition requires an explicit
  `SCOUT_WAKE_CLOUD_FALLBACK=true` opt-in. The Windows hotkey remains local.
- **Overlay streaming:** `AgentHooks.on_model_chunk` drives a queued Qt signal so
  the HUD shows text while the worker thread streams.

## Filesystem safety

Model-supplied paths are never used directly:

1. Expand `~` and resolve relative paths against the working directory.
2. `Path.resolve()` follows symlinks and collapses `..`.
3. The resolved path must be relative to one of the approved workspaces.
4. Read tools additionally enforce a text-extension allowlist, a byte cap and a
   NUL-byte binary check.

Search uses `os.walk(..., followlinks=False)`, skips heavy/hidden directories and
bounds depth and result count.

## Application safety

Applications are resolved from an explicit allowlist. Resolution order: absolute
allowlisted path, `PATH` lookup, then a small Windows fallback table. Launch uses
`os.startfile` on Windows and an argument-array `Popen` without a shell elsewhere.
Scout reports that the OS accepted the launch request; it does not claim to know
the window state.

The separate `launch_app` tool resolves any installed application from Start Menu
shortcuts (`.lnk`/`.url`), refuses ambiguous names with a candidate list, and runs
at `EXECUTE` level, so an arbitrary app launch always needs confirmation.

## Desktop control

Desktop tools live in `tools/desktop.py` and use `pyautogui`/`pygetwindow`, imported
lazily so a missing GUI dependency only disables those tools. Guardrails:

- coordinates are checked against the current screen size;
- key names are validated against `pyautogui.KEYBOARD_KEYS` before any press;
- typing is ASCII-only and capped at 2000 characters;
- window lookup prefers an exact title and refuses ambiguous matches;
- `pyautogui.FAILSAFE` stays enabled: moving the pointer to a screen corner aborts;
- screenshot files go to Scout's data directory, not user workspaces.

## Write, command and Git tools

`tools/editing.py` adds the mutating half of the filesystem. Every path goes
through `ensure_within_workspaces` (which resolves symlinks and `..`) before it
is touched, and `_refuse_sensitive` blocks `.env`, `.ssh`, `.git`, `.aws`,
private keys, Scout's own memory database and audit ledger. Writes are UTF-8,
line endings are preserved as supplied, content is capped at 2,000,000
characters, and `write_file` refuses to replace an existing file unless
`overwrite=true`. `edit_file` requires the old text to match verbatim and to be
unique unless `replace_all` is set, so an edit cannot silently hit the wrong
occurrence. `delete_path` is `HIGH_RISK`, refuses a workspace root, requires
`recursive=true` for a non-empty folder, caps the delete at 20,000 entries,
and moves to the Recycle Bin on Windows.

`tools/shell.py` is deliberately not a shell. `run_command` takes a program name
and an argument array and runs it with `shell=False`. The program must be on
PATH, contain no path separators, and appear in `SCOUT_SHELL_ALLOWED_COMMANDS`
(the built-in developer set when empty; `*` is an explicit allow-all). The
working directory must resolve inside a workspace, output is capped at 20,000
characters, and `_clean_env` removes `SCOUT_*` plus any variable whose name
contains KEY/TOKEN/SECRET/PASSWORD/PASSWD/CREDENTIAL before the child starts.
A completed run returns `exit_code` and `success`; a non-zero exit is data, not
a Scout failure, so the model can read stderr and recover.

`tools/dev.py` runs `git -C <repo>` with argument arrays for `git_status`,
`git_diff` and `git_log`. All three are `READ`, and an optional file path is
resolved relative to the repository and re-confined to it. Writing history
(commit, push) is left to `run_command`, where the policy gate applies.

## Web access and SSRF

`tools/web.py` is the only place Scout fetches arbitrary model-chosen URLs.
`security/net.py` validates the scheme (http/https), rejects embedded
credentials and non-80/443 ports, refuses localhost and metadata hostnames,
resolves the hostname, and requires every resolved address to be public. A
custom `HTTPRedirectHandler` re-runs the same check on every redirect, and the
final URL is checked again. Responses are capped at 2 MB.

`web_search` posts a query to DuckDuckGo's HTML endpoint, then parses result
anchors with the standard-library `HTMLParser` and decodes the `uddg=` redirect
parameter. `fetch_page` accepts only text-like content types and reduces HTML to
visible text (scripts, styles, forms and iframes are dropped). It reports an
empty page as an error rather than pretending it read something. Both apply
`SCOUT_EGRESS_ALLOWLIST` before and after the request. They do not execute
JavaScript; that is the boundary between reading a page and browser automation.

## Image generation

`tools/media.py` calls Gemini's image-capable model with the configured API key
(`SCOUT_IMAGE_MODEL`) and writes the returned bytes to `images/` under Scout's
data directory, never a workspace. The tool is `LOW_RISK`: it makes a cloud
request and creates one Scout-owned file, but does not modify user data. Errors
are redacted with `redact_secrets` before they reach the model.

## Screen perception

`perception.py` is the Windows-facing screen layer:

- `active_window_info()` returns the focused window title, process name, pid,
  rectangle and minimized state using `pygetwindow`, the Win32 foreground-window
  API and `psutil`.
- `capture_screen()` captures the primary screen with `pyautogui`, then paints
  black boxes over visible windows whose titles match
  `SCOUT_SCREENSHOT_BLOCKED_TITLES`. A sensitive focused window is refused by
  the tool instead of masked, because that is the user's active work.
- `crop_region()` validates and crops an explicit rectangle. `save_screenshot()`
  writes `shot-`, `region-` or `ocr-` PNGs; `prune_screenshots()` applies age and
  count retention.
- `ocr_image()` uses the installed Windows OCR engine through PowerShell (no
  extra Python dependency), upscaling small crops for better glyph recognition.
  It runs locally, returns at most 20,000 characters at the tool boundary, and
  reports missing language/engine errors instead of guessing.

Tools: `active_window` (READ), `screenshot` / `screenshot_region` (LOW_RISK) and
`read_screen_text` (LOW_RISK, OCR). UI automation still targets screen
coordinates; an accessibility-tree implementation is future work.

## Voice and overlay`voice/` records 16 kHz mono PCM with `sounddevice`, stops after a configurable
silence window, and wraps the audio in a WAV container. The transcript is
treated exactly like typed input and goes through the same agent and approval
path.

Transcription picks the best configured engine: the optional voice API first,
then Groq Whisper when `SCOUT_GROQ_API_KEY` is set (`SCOUT_STT_PROVIDER=auto`),
then the primary provider's audio input (Gemini). A failure falls through to the
next engine, so a Groq outage still listens through Gemini. The wake-word
fallback uses the same selected transcription provider. Final answers are
spoken through the voice API when configured, otherwise the OS engine speaks
them.

When `SCOUT_VOICE_API_URL` is set, `voice/provider.py` calls an OpenAI-compatible service:
`/audio/transcriptions` as multipart (`file`, `model`, `response_format`) and
`/audio/speech` as JSON (`input`, `voice`, `model`, `response_format=wav`). The
paths, models, voice and timeout are configurable, and the key travels only in
the `Authorization: Bearer` header. `voice/service.py` chooses the cloud first
and falls back to the Groq/Gemini/OS path if construction, the request, or
playback fails, so an outage degrades instead of silencing Scout. `voice/playback.py`
plays WAV bytes with `winsound` on Windows and `afplay`/`paplay`/`aplay`/
`ffplay` elsewhere. Errors are redacted before they reach a log or the model.

`desktop/overlay.py` is a frameless PyQt6 HUD and `desktop/character.py` is the
animated companion. The agent runs in a `QThread`, so the UI never blocks; click
the character to summon the assistant, drag to move, right-click for a typed
prompt or to quit. The overlay keeps a bounded conversation history. Its approval
path uses `OverlayApprover`, which bridges the worker thread to a queued PyQt
dialog. The overlay, tray and character expose Stop, all backed by
`EMERGENCY_STOP` (see `control.py`).

Token streaming is wired into the CLI (`cli/streaming.py`) when stdout is a TTY.
The overlay receives `on_model_chunk` through `AgentHooks` and forwards deltas
over a queued Qt signal, so the HUD updates while the QThread is running.

Background threads never touch widgets directly. Recording/transcription, the
agent model/tool hooks, error reporting, and text-to-speech all emit queued
signals (`sig_ui_state`, `sig_ui_error`, `sig_agent_request`, `sig_speech_done`)
that are delivered on the GUI thread. A transcribed request carries the Stop
epoch so a late delivery cannot start a run the user cancelled. When speech is
enabled, the HUD and character enter `speaking` while playback runs and only
then settle to `success`; the settle timer is stopped during speech so the
animation cannot be cut short. `start_voice` refuses to record while Scout is
speaking, which avoids transcribing his own voice.
Wake audio is local-only by default; cloud recognition requires an explicit
`SCOUT_WAKE_CLOUD_FALLBACK=true` opt-in.

## Logging and privacy

Logs are JSON lines in a rotating file (5 MB × 3). Records may carry `task_id`,
`tool`, `event`, `status`, `permission` and `duration_ms`. A filter replaces the
configured API key with `***redacted***` in messages and tracebacks. Logs never go
to stdout, so the CLI output stays clean. The separate audit ledger records
approvals and tool results even when diagnostic logging is quiet.

## Testing strategy

- Unit tests cover schema validation, permission decisions, path traversal and
  symlink escapes, allowlisting, timeouts and provider parsing.
- Agent tests use scripted fake providers (blocking and streaming) — no network.
- Event tests cover listener order, failure isolation and async queues; async
  agent tests cover streaming assembly, tool events, approval events, limits,
  cancellation and the synchronous facade. Control tests cover the global stop
  and the queued approval bridge.
- Phase 2 tests cover hard-deny precedence, auto-approved tools, audit redaction,
  plan verification, egress blocking, screenshot exclusion/retention and
  local-only wake audio. Phase 3 tests cover active-window metadata, region
  capture, privacy masks and OCR dispatch. Overlay tests cover chunk forwarding
  to the HUD.
- CLI tests use Typer's runner with the provider patched; the stream renderer is
  tested independently so non-TTY output stays stable.
- Overlay regressions cover the worker's tool-name reporting and the completion
  handler's history turns.
- Filesystem tests use `tmp_path` only; nothing touches user data.
- Symlink tests skip on systems where creating links is not permitted.
