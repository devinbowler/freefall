# Voice Pilot

Hold a key, say what you want, and watch your PC do it. Voice Pilot looks at the screen and
works the way a person would: its pointer glides to each button, field and link and clicks
it, and the text appears as it types. It lives in the system tray.

## Download (no setup)

1. Go to the [latest release](https://github.com/devinbowler/freefall/releases/latest) and
   download **VoicePilot-windows.zip** (Windows 10 or 11, 64-bit).
2. Unzip it anywhere and open **Voice Pilot.exe** in the `Voice Pilot` folder. Windows may
   say it protected your PC, because the app is not signed: choose **More info**, then
   **Run anyway**.
3. Settings opens on the **Claude** page: paste your Anthropic API key (create one at
   <https://platform.claude.com/keys/api-keys>), press **Test**, then **Save**.
4. The first start downloads the speech model (about 460 MB) into
   `%LOCALAPPDATA%\Voice Pilot`; after that, hold **Ctrl+Shift+Space** and talk.

The download works with an API key only; signing in with a Claude plan needs the version
run from source (below). To check an install without opening anything, run
`"Voice Pilot.exe" --selftest` and read `%LOCALAPPDATA%\Voice Pilot\data\voicepilot.log`.

## Run from source

Python 3.15 on Windows: `python -m venv .venv`, then
`.venv\Scripts\pip install -r requirements.txt`, then start `Start Voice Pilot.bat`.
To build the download yourself: `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`
(writes `release\VoicePilot-windows.zip`).

## Start it

Double-click **Voice Pilot** (the shortcut in this folder) or `Start Voice Pilot.bat`.
You can copy the shortcut to the desktop or pin it to the taskbar.

## One-time setup: sign in to Claude

Voice Pilot runs on your Claude subscription. There is no API key to create or paste.

1. If you are not signed in, Settings opens by itself on the **Claude** page.
2. Press **Sign in**. A small window opens and your browser asks you to approve.
3. When the page says you are done, Settings shows **Signed in · Claude … plan**.

Things worth knowing:

- The sign-in is the Claude Code one, kept in your `.claude` folder. Voice Pilot never sees
  your password. Signing in here also signs in the `claude` command on this PC, if you use it.
- Use counts against your plan's usage limits, the same pool as your other Claude use. Each
  step sends a screenshot, so a long task uses more than a chat message. Sonnet and Haiku
  (Settings → Claude → Model) go further than Opus.
- If your organisation limits how long a sign-in lasts, Voice Pilot will say "Your Claude
  sign-in needs renewing" and reopen Settings. Press **Sign in** again.
- Anthropic's terms allow a subscription sign-in for your own, individual use of Claude Code
  and its Agent SDK, which is what this is. Do not pass this app to other people to run on
  your sign-in, and do not sign in for someone else.

### Using an API key instead

Settings → Claude → **API key**. Create a key at <https://platform.claude.com/keys/api-keys>,
paste it, press **Test**, then **Save**. API use is billed by Anthropic separately from a
subscription (roughly 3 to 5 cents for a simple command with the default model). The key is
stored in Windows Credential Manager, not in a file. Fast mode is only available this way.

## Using it

| Do this | What happens |
| --- | --- |
| Hold **Ctrl+Shift+Space**, speak, let go | It listens while you hold, then acts |
| Tap **Ctrl+Shift+Space** once | Hands-free: it listens until you stop talking |
| **Esc** | Cancels listening, or stops the assistant mid-task |
| Move the mouse while it works | Stops it (can be turned off in Settings) |
| Speak again while it works | Stops the current task and takes the new one |

**It acts while you are still talking.** It reads what you have said every fifth of a
second (only the part not settled yet, so this stays quick however long you talk).

- **Apps and websites open the instant you name them**, without waiting for Claude: "open
  up **Edge**" brings Edge up about half a second after you say "Edge"; "go to **YouTube**"
  opens it in a new tab of that browser, typed into the address bar. Only exact names count:
  installed apps by their own or everyday names (Chrome, Edge, Word, Spotify, Claude, ...)
  and well-known sites (YouTube, Gmail, Reddit, ...). Everyday words that are also app names
  ("settings", "calendar", "mail", "photos") are left to Claude, which knows whether you
  mean the app or a page.
- **Everything else goes to Claude as soon as it is said**, told what has already been
  opened so it does not do it again. What you say next reaches it while it works; if it has
  already finished, the rest runs straight after.
- **While you are still talking it does only what will not change**: open the app, a new
  message, the recipient. The text you are dictating is typed once you finish, in one go.
- **Corrections take over at once.** "No", "sorry", "wait", "I meant", "actually", "stop":
  whatever is under way stops, what you name instead opens straight away ("go to Claude
  Code ... no, sorry, the desktop app" opens the Claude app), and Claude starts again on the
  corrected request. "Stop" on its own just stops. Once it has started, Windows is told your talk keys are up even though you are still
holding them, so its clicks and typing are not turned into Ctrl+Shift shortcuts; letting go
still ends listening as usual. `tests\live_speech.py` replays a recorded sentence through
the app and reports exactly when the request went off.

A small caption at the bottom of the screen shows what it heard and what it is doing.
While it works, an orange **Voice Pilot** tag follows the mouse pointer and pulses on each
click, so you can tell its hand from yours.

It does everything inside the app, in view. For "email Sam about Friday" it clicks Compose,
clicks the To field and types, then the Subject, then the body. For "go to Gmail" it clicks
the browser's address bar and types the address. It does not use links that open a draft or
form already filled in.
Follow-ups work: "open Gmail", then "draft a message to Sam about Friday".
After about five minutes of silence it starts a fresh conversation.

Right-click the tray icon for: Type a command, Stop, New conversation, Settings, the log,
how much you have used it since launch, and Quit.

## Settings

Click the tray icon. Four pages:

- **General**: the talk key (press **Change**, then the new keys), start with Windows,
  sounds, and light or dark appearance (it follows Windows unless you choose).
- **Claude**: the connection only. Which model does the work is not a choice: it is the
  one that measured fastest on whole tasks (see `voicepilot\router.py` and
  `tests\live_task.py`): Opus 5.5 in fast mode, effort low, with an API key (it decides
  each step in about 0.5-1 s); Haiku 5.5, effort low, on a Claude plan, which cannot use
  fast mode. Fast mode costs twice Opus's normal price: roughly 10-30 cents for a spoken
  task.
- **Microphone**: which one, and how long it stays ready.
- **Safety**: stop when you move the mouse, whether a screenshot goes with each request,
  whether to show Voice Pilot's pointer tag, and the pointer speed (Relaxed, Normal, Fast).
  Fast moves and types almost instantly; Relaxed is easiest to follow.

## What it asks before doing

- It asks only before **sending**: clicking Send, Post, Publish or Submit, pressing
  Ctrl+Enter, or pressing Enter in a chat app or chatbot (Claude, ChatGPT, Slack, Teams, ...).
  It shows a yes/no prompt (press Y or N). Everything else, including deleting, buying and
  changing settings, it now does without asking, so watch it on anything that matters.
- It does not stop to ask clarifying questions; it makes its best guess and acts.
- Ask for a file ("open the annual report") and it searches the Windows Search index and
  your drives by name, then opens the match directly.
- It will not type into a password box. Sign in yourself.
- It cannot control windows that run as administrator.

This is a backstop, not a guarantee: it drives your real desktop, so watch it on anything
that matters and press Esc if it goes the wrong way.

## How it works

Speech is turned into text on this PC; the recording never leaves it. With the plan
connection, Voice Pilot starts the copy of Claude Code that ships inside Anthropic's Agent
SDK and gives it only Voice Pilot's own tools (look at the screen, move the pointer, click,
type, open or switch to an app, find and open your files). It gets none of Claude Code's usual tools (no shell, no file access) and none of
your plugins or connectors, and it keeps no transcript on disk. Rules your organisation
manages for Claude Code still apply.

Each step, Claude gets a 1280-pixel screenshot plus a list of the active window's buttons,
fields and links with their exact positions (read through Windows accessibility), so it
clicks precise points instead of estimating from the picture. With an API key, each action
starts as soon as Claude has finished writing it, while it is still writing the next.

## Files

- `data\voicepilot.log` is the log; `data\settings.json` holds your settings.
- `models\` holds the speech model (about 630 MB on disk).
- `.venv\` holds the Python packages, including the Agent SDK and its Claude Code (about
  320 MB).
- `voicepilot\theme.py` holds every colour, in one light and one dark palette. Change them
  there, then run `.venv\Scripts\python.exe tests\render_ui.py` to see every window as
  pictures in `data\preview\`.
- `tests\` are the checks, each run as `.venv\Scripts\python.exe tests\<name>.py`:
  - `test_agent.py`, `test_plan.py`: the two connections, with a stand-in for Claude.
  - `test_ui.py`, `test_input.py`, `test_apps.py`: the windows, the keyboard and mouse, and
    opening apps. These show windows and move the mouse for a few seconds. Quit Voice
    Pilot first: its talk key would catch the keys these tests press.
  - `test_live.py`: starting early and picking a model. `test_files.py`: file search and
    the send-only prompts.
  - `live_plan.py`: a real end-to-end check on your plan. Claude is shown a made-up picture
    instead of your screen and its clicks are only recorded. Uses a few requests' worth of
    plan usage.
