"""Every main screen at a given width, as plain text (used by test_step5 and by hand)."""

import asyncio

from test_app import plain_screen, ready, send
from ui.app import XframeApp


SCREENS = ("welcome", "help", "usage", "toolfail", "trust", "sessions", "agents")


async def capture(box, width, height=40):
    shots = {}
    app = XframeApp(box.db, box.workspace)
    async with app.run_test(size=(width, height)) as pilot:
        await ready(pilot, app)
        for _ in range(100):
            if all(s.state != "checking" for s in app.welcome.facts["agents"]):
                break
            await pilot.pause(0.05)
        shots["welcome"] = plain_screen(app)
        for name, command in (("help", "/help"), ("usage", "/usage"), ("trust", "/trust")):
            app.composer.set_value(command)
            await pilot.press("enter")
            await pilot.pause(0.3)
            shots[name] = plain_screen(app)
            if app.chooser.is_open:
                await pilot.press("escape")
        await send(pilot, app, "check [fake:toolfail]")
        shots["toolfail"] = plain_screen(app)
        for name, command in (("sessions", "/sessions"), ("agents", "/agents")):
            app.composer.set_value(command)
            await pilot.press("enter")
            await pilot.pause(0.3)
            shots[name] = plain_screen(app)
            await pilot.press("escape")
    return shots


def run(box, width, height=40):
    return asyncio.run(capture(box, width, height))
