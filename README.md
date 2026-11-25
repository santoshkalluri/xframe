# xframe

Run `xframe` in a project directory. It opens a full-screen workspace for the
Claude Code and Codex CLIs you already have installed. Four zones, top to
bottom: the tab bar, the chat, the input, and a two-line footer.

Each agent has its own chat pane, kept alive in the window: its own chat, scroll
position, running reply, draft and waiting messages. Switching only shows the other
pane, exactly as you left it; nothing is redrawn or replayed. The tab bar on the
first row has one tab per agent, Codex on the left and Claude Code on the right: a
state glyph (● ready, a spinner with the seconds while replying, ✓ "new reply" for a
reply that finished while you were elsewhere, ! with the state word when the agent
cannot be used), the name, "model · effort", and "+N" for waiting messages. The
shown tab is bold in its agent's colour over a heavy rule. Each agent has its own
colour (Codex cyan, Claude Code orange; declared on the adapter, checked for
contrast on your terminal's colours): its tab, a thin bar down the left of each of
its replies, its name in the reply footer and the usage line, and the input's
marker. Your own messages stay neutral. On a narrow screen the tabs drop the model
and seconds, then shorten the names. With `NO_COLOR` there are no colours (the
bar stays plain); ASCII mode draws `=` and `-` rules and a `|` bar.

The transcript starts with the wordmark and an overview of the workspace:
the path, each agent with its detected version (or "not installed"), task
counts and recent tasks, and recent conversations here. Empty sections are
left out. The overview scrolls away as you talk; it is never printed again.

## Talking to an agent

Type and press Enter. This is **interactive** mode: the reply streams into the
transcript as Markdown. Tool calls are single rows: name, a short summary of
the arguments, and a mark (spinner while running, a check when done, a red
mark and the first output lines when it failed). Each turn ends with a dim
line: agent, duration, tools, and tokens when the CLI reports them. A dollar
cost is shown only when the CLI's own login status says the account pays per
token (an API key); on a subscription it would be a made-up number, so it is
left out.

The first message goes to the agent you used last, or the first one
installed. **Native** mode (ctrl+t, `/native`, `/open`) hands the terminal to the
real CLI on the same session; exit it (`/exit` there) to come back.

The footer has two lines. The first: the chat's title (or "new chat") · task ·
state, and on the right only the keys that matter now (the agent and its model are
on the tab bar). The
second: plan usage of every agent, each with its name (see Plan usage). The model
is the one the next turn really uses, in plain words ("fable · high effort"): your
choice when you set one; for Codex, a resumed chat's own model, else its config;
for Claude, `ANTHROPIC_MODEL`, else your own Claude settings ("model",
"effortLevel", read only); in a folder whose config you approved, the model that
folder's config sets. Where it comes from is shown in `/help`, not on the main
screens. When it is not known, nothing is shown. A model only seen in earlier
turns is history (turn footers), never shown as the next turn's. While a turn
runs, its pane, tab and history belong to that turn's agent. On a narrow terminal whole items drop out; words
are never cut.

Where the checks run, and what they mean: everything XFRAME starts on its own
(the `--version`/`--help` probes, `claude auth status`, Codex's app server for
`account/read`, `model/list`, `config/read` and usage) runs in XFRAME's own
private, empty folder (`~/.local/state/xframe/neutral`, or `/` if that would lie
inside the folder in use), never in the folder you opened. A folder's config can
change what the agent says about the login: measured with Claude 2.1.331, `claude
auth status` started inside a folder whose `.claude/settings.json` sets
`apiKeyHelper` answers "api_key_helper". So the login, plan and usage shown are
always your own setup. Only after you approved a folder's config does XFRAME
read what it changes for turns there (as text for Claude's settings, through
`config/read` with that folder for Codex), and it shows it with the file it
comes from: "turns here log in with apiKeyHelper from this folder's
.claude/settings.json, not yours", and the folder's model. Usage windows are
then hidden for that agent (they describe your plan, not that login).

The state of each agent comes from what it says at every launch, checked in
the background, each agent on its own (a slow one holds up nobody, and no
check ever runs on the screen's own loop): checking · not installed · cannot
start (with the first useful line of its error) · did not answer (a probe
that took longer than 8 s) · not logged in (`claude auth status`, Codex
`account/read`) · login unknown (that check failed; the reason is shown, a
turn may still be tried) · login failed (the last turn was refused for its key;
until a turn succeeds) · limit reached (with the reset time) · ready, or "in use
in another window" for a conversation another window is running. A broken agent
shows no model or usage, and usage windows are not shown for a key that pays per
token. An agent that did not answer or could not start is checked again when you
next send (at most every 30 s), with the true reason. The status line shows the
model the next turn will really use (your choice once you make one). The
dot on the welcome line is green only when the agent is ready. An agent is
checked again after you come back from its own terminal (you may have logged
in or out there) and after a turn that failed; while that runs it shows
"checking", never the last answer. A message sent while an agent is still being
checked waits for that check. A message to an
agent that is not logged in is not sent; ctrl+t opens its terminal to log in.

Only an exact command is a command. A message that starts with a path
(`/etc/hosts has a weird line`) is sent as a message. A near-miss of a command
(`/modle`, `/exti`) asks "did you mean /model?" with running it as the default,
so it is never sent to the agent by a second Enter. Any other unknown `/word`
stays in the input with a hint, and Enter again sends it. Slash commands that
live in an agent's own terminal (`/login`, `/mcp`, `/doctor` …) get a ctrl+t
hint and stay in the input. XFRAME never clears text it did not act on.

### Keys

    enter          send; while this pane's reply runs, the message waits its turn (see Waiting messages)
    ctrl+j         new line (also alt+enter, or \ then enter)
    up / down      previous / next input (kept per workspace)
    /              command list: type to filter, up/down, enter runs, tab completes
    esc            close a list; take back the newest waiting message; else interrupt the reply
    tab            the other agent's pane (a tap; it switches a quarter second later)
    tab + left     open Codex's own program on the Codex pane's chat (what ctrl+t does there)
    tab + right    open Claude Code's own program on the Claude Code pane's chat
    tab + up/down  the previous / next model of the pane Tab was pressed on (also the wheel);
                   from the next message, also while a reply runs
    ctrl+t         native: open this conversation in the agent's own terminal
    pgup / pgdn    scroll; the transcript follows new output unless you scrolled up
    ctrl+c         interrupt, else clear the input, else twice to exit
    ctrl+d         exit when the input is empty

A terminal cannot see a key held down or let go, so Tab works as a switch mode:
Tab turns it on (the tab bar lights up with "← Codex program   → Claude Code
program   ↑↓ model"); an arrow within a quarter second acts at once and no pane
switch happens; with no arrow, the pane switches. The mode stays on about a second
after the last key, so "Tab, Up, Up" works in one go; further Tabs while it is on
(a held Tab's key repeat) are ignored; Esc, Enter or any other key ends it, and that
key is handled as usual.

Switching panes is allowed any time, also while replies run: a reply keeps
streaming into its own pane, and two agents may reply at the same time. Esc and
waiting messages act on the pane you see. `/exit`, ctrl+c and ctrl+d say once which
agents are replying and how many messages still wait; the same key again within a
few seconds stops them and leaves. `/model` and `/effort` work during a reply (for
the next message). `/new`, `/sessions`, `/native`, `/trust` and opening a task are
refused with one line while that pane's reply runs. `/sessions` opens a chat in its
own agent's pane.

### Waiting messages

While a pane's reply runs, Enter adds your message to that pane's queue: nothing is
cut off or replaced (at most 20; one line says so when full). The waiting messages
are listed right above the input, oldest first ("1 waiting  …"; more than four: the
first three, then "+N more waiting"). When the reply ends cleanly the oldest one is
sent by itself, and so on. Esc takes back the newest waiting one (into the input if
it is empty); with none waiting, Esc interrupts. A reply that fails, is interrupted
or needs the trust question leaves the queue paused: "N messages waiting · enter
sends the next · esc takes them back". Queues are per pane: a message typed in the
Codex pane only ever goes to Codex. Waiting messages are not stored before they are
sent: a crash loses them.
    //text         send a message that starts with /

### Commands

    /new                start a new chat: the chat area is cleared and headed "New chat with …";
                        the previous chat is in /sessions
    /sessions           open a saved chat (also /resume): a clean area headed "Chat: <title> ·
                        agent · last used …", then its history. A list with nothing in it does
                        not open; one line says what to do
    tab (no list open)  the other agent's pane, as you left it (see Keys); in the command
                        list Tab still completes
    /claude, /codex     show that agent's pane: one command per registered agent, built from the
                        adapter registry; the palette shows each with its state ("switch to Codex ·
                        ready"); an agent that is not installed, not logged in or cannot start is
                        not switched to, and the reason is said. An adapter whose id would clash
                        with a command (an agent called "help" or "new") gets "-agent" added
                        (/help-agent). /agents and /agent are gone; typed, they name these.
    /model              which model the agent uses (also /models): "Default · fable", then the
                        models the agent offers; "current" marks the one in use
    /effort             how much effort the agent puts in; "Default" first
    /tasks              job cards: a named job, the chat for it, notes, done or not. The list
                        starts with "+ new task" (one line); a task opens its card: open in the
                        agent (a new chat that sends the task text as the first message, or back
                        to its chat), add a note, finish with a review line, assign. "/task some
                        text" still creates one directly but is not listed
    /benchmark          start or reopen a benchmark trial
    /native             open the agent's own terminal (also /open)
    /usage              plan usage per agent: the same bars, reset time, when it was seen, plan,
                        and whether it came from the agent's replies or from the agent itself
    /trust              show what this folder would load, then trust it for chats or not
    /help               keys, commands, each agent's state and how its turns run
    /exit               leave

Lists open directly above the input. The input is the filter; arrows or the
mouse wheel move, Enter or a click picks, Esc closes. With any list open, typing
a command ("/" first) turns it into the command list with that text, and Enter
runs what the input says, also when the keys arrive all at once (over SSH). In
the two one-line prompts ("+ new task", a task's review line) a leading "/" is
plain text, and their hint says so.

## Plan usage

The second footer line always shows every agent's weekly (and, when reported,
5-hour) plan usage, each with its name:

    Claude Code  week ▰▰▰▱▱▱▱▱▱▱ 34% used · resets Mon 20:00     Codex  week ▰▰▱▱▱▱▱▱▱▱ 19% used · resets Wed 05:35

When space is short the reset times go first, then the bars, leaving "Claude
Code week 34% · Codex week 19%". `/usage` shows the same bars with the plan,
when it was seen and where it came from. Amber from 80%, red from 95% or when the CLI says the
limit is reached. The bar is honest at the edges: 0% fills nothing, any use
above 0 fills at least one cell, and it is full only at 100% or a reached limit.
No reading yet: an empty bar and "no reading yet" (`/usage` says why: Claude
reports it only after its first turn); a limit: a full bar, "limit reached" and
the reset time. Without fancy glyphs or with `NO_COLOR` a bar is "[##--------]",
and the words carry the meaning. Numbers come only from what the CLIs report, never
estimated:

- Claude Code: the `rate_limit_event` lines of its stream (`utilization` is a
  0–1 fraction per the CLI's own schema). Known only after a turn; until then
  its row says so.
- Codex: `account/rateLimits/read` of `codex app-server` (its documented
  protocol), read at start and after each Codex turn, without spending a turn.

A reading from before its window reset says nothing about now: it is shown as
"reset, no reading since" with an empty bar (in `/usage` with the old number
marked as before the reset), never as the current percent, never as a limit, and a reset time in
the past is never shown as one to come.

No credential files, private web endpoints or interactive screens are read.
When a turn fails because a limit is reached, the error line names the window
and the reset time from the event.

## How turns run

    claude -p --verbose --output-format stream-json --include-partial-messages [--model M] [--effort E] (--session-id|--resume) ID -- PROMPT
    codex app-server   (JSON-RPC: thread/resume, turn/start with model and effort, streamed item/agentMessage/delta)
    codex exec resume --json [--model M] [-c model_reasoning_effort=E] ID -- PROMPT   (only if the app server cannot run the turn)

`--model` and effort are passed only when you set them; the native terminal
gets the same (`claude --model M --effort E`, `codex resume -m M -c
model_reasoning_effort=E`). Whether a Claude session is new or resumed comes
from Claude's own session record (`<config>/projects/…/ID.jsonl`, read only),
for interactive turns and native alike; if Claude still says the id is
missing or in use, XFRAME switches once and retries. Codex replies stream
through `codex app-server`; when it cannot run a turn, XFRAME says so in that
turn and uses `codex exec`, and `/help` shows which path the last turn took.
The state word follows real events: starting (nothing heard yet), working,
writing (text is streaming), or the running tool's name.

A native visit that sent nothing (Claude or Codex wrote nothing to their
session record) is logged as "opened … nothing was sent", and a brand-new
conversation that never got a message is not kept in `/sessions`. If the
native program fails at once, its last error lines are shown after the
screen comes back.

## Trust

An interactive turn runs the agent without its own prompts, so whatever agent
config the folder carries is loaded without asking. XFRAME therefore asks one
question: does the folder the agent will really run in (the conversation's own
folder, or a task's, not just the window's) carry agent config you have not
approved?

What a folder carries is found by the name of its container, not from a list of
known files: any `.claude/`, `.codex/` or `.agents/` folder (unknown files in
them count), `.mcp.json`, instruction files (`CLAUDE.md`, `CLAUDE.local.md`,
`AGENTS.md`, `AGENTS.override.md`) and the files they import with `@path`.
They are looked for in the folder and in EVERY folder above it up to `/`, and,
reached through git, in the main checkout of a worktree (`.git` file, gitdir,
commondir) and the superproject of a submodule, with the folders above those,
for both agents. Listing more than an agent loads only costs a question;
listing less is a hole. What the real agents load was measured
(`tools/reality_check.py`; `--levels` spends no tokens: Claude logged out still
reports what it loaded, Codex answers `hooks/list`, `skills/list`,
`config/read`; claude 2.1.331, codex 0.167.0):

| carried config, where it sits | Claude loads it | Codex loads it |
| --- | --- | --- |
| `.claude/settings.json` hooks | the start folder only | no |
| `.claude/commands`, `agents`, `skills` | the start folder and its parents up to the git root; in no repository: every parent (seen 3 levels up); in a worktree: also the main checkout; in a submodule: not the superproject | no |
| `.mcp.json` | every folder up to `/`, also above a submodule | no |
| `CLAUDE.md`, `CLAUDE.local.md`, `.claude/CLAUDE.md`, `@imports` | every folder up to `/` | no |
| `AGENTS.md` / `AGENTS.override.md` | no | from the git root down to the start folder |
| `.codex/config.toml` (MCP), `.codex/hooks.json`, `.codex/skills`, `.agents/skills` | no | from the git root down to the start folder; not from parents of a folder in no repository, not from a worktree's main checkout, not from a superproject |

The home folder itself and the agents' own config folders are your own setup,
not carried by a project.

- No carried config: no question (an empty folder never asks). One exception:
  Codex writes its own trust record when a new conversation starts in a git
  repository and your `sandbox_mode` allows writes (measured: app-server
  `thread/start` and `codex exec`; not on resume, not in a plain folder), so that
  still needs your yes first, and `/trust` says so. What it writes
  (`tools/reality_check.py --codex-trust`) is the repository's root from any
  subfolder, the MAIN checkout from a worktree, and the start folder itself in a
  submodule: the sentence names that folder and says when it makes the whole
  repository trusted for your own Codex. When nothing is carried, the question says
  so: the only reason to ask is that record.
- Carried config: a turn needs approval, either your yes in `/trust`, or the
  agent's own record (Claude's `hasTrustDialogAccepted`, Codex's
  `trust_level = "trusted"`, read only, never written by XFRAME) for exactly
  every folder that carries it. A record for a parent or a git root never
  approves config that sits in a folder below it: a home folder that is a git
  repository and trusted does not approve `~/Downloads/some-repo/.claude/`.

A yes is bound to the content of everything that can run commands or change
permissions (settings, hooks, MCP config, plugin config, skills, commands,
agents, anything unknown in a container), complete, through symlinks; the
screen shows where a symlink points. A change there asks again and shows what
it is now. Config too large to check (over 20,000 files, 256 MB or 5 s to hash)
cannot be bound: the screen says why (for example "more than 20,000 files and
folders") and what you can do (move what is not agent config out, or accept it
in the agent's own terminal if that records every folder listed), and a yes
counts for one turn. After that full screen once, the question before each
message is one short line. Instruction
text is listed but not bound: once a project is trusted any file in it can carry
text to the agent, so asking again when you edit a CLAUDE.md protects nothing.
The yes stores what the screen showed (taken when the screen was built), and it
is compared with the folder at the moment you say yes: if anything that can run
commands changed while you were reading, nothing is recorded, XFRAME says so at
once and shows what it is now. The check runs again right before the agent
starts. The folder must also still be the same folder (not one replaced under
its name).

Reading a folder never freezes the screen or hangs: it runs in a thread (sends,
ctrl+t, `/trust`, status), the status line says "checking this folder's agent
config" when it takes more than a moment, and Esc stops a send at once. A
symlinked folder is followed once (a link loop ends), folders count toward the
20,000 limit, only regular files are ever opened (a FIFO or device named like
config is listed as what it is, never opened for reading), and a file that
cannot be read is named on the screen and becomes a change once it can be. Files
that did not change are not read again (a file changed in the last 2 s always
is). Past 100 file names in one item the screen counts the rest; their content
is still bound by the yes. Commands are never folded.

A refused message stays in the input and the question opens right away (no is
the default); after yes, Enter sends the message. ctrl+c clears the whole input.
The screen lists, per agent, every key each settings or config file sets, with
its value: what runs commands first (hooks, helpers, MCP commands, environment
overrides, each command in full), then permission and sandbox settings, then the
rest. A key XFRAME does not know is shown as able to run commands. Only lists of
file names inside skill, command and agent folders are counted instead of listed
(their content is still bound). ctrl+t
(the agent's own terminal) is allowed without your yes only where the agent will
really ask itself by its own rules; where it would not (Claude lets a trusted
parent such as `/tmp` or your home cover every folder below it) it needs the
same yes. Line mode asks the same question. Nothing is trusted automatically.

Esc stops a turn: the agent's whole process group gets SIGTERM, then SIGKILL
after 1.5 s; the session lock is released; the next message continues the
same session. Esc right after Enter says truthfully what happened: before the
message was handed over (Codex: between each app-server step, before
`turn/start`; Claude: before its stdin is written), or when the agent never
wrote it into its own session record, it says "Stopped before … had your
message: nothing was sent" and puts the message back in the input; once the
agent has it, it says "It reached … before the stop: … has your message" and
does not put it back. Esc while a new conversation is being created stops it
before any message is sent. Claude and Codex both keep none of a reply
that was streaming when it was stopped (measured: their session records keep
the question, not the partial answer), so the footer says the partial reply
above was not kept. If XFRAME gets SIGTERM or SIGHUP, or you leave during a
turn, the turn's process group gets SIGTERM and, before XFRAME exits, SIGKILL
for whatever is left after 1.5 s; the terminal is restored. When the terminal
itself goes away (closed window, killed tmux session: SIGHUP, then every read
fails), XFRAME has 4 s to leave by itself; then it sends SIGKILL to the agent's
process group and ends. If XFRAME is killed with SIGKILL, the agent gets SIGKILL too
(Linux parent-death signal), but processes the agent started itself may keep
running, and the terminal is left as it was (run `reset`).

XFRAME adds no permission or sandbox setting of its own: no approval policy
or sandbox is sent to Codex (your Codex config applies), and Claude gets no
permission flag. Interactive turns cannot ask you for permission: a Claude tool
that needs it is marked denied; when Codex asks for an approval, XFRAME declines
it, the turn goes on without it, and one line says what was asked, that nothing
is left waiting, and that in Codex's own terminal (ctrl+t) you can ask again and
Codex asks you itself. `codex exec` refuses
folders that are neither trusted nor a git repository; XFRAME says so and does
not pass `--skip-git-repo-check` for you.

Prompts are sent on stdin (`claude -p`, `codex exec ... -`) or inside the app
server's own message, never on the command line: no size limit from the
argument list, and other users cannot read them with `ps`. A message that never
reached the agent (refused, stopped before it started, or failing inside XFRAME)
goes back into the input.

Nothing from outside reaches the terminal as a control sequence. Every
character drawn passes one place (`ui/safe_output.py`, the last step before the
screen is written) that removes C0/C1 control characters, DEL and bidirectional
overrides and drops hyperlinks; text is also cleaned where it arrives (agent
output, streamed as one stream so a sequence split between two chunks is
removed whole), where it is stored (the database holds no control bytes; a
folder path that contains them is stored in a reversible encoded form) and
where it is read back. Line mode and the exit printout write through the same
cleaner. Nothing is read as markup.

## What is stored

SQLite (`database/state.db`, or `--db PATH`):

- `agent_sessions`: native session id, agent, directory, title, task link, last exit.
- `turns` and `turn_events`: every interactive turn as an event log (user text,
  final reply text, tool start/end with status and output, notices, errors,
  model and usage as reported, exit), with how it ended: completed, failed,
  interrupted, or crashed (no result from the agent). Resuming a conversation
  replays its last 40 turns from this log. Turns typed in the native terminal
  are not captured; a dim line marks where they happened.
- `tasks` and `task_events`: objectives, agent, state, timeline.
- `usage`: the latest reported usage per agent and window, with when it was
  seen (each observation is also in the turn's event log).
- `runs`: benchmark trials. `settings`: last agent, model and effort per agent,
  probe cache. `input_history`.

The database, its `-wal`/`-shm` files and the `database/` folder are created
for your user only (0600/0700); an existing database loses group and other
permissions when XFRAME opens it (nothing is added: a read-only file stays
read-only). The database uses WAL mode so another process writing never
blocks reads. History writes never stop a turn: if the disk is full or the
database is locked, the turn goes on and one warning says history is not being
saved. Starting a conversation while another process holds the database
retries for a few seconds, then says so and keeps your message in the input.
A read-only or locked database is refused at start with a plain message (the
check is a real write, rolled back, so a WAL database with read-only files is
caught too); use `--db PATH` for another file.

Sessions are guarded by a per-user lock (`~/.local/state/xframe`, or
`XFRAME_STATE_DIR`) and a lock next to the database; a second window on the
same session is refused, interactive or native. Interactive turns do not
inherit the lock, so a process the agent leaves running (a daemon started by
a tool) does not keep the session locked; the native terminal does inherit it
while it runs. XFRAME also refuses a session whose id is on the command line of
a live process it did not start whose command line carries the session id
anywhere (`claude --resume ID`, `--resume=ID`, …) in another terminal, naming
that process. That check is best effort: it reads `/proc`
(Linux only), sees only your own processes, and misses a program that opened
the session without the id on its command line (such as `claude --continue`).

Redaction: before anything is stored (the turn event log, input history,
session titles), XFRAME replaces private key blocks, keys with known prefixes
(`sk-ant-`, `sk-`/`sk-proj-`, `ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`,
`github_pat_`, `glpat-`, `xox?-`, `AKIA…`/`ASIA…`, `AIza…`, Stripe, npm, Hugging
Face, PyPI, SendGrid keys, Slack webhooks, JSON web tokens), a password inside a
URL (`scheme://user:password@host`), `Authorization: Bearer …` and
`Authorization: Basic …`, `Cookie:` and `Set-Cookie:` header values, curl's
`-u`/`--user user:password`, and `password`/`passwd`/`secret`/`token`/`api_key`/
`auth_token`/`access_key` assignments of six or more characters, with markers
like `[redacted: api key]`. The live screen shows what the agent printed; replay
and the exit transcript show the redacted text. Not redacted: secrets without
one of these shapes (a bare random string, a password in a sentence), cookies
passed another way (`curl -b`), credentials in a URL query string, and task
objectives and notes. The agents' own session files
are theirs and are not touched.

## Terminals

XFRAME uses the terminal's own background and colours: one accent (green), red
for errors, yellow for warnings, two quieter levels for secondary text. It asks
the terminal for its foreground, background, red, green and yellow at start. The
quiet levels never use a palette slot a theme may redefine (Solarized makes
bright black its background): they are mixed from your foreground toward your
background only as far as 4.5:1 and 3:1 contrast allow; green, red and yellow
are your theme's own, moved toward the foreground only if one falls under 3:1.
If the terminal answers nothing, secondary text uses the normal text colour.
`tools/contrast_check.py` measures every character on the main screens against
the background on Solarized Dark and Light, Dracula, Gruvbox dark, Tilix's
default, xterm's default, a light GNOME profile and Ubuntu's (in the suite).
The terminal's answers are never typed into the input, however late they come
or however they are split (a slow link): colour and other string replies (OSC,
DCS, APC) and reports with a private marker ending in c or u (device attributes,
the kitty keyboard flags, which an agent opened with ctrl+t may ask for) are
recognised and dropped. Keys are never dropped: a kitty-encoded key has no marker.

The opening plays the "[X]FRAME" logo: pre-rendered rainbow frames
(`ui/data/opening.bin`, made at build time by `tools/opening/` with PIL and numpy;
the app itself only reads the file) at 24 frames a second, laid over your
terminal's background. Its last frame stays as the banner. The size is chosen by
width AND height: 46 x 5 cells or 40 x 4, the larger whose columns fit
and whose rows fit the screen (5 rows from 20 screen rows up, 4 from 14), with the whole welcome
fitting above the input (the tip goes first, then the lists get shorter, before a
smaller logo). Where no size fits, one line: "[X] FRAME" in the same rainbow. In
truecolor the colours are exact; in 256 colours each is the nearest of the 256
and the soft glow is left out. With `NO_COLOR` or ASCII glyphs the line is plain
bold; on a light background or a 16-colour terminal the coloured line is shown.
The frames are built in the background after the first paint. Any key skips the
opening and still reaches the input; the end is exactly the static welcome;
`XFRAME_NO_ANIMATION=1` shows the still at once. Under the art: the tagline, the
version, the agents, "here" (the folder, its chats and tasks), the open tasks
and recent chats, and one tip, different each launch.

Fallbacks: `NO_COLOR` (no colour, no animation; secondary text is dim, never
brighter than the main text), a non-UTF-8 locale as you set it (`LC_ALL`,
`LC_CTYPE`, `LANG`; the launcher records it before Python turns `LANG=C` into
UTF-8 on its own) or
`XFRAME_ASCII=1` (ASCII glyphs and a one-line mark), small terminals (one-line
mark), `TERM=dumb` or no Textual (a plain line mode with `/claude`, `/codex`,
`/resume ID`, `/sessions`, `/native`), no terminal (prints `--help`).
`XFRAME_NO_ANIMATION=1` turns the animation off.

Pastes stay pastes: a bracketed paste that contains escape sequences (a
coloured log line) arrives whole, in order, with the sequences removed, and is
never sent by itself, also when it arrives during the opening animation. A large
paste (over 2,000 characters or 30 lines) is one piece in the input ("[pasted
text #1: 30,000 lines, 1.5 MB]"; Backspace removes all of it) and in the
transcript (its first lines and its size); it is sent in full.

After a normal exit, every conversation that got a turn in this run (new or resumed) is printed once to the
terminal in a compact plain form (from the redacted log; at most 400 lines,
with a note when more were cut; no colour with `NO_COLOR` or when not a
terminal), with one line on how to get back to them (`xframe`, then
`/sessions`). A full-screen app cannot write into the terminal's scrollback
while it runs, so inside XFRAME the transcript scrolls with pgup/pgdn; the
printout is a record to scroll back to, not a way to continue.

Limits: no history for native turns; replay shows at most the last 40 turns;
one reply is shown up to 200,000 characters (the log keeps up to 1,000,000);
at most 20 waiting messages per pane, kept only in memory. XFRAME sets no execution or resource limits of
its own (time, tokens, cost, processes) on what an agent does in a turn: those
belong to the controller planned for roadmap phase 2; today the agent's own
settings and Esc are the only limits.

## Benchmark

The benchmark measures whether a reader can predict how an existing worker
behaves after a settings change and cite an observation that proves the final
answer. `/benchmark` runs a trial in the workspace (pick a prediction, see the
recorded output, pick the answer and the citation line, see the scores). The
same trials work from the command line, with the same data and rules:

    xframe start --case a --agent manual --config source-only
    xframe observe RUN_ID --prediction blue
    xframe submit RUN_ID --answer blue --quote 'worker.after=blue'
    xframe list
    xframe show RUN_ID

Global options (`--db PATH`, `--json`) go before the command. Prediction,
answer and citation are scored separately; citation support needs the exact
`worker.after=` line from the recorded output. The fixture runner is for the
bundled trusted examples.

## Adding another agent

Every agent sits behind one interface (`agents/base.py`, from section 5 of
docs/ARCHITECTURE.md): `detect`, `capabilities`, `start_session`,
`resume_session`, `send_message`, `stream_events`, `interrupt`, `open_native`,
`get_status`. Everything agent-specific lives in its own module:
`agents/claude.py` and `agents/codex.py` are the two real ones.

To add one, subclass `AgentAdapter` and register an instance in
`agents/__init__.py`:

- `id` (stored in the database; never change it), `name`, `executable`;
- `probe(path, cwd)` reads the CLI's `--version`/`--help` (run it in `cwd`, the
  neutral folder), and `report(facts)` turns that into `Capabilities`. Each
  capability is `yes()` or `no("reason")`. Anything else the adapter starts on
  its own uses `neutral_folder()` as its working folder;
- optionally `folder_view(folder)`: what a turn in an approved folder uses
  instead of your own setup (model, login), with the file it comes from;
- `start_session`, `turn_argv`, and `parser()` (an object whose
  `feed(json_line)` returns the common events: TextDelta, Text, Tool, Notice,
  Error, Done, Usage, Model);
- optionally `open_native`, `read_usage`, `retry` (session-id rules) and
  `refusal` (how the CLI says it will not run here).

What an agent does not support is not offered (palette, hints), and asking for
it anyway is refused with the agent's own reason. tests/echo_adapter.py is a
complete third agent in about 50 lines; tests/test_adapter.py shows it working
across XFRAME with no other change.

## Install

Python 3.10 or later.

    python3 -m venv .venv
    uv pip install --python .venv/bin/python -r requirements.txt
    ln -s "$PWD/xframe" ~/.local/bin/xframe

## Tests

    cd tests && ../.venv/bin/python -m unittest

Tests never touch database/state.db or ~/.local/state/xframe. Fake `claude`
and `codex` executables (tests/fakes) check their arguments the way XFRAME
calls the real CLIs and replay streams recorded from the real CLIs
(tests/fixtures). `[fake:MODE]` in a message picks the behaviour. test_tmux.py
drives the installed `xframe` in a private tmux server.

Screenshots: `XTERM_DIR=... .venv/bin/python tools/shots.py docs/screens`
(headless app rendered through xterm.js; see tools/render_png.py).
