# xframe

Run `xframe` in your project directory. It opens a full-screen workspace where
you talk to your installed Claude Code and Codex CLIs.

The screen has three zones, top to bottom: the transcript, the input, and one
status line. The input always sits at the bottom. The welcome block (wordmark,
workspace, detected agent versions, recent conversations here) is the first
thing in the transcript and scrolls away once you talk; it is never printed
again.

## Talking to an agent

Type a message and press Enter. The reply streams into the transcript. XFRAME
uses the agent you used last (stored in SQLite), or the first one installed, so
the first message never asks you to pick.

- Agent text is shown as Markdown. Tool calls are single rows: name, a short
  summary of the arguments, and a state mark (spinner while running, a quiet
  check when done, a red mark and the first output lines when it failed).
- A dim footer ends each turn: duration, tool count, and cost or tokens when
  the agent's event stream reports them.
- The status line shows: mode, agent, session id (or "new session"), and state.
  On the right it shows only the keys that matter right now.

### Keys

    enter          send
    ctrl+j         new line (also alt+enter, or a trailing \ then enter)
    up / down      previous / next input (history is kept per workspace)
    /              command list; type to filter, up/down, enter runs, tab completes
    esc            interrupt the running turn; close a list
    ctrl+t         open this conversation in the agent's own terminal (native)
    pgup / pgdn    scroll the transcript; it follows new output unless you scrolled up
    ctrl+c         interrupt, else clear the input, else press twice to exit
    ctrl+d         exit when the input is empty

### Commands

    /new        start a new conversation
    /sessions   resume a saved conversation (also /resume)
    /agents     switch between Claude Code and Codex
    /native     open this conversation in the agent's own terminal (ctrl+t)
    /help       keys and commands
    /exit       leave

Lists (commands, sessions, agents) open directly above the input. The input
becomes the filter: type to narrow, arrows to move, Enter to choose, Esc to
close.

### Embedded and native

Embedded turns run one process per message:

    claude -p --verbose --output-format stream-json --include-partial-messages (--session-id|--resume) ID -- PROMPT
    codex exec resume --json ID -- PROMPT

The first Claude turn uses `--session-id`, later turns `--resume`. If Claude
reports the saved id as missing or as already in use, XFRAME switches the flag
once and retries. Codex threads are reserved first through `codex app-server`.
Esc stops a turn: XFRAME signals the agent's whole process group (SIGTERM,
then SIGKILL after 1.5 s), releases the session lock, and marks the turn
"interrupted". The next message continues the same session.

Embedded turns follow each CLI's non-interactive permission rules, so a tool
that needs approval is denied; XFRAME marks it and says so. Press ctrl+t to
continue in the agent's own terminal, approve there, and type `/exit` to come
back. XFRAME suspends itself, hands the terminal to the real CLI on the same
session, and on return adds one line such as
`returned from Claude Code · exit 0 · 3m12s`.

Codex's exec mode refuses to run outside a trusted directory or git
repository ("Not inside a trusted directory..."). XFRAME shows that error as
reported; it does not pass `--skip-git-repo-check` for you.

Agent output is untrusted: escape sequences and control characters are
removed before display, and text is never interpreted as markup.

