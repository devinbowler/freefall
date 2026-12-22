# Freefall

Tap a key (or say "Hey Freefall"), say what you want, and watch your PC do it. Freefall
looks at the screen and works in view: its pointer glides to each button, field and link,
which is then pressed or filled in. A small bar at the bottom of the screen shows it is
there. (The project began as Voice Pilot, and its folders and
shortcut still carry that name.)

## The bar and the key

A small dark pill sits at the bottom centre of the screen your mouse is on. It is always
there, so nothing has to appear when you want it: the pill itself opens into the caption.

| Do this | What happens |
| --- | --- |
| Tap **Ctrl+Shift** (or your key), speak | The pill opens at once and listens. It stops by itself when you stop talking |
| Hold the key while you speak, let go | Listens exactly as long as you hold |
| Tap again while it listens | Ends listening now |
| Tap the key, then **type** instead of talking | The bar becomes a text box with what you type in it. **Enter** sends it, **Esc** puts it away |
| **Esc** | Cancels listening, or stops the assistant mid-task |

- **When you cannot talk, type.** After a tap the caption reads *Listening, or just
  type*. Start typing and the listening stops: your keys go to Freefall's box, not to
  the app you were in (the first ones are held back from it while the box comes to the
  front, so nothing lands in your document). Shortcuts and arrow keys are left alone,
  and it does not happen at all when the keyboard is in a password box, or once you
  have started speaking. Nothing typed is sent anywhere until you press Enter. The
  tray menu's *Type a command* opens the same box without the key.
- **Nothing is clipped.** The microphone is already open (Settings, Microphone, *Keep it
  ready*: Always), and the half second before your key press is kept, so a word begun as
  you press is whole.
- **It knows when you have finished.** A finished sentence ends after 0.8 s of quiet. A
  sentence left hanging ("...and could you draw like") gets three and a half seconds,
  because you are thinking, not done. In a room too noisy for quiet to be heard, it ends
  when your words have stopped changing.
- **How loud counts as speech** is measured against the room and your microphone, so a
  soft voice on a quiet microphone is heard and a noisy room is not mistaken for talking.
- The pill passes clicks through to whatever is under it, is left out of screenshots,
  follows the mouse to another screen, and steps aside for anything full-screen. It
  turns grey when muted and shows a green dot in conversation. Settings, General,
  **Show the bar** switches it off.
- Prefer no key at all? Settings, General, **Listening**: *Always, by name*, described next.

## Always listening

Choose *Always, by name* in Settings and you do not press anything:

- **Say its name, then the request**: "Hey Freefall, open Chrome and go to Gmail." A short
  tone and the word *Listening* show it heard you; it stops listening when you stop
  talking. The name can also come last: "Read me the latest email, Freefall."
- **Anything else is ignored.** Talk in the room, a call, a video: none of it is kept,
  shown, written to the log or sent anywhere. Speech is turned into text on this PC only to
  look for the name, in a few seconds of memory that is overwritten as it goes. "The market
  was in free fall" does not count either: the name has to be said the way you say a name
  to someone, at the start of a sentence or at the end of a request.
- **If it hears its name and what follows is not a request**, Claude says so and nothing
  happens.
- **Then just keep talking.** After an exchange it stays attentive for about a minute and
  a half (the tray icon turns green): "now make the title bigger", "send it to Sam" need
  no name. See *Conversation* below for how it tells you from the person at your desk.
- **The key mutes it.** Press **Ctrl+Shift** (or whatever you set) once and the microphone
  switches off; the tray icon turns grey. Press it again and it listens. The tray menu has
  the same switch, and it remembers the setting when restarted.
- **"Stop"** on its own stops a task under way, without the name. So does **Esc**.
- From across a room it hears a quieter voice, and it adapts to the room's background
  noise. A very noisy room or a faint voice will make it miss its name; come closer.
- Listening costs almost nothing while the room is quiet, and two to three processor
  cores' worth while people are talking near the microphone (the speech model reads what
  is said with two threads, which is what makes it quick to answer).
- Prefer a key? Settings, General, **Listening**: *While I hold a key* brings back
  hold-to-talk, described below.

## Conversation

You start it in the morning and talk to it through the day. Say its name once; after
that exchange it stays attentive for about ninety seconds, and each new exchange starts
the ninety seconds again.

- While it is attentive, what you say next does not need the name. Each thing said is
  first judged: *was that meant for Freefall?* A small, fast model (Claude Haiku 5.5)
  answers yes or no in about half a second, from the words and the last exchange. "Now
  make it bold" is for it; "did you see the game last night?" to the person who walked
  up is not, and nothing happens.
