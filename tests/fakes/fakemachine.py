"""Stand-in for docker, podman, virsh and VBoxManage (controller/machines.py). Started as one of
those names. What "runs" is kept in FAKE_MACHINES (a JSON file {"docker": [[id, name], ...], ...}).
Only the read-only list commands and the stop commands xframe uses are known; every call is logged
to FAKE_LOG as {"agent": "machine", "argv": [tool, ...]}. FAKE_MACHINE_FAIL=<tool>: that tool errors."""
import json
import os
import sys


def main(tool, args):
    log = os.environ.get("FAKE_LOG")
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps({"agent": "machine", "argv": [tool, *args]}) + "\n")
    if os.environ.get("FAKE_MACHINE_FAIL") == tool:
        print(f"ghost{os.getpid()}\tghost{os.getpid()}")   # output that must not count: the tool failed
        sys.stderr.write(f"{tool}: cannot connect\n")
        return 1
    path = os.environ.get("FAKE_MACHINES")
    state = json.load(open(path)) if path and os.path.exists(path) else {}
    running = state.get(tool, [])
    if args[:1] in (["ps"], ["list"]):
        for ident, name in running:
            if tool in ("docker", "podman"):
                print(f"{ident}\t{name}")
            elif tool == "virsh":
                print(name)
            else:
                print(f'"{name}" {{{ident}}}')
        return 0
    target = {"docker": args[1:2], "podman": args[1:2], "virsh": args[1:2], "VBoxManage": args[1:2]}[tool]
    if args[:1] in (["stop"], ["shutdown"], ["controlvm"]) and target:
        left = [item for item in running if target[0] not in item]
        if len(left) == len(running):
            sys.stderr.write(f"Error: No such container: {target[0]}\n")
            return 1
        state[tool] = left
        json.dump(state, open(path, "w"))
        print(target[0])
        return 0
    sys.stderr.write(f"{tool}: not known to the stand-in: {args}\n")
    return 2


def start(tool, ident, name):
    """Used by the stand-in agent: something it "started"."""
    path = os.environ["FAKE_MACHINES"]
    state = json.load(open(path)) if os.path.exists(path) else {}
    state.setdefault(tool, []).append([ident, name])
    json.dump(state, open(path, "w"))


if __name__ == "__main__":
    sys.exit(main(os.path.basename(sys.argv[0]), sys.argv[1:]))
