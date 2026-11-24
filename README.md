# xframe

Run `xframe` in a project directory. It opens a full-screen workspace for the
Claude Code and Codex CLIs you already have installed. Three zones, top to
bottom: the transcript, the input, and one status line.

The transcript starts with the wordmark and an overview of the workspace:
the path, each agent with its detected version (or "not installed"), task
counts and recent tasks, and recent conversations here. Empty sections are
left out. The overview scrolls away as you talk; it is never printed again.

## Talking to an agent

Type and press Enter. This is **interactive** mode: the reply streams into the
transcript as Markdown. Tool calls are single rows: name, a short summary of
the arguments, and a mark (spinner while running, a check when done, a red
mark and the first output lines when it failed). Each turn ends with a dim
line: agent, duration, tools, and cost or tokens when the CLI reports them.

The first message goes to the agent you used last, or the first one
installed. **Native** mode (ctrl+t, `/native`, `/open`) hands the terminal to the
real CLI on the same session; exit it (`/exit` there) to come back.

The status line shows agent · model (once the stream reports one, or you set
one) · session id · task · state, and on the right only the keys that matter
now. On a narrow terminal whole items drop out; words are never cut.

### Keys

    enter          send; while a turn runs, queue one message (sent when the turn ends cleanly)
    ctrl+j         new line (also alt+enter, or \ then enter)
    up / down      previous / next input (kept per workspace)
    /              command list: type to filter, up/down, enter runs, tab completes
    esc            close a list; drop the queued message; interrupt the turn
    ctrl+t         native: open this conversation in the agent's own terminal
    pgup / pgdn    scroll; the transcript follows new output unless you scrolled up
    ctrl+c         interrupt, else clear the input, else twice to exit
    ctrl+d         exit when the input is empty
    //text         send a message that starts with /

### Commands

    /new                start a new conversation
    /sessions           resume a saved conversation (also /resume); its history is shown again
    /agents             switch between Claude Code and Codex
    /model              model for interactive turns (also /models)
    /effort             effort level (only for a CLI whose help lists one: Claude Code)
    /task [objective]   create a tracked task for the current agent
    /tasks              browse tasks; a task opens its timeline and actions
    /benchmark          start or reopen a benchmark trial
    /native             open the agent's own terminal (also /open)
    /usage              plan usage per agent: window, percent, reset time, when it was seen, plan
    /help               keys and commands
    /exit               leave

Lists open directly above the input. The input is the filter; arrows or the
mouse wheel move, Enter or a click picks, Esc closes.

## Plan usage

XFRAME shows the 7-day (and, when reported, 5-hour) usage of each agent: on
the welcome agents line, in the status line for the current agent, and in full
with `/usage`. Amber from 80%, red from 95% or when the CLI says the limit is
reached; an old number shows its age ("7d 18% · 3h ago"). Numbers come only
from what the CLIs report, never estimated:

- Claude Code: the `rate_limit_event` lines of its stream (`utilization` is a
  0–1 fraction per the CLI's own schema). Known only after a turn.
- Codex: `account/rateLimits/read` of `codex app-server` (its documented
  protocol), read at start and after each Codex turn, without spending a turn.

No credential files, private web endpoints or interactive screens are read.
When a turn fails because a limit is reached, the error line names the window
and the reset time from the event.

## How turns run

    claude -p --verbose --output-format stream-json --include-partial-messages [--model M] [--effort E] (--session-id|--resume) ID -- PROMPT
    codex exec resume --json [--model M] ID -- PROMPT

`--model` and `--effort` are passed only when you set them, and only the
options each CLI's `--help` lists (Claude: `--model` with its listed aliases,
`--effort`; Codex: `--model`, no effort option). The first Claude turn uses
`--session-id`, later ones `--resume`; if Claude says the id is missing or
already in use, XFRAME switches once and retries. Codex threads are reserved
through `codex app-server` first.

Esc stops a turn: the agent's whole process group gets SIGTERM, then SIGKILL
after 1.5 s; the session lock is released; the next message continues the
same session. If XFRAME gets SIGTERM or SIGHUP it does the same and restores
the terminal. If XFRAME is killed with SIGKILL, the agent gets SIGKILL too
(Linux parent-death signal), but processes the agent started itself may keep
running, and the terminal is left as it was (run `reset`).

Interactive turns cannot ask for permission; a denied tool is marked and
ctrl+t continues natively where you can approve. Codex refuses folders that
are neither trusted nor a git repository; XFRAME says so and does not pass
`--skip-git-repo-check` for you.

Agent output is untrusted: escape sequences, control characters and
bidirectional overrides are removed (also from pasted text), and no text is
read as markup.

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

The database uses WAL mode so another process writing never blocks reads.
History writes never stop a turn: if the disk is full or the database is
locked, the turn goes on and one warning says history is not being saved. A
read-only or locked database at start gives a plain message instead of a
crash. Sessions are guarded by a per-user lock (`~/.local/state/xframe`, or
`XFRAME_STATE_DIR`) and a lock next to the database; a second window on the
same session is refused, interactive or native.

## Terminals

XFRAME uses the terminal's own background and palette: one accent (green),
red for errors, yellow for warnings, greys for secondary text; the grey levels
swap on a light background (asked from the terminal at start).

The opening animation (the wordmark wipes in, then the subtitle and the
overview settle) plays once per launch, about a second; any key skips it and
still reaches the input. Agent probing and usage reads run while it plays. It
is off with `NO_COLOR`, ASCII glyphs, small terminals (one-line mark) and
`XFRAME_NO_ANIMATION=1`. It stays on for 16-colour terminals: it uses only
the ANSI green and the dim attribute, which look the same there.

Fallbacks: `NO_COLOR` (no colour, no animation), a non-UTF-8 locale or
`XFRAME_ASCII=1` (ASCII glyphs and a one-line mark), small terminals (one-line
mark), `TERM=dumb` or no Textual (a plain line mode with `/agent NAME`,
`/resume ID`, `/sessions`, `/native`), no terminal (prints `--help`).
`XFRAME_NO_ANIMATION=1` turns the animation off.

Limits: no history for native turns; replay shows at most the last 40 turns;
one reply is shown up to 200,000 characters (the log keeps up to 1,000,000);
one queued message at a time.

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
- `probe(path)` reads the CLI's `--version`/`--help`, and `report(facts)` turns
  that into `Capabilities`. Each capability is `yes()` or `no("reason")`;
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