XFRAME stores the native session UUID, agent, directory, short title,
optional task link, last exit code, your input history and the last agent in
SQLite. The agents own the full transcripts. A per-user lock guards each
session id while either mode writes to it, including XFRAME windows using
different databases.
[Claude print mode](https://code.claude.com/docs/en/headless) ·
[Codex noninteractive mode](https://developers.openai.com/codex/noninteractive/) ·
[Codex app server](https://developers.openai.com/codex/app-server/)

### Terminals

XFRAME uses the terminal's own background and palette: one accent (the
terminal's green), red for errors, yellow for warnings, and greys for
secondary text. It asks the terminal for its background colour at start (or
reads `COLORFGBG`) so the grey levels stay in the right order on light
themes. `NO_COLOR` is honoured. Narrow or short terminals get a one-line
wordmark. Without a UTF-8 locale, plain ASCII glyphs are used.

With `TERM=dumb`, or when Textual is not installed, XFRAME falls back to a
plain line mode (`/agent codex`, `/resume ID`, `/sessions`, `/native`).
Without a terminal and without a subcommand it prints `--help`.

Environment: `XFRAME_STATE_DIR` (lock directory, default
`~/.local/state/xframe`), `XFRAME_BACKGROUND=light|dark`, `XFRAME_ASCII=1`,
`XFRAME_PLAIN=1` (force line mode).

## Benchmark

The benchmark measures whether a reader can predict how an existing
worker behaves after a settings change and cite an observation that proves
its final answer. Two bundled Python applications expose the same interface.
The controller records a prediction, executes the saved source in a fresh
temporary directory, and scores the answer against a fixed answer key.

Requires Python 3.10 or later and Textual (requirements.txt) in the project's virtual environment.

## Command line

Run `xframe --help` for the command list, `xframe start` for a trial with defaults, or
`xframe start --help` for options. Use `xframe --json list` for machine-readable
output. Global options such as `--db` and `--json` precede the command.

The executable is linked from `~/.local/bin/xframe`. To install from a new
checkout, run the following in the project directory with ~/.local/bin on PATH.

    python3 -m venv .venv
    uv pip install --python .venv/bin/python -r requirements.txt
    mkdir -p ~/.local/bin
    ln -s "$PWD/xframe" ~/.local/bin/xframe

## Run a trial

Create a trial from any directory and give the source packet to a fresh agent
session. Use a session that sees only the packet. Case names, the database,
the answer key and prior trials belong to the experiment operator. The
controller does not enforce isolation for external agent sessions.

    xframe start --case a --agent manual --config source-only

Copy the returned run ID. Once the agent predicts a color, record its prediction
and give the resulting output to the same session. Replace the example color
with the actual prediction.

    xframe observe RUN_ID --prediction blue

Enter the agent's final color and exact cited output line. Supply an empty
string for a missing citation. The values below illustrate the input format.

    xframe submit RUN_ID --answer blue --quote 'worker.after=blue'

Use case b for the other application. Start each trial in a fresh session.
Agent and configuration labels describe the trial and do not launch software.

## Evidence and recovery

    xframe list
    xframe show RUN_ID

SQLite stores the source packet, timestamps, prediction, command, exit code,
stdout, stderr, fixture runtime, final answer, quotation and scores in
database/state.db. Use --db PATH before the subcommand for a separate dataset.
A saved observation can be retrieved after restart without rerunning the fixture.
Each run accepts one final submission. An invalid fixture result prevents
scoring and retains the subprocess output for inspection.

Prediction correctness, final answer correctness and citation support are
separate booleans. Citation support requires an exact worker-after line from
the recorded output that agrees with the submitted color. A settings-after
line is insufficient even when the colors match. These scores do not measure
the quality of a free-form explanation. Fixture runtime excludes agent time;
start and finish timestamps include any operator delay.

Benchmark trials use manual handoff. The fixture runner is for the bundled trusted
examples.

## Tests

    cd tests && ../.venv/bin/python -m unittest

The tests never touch database/state.db or ~/.local/state/xframe. They put
fake `claude` and `codex` executables (tests/fakes) first on PATH. The fakes
check their arguments the way XFRAME calls the real CLIs and replay streams
recorded from the real CLIs (tests/fixtures). A switch picks the behaviour:
normal, long markdown, tool failure, permission denied, non-zero exit, garbage
lines, crash mid-stream, hang (with a child process), hang ignoring SIGTERM,
rate limit, escape/markup injection, and a full-screen interactive form for
the native handoff. Put `[fake:MODE]` in a message to pick one per turn.
tests/test_tmux.py runs the installed `xframe` in a private tmux server.

Screenshots: `XTERM_DIR=... .venv/bin/python tools/shots.py docs/screens`
drives the app headless and renders PNGs through xterm.js (see
tools/render_png.py).
