"""Containers and VMs a try left running (the owner's clean-up decision, part 2).

Before and after a try xframe lists what runs, with each tool's own read-only list command and a
short time limit: docker, podman, virsh, VBoxManage. A tool that is not installed, errors or is too
slow is skipped silently. What runs after the try and did not before is shown on the task's card;
it is stopped only when the owner says so, through that same tool. Anything that was running
before the try is never offered.
"""

import os
import shutil
import subprocess

LIST_SECONDS = 3
STOP_SECONDS = 60

# tool: (what it runs, its read-only list command)
TOOLS = {
    "docker": ("container", ["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"]),
    "podman": ("container", ["podman", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"]),
    "virsh": ("VM", ["virsh", "list", "--name"]),
    "VBoxManage": ("VM", ["VBoxManage", "list", "runningvms"]),
}


def _parse(tool, text):
    """[(id, name)] from a list command's output."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if tool in ("docker", "podman"):
            ident, _, name = line.partition("\t")
            out.append((ident, name or ident[:12]))
        elif tool == "virsh":
            out.append((line, line))
        else:                                              # "name" {uuid}
            name, _, rest = line.rpartition(" ")
            out.append((rest.strip("{}"), name.strip().strip('"') or rest))
    return out


def running():
    """{"tool:id": {"tool", "kind", "id", "name"}} of what runs now. Tools that are missing or
    fail are left out (never an error). XFRAME_NO_MACHINES=1: nothing is looked at."""
    if os.environ.get("XFRAME_NO_MACHINES"):
        return {}
    found = {}
    for tool, (kind, argv) in TOOLS.items():
        if shutil.which(tool) is None:
            continue
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=LIST_SECONDS,
                                    stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        for ident, name in _parse(tool, result.stdout):
            found[f"{tool}:{ident}"] = {"tool": tool, "kind": kind, "id": ident, "name": name}
    return found


def new_since(before, after):
    """What runs after and did not before (by tool and id), in a stable order."""
    return [after[key] for key in sorted(after) if key not in before]


def stop(item):
    """Stop one container or VM through its own tool. (True, plain words) or (False, why)."""
    tool, ident, name = item["tool"], item["id"], item["name"]
    argv = {"docker": ["docker", "stop", ident], "podman": ["podman", "stop", ident],
            "virsh": ["virsh", "shutdown", ident],
            "VBoxManage": ["VBoxManage", "controlvm", ident, "acpipowerbutton"]}[tool]
    words = f"the {tool} {item['kind']} {name}"
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=STOP_SECONDS,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not stop {words}: {exc}"
    if result.returncode != 0:
        why = (result.stderr or result.stdout).strip().splitlines()
        return False, f"Could not stop {words}: {why[-1] if why else f'{tool} exited with {result.returncode}'}"
    if tool in ("virsh", "VBoxManage"):
        return True, f"Asked {words} to shut down (it may take a moment)."
    return True, f"Stopped {words}."
