# Good to know

The details behind the [README](../README.md).

## Permissions: read this first

**Agents work with the permissions in your own Claude Code and Codex settings.**
xframe passes no permission-bypass or full-access flag in chats, reviews or jobs.
If your own settings already turn approvals or the sandbox off, that applies here
too, and xframe does not add a fence.

- When an agent asks for approval during a reply, xframe cannot show the
  question. The action is declined and a line says so. To answer such questions,
  open the agent's own window (Tab then an arrow, or ctrl+t).
- xframe sends nothing in a folder that the agent's own record does not trust.
- With an external API provider profile, approval questions can appear inside
  xframe, and Codex then starts read-only.
- **One exception: `xframe playground run` and `playground batch`.** These start
  real agents on small bundled exam tasks. There Codex runs with
  `--sandbox danger-full-access` and Claude Code with Read, Edit, Write and Bash
  allowed in advance. xframe limits file access for these runs with Linux
  Landlock (kernel 6.2 or newer) and refuses to start them without it. It does
  not limit their network access. Nothing else uses these flags.

## Limits

- Linux only. macOS and Windows are not supported or tested.
- xframe reads the output of Claude Code and Codex, so a new version of either can
  break something. Last tried with Claude Code 2.1.358 and Codex 0.177.1.
- What xframe says it saw is a record, not proof that the work is right.

## Background service and voice

**xframe installs a small background service.** `xframe setup`, and each window
start (at most once a day), sets up the systemd user service `xframe-watch`,
which warns about falling disk space and low memory even with no window open. To
turn it off for good:

```sh
systemctl --user disable --now xframe-watch
```

It stays off after that. Without user systemd, nothing is installed.

**Voice is on by default.** When Claude Code is signed in and you are not on SSH,
xframe keeps a hidden Claude Code session open so that holding Space can use
Claude Code's own speech-to-text. It has no tools and xframe never sends a
message in it. `/voice off` turns it off.

## What it stores

- `database/` in the xframe folder: your chats, replies and command output in
  SQLite, readable only by you. Values that look like secrets are masked before
  saving, but the masking cannot catch everything. A message that is still waiting
  to be sent is saved as you typed it until it goes out.
- `~/.local/state/xframe`: locks, settings of provider profiles, watch readings.
- `~/.config/systemd/user/xframe-watch.service`: the service above.

xframe itself sends no telemetry. The agents talk to their own providers as
usual. If you set up the optional Silk Compute profile, xframe also asks that
provider for your balance.

## Uninstall

This deletes your saved xframe chats. The agents' own sessions stay.

```sh
systemctl --user disable --now xframe-watch
rm -f ~/.config/systemd/user/xframe-watch.service
systemctl --user daemon-reload
rm -f ~/.local/bin/xframe
rm -rf ~/.local/state/xframe ~/xframe
```

## Tests

The suite uses stand-in agents and never starts the real ones. It needs `git`,
`tmux` and Python at `/usr/bin/python3`, and a full clone (some tests open old
commits, so `--depth 1` is not enough). It takes a while. Some tests that time real key presses fail now and then,
more often on a busy machine.

```sh
cd tests && ../.venv/bin/python -m unittest
```
