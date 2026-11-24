"""A third agent, defined only in the tests, to prove the adapter seam is real.

Registering it must make it work across XFRAME without touching any non-test file.
"""

import subprocess
import uuid

from agents.base import AgentAdapter, Capabilities, Done, Text, TextDelta, no, yes


class EchoParser:
    hold = False

    def __init__(self):
        self.parts = []

    def feed(self, event):
        if "say" in event:
            self.parts.append(str(event["say"]))
            return [TextDelta(str(event["say"]))]
        if event.get("done"):
            return [Text("".join(self.parts).strip()), Done(ok=True)]
        return []


class Echo(AgentAdapter):
    id = "echo"
    name = "Echo"
    executable = "echo-agent"

    def probe(self, path, cwd):
        version = subprocess.check_output([path, "--version"], text=True, timeout=8, cwd=cwd).split()[-1]
        return {"version": version}

    def report(self, facts):
        return Capabilities(self.id, self.name, yes(), facts.get("version", ""),
                            sessions=yes(), interactive=yes(), interrupt=yes(),
                            native=no("Echo has no terminal of its own"),
                            model=no("Echo has no model choice"),
                            effort=no("Echo has no effort setting"),
                            usage=no("Echo does not report usage"))

    def start_session(self, workspace, title):
        return str(uuid.uuid4())

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        # Echo has no model choice: if XFRAME ever passed one, this argv (and the fake CLI) would show it.
        extra = ["--model", model] if model else []
        return [self.executable, "--session", native_id, *extra, "--", prompt]

    def parser(self, native_id, workspace):
        return EchoParser()