- Three things in a row that are not for it, and it goes back to waiting for its name.
  So does "thanks", "that's all" or "never mind", and so does muting.
- Its name always works, whatever the judge thinks.
- **What leaves the PC:** only while attentive, the *text* of what was just said goes to
  Anthropic for that yes-or-no (no audio, no screen). Talk judged not for it is not shown
  or written to the log. Outside the attentive window nothing is sent, as before. Each
  judgement costs about a two-hundredth of a cent.
- It will sometimes be wrong: act on something said to a colleague that sounds like a
  request to a computer, or let a follow-up pass. Claude gets a second look with the
  screen in view and drops what is plainly not for it; and before anything is sent to
  another person it still asks you.
- Needs an API key (the judge is an API call). Switch it off in Settings, General,
  **Conversation**; then the name is needed every time.

## Careful work: code, drawings, writing

Everyday requests go to a model set up for speed: lowest effort, told to hurry. That is
right for opening, clicking and filling in, and wrong for making something that has to
be good. So there are two engines:

| | Quick | Careful |
|---|---|---|
| For | getting somewhere: open, click, fill in, order, a short message | making something: code, a drawing or diagram, longer writing, analysis |
| Model (API key) | Opus 5.5, fast mode, low effort | code, writing, analysis: Fable 5.2, the most capable, high effort. Drawings: Opus 5.5, high effort, fast mode |
| Model (Claude plan) | Haiku 5.5, low effort | Opus 5.5, high effort |
| A step takes | about a second | ten seconds to a minute |
| A request costs | cents | tens of cents to a couple of dollars |

