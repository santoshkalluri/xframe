# How xframe works

![How xframe works: you type in one window; xframe passes the message to Claude Code or Codex, checks the folder and saves the chat](images/architecture.png)

## What happens when you send a message

1. You type in **the window** and press Enter.
2. **One chat** decides which agent gets it. If the other agent did something since, a short record of that goes along.
3. The agent's **adapter** starts your own `claude` or `codex` program in your project folder and reads its output as it arrives.
4. xframe looks at the folder before and after the reply. Together with the commands the agent reported, that becomes the "xframe saw" line.
5. Your message, the reply and what xframe saw are **saved** on your computer.
6. `/review` sends that reply and what xframe saw to the other agent, and shows its verdict.

The agents do the thinking. xframe keeps the record.

## Where things are

| Part | Files | What it does |
| --- | --- | --- |
| Start | `cli.py` | reads the command line and opens the window |
| Window | `ui/`, `linemode.py` | the full-screen window, and a plain mode for simple terminals |
| Chat | `workspace.py`, `waiting.py` | the current agent, the running reply, waiting messages |
| Adapters | `agents/` | everything that is special to one agent; a new agent goes here |
| Hand-overs | `catchup.py`, `aware.py`, `fresh.py` | what one agent is told about the other's work |
| Checks | `chat_evidence.py`, `folder_snapshot.py`, `review.py` | changed files, commands that ran, reviews |
| Saved chats | `sessions.py`, `history.py`, `saved_find.py` | the SQLite record and `/find` |
| Safety | `trust.py`, `redact.py`, `textsafe.py` | folder trust, masking secrets, cleaning text for the screen |
| Jobs and teams | `controller/`, `ui/jobs.py`, `ui/team.py` | a plan you approve, a worker per task, a check per task |
| Background | `watch_service.py`, `machine_watch.py` | warnings about disk space and memory |

The [guide](GUIDE.md) covers every feature in detail.
