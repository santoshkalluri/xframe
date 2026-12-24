<p align="center">
  <img src="docs/images/banner.png" width="720" alt="xframe: Claude Code and Codex, one window, one chat">
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="docs/GUIDE.md">Guide</a> ·
  <a href="docs/ARCHITECTURE.md">How it works</a> ·
  <a href="docs/DETAILS.md">Good to know</a>
</p>

One agent writes the code. The other one checks it. You stay in one chat.

![Claude Code fixes a bug, Codex reviews it and finds a missed case, Claude Code fixes that too](docs/images/demo.gif)

<sub>The real xframe window and a real small bug. The agents' words are scripted for the demo; the edits and test runs are real.</sub>

## Why use it

- **One chat for both.** Press <kbd>Tab</kbd> to pick who gets your next message. xframe tells each agent what the other one did.
- **A second opinion in one step.** `/review` asks the other agent to check the last reply.
- **See what really happened.** xframe lists the files that changed and the commands that ran, apart from what the agent says it did.
- **Your chats are saved.** They stay on your computer, and you can search them.

xframe has no AI model of its own. It runs the `claude` and `codex` programs you already have, with your own sign-in.

## Install

You need **Linux**, **Python 3.11+**, **git**, and [Claude Code](https://code.claude.com/docs/en/setup), [Codex](https://developers.openai.com/codex/cli/), or both.

```sh
git clone https://github.com/santoshkalluri/xframe.git ~/xframe
cd ~/xframe
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p ~/.local/bin && ln -s "$PWD/xframe" ~/.local/bin/xframe
export PATH="$HOME/.local/bin:$PATH"
```

Then check your agents and start:

```sh
xframe setup
cd ~/your-project
xframe
```

## The five things to know

| Do this | To |
| --- | --- |
| <kbd>Tab</kbd> | switch between Claude Code and Codex |
| `/review` | have the other agent check the last reply |
| `/evidence` | see which files changed and which commands ran |
| `/find words` | search your old chats |
| <kbd>Esc</kbd> | stop a reply |

Type `/` to see every command.

## A closer look

**Ask for a second opinion.** Codex runs the code itself and finds a case Claude Code missed.

![Codex reviews Claude Code's fix and asks for a revision](docs/images/review.png)

**Check what was really done.** The files and commands xframe saw during the reply.

![The evidence list under a reply](docs/images/evidence.png)

**Find it again later.** Search every saved chat.

![Search results over saved chats](docs/images/find.png)

## How it works

You type once. xframe passes your message to the agent you picked, watches what changes in your project, and saves the chat.

![xframe sits between you and the two agents, checks the project folder and saves the chat](docs/images/architecture.png)

[How xframe works](docs/ARCHITECTURE.md) explains each part.

## Before you start

- **Your settings apply.** Agents work with the permissions you gave them in Claude Code and Codex. xframe adds no fence of its own.
- **It uses your plan.** Every message counts, and reviews and hand-overs send extra ones.
- **Voice is on at first.** It keeps a hidden Claude Code session open so you can hold Space to talk. `/voice off` turns it off.
- **It installs a small background service** that warns you when disk or memory runs low.
- **It will not make the agents smarter.** In the author's own small tests it made no measurable difference. Use it for the one window and the record.

[Good to know](docs/DETAILS.md) covers permissions, what is stored, the service, voice and how to uninstall.

## License

[MIT](LICENSE)
