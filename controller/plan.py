"""Asking an agent for a task list, and reading its answer. The answer is only a proposal:
nothing is created from it until the user approves (store.create_job, store.approve_job)."""

import json
import re

MAX_TASKS = 30


class PlanError(Exception):
    """The answer cannot be used. Nothing was created."""


def plan_prompt(description, agent_ids, folder):
    names = ", ".join(f'"{a}"' for a in agent_ids)
    return (
        f"Plan this job as a short list of tasks. Do not do the work and do not change any file: only plan.\n\n"
        f"Job: {description}\n"
        f"Folder: {folder}\n\n"
        f"Answer with a JSON list and nothing else. Each item:\n"
        f'  {{"task": "what to do, in one or two sentences",\n'
        f'   "agent": one of {names},\n'
        f'   "after": [numbers of the tasks (1 = the first) that must be accepted before this one starts],\n'
        f'   "check": "one shell command, run in the folder, whose exit code shows the task is done, '
        f'or an empty string"}}\n'
        f"Keep it to the tasks really needed (at most {MAX_TASKS}). Tasks run one at a time."
    )


def _json_part(text):
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", text or "", re.S)
    if fenced:
        return fenced.group(1)
    start, end = (text or "").find("["), (text or "").rfind("]")
    if start < 0 or end < start:
        raise PlanError("The answer has no task list (a JSON list was asked for).")
    return text[start:end + 1]


def parse_plan(text, agent_ids):
    """The agent's answer -> [{description, agent, after (0-based positions), check}], or
    PlanError with a plain reason. A list with any wrong item is refused whole."""
    try:
        items = json.loads(_json_part(text))
    except json.JSONDecodeError as exc:
        raise PlanError(f"The task list is not valid JSON ({exc.msg}, line {exc.lineno}).") from None
    if not isinstance(items, list) or not items:
        raise PlanError("The answer is not a list of tasks, or the list is empty.")
    if len(items) > MAX_TASKS:
        raise PlanError(f"The list has {len(items)} tasks; at most {MAX_TASKS} are taken.")
    tasks = []
    for number, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise PlanError(f"Task {number} is not an object with task, agent, after, check.")
        description = item.get("task")
        if not isinstance(description, str) or not description.strip():
            raise PlanError(f"Task {number} has no text.")
        agent = item.get("agent")
        if agent not in agent_ids:
            raise PlanError(f"Task {number} names an unknown agent {agent!r} (known: {', '.join(agent_ids)}).")
        after = item.get("after") or []
        if not isinstance(after, list) or not all(isinstance(a, int) and not isinstance(a, bool) for a in after):
            raise PlanError(f"Task {number}: \"after\" must be a list of task numbers.")
        for other in after:
            if not 1 <= other <= len(items):
                raise PlanError(f"Task {number} comes after task {other}, which is not in the list.")
            if other == number:
                raise PlanError(f"Task {number} comes after itself.")
        check = item.get("check") or ""
        if not isinstance(check, str):
            raise PlanError(f"Task {number}: \"check\" must be a command line or empty.")
        tasks.append({"description": description.strip(), "agent": agent,
                      "after": sorted({a - 1 for a in after}), "check": check.strip() or None})
    _refuse_loops(tasks)
    return tasks


def _refuse_loops(tasks):
    state = {}                                  # 1: being visited, 2: done

    def visit(index, path):
        if state.get(index) == 2:
            return
        if state.get(index) == 1:
            loop = path[path.index(index):] + [index]
            raise PlanError("The order makes a loop: " + " after ".join(f"task {i + 1}" for i in loop) + ".")
        state[index] = 1
        for other in tasks[index]["after"]:
            visit(other, path + [index])
        state[index] = 2

    for index in range(len(tasks)):
        visit(index, [])