A request reaches the careful engine when its words plainly ask for that kind of work
("write a function that...", "draw a...", "write a cover letter", "fix the bug", "think
hard about..."); when the quick model, seeing the request and the screen, hands it over;
or when it follows within three minutes of careful work, in the same window, and is not
plain navigation ("now add a docstring" stays; "open Chrome" does not). Two things never
go there: anything you ask to be done fast or quickly, and anything done step by step on
screen, such as a game: the careful model takes ten seconds and more over every move. The caption says *Thinking
carefully* while it works.

The careful engine has two tools made for the job, and the quick one can use them too:

- **Pasting.** Code and long text are put in at once, exactly as written, instead of
  being typed (typing into an editor that indents and closes brackets by itself mangles
  code). The clipboard is borrowed for a moment and what you had on it is put back; the
  pasted text is kept out of the clipboard history.
- **Drawing strokes.** In a drawing or whiteboard app it draws like a pen: dozens of
  smooth strokes in one go, built up in passes (outlines, features, detail).

Measured with `tests\live_deep.py` on a made-up drawing app, "a detailed picture of a cat
sitting on a windowsill, with the moon outside":

| Careful engine | Whole drawing | Strokes | Cost | Result |
|---|---|---|---|---|
| Fable 5.2, high effort | 5 min 19 s | 177 | $1.78 | filled in with colour, the most finished |
| Fable 5.2, medium effort | 1 min 52 s | 116 | $0.68 | a clean line drawing |
| Opus 5.5, high effort, fast mode | 1 min 1 s | 183 | $1.02 | a line drawing with the most in it |

A drawing is mostly output (hundreds of strokes), which is what fast mode speeds up, so
drawings go to Opus 5.5 at high effort in fast mode: a fifth of the wait. Say "take your
time" (or "think hard") and a drawing goes to Fable 5.2 instead, for the slower, more
finished kind. Code, writing and analysis are mostly thinking, and stay with Fable 5.2.
That is what careful work costs; an everyday request is seconds and cents. Past two and
a half minutes the app tells the model how long you have been waiting, so it finishes
rather than polishes. If a key may not use Fable 5.2, careful work falls back to Opus 5.5 at
high effort. Switch it off in Settings, General, **Careful work**; then everything stays
on the quick model.

## Slow pages and bad connections

A slow connection used to make it give up: it waited three seconds for a page, showed
Claude whatever was there, and Claude replied "it is still loading". Now:

- **A page is used as soon as there is something of it to use**: a few buttons or fields,
  or a fair part of it drawn (a logo on an empty page does not count). Many sites never
  finish loading as far as the browser is concerned (adverts, trackers, live
  connections), so "finished" is not waited for. A first version did wait for it, and
  sat for thirty seconds, twice, on chess.com: that is gone.
- **What never stops moving is not waited for.** Before each look it waits for the window
  to hold still, 0.6 s at most, or 1.5 s when a page may have opened. Only the window in
  front counts, and a part of it that keeps changing (a banner, a video) is left out
  after a quarter of a second.
- **Nothing there yet is waited for.** When nothing of a page has arrived, or it has
  arrived blank, it waits (up to twelve seconds a step; the caption says *Waiting for
  the page*) and shows Claude the page the moment anything appears.
- **A page that stays blank is reloaded, once,** after five seconds. The browser's own
  "can't reach this page" is tried again after two and then six seconds.
- **Never after sending something.** A page reached by pressing a button or Enter in a
  form may have sent an order or a payment; that one is never reloaded. Only pages that
  were opened (an address, a link, an app) are.
- **Claude is told the same:** use what is on screen as soon as what it needs is
  there; wait only for what is not; "it is still loading" is not an answer.
- **Waiting for a reply.** When Claude waits (for an opponent's move, say), the wait
  ends as soon as the screen has changed and settled, not after a fixed time.
- **Smaller requests.** Every step sends every screenshot in the conversation again.
  A conversation is restarted from a list of the steps done once it holds ten, and
  after four when answers are slow to start, which is what a slow connection looks
  like.
- **The connection to Claude itself** is retried for a minute and a half (the caption
  says *Reconnecting*), where a five-second drop used to lose the request. If a reply
  is cut off after some of its steps were carried out, it carries on from what was done
  and the screen as it is, instead of asking you to say it all again.
- **A site's terms in the way** ("I agree") get a yes/no prompt, and the task carries
  on at your yes, where it used to stop and tell you about it.

`tests\test_slow.py` checks all of this in a real browser against a web server on this
PC that is slow on purpose.

## Memory

Measured on this PC: the speech model is about 680 MB of the app's memory, the rest
about 180 MB. Two settings in how the model's runtime is started cut what it holds
after use from 1140 MB to 760 MB and its processor time by a third, with no loss of
speed; another stops a maths library reserving 350 MB it never used.

Settings, General, **Memory** decides what happens to the speech model when idle:

| | What it does |
| --- | --- |
| **Automatic** | 16 GB or more: kept ready, unless Windows itself is running short. 8 GB: put away after ten quiet minutes. 6 GB or less: after two |
| **Always ready** | Never put away |
| **Lightest** | Put away after a minute |

Put away, the app holds about 180 MB. The model loads again when you press the key,
while you are speaking, so that one request is read about three seconds later than usual.
(Always listening by name needs the model all the time, so it is never put away then.)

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

## While you talk, and while it works

| Do this | What happens |
| --- | --- |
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

- **General**: how it listens (always, by name, or while you hold a key), the mute or talk
  key (press **Change**, then the new keys), **Conversation** (follow-ups without the
  name), **Careful work** (the most capable model for code, drawings and writing), start
  with Windows, sounds, and light or dark appearance (it follows Windows unless you
  choose).
- **Claude**: the connection only. Which model does the work is not a choice: for
  everyday requests it is the one that measured fastest on whole tasks (see
  `voicepilot\router.py` and `tests\live_task.py`): Opus 5.5 in fast mode, effort low,
  with an API key (it decides each step in about 0.5-1 s); Haiku 5.5, effort low, on a
  Claude plan, which cannot use fast mode. Fast mode costs twice Opus's normal price:
  roughly 10-30 cents for a spoken task. Careful work uses the most capable model
  instead (see above).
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
fields and links (read through Windows accessibility). Each has a short name of its own
(`e12`), and those in view their exact position. With an API key, each action starts as soon as Claude
has finished writing it, while it is still writing the next.

**Pressing and filling in, rather than clicking and typing.** With a control's short name
Claude can `press` it or `set_text` in it. The pointer still glides there so you can
follow, but the control itself is told to act, through Windows' accessibility interface:
a press cannot miss, a field takes its whole text at once and is read back, and Claude is
told what a box or field now says, so a whole form can be one decision. Where a control
cannot do that (some rich editors, drawings, games), it is clicked and typed into as
before. A password box is still refused, and checked again right before anything is put
in a field.

**Actions belong to the screen they were decided on.** Claude decides from a picture that
is a few seconds old. If another window has come to the front since, or the window has
moved, nothing more of that turn is done: Claude is shown the screen as it is now and goes
on from there. If the page has moved under a click (a banner slid in, a row was added), the
click goes to the button Claude meant, where it is now; if that button is gone and another
is in its place, nothing is clicked.

**Why it does not scroll around looking for things.** Each look at the screen is a round
trip to Claude, which is where the time goes. So Claude can click controls by name:
`click_named` finds each one anywhere in the window or web page, scrolls it into view and
clicks it with the pointer, and takes a whole list at once. "A bowl with romaine, brown
rice, chicken, tzatziki, corn, cucumber and broccoli" is one decision to open the item and
one to tick all seven and add it to the cart. `find` searches the whole page for a word
when Claude does not know what something is called. When a dialog is open on a page (an
item's options, a confirmation), only its controls are offered, as only they can be used.
This works in Chrome, Edge and most Windows apps; where an app exposes nothing, Claude
falls back to the screenshot and clicks by position as before.

**Why conversations are kept short.** Every step sends the whole conversation again, old
screenshots included, so a long one makes each decision slower and dearer. A new request
starts a fresh conversation once the current one holds more than a few screenshots,
carrying a short recap of what was asked and done; a very long task restarts its own from
a list of the steps so far.

## Files

- `data\voicepilot.log` is the log; `data\settings.json` holds your settings.
- `data\turns.jsonl` has a line for each decision Claude makes: how long the answer, the
  actions, the wait for the screen and the screenshot took, and what it cost. Nothing you
  said or typed is in it, and no window or button names.
- `data\crash.log` is the black box. If a library crashes the app, where every thread was
  is written there. The log itself records an orderly end ("process ending") and every
  yes/no prompt shown and answered. A log that just stops, with nothing in either file,
  means the process was ended from outside: for example by closing the program it was
  started from. (Started from another program's terminal, it belongs to that program
  and closes with it. Start it from the shortcut, or switch on Settings, General,
  **Start with Windows**.)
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
  - `test_wake.py`: always listening. Spoken phrases are made with Windows' own
    text-to-speech and fed in directly (nothing is played aloud, the room is not
    recorded): the name is heard, other talk is ignored and not logged, the key mutes.
  - `test_page.py`: clicking by name on a real page. Opens `tests\pages\menu.html` (a
    made-up food-ordering page) in a new Chrome or Edge window and works it with the real
    pointer for about ten seconds, then closes that window.
  - `test_semantic.py`: pressing and filling in every kind of control, on a made-up page in
    Chrome or Edge (`chrome` or `msedge` after the name) and in Calculator.
  - `test_stale.py`: the page or the windows change between the screenshot and the action,
    also in either browser.
  - `live_task.py`: the benchmark. Ten fixed tasks (Wikipedia, YouTube, a Gmail draft, an
    Outlook draft, a file, a Windows setting, a form, a food order, a set-up wizard,
    Calculator) done by the real Claude on this desktop, timed, and judged by what is
    really there afterwards. `--label NAME` names a run and `--compare` puts the runs side
    by side. It takes the mouse for about five minutes and costs $1.50 to $2.50 with your
    API key. The drafts are never sent, and are thrown away.
  - `live_order.py`: the same page as `test_page.py`, ordered from by the real Claude with your API key
    (about 10 to 20 cents). Prints how long it took and how many decisions it needed.
  - `test_slow.py`: waiting for slow pages, in a real browser, against a deliberately slow
    web server on this PC (`tests\pages\slow_server.py`). About a minute.
  - `test_canvas.py`: drawing and pasting on a real page. Opens `tests\pages\canvas.html`
    (a made-up sketching page with a code box) in a new browser window, draws four
    strokes and pastes a few lines with the real mouse and keyboard, and checks what the
    page received. Your clipboard is borrowed and given back.
  - `live_judge.py`: the judge of follow-ups, on 27 written examples, with your API key
    (a fraction of a cent).
  - `live_deep.py`: the careful engine with your API key, on a made-up drawing app that
    exists only in memory (nothing on the desktop moves). `draw` makes one picture and
    saves it to `data\live_draw.png` (about a dollar, a minute or more); `--engine` tries
    another model or effort and `--cap` stops at a spending limit; `handover` checks that
    the quick model passes the right requests on (about 20 cents).
  - `live_plan.py`: a real end-to-end check on your plan. Claude is shown a made-up picture
    instead of your screen and its clicks are only recorded. Uses a few requests' worth of
    plan usage.

## Licence

Apache License 2.0: see `LICENSE`. The way controls are pressed and filled in through
Windows accessibility, and the rule that an action belongs to the screen it was decided on,
come from [NVIDIA NOCA](https://github.com/NVIDIA/NOCA) (also Apache 2.0); `NOTICE` says
exactly what was taken and how it was changed.
