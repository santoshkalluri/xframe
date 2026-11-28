"""While a reply's text arrives it is shown plain (the raw characters): Markdown re-built on every
piece made typing lag. When the text is finished, stopped or followed by a tool step, it becomes
Markdown exactly as before. Stand-in agents only."""

import unittest

from helpers import Sandbox

from test_app import plain_screen, until
from test_step16 import run, send


def replies(app):
    from ui.items import Reply
    return list(app.transcript.query(Reply))


class PlainWhileStreaming(unittest.TestCase):
    def test_raw_while_it_arrives_then_markdown(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "write the plan [fake:markdown]")
                await until(pilot, lambda: any(r.raw is not None and "**partial lines**" in r.source
                                               for r in replies(app)), timeout=30)
                await pilot.pause(0.3)
                during = plain_screen(app)
                plain = [r for r in replies(app) if r.raw is not None]
                await until(pilot, lambda: not app.running, timeout=60)
                await pilot.pause(0.5)
                return during, len(plain), plain_screen(app), [r.raw for r in replies(app)]
            during, streaming, after, raws = run(box, scenario, size=(146, 60))
            self.assertEqual(streaming, 1)
            self.assertIn("**partial lines**", during)              # the raw characters, as they came
            self.assertIn("## Plan for the parser fix", during)
            self.assertNotIn("**partial lines**", after)            # Markdown once it is finished
            self.assertIn("The bug is in how partial lines are buffered", after)
            self.assertIn("Plan for the parser fix", after)
            self.assertNotIn("## Plan", after)
            self.assertEqual(raws, [None] * len(raws))
            self.assertIn("The final line of this reply must stay visible.", after)

    def test_stopped_mid_stream_it_becomes_markdown_too(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "write the plan [fake:markdown]")
                await until(pilot, lambda: any(r.raw is not None and "**partial lines**" in r.source
                                               for r in replies(app)), timeout=30)
                await pilot.press("escape")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.5)
                return plain_screen(app), [r.raw for r in replies(app)]
            screen, raws = run(box, scenario, size=(146, 60))
            self.assertEqual(raws, [None] * len(raws))
            self.assertIn("The bug is in how partial lines", screen)       # (as far as it came)
            self.assertNotIn("**partial lines**", screen)


if __name__ == "__main__":
    unittest.main()
