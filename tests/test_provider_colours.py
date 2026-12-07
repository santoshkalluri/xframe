"""Each API provider is its own entry on screen: it has its own colour, never the colour of the
program it runs on (the owner could not tell silk from Claude Code)."""
import os
import unittest
from unittest import mock

from helpers import Sandbox
import agents
from agents import profiles
from ui import theme


def add(box, name, runtime):
    row, = profiles.manage(box.db, "add", name, runtime=runtime, endpoint="http://127.0.0.1:1/v1",
                           model="demo", key_env="XFRAME_PROVIDER_KEY")
    return row["id"]


class ProviderColours(unittest.TestCase):
    def colours(self, known):
        """The colour of every entry, with the terminal's own colours known or not."""
        environ = {key: value for key, value in os.environ.items() if key != "NO_COLOR"}
        with mock.patch.dict(os.environ, environ, clear=True), mock.patch.object(theme, "KNOWN", known), \
                mock.patch.dict(theme.REPORTED, {"fg": "#ffffff", "bg": "#300a24"}), \
                mock.patch.dict(theme._AGENT_COLOURS, clear=True), mock.patch.dict(getattr(theme, "_PROVIDER_PLACES", {}), clear=True):
            return {agents.name(key): str(theme.agent_colour(key)) for key in agents.ids()}

    def test_every_provider_has_a_colour_of_its_own(self):
        with Sandbox() as box:
            profiles.initialize(box.db)
            self.addCleanup(profiles.unload)
            for name, runtime in (("silk", "claude"), ("claude-api", "claude"), ("openai-api", "codex")):
                add(box, name, runtime)
            profiles.load(box.db)
            for known in (True, False):
                seen = self.colours(known)
                self.assertEqual({"Claude Code", "Codex", "silk", "claude-api", "openai-api"}, set(seen))
                self.assertEqual(len(set(seen.values())), len(seen),
                                 f"two entries share a colour (terminal colours known: {known}): {seen}")

    def test_a_provider_keeps_its_colour_whatever_is_drawn_first(self):
        with Sandbox() as box:
            profiles.initialize(box.db)
            self.addCleanup(profiles.unload)
            keys = [add(box, name, runtime) for name, runtime in
                    (("silk", "claude"), ("claude-api", "claude"), ("openai-api", "codex"))]
            profiles.load(box.db)
            first = self.colours(True)
            with mock.patch.dict(theme._AGENT_COLOURS, clear=True), mock.patch.dict(getattr(theme, "_PROVIDER_PLACES", {}), clear=True), \
                    mock.patch.object(theme, "KNOWN", True), \
                    mock.patch.dict(theme.REPORTED, {"fg": "#ffffff", "bg": "#300a24"}):
                backwards = {agents.name(key): str(theme.agent_colour(key)) for key in reversed(keys)}
            self.assertEqual(backwards, {name: first[name] for name in backwards})

    def test_the_two_programs_keep_their_colours(self):
        with Sandbox() as box:
            profiles.initialize(box.db)
            self.addCleanup(profiles.unload)
            before = self.colours(False)
            add(box, "silk", "claude")
            profiles.load(box.db)
            after = self.colours(False)
            self.assertEqual({name: after[name] for name in before}, before)


if __name__ == "__main__":
    unittest.main()
