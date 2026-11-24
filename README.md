# xframe

Run `xframe` in your project directory. Type a task at the prompt or press
`/` to open the command menu. Type to filter, use the arrow keys to move, and
press Enter to choose. Esc returns to the prompt. In a basic terminal,
enter `/` followed by Enter for the numbered menu.

## Working with agents

Enter a prompt at the workspace screen and choose Claude Code or Codex.
XFRAME opens the installed CLI in the workspace. Keep typing there for
multi-turn conversation. The CLI displays its streaming response, tool
activity, approval prompts, and provider errors directly in your terminal.

To chat inside XFRAME, enter `/embedded` and type a message. Use `/sessions`
to select an existing conversation, or `/new` to choose an agent for a fresh
one. In embedded mode the first message creates the new session. Each
subsequent message resumes that exact ID in its saved working directory.

Enter `/native` to open the selected conversation in the installed agent's
interactive terminal. Use its model picker and approval dialogs as usual.
Enter `/exit` there to return to XFRAME. If you entered from embedded mode,
the next workspace message continues there. Ctrl+C during an embedded turn
stops that turn and returns to the workspace prompt.

Embedded turns run Claude's print mode or Codex's JSON event mode. Claude
streams text deltas. Codex publishes completed messages and tool events.
These modes follow each client's noninteractive permission behavior. Use
Claude print mode in a trusted directory because it loads project hooks and
MCP configuration without showing the interactive workspace trust dialog.
[Claude print mode](https://code.claude.com/docs/en/headless) ·
[Codex noninteractive mode](https://developers.openai.com/codex/noninteractive/)

- **Model and effort.** Open `/model` inside the agent. The native picker
  lists the choices supported by your installation and account. Claude also
  provides `/effort` on supported versions. Use the native session-only
  selection when you want a temporary override.
- **Interrupt and return.** Use the agent's interrupt key during a turn.
  Enter `/exit` inside the agent to return to XFRAME. The next workspace
  prompt continues the selected conversation. Entering `/exit` in XFRAME
  closes the launcher.
- **Create, switch, recover.** At the workspace screen, `/new` starts a
  separate session, `/agents` selects an agent for the next new
  conversation, and `/sessions` or `/resume` opens the session picker.
  After a restart pick the saved conversation there. Rows include the
  agent, title, ID prefix, and original working directory.
- **Tracked tasks.** Use `/task` to create a task record and `/tasks` to
  browse records. Opening its assigned agent reuses the conversation linked
  to the task. Existing task records get a session link the first time they
  open an agent under this release.
- **Other commands.** `/benchmark` opens existing trials and `/help` lists
  workspace commands.

XFRAME stores the native session UUID, agent, directory, short title, optional
task link, and last exit code in SQLite. The agents own the full transcripts.
A per-user lock guards each native session ID while either mode has a
writer, including XFRAME windows using different databases. The lock is
released when the agent exits. Independently launched CLI commands do
not participate in XFRAME's lock. Local deletion of native history can
make a saved UUID unavailable. Authentication, quota messages, native history
retention, and account recovery remain under the CLI's control.

Claude sessions use `--session-id` on first launch and `--resume` on later
visits. For Codex, XFRAME requests and names a thread through the installed
app server's stdio protocol, then uses `codex resume UUID` for the actual
interactive session. Both launches inherit the environment, configuration,
permissions and working directory. XFRAME needs no separate API credentials.
[Claude CLI reference](https://code.claude.com/docs/en/cli-reference) ·
[Codex app server](https://developers.openai.com/codex/app-server/)

The benchmark measures whether a reader can predict how an existing
worker behaves after a settings change and cite an observation that proves
its final answer. Two bundled Python applications expose the same interface.
The controller records a prediction, executes the saved source in a fresh
temporary directory, and scores the answer against a fixed answer key.

Requires Python 3.10 or later. The interactive editor uses prompt_toolkit in the project's virtual environment.

## Command line

Run `xframe --help` for the command list, `xframe start` for a trial with defaults, or
`xframe start --help` for options. Use `xframe --json list` for machine-readable
output. Global options such as `--db` and `--json` precede the command.

The executable is linked from `~/.local/bin/xframe`. To install from a new
checkout, run the following in the project directory with ~/.local/bin on PATH.

    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt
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
