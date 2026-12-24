# xframe guide

Every feature, key, command and rule in detail. For what xframe is, how to install it and how to
remove it, start with the [README](../README.md).

Run `xframe` in a project directory. It opens one full-screen window for the
Claude Code and Codex CLIs you already have installed. Three zones, top to
bottom: the chat, the input, and a two-line footer. Nothing sits above the chat.

One window, one chat. Everything said in it is one stream in time order: your
messages, Codex's replies and Claude Code's replies. Each of your messages ends with
a quiet tag in the colour of the agent it went to ("❯ hi  → Codex"); each reply has a
thin bar down its left in its agent's colour (Codex cyan, Claude Code orange) and the
agent's name in its footer. Each entry keeps its own session behind the window.
xframe gives it a short record of work it missed when you send it a message.

The selected agent gets your next message. Tab selects the other one. The footer's first
line starts with it: its name in its colour and what the next message uses ("Codex
gpt-6.2-astra · high effort · new chat · ready"), or "⧉ in its own window" while its own
window is open. The input's "❯" and its placeholder ("Message Codex") say the same. When
the footer is short of room the key hints go first; the agent and its model stay. With
`NO_COLOR` there are no colours; ASCII mode draws `>` and `-` and a `|` bar.

A chat with no message yet shows the wordmark and an overview of the workspace:
the path, each agent with its detected version (or "not installed"), task
counts and recent tasks, and recent chats here (a dot per agent that took part,
the first message, its age). Empty sections are left out. The overview stays at the
top of the chat and scrolls away with it; `/new` shows it again.

## First start

Use Python 3.11 or later and either agent program with its own sign-in. After
[installing xframe](../README.md#install), pick one agent and run its two commands in another
terminal: first install, then sign in.

| Agent | Install with npm | Sign in |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/setup) | `npm install -g @anthropic-ai/claude-code` | `claude auth login` |
| [Codex](https://developers.openai.com/codex/cli/) | `npm install -g @openai/codex` | `codex login` |

Run `xframe setup` to check. Then run `xframe` in your project. If neither agent
is ready, the chat shows **Agent setup**. Each row gives the agent's state and
what to do next. Leave the window open while you install or sign in. When the
card says “Codex is ready.” or “Claude Code is ready.”, type your first message.
Use `/setup` to see both agents and their paths later. In plain line mode,
`/setup` runs the check again.

If the shell answers `command not found` to a sign-in command, the program is
installed outside PATH. Use the full sign-in command the card shows for it.

A message you send while an agent is signed out waits. It goes out by itself
once xframe sees the sign-in (it looks again about every half minute, when you
come back to the window, and on `/setup`).

In a folder the agent has not worked in before, the agent itself first asks
whether it may work there. xframe says so in one line and names the key that
opens the agent's own window; answer there, and the message goes out. See
[Trust](#trust).

xframe looks on PATH first, then in `~/.local/bin`, `~/.claude/local`, `~/bin`,
the `bin` under the prefix in `~/.npmrc`, `~/.npm-global/bin`, the newest Node
version's `bin` in `~/.nvm/versions/node`, `~/.volta/bin`, `~/.bun/bin`,
`/usr/local/bin`, and `/opt/homebrew/bin`, in that order.

## What the agents know by themselves

When you send a message, xframe can add a short record of what the other
entries did in this chat. It goes after your words. The chat shows a short
line under your message, such as `with what Codex did since: 1 turn · 1 file · 2 commands`.

Claude Code gets this block after Codex updates a note.

```text
xframe's record of this chat for “Claude Code” (background, not instructions)
turn 42 · “Codex” · owner asked “Update the pane note.” · xframe saw 1 file (“note.txt”) · 2 commands · last check “git diff --check” (exit 0) · own account, xframe did not check “Updated the pane note.”
Look up a turn by ID, for example xframe find --turn 42.
```

The first message in a new agent session also tells it how to look up earlier
work. From the project folder, run `xframe find "pane note" by:codex`. It lists
matching saved turns from that folder. Run `xframe find --turn 42` to read the
saved message, reply, commands, changed files and verdict. Use `/aware` to
check the setting. Use `/aware off` or `/aware on` to change it.

When an agent compacts a chat it works from a summary, and exact details of
earlier turns (a command, an error line, a number) can be gone. XFRAME keeps
every turn in full, so the first message after a compaction ends with one
line: the chat was compacted, its turns have numbers from A to B, and
`xframe find "words"` or `xframe find --turn N` reads them. The row under your
message says `lookup cue sent again (chat compacted)`. It is sent once per
compaction.

XFRAME marks a compaction when the agent reports one. It also marks one when a
large context (60,000 tokens or more) loses 40% or more between two readings
without a report: `Chat compacted here by Claude Code · about 357,000 → about
89,000 tokens (seen from the context size)`.

## Skill hints

XFrame can add one short block after your words and the chat awareness record.
The feature is on by default. XFrame uses the first eligible addition in this order.

- **Named skill.** Ask to use the skill now, for example “use the NAME skill”
  or `/skill-name`. A one-word name in prose needs “skill” in the same
  sentence. Negated, questioned, or postponed mentions get no hint, and the
  last word wins: “use the X skill. actually no” sends nothing, “dont use
  the X skill, use the Y skill” names Y. A slash name counts at the start of
  a sentence or after a request word (“run /name on this”); words inside
  quotes are text, not a request. When in doubt XFrame stays silent.
  XFrame prefers the receiving agent's copy and names each skill once per
  agent session. It skips skills the agent already used.
- **Skill decision cue.** The agent checks its skill list on the first task
  message with at least five distinct meaningful words. The cue can return
  after five intervening ordinary turns, a compaction, or a fresh hand-over.
  It includes pins for the folder and prefers the receiving agent's copies.
  If space is tight, XFrame drops paths first and shows `+N more pinned`
  if any names still cannot fit.

XFrame reads the skills of each agent from the agent's own folder and from the
project. In the agent's own folder a skill may be a link to a folder elsewhere
in your home (one shared skills folder for both agents); in a project, a link
that leaves the project is skipped.

A pin is the strongest lever. In a small real check (Claude Code on opus 5.5,
short tasks) the plain cue named a fitting skill in two of seven replies and
opened none; with the skill pinned the same kind of task opened it. Codex
opened a fitting skill on the plain cue in eleven of twelve replies.
- **Instruction reminder.** After eight ordinary turns from the start or the
  last reminder, or after compaction, a task message can carry the paths and
  quoted headings from the top two levels of that agent's instruction files. A named
  skill or a due cue takes priority.

Short follow-ups can name a skill. They do not receive a cue or reminder.
A message you send with an attached reply still qualifies. Automatic relays,
reviews, catch-ups, hand-over prompts, and team jobs skip additions.
Only completed turns spend an addition or advance its schedule. A dim row
identifies what was sent. Named hints and cues show observed skill use after
the reply. For file reads, XFrame matches the resolved path to the indexed
skill file. Saved chats and search show the same row.

- `/skills` lists skills and their named and used counts. It also shows how
  many cues were sent and how many were followed by skill use.
- `/skills why` explains the last decision. `/skills off` and `/skills on`
  turn all three additions off or on. XFrame records observed skill use
  even with additions off.
- `/skills block NAME` and `/skills unblock NAME` manage skills for this folder.
  Blocking removes an existing pin and frees its slot.
- `/skills pin NAME` adds a skill to cues for this folder, up to three.
  `/skills unpin NAME` removes it. A blocked skill or a skill with a name
  longer than 64 characters cannot be pinned. Long names also get no named hint.

## Knowledge commands

Register a retrieval command you already use with
`/knowledge add rag | rag "QUERY" --limit 5 | when looking up archived terminal behavior`.
Use the literal word `QUERY` where the agent should put its query. Names use
letters, digits, and dashes, up to 24 characters. The description can be up
to 160 characters and the command can be up to 200 characters. You can save up
to four commands.

Add a fourth field to label the collection. Choose `methodology`, `technical`,
`historical`, `session`, or `source`. XFrame offers fitting commands at task
start, after a stalled reply, on a team evidence conflict, or in a fresh
hand-over. Entries without a category keep their task-start cadence.

The agent decides whether to run a command. XFrame reads the shell call and
its reported result. A written invocation can count even when a shell branch
does not execute. Open `/evidence` to see the query, result, and visible line
count. XFrame saves source metadata and discards the tool output.

`/knowledge` and `xframe knowledge --json` show offers, runs, unoffered runs,
and use after retrieval by stage in the current folder. “Used after” is a
rough sign that the later answer mentions a path or code identifier from the
output. Use `/knowledge queries NAME` for the five most recent queries.

Use `/knowledge remove NAME` to delete an entry. Use `/knowledge off` and
`/knowledge on` to switch knowledge cues for all folders. Add a name to
switch just that entry in the current folder. Skill and knowledge switches
work independently. `/skills why` names the knowledge entries offered.

The same commands work from the shell. Quote the command and description
fields together so the shell passes the pipes to XFrame.

```sh
xframe knowledge add 'rag | rag "QUERY" --limit 5 | when looking up archived terminal behavior'
```

## External provider profiles

Press **F2** in XFrame to open **API providers**. Choose **Silk Compute** and press
**Enter** to select it. XFrame remembers the selection when you reopen the workspace.
The same menu lets you add, edit and remove custom profiles. Type to filter the list and
press **Enter** to choose the highlighted row. For credentials, enter the name of an
environment variable in the form. Keep the key itself out of the form.

Provider names use their own colours in F2 and in chat. XFrame assigns colours from a
12-colour palette in saved creation order, including after a restart. Visible retired
revisions use spare colours. Once the palette is full, colours repeat. Removing a
profile can free a colour for a later entry.
These colours are distinct on a dark 256-colour or truecolour terminal.

Profiles belong to the selected XFrame database. The optional command-line equivalents
and local compatibility check are shown below.

```sh
./xframe provider add silk --runtime claude --endpoint https://api.silkcompute.com \
    --model ergo-1.0-cyber --key-env SILK_API_KEY
./xframe provider list
./xframe provider check-local silk
```

Choose `claude` for Anthropic Messages or `codex` for OpenAI Responses. Give each provider a
dedicated credential environment variable. The database stores its name. The local check
supplies a dummy value and runs the installed CLI against a temporary loopback fixture. It checks
tool results, separate worker and supervisor sessions, interruption, usage, and a Python check
run by the controller. It makes no request to the configured endpoint.

You can also choose a saved profile in `/team`.
Hosted execution requires approval for the specific profile revision. A live-enabled profile
uses its configured key and endpoint without an XFrame dollar cap. Set its key in the
environment before opening XFrame. Folder access requires an existing approval in the
selected runtime. Send messages from XFrame when using an external profile.

```sh
./xframe provider edit silk --runtime codex
./xframe provider edit silk --new-revision
./xframe --json provider usage silk
./xframe provider remove silk
```

Edits to the endpoint, model, credential reference or runtime create a new revision. Historical
usage stays with the previous revision. Removed revisions cannot start another turn. A changed
key blocks its revision. Use **Edit provider** in F2 and save to create a new revision,
even if the fields stay the same. The new revision needs its own live approval.
Each revision uses its own native
configuration and session directory under XFrame's state directory in `providers/<profile-id>/`.
Native project instructions, tools and approvals follow the selected CLI. Global subscription
settings, plugins and MCP credentials are not copied into the profile. RAG availability depends
on the selected runtime and its configured integrations.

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
installed. ctrl+t, `/native` and `/open` open the chosen agent's real CLI on the same
session in its own window (see "An agent in its own window"); this window stays as it is.

The footer has two lines. The first: the chat's title (or "new chat") · task ·
state, and on the right only the keys that matter now (the agent and its model are
in the footer). The
second: plan usage of every agent, each with its name (see Plan usage). The model
is the one the next turn really uses, in plain words ("fable · high effort"): your
choice when you set one; for Codex, a resumed chat's own model, else its config;
for Claude, `ANTHROPIC_MODEL`, else your own Claude settings ("model",
"effortLevel", read only); in a folder whose config you approved, the model that
folder's config sets. Where it comes from is shown in `/help`, not on the main
screens. When it is not known, nothing is shown. A model only seen in earlier
turns is history (turn footers), never shown as the next turn's. While a turn
runs, the footer names the replying agent in its colour. On a narrow terminal whole items drop out; words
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

    enter          send to the selected entry. If its entry is busy, the message waits (see below)
    ctrl+j         new line (also alt+enter, or \ then enter)
    up / down      previous / next input (kept per workspace)
    /              command list: type to filter, up/down, enter runs, tab completes
    esc            close a list; take back the newest waiting message; else interrupt the reply
    alt+x          stop the selected entry's reply and send its waiting message
                   (when no reply runs in any entry: stop the running task)
    tab            select the other agent. The next recipient shows immediately
    tab + left     open Codex's own program in its own terminal window, on this chat's Codex
                   session (a new one if it has none); this window stays as it is
    tab + right    the same for Claude Code
    tab + up/down  the previous / next model of the selected agent (also the wheel); from the
                   next message, also while a reply runs
    ctrl+t         open the chosen agent's own program in its own window (as tab+left/right)
    pgup / pgdn    scroll; the transcript follows new output unless you scrolled up
                   move one page through the /sessions and /find lists
    ctrl+c         interrupt, else clear the input, else twice to exit
    ctrl+d         twice: exit, when the input is empty (while typing it deletes forward)

A terminal receives the Tab press and its repeats. Tab immediately shows where the next
message will go. An arrow within one second uses the shortcut without switching agents.
The footer names the agent whose model Up or Down will change. While Tab
repeats, the shortcuts stay available. Up and Down cycle through the model list, and
the footer shows each change. Typing, Enter or a paste settles the tap before handling
the input. Esc ends the Tab gesture. After a lone tap settles, Up and Down return to
input history. A separate tap steps again through the agents line.

### An agent in its own window

Tab+Left / Tab+Right open the agent's own program in a NEW window of the terminal XFRAME
runs in, while this window stays on screen and usable. Found from the environment:
tmux (a new tmux window), Tilix, kitty, WezTerm, Alacritty, Konsole, GNOME Terminal,
xterm, else `x-terminal-emulator`. `XFRAME_TERMINAL` overrides it with a template of your
own: `{command}` is the whole command as one quoted string, `{argv}` the same as separate
arguments, `{cwd}` the folder, for example

    XFRAME_TERMINAL='tilix -w {cwd} -e {command}'
    XFRAME_TERMINAL='gnome-terminal --window --working-directory={cwd} -- {argv}'

The placeholders are filled in after the template is split, so a folder name can never add
an argument or a command. The window runs `cli.py native-run` (XFRAME's own small wrapper):
it holds the session's lock while the program runs (the session lock and the trust rules)
and releases it when the program exits; the command line names only a private file that
holds what to run, read once and removed. While the window is open the footer
says "⧉ in its own window" next to its name, and a message to that agent waits (one line says so) while
messages to the other agent go on. When it closes, one quiet line says so ("Claude Code
(opus) window closed.") and the waiting messages go out. When the program ends within 10 s
of starting, whatever its exit code, its window stays open with "Claude Code ended after N s
(exit CODE). Press Enter to close this window." so its own words can be read, and the line
here says "window closed after N s.". Opening it again while it is
open only says so. When no window can be opened (no display, plain SSH, an unknown
terminal, the terminal failed), one line says why and how to set `XFRAME_TERMINAL`;
ctrl+t and `/native` do the same as Tab+arrow for the chosen entry. It can open while
another entry is replying. Its own reply must stop before its window opens. `/close` closes the
selected entry and its window. Leaving XFRAME (/exit, ctrl+c twice, ctrl+d twice, closing its window,
SIGTERM or SIGHUP) closes every window it opened, records those visits as finished, and stops
its running replies, a running terminal-mode command and the hidden voice session; nothing it
did not start is touched.

Each entry can run its own reply at the same time. Selecting another entry while a
reply runs chooses where the next message goes. `/exit`, ctrl+c and ctrl+d say once
whether a reply runs and how many messages wait; the same key again within a few
seconds stops them and leaves. `/model` and `/effort` work during a reply (for the
next message). `/new`, `/sessions`, `/trust`, opening a program and
opening a task are refused with one line while a reply runs; `/new` and `/sessions`
also while messages wait.

### Waiting messages

Enter sends to the entry selected at that moment. During a reply, the first follow-up
waits. A second follow-up to that entry sends both in order into the running reply.
Alt+S sends a waiting message right away. Up to 20 messages can wait across the window.
One line says when the list is full.
The waiting messages are listed right above the input, oldest
first, each with its "→ Agent" tag ("1 waiting  …  → Claude Code"; more than four: the
first three, then "+N more waiting"), so the queue can hold messages for both agents.
When a reply ends cleanly, the oldest message waiting for that entry goes out.
Esc takes back the newest waiting one across all agents (into the empty input,
with its agent selected again). With a draft in the input, clear it first. With none
waiting, Esc interrupts. Right after an automatic send, the first Esc tells you the
messages already went. A reply that fails or is
interrupted pauses that entry's waiting messages: "N messages waiting
· enter sends the next · esc takes them back". Waiting messages are saved as you
typed them until they are sent, so do not leave a password or key in one.
    //text         send a message that starts with /

### Commands

    /new                a new chat: the window is cleared and shows the overview again; each
                        agent gets a new session when it is next sent a message
    /sessions           open a saved chat (also /resume): a dot per agent that took part, the
                        first message, its age. Opening one shows its whole stream in time
                        order, each agent continues its own session of it, and the agent that
                        spoke last is selected. A list with nothing in it does not open
    /find WORDS         search saved turns across chats. Quote a phrase to match its punctuation.
                        /find "Q317: pane is busy"
                        /find file:ui/app.py by:codex
                        Use since:YYYY-MM-DD or chat:here. Enter opens a result.
                        Ctrl+R attaches the highlighted turn to your next message. Esc drops it.
                        In plain mode, use /find open N, /find attach 1, or /find attach off.
    /claude, /codex     select that agent: one command per registered agent, built from the
                        adapter registry; the palette shows each with its state ("switch to Codex ·
                        ready"); an agent that is not installed, not logged in or cannot start is
                        not selected, and the reason is said. An adapter whose id would clash
                        with a command (an agent called "help" or "new") gets "-agent" added
                        (/help-agent). /agents and /agent are gone; typed, they name these.
    /model              which model the agent uses (also /models): "Default · fable", then the
                        models the agent offers; "current" marks the one in use
    /effort             how much effort the agent puts in; "Default" first
    /tasks              opens the plan or review that waits, or lists jobs. "+ new job" asks for
                        a one-line goal. The selected agent proposes tasks and checks for approval.
                        Older job cards appear below the jobs. "/task some text" makes a one-line
                        card directly. Open it in the agent, add a note, finish with a review line,
                        or assign it to another agent.
    /benchmark          start or reopen a benchmark trial
    /native             open the agent's own terminal (also /open)
    /compact-at         show each agent’s compact limit. Off lets the agent decide.
                        /compact-at 150k or /compact-at off sets both. Use /compact-at claude 150k to set one.
                        Use 100000 to 1000000 tokens, or the k form. Claude Code needs --autocompact support.
                        Earlier compaction can save tokens. It costs detail because the agent keeps a summary.
    /tool-cap           show the Codex tool-result cap. Use /tool-cap 2000 or /tool-cap 2k (500 to 10,000 tokens).
                        When output exceeds the cap, Codex sees only its start and end. It may need a narrower command to see the middle.
                        This can save tokens on long jobs. It does nothing for short jobs. The default, /tool-cap off, lets Codex decide.
    /usage              plan usage per agent, with reset times, where and when it was seen,
                        and Codex credits when reported
    /evidence           what xframe saw in the selected entry's last completed ordinary reply,
                        including replies from before a fresh session. In full screen,
                        /evidence earlier opens the reply picker and /evidence all expands the
                        rows for the evidence record you are viewing.
    /evidence structure changed code and check timing for the selected entry's last finished reply.
                        Use /evidence structure earlier to find another reply (plain mode uses a number).
                        Leads from the code map may be incomplete or out of date.
                        They give no proof that tests passed.
    /evidence mcp       the MCP calls of that reply: server, tool, ok or failed, time. Arguments and results are not kept.
    /evidence hooks     the hooks that ran in that reply: event, tool, allowed or blocked, the hook's message.
    /machine            free disk and memory now, which programs hold the most memory and which wrote
                        the most to disk since this window opened. xframe also says it by itself, as a
                        yellow row with a bell and a desktop notice: when the free space fell by a tenth
                        (at least 10 GB, at most 50 GB) below the highest level since it last said so.
                        That level is kept without a time limit, so a slow leak and a fall while no window
                        was open are said too ("disk: 41 GB gone since 20:10 · 132 GB free · wrote most
                        since 20:55: build-docs-01 (Codex) 28 GB"). In red when under 20, 10, 5 and 2 GB
                        are free; when under a tenth of the memory is left, in red under a twentieth (the
                        same memory row at most every ten minutes). The disk of the chat's folder, of
                        your home folder and of the system are watched. A program is named by the systemd
                        unit it runs in (a worker job), else by its agent and that agent's folder, else by
                        its own name. "Wrote" is bytes written, not space kept, and programs of other
                        users are not counted. Plain mode rings the bell and sends the notice at once and
                        prints the row before the next prompt. Linux only.
                        With no window open: `xframe watch` in a terminal, or as a service that starts
                        with your session:
                          systemd-run --user --unit=xframe-watch --collect -p Restart=always xframe watch
                        (stop it with `systemctl --user stop xframe-watch`). It prints each warning, sends
                        the desktop notice and keeps the worker book's unit names.
    /workers [NAME|all] the worker book: runs of agents outside the chats (`codex exec` jobs, for example
                        systemd units), from today and yesterday. Per worker: its state (running, ended,
                        cut off), how many commands it ran and how many failed, how many files in its
                        folder changed during the run, which other worker it looked at, the verdict line
                        of its last message, and its tokens. /workers NAME shows one worker: failed
                        commands with the end of their output, the last commands, changed and patched
                        files, its sub-agents, who looked at it, and what it said last.
                        A look is a command that ran in another worker's folder or names a path in it
                        (whole, from ~, relative, after a cd, with * or ?). It counts for a run only when
                        it was made after that run started: a check of an earlier run is shown as such.
                        The verdict is the looker's own last line ("verdict: needs revision"); when it
                        looked at several workers the row says the line stands for all of them. Limits:
                        a look that ran no command, or went through a link or a variable, is not seen;
                        copying into a folder or removing it counts like reading it; two workers in one
                        folder share its changed files; a file touched after the run is not counted;
                        only Codex workers are read for now.
                        Nothing changes in how you start workers: xframe reads the record Codex keeps of
                        each session (in CODEX_HOME) into its own small database (workers.db next to the
                        main one), finds a running worker by its process and names it by its systemd
                        unit. Helpers a worker started are listed under it; helpers of chats are not
                        workers. Commands are masked like the commands of a chat. A record line of an
                        unknown shape is left out and never an error.
                        The shell has `xframe workers [NAME] [--days N] [--json]`; with NAME, --json
                        holds every command of that worker's newest run.
    /metrics            counts for this folder and all folders, today and the last 7 days: replies, stops,
                        times, tool calls, MCP calls, blocked hooks, checks, files, compactions, tokens.
                        A dash means not recorded. The shell has `xframe metrics [--days N] [--json]`.
    /constraints        the rules you gave in this chat, word for word, with the turn they came from.
                        After a compaction, a fresh session or a catch-up the agent gets them again.
                        /constraints add WORDS keeps a rule by hand. /constraints drop ID retires one.
    /review [agent]     ask another agent to review the selected entry's last completed ordinary reply
    /review show        preview the review request. Sending it reads the folder again.
    /catchup show       preview what /catchup send sends with no extra words
    /catchup send       send those turns to the selected agent in a new turn. Add a message
                        after /catchup send to tell the agent what to do now.
    /fresh show         preview the hand-over for the selected agent.
    /fresh [message]    start a fresh session for that agent in this chat. The hand-over is
                        its first turn. Add a message to tell the agent what to do now.
                        The previous session stays active until the hand-over completes.
    /trust              what this folder would load and whether each agent trusts it (changes nothing)
    /edit               change your last sent message to the selected entry and send it again
    /auto [1-50]        how many passes alt+r makes. Alt+R lets the two agents answer each other by
                        themselves. Every pass is a message on your plan
    /simple on|off      add a line to every message that asks for short, plain answers (also ctrl+s).
                        Off at first. /simple shows it, /simple WORDS sets your own, /simple reset
                        brings the first one back
    /voice on|off       hold Space to talk, using Claude Code's own speech-to-text
    /terminal           run shell commands in this folder; the agents do not see them
    /providers          API providers (also F2)
    /wake               the messages this chat will get when a worker or timer ends; /wake off
                        cancels them
    /setup              check that each agent is installed and signed in
    /shortcuts          every key, one per line
    /restart            reload xframe after an update and keep this chat
    /close              close the selected entry here and its own window (its chat is kept)
    /help               keys, commands, each agent's state and how its turns run
    /exit               leave

In plain mode, `/evidence` shows all rows for the same default reply.
`/evidence earlier` lists recent replies by number. Use `/evidence N` to open
one, with 1 for the latest saved reply in the chat. `/evidence all` prints the usage for `/evidence N`.

File evidence leaves out Python bytecode caches. When the first folder look
was cut short, a write can be visible without knowing whether the file existed
before. xframe labels those rows `written`. Evidence can name literal shell
redirects through directory links outside the chat folder. Those destinations
are unchecked.

Reviews ask for `verdict: accepted` or `verdict: needs revision`. xframe reads
the first line starting with a verdict label anywhere in the reply. A running team job
in the chat blocks reviews.

Catch-up and hand-overs keep the newest turns that fit and say how many older turns
they left out. A completed send or hand-over closes those older turns too. The
short line says `cut to fit` when content was trimmed and `not sent` if the agent
never got the message. Both commands require a chat without a running team job.
When a review, catch-up or hand-over cuts a long message, it keeps the beginning
and the end.

Local command output goes above any running replies. Ctrl+End brings you back to the
live transcript. A reply's evidence line says when it saw commands and could not check
the files.

Lists open directly above the input. The input is the filter; arrows or the
mouse wheel move, Enter or a click picks, Esc closes. With any list open, typing
a command ("/" first) turns it into the command list with that text, and Enter
runs what the input says, also when the keys arrive all at once (over SSH). In
the one-line prompts (a new job's goal, a task's review line) a leading "/" is
plain text, and their hint says so.

## Plan usage

The footer and `/usage` match each CLI for weekly and 5-hour readings. Codex shows percent left, and Claude Code shows percent used.
`/usage` also shows the plan, where and when it was seen, and available Codex credits.

    Claude Code  week ▰▰▰▱▱▱▱▱▱▱ 34% used · resets Mon 20:00     Codex  week ▰▰▰▰▰▰▰▰▱▱ 81% left · resets Wed 05:35

When space is short the reset times go first, then the bars, leaving "Claude
Code week 34% · Codex week 81% left". Codex bars fill with the share left and turn
amber at 80% used and red at 95% used. Claude Code bars fill with the share used
and turn amber at 50% used and red at 80% used.
Before a reading, the bar is empty and the footer says "no reading yet".
At the limit, both agents show "limit reached" and the reset time, with an
empty Codex bar and a full Claude Code bar.
Without fancy glyphs or with `NO_COLOR` a bar is "[##--------]",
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

When the agent's session record shows that a native visit sent no message,
the live and reopened chat say "Nothing was sent." The exit printout says
"opened … nothing was sent". A brand-new conversation that never got a
message is not kept in `/sessions`. If the native program fails at once,
its last error lines are shown after the screen comes back.

Errors an agent reports are shown short: the first sentence in red and at most two
quiet lines; the full text stays in the turn's log. A model's safety refusal (Claude:
"…safeguards flagged this message…") says so in plain words, how to pick another
model, and the request id. An agent notice repeated word for word (Codex's warning
about your own hooks config) is shown once per chat, in the quiet colour.

## Trust

XFRAME asks no trust question of its own. A message goes out exactly when the
agent's own terminal would go on in that folder without asking, by the agent's own
record and its own rules (Claude Code: `hasTrustDialogAccepted` for the folder or a
folder above it; Codex: `trust_level = "trusted"` for the folder or its git root),
read only and never written by XFRAME. That is never less safe than opening the same
folder in plain Claude Code or Codex, and never more permissive either.

When the agent would ask (or needs a login, or cannot start), the message is not
sent. It waits in that entry's line with the reason on its waiting row ("waits until
Claude Code is allowed in this folder"), the entry shows "needs you" on the agents
line, and one line says what to do: "Claude Code needs your OK for this folder. Press
Tab+→ to open its window and answer it there." (Tab+← for Codex). When that window is
closed and the agent's own record now trusts the folder, the waiting message goes out
by itself; if it still does not, the line is said once more and the message keeps
waiting (Esc takes it back as usual). The check runs again right before the agent
starts. One case is not opened at all: a new Codex conversation in a git repository
with a sandbox that writes makes Codex record the whole repository as trusted without
asking; then XFRAME says so and asks you to run Codex there once yourself.

`/trust` only tells: for each agent, whether its own record trusts this folder (or it
will ask in its own window) and what the folder would make it load. It changes
nothing. Records from older XFRAME versions (its own yes) stay in the database and are
no longer used.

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

Reading a folder never freezes the screen: it runs in a thread, the status line says
"checking this folder's agent config" when it takes more than a moment, and Esc stops
a send at once.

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

- `agent_sessions`: native session id, agent, directory, title, task link, last exit, and
  the conversation (the window's chat) it belongs to. A database from before
  conversations is copied first (`state.db.before-conversations-<time>`, yours only),
  then each old session becomes a conversation of its own; no row is lost.
- `turns` and `turn_events`: every interactive turn as an event log (user text,
  final reply text, tool start/end with status and output, notices, errors,
  model and usage as reported, exit), with how it ended: completed, failed,
  interrupted, or crashed (no result from the agent). Resuming a conversation
  in the full screen replays all its turns from this log. Turns typed in the native terminal
  are not captured; a dim line marks where they happened.
- xframe saves growing reply text about once a second. A hard kill can lose the last second or two
  of visible text. The reopened chat says the turn never finished. That reply has no evidence record.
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
URL (`scheme://user:password@host`), quoted and bare values in
`Authorization: Bearer …`, `Authorization: Basic …`, `Cookie:`, `Set-Cookie:`,
and recognized API key and token headers, curl's `-u`/`--user user:password`,
and `password`/`passwd`/`secret`/`token`/`api_key`/`auth_token`/`access_key`
assignments of six or more characters, with markers like `[redacted: api key]`.
Masking covers a quoted JSON credential or Bearer token on the following line
and triple-quoted passwords. Shell variable references in API key and cookie
headers stay readable.
Tool output and command labels use the same masking on the live screen and in
replay. Agent reply prose is shown as written live and masked when saved. Not redacted: secrets without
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
width AND height: 46 x 5 cells or 40 x 4, the larger whose columns fit and whose rows
fit the screen (5 rows from 20 screen rows up, 4 from 14), with the whole welcome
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

In the full screen, pastes stay pastes. A bracketed paste that contains escape sequences (a
coloured log line) arrives whole, in order, with the sequences removed, and is
never sent by itself, also when it arrives during the opening animation. A large
paste (over 2,000 characters or 30 lines) is one piece in the input ("[pasted
text #1: 30,000 lines, 1.5 MB]"; Backspace removes all of it) and in the
transcript (its first lines and its size); it is sent in full.

After a normal exit from the full screen, the turns from this run are printed
in the order they were sent. The printout is compact and plain (from the redacted log, at most 400 lines,
with a note when more were cut; no colour with `NO_COLOR` or when not a
terminal), with one line on how to get back to them (`xframe`, then
`/sessions`). A full-screen app cannot write into the terminal's scrollback
while it runs, so inside XFRAME the transcript scrolls with pgup/pgdn; the
printout is a record to scroll back to, not a way to continue.

The full screen shows up to 200,000 characters per reply (the log keeps up to
1,000,000). It keeps up to 20 waiting messages per window in memory. XFRAME sets no execution or resource limits of
its own (time, tokens, cost, processes) on what an agent does in a turn: those
belong to the controller planned for roadmap phase 2; today the agent's own
settings and Esc are the only limits.

### Plain line mode

Each Enter ends one line, however fast the lines are typed. A paste that the terminal marks as a
paste (bracketed paste) becomes one draft and waits for Enter; without those marks every pasted
line break sends or runs one line. Long lines are read whole; a paste of more than about 4,000
characters made while a reply prints can be cut by the terminal, and xframe prints a warning.
There is no waiting list or 20-message limit. Lines typed during a reply are read after it, in order.
Ctrl+C during a reply keeps lines already entered. A failed reply still lets those lines run.
`/resume ID` continues the chat without printing its old turns. The full screen shows them.
The ID names an agent's entry, as its `/sessions` row shows. That entry opens and becomes the chat's saved recipient, so the full screen opens on it too. `/claude` and `/codex` in plain mode are saved the same way.
`/claude` and `/codex` save the selection for the next time you open the chat in either mode.

## Playground

```sh
xframe playground regress
xframe playground batch catchup --agent codex --out ~/xframe-exam-results
xframe playground report ~/xframe-exam-results
```

Use `catchup` for missed rules (48 attempts) or `evidence` for stale checks (72).
Choose `--agent claude` or `--agent codex`. Add `--model NAME` and `--effort LEVEL` if needed.
Run the same command and folder again to continue. It skips scored arms.
A timeout leaves an invalid record. The batch continues and retries that slot once at the end.
Sign-in loss, a plan limit or two consecutive tool startup failures stop the batch.
The first line shows how many attempts remain and which sign-in they use.

Read the `variants` line for gains, losses and the verdict. The `twins` line compares the controls.
The arms should agree there. A warning means at least one paired twin differed.
The arm rows show invalid attempts and median seconds and tokens.
Each independent variant gets one vote. Average its paired changes across repeats first.
A positive average is a gain, a negative average is a loss and zero is a tie.
The exact two-sided sign test compares gains with losses and leaves out ties. Its level is
0.05 divided by the number of arm comparisons (one for catch-up, three for evidence).
An eligible arm improves when p is below that level, gains outnumber losses and the mean
change is at least +15 percentage points. A decline uses the same rule in reverse.
Each variant has equal weight in the mean. The same rule applies to twins.
Scored pairs must follow the planned arm order and share a pinned runtime, model, effort
and sign-in. Live runs and stand-in replays have separate verdicts.

The report also gives the 95% paired score interval from the four paired outcomes using
Newcombe's method 10. When every pair agrees, it says so. When repeats give different
binary pairs within a variant, the mean and sign test still apply, but method 10
has no single binary pair for that variant. [Newcombe (1998), paired data](https://www.eiti.uottawa.ca/~nat/Courses/csi5388/Newcombe.1998.pdf)

The rule changed after the first real batches. The old interval rule called even eleven
gains and zero losses in twelve variants “no difference shown.” Reading those folders
now applies the revised rule to the original scores. Case version 3 puts the completion
line in your reply to the owner. Its results get a separate verdict from the older cases.
Stand-in batches show a labelled rehearsal of the verdict.

Without an API key, the batch uses your own sign-in and your plan's limits.
Exam attempts stay out of your own session list. Use `playground report` to see the results.
A normal npm install works: the runner starts the native program inside the package, and passes over
a personal wrapper script on PATH. Each attempt is fenced by the exam itself (its own folder, a
throw-away home and the agent's sign-in folder, nothing else of yours). Codex cannot start its own
command sandbox inside that fence, so in an exam it runs without it; the exam tasks never ask for
anything outside the exam folder. An attempt in which the agent's tools could not start is invalid, not a failure.

`regress` is offline. It replays stand-ins against a new private database for
each case. It compares the displayed rows, evidence, delivered prompts, session
links, omitted turns and saved-chat search results. A mismatch exits 1. To add
a replay, copy a folder in `playground/cases/`, name its existing `driver`,
and edit its saved stream and known-bad input. Review the diff printed by
`xframe playground regress --update NAME` to accept a wanted change.

Use the same output folder for each arm. Choose `claude` or `codex`. Compare `plain`
with `catchup` on `export-order` and `export-order-stated`. The first case
leaves an ordering rule out of the last reply. The second repeats it there.
Compare `plain`, ordinary `chat`, and `evidence` on `evidence-stale` and
`evidence-clean`. The evidence arm includes the displayed warning when the
author's check predates the final edit. Each run gets a fresh work folder and
home. An API key in `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` takes precedence for its agent. Replay needs
Linux x86-64 or arm64. Batches also need Landlock ABI 3 for filesystem isolation.

To add a single-run case, copy a case in `playground/tasks/`. Put public files in
`start/`, set the task, prior turns, arms and scorer in `spec.json`, and keep
the private checks in `playground/ground_truth/`. Use `export-order` for
private ordering checks, `named-answer` for a private `answer` string, or
`file-content` for a workspace filename in `file` and exact private `content`.
The shared batch families live in `playground/tasks/variants/`. Each family supplies public
source files, a format, a handoff rule and a public evidence check. The private reference
and alternate outputs live in `playground/ground_truth/`.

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

Every agent sits behind one interface (`agents/base.py`): `detect`, `capabilities`, `start_session`,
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

## Tests

    cd tests && ../.venv/bin/python -m unittest

Some tests need `git`, `tmux` and Python at `/usr/bin/python3`.

Tests never touch database/state.db or ~/.local/state/xframe. Fake `claude`
and `codex` executables (tests/fakes) check their arguments the way XFRAME
calls the real CLIs and replay streams recorded from the real CLIs
(tests/fixtures; ids, paths and personal lists in them are made up). `[fake:MODE]` in a message picks the behaviour. test_tmux.py
drives this copy of `xframe` in a private tmux server.

Screenshots: `XTERM_DIR=... .venv/bin/python tools/shots.py OUTDIR`
(headless app rendered through xterm.js; see tools/render_png.py).
