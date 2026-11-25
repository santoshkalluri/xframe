"""Step 23: copying with the mouse, longer pickers, short own-window notes, and an own window
that ended at once stays open with its reason. Fakes only; never the real clipboard."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402
from test_step17 import Window  # noqa: E402

RECORDER = """#!/bin/sh
# A stand-in clipboard program: what it is given goes to a file named after it and its arguments.
cat > "{folder}/$(basename "$0")$(printf '_%s' "$@" | tr -c 'a-z_\\n-' '_')"
"""


def fake_programs(folder, *names):
    for name in names:
        path = Path(folder) / name
        path.write_text(RECORDER.format(folder=folder))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)


def taken(folder):
    """{file name: text} of what the stand-in clipboard programs received."""
    return {p.name: p.read_text() for p in Path(folder).iterdir() if "_" in p.name}


class ClipboardChoice(unittest.TestCase):
    def test_the_first_program_that_exists_for_the_display_is_used(self):
        from ui import clipboard
        with tempfile.TemporaryDirectory() as folder:
            fake_programs(folder, "wl-copy", "xclip", "xsel", "pbcopy")
            bare = {"PATH": folder}
            def names(env):
                return [[os.path.basename(a[0]), *a[1:]] for a in clipboard.commands({**bare, **env})]
            self.assertEqual(names({"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}), [["wl-copy"]])
            self.assertEqual(names({"DISPLAY": ":0"}), [["xclip", "-selection", "clipboard"],
                                                        ["xclip", "-selection", "primary"]])
            os.unlink(Path(folder) / "xclip")
            self.assertEqual(names({"DISPLAY": ":0"}), [["xsel", "--clipboard", "--input"],
                                                        ["xsel", "--primary", "--input"]])
            self.assertEqual(names({}), [["pbcopy"]])                    # no display: the Mac one
            os.unlink(Path(folder) / "pbcopy")
            self.assertEqual(names({}), [])
            self.assertTrue(all(a[0].startswith(folder) for a in clipboard.commands({**bare, "DISPLAY": ":0"})))

    def test_copy_gives_the_text_to_clipboard_and_primary(self):
        from ui import clipboard
        with tempfile.TemporaryDirectory() as folder:
            fake_programs(folder, "xclip")
            done = clipboard.copy("two\nlines", {"PATH": f"{folder}:/usr/bin:/bin", "DISPLAY": ":0"})
            self.assertEqual(done, ["xclip", "xclip"])
            self.assertEqual(taken(folder), {"xclip_-selection_clipboard": "two\nlines",
                                             "xclip_-selection_primary": "two\nlines"})


class SelectionToText(unittest.TestCase):
    def test_band_reply_and_a_selection_over_several_lines(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from textual.geometry import Offset
                from textual.selection import Selection
                from ui.items import Reply, UserMessage
                await to(pilot, app, "claude")
                await send(pilot, app, "remember PLUM-204\nand the second line [fake:lines]")
                await settle(pilot, app, 1)
                band = app.query(UserMessage).last()
                reply = app.query(Reply).last()
                found = {}
                screen = app.screen
                screen.selections = {band: Selection(None, None)}
                found["band"] = app.selected_text()
                screen.selections = {band: Selection(Offset(0, 0), Offset(200, 0))}
                found["band line"] = app.selected_text()          # the drawn line: no marker, no tag
                screen.selections = {w: Selection(None, None) for w in reply.query("MarkdownParagraph")}
                found["reply"] = app.selected_text()
                screen.selections = {band: Selection(None, None),
                                     **{w: Selection(None, None) for w in reply.query("MarkdownParagraph")}}
                found["both"] = app.selected_text()
                from ui.items import Line, ReplyBlock
                meta = [w for w in app.query(ReplyBlock).last().query(Line) if getattr(w, "meta", False)][-1]
                screen.selections = {w: Selection(None, None) for w in meta.query("*") if w.allow_select}
                found["meta"] = app.selected_text()
                screen.selections = {}
                return found, reply.source
            found, source = run(box, scenario)
        self.assertEqual(found["band"], "remember PLUM-204\nand the second line [fake:lines]")
        self.assertEqual(found["band line"], "remember PLUM-204")
        self.assertIn("FIRST: LANTERN", found["reply"])
        self.assertIn("SECOND: COBALT", found["reply"])
        self.assertIn("\n", found["reply"].strip())                      # its line breaks are kept
        self.assertNotIn("▎", found["both"])                             # no bar
        self.assertNotIn("→", found["both"])                             # no arrow tag
        self.assertNotIn("❯", found["both"])
        self.assertTrue(found["both"].startswith("remember PLUM-204\nand the second line"))
        self.assertIn("FIRST: LANTERN", found["both"])
        self.assertIn("Claude Code", found["meta"])
        self.assertNotIn("●", found["meta"])                            # the glyph in front is not copied
        for line in found["both"].splitlines():
            self.assertEqual(line, line.rstrip())                       # no padding at line ends

    def test_a_bullet_line_copies_with_one_space_as_drawn(self):
        from ui.clipboard import plain_selection
        self.assertEqual(plain_selection("•  note.txt: contains\n  •  missing.txt"), "• note.txt: contains\n  • missing.txt")
        with Sandbox() as box:
            async def scenario(pilot, app):
                from textual.selection import Selection
                from ui.items import ReplyBlock
                await to(pilot, app, "claude")
                await send(pilot, app, "read the two files")
                await settle(pilot, app, 1)
                block = app.query(ReplyBlock).last()
                lists = list(block.query("MarkdownBulletList"))
                app.screen.selections = {w: Selection(None, None) for w in lists[0].query("*") if w.allow_select}
                text = app.selected_text()
                app.screen.selections = {}
                return text, plain_screen(app)
            text, screen = run(box, scenario)
        first = text.splitlines()[0]
        self.assertTrue(first.startswith("• note.txt"), repr(first))
        self.assertIn("• note.txt", screen)                              # as the screen shows it

    def test_a_mouse_drag_copies_to_the_clipboard_and_says_copied(self):
        with Sandbox(DISPLAY=":fake-display") as box:
            fake_programs(box.bin, "xclip")

            async def scenario(pilot, app):
                from ui.items import UserMessage
                await to(pilot, app, "claude")
                await send(pilot, app, "copy me please")
                await settle(pilot, app, 1)
                band = app.query(UserMessage).last()
                await pilot.mouse_down(band, offset=(0, 0))
                await pilot.hover(band, offset=(40, 0))
                await pilot.mouse_up(band, offset=(40, 0))
                await pilot.pause(0.3)
                footer = plain_screen(app).splitlines()[-2]
                await until(pilot, lambda: len(taken(box.bin)) == 2, timeout=5)
                osc = app._clipboard
                await pilot.pause(app.COPIED_SECONDS + 0.4)
                later = plain_screen(app).splitlines()[-2]
                return footer, osc, later
            footer, osc, later = run(box, scenario)
            got = taken(box.bin)
        self.assertEqual(got, {"xclip_-selection_clipboard": "copy me please",
                               "xclip_-selection_primary": "copy me please"})
        self.assertEqual(osc, "copy me please")                         # OSC 52 as well
        self.assertRegex(footer, r"^  copied ")
        self.assertNotIn("copied", later)                               # only for a moment


def render(app, colours="truecolor"):
    """The screen as a terminal with that colour system gets it."""
    import io
    from rich.console import Console
    width, height = app.size
    out = io.StringIO()
    console = Console(width=width, height=height, file=out, force_terminal=True, color_system=colours)
    console.print(app.screen._compositor.render_update(full=True))
    return out.getvalue().replace("\x1b[", "\n\x1b[", 0)


def look_of(screen, text):
    """The SGR codes in force where `text` is drawn (the last ones before it on its line)."""
    import re
    for line in screen.splitlines():
        at = line.find(text)
        if at >= 0:
            codes = re.findall(r"\x1b\[([0-9;]*)m", line[:at])
            return codes[-1] if codes else ""
    raise AssertionError(f"{text!r} is not on the screen")


class SelectionLooks(unittest.TestCase):
    def test_a_dragged_selection_has_a_clear_background_on_the_band_and_on_a_reply(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import UserMessage
                await to(pilot, app, "claude")
                await send(pilot, app, "copy me please")
                await settle(pilot, app, 1)
                band = app.query(UserMessage).last()
                await pilot.mouse_down(band, offset=(2, 0))
                await pilot.hover(band, offset=(9, 0))
                await pilot.mouse_up(band, offset=(9, 0))
                await pilot.pause(0.3)
                on_band = render(app), None
                para = app.query("MarkdownParagraph").last()       # a second drag, on a reply
                await pilot.mouse_down(para, offset=(0, 0))
                await pilot.hover(para, offset=(10, 0))
                await pilot.mouse_up(para, offset=(10, 0))
                await pilot.pause(0.3)
                return on_band, render(app), app.screen.get_selected_text()
            (band, band256), reply, second = run(box, scenario)
        blue, white = "48;2;61;90;128", "38;2;255;255;255"
        self.assertIn(blue, look_of(band, "copy me"))                     # selected on the grey band
        self.assertIn(white, look_of(band, "copy me"))
        self.assertNotIn(blue, look_of(band, "please"))                   # the rest stays as it was
        self.assertIn("48;2;58;58;58", look_of(band, "please"))
        # A 256-colour terminal gets the nearest colours (Rich's own downgrade), still readable.
        from rich.color import Color, ColorSystem
        from ui import theme
        low = [Color.parse(c).downgrade(ColorSystem.EIGHT_BIT)
               for c in (theme.SELECTION_BACKGROUND, theme.SELECTION_FOREGROUND)]
        self.assertEqual([c.number for c in low], [60, 231])
        triplets = [c.get_truecolor() for c in low]
        self.assertGreaterEqual(theme.contrast(*(f"#{t.red:02x}{t.green:02x}{t.blue:02x}" for t in triplets)), 4.5)
        self.assertEqual(reply.count(blue), 1)                            # the second drag: only it
        self.assertNotIn(blue, look_of(reply, "copy me"))                 # the first one is gone
        self.assertTrue(second.strip())


class Pickers(unittest.TestCase):
    def test_up_to_twelve_rows_then_fewer_on_short_screens(self):
        from ui.chooser import Choice, Picker
        shown = {}
        for height in (32, 20):
            with Sandbox() as box:
                async def scenario(pilot, app):
                    picker = Picker("palette", "pick one", [Choice(n, [(f"choice {n}", None)]) for n in range(14)])
                    app.chooser.open(picker)
                    await pilot.pause(0.2)
                    return app.chooser.visible_rows(), plain_screen(app)
                shown[height] = run(box, scenario, size=(146, height))
        self.assertEqual(shown[32][0], 12)
        self.assertIn("choice 11", shown[32][1])
        self.assertNotIn("choice 12", shown[32][1])
        self.assertEqual(shown[20][0], 7)

    def test_all_of_codexs_models_are_visible_at_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "/model")
                await pilot.pause(0.4)
                return len(app.chooser.matches), app.chooser.visible_rows()
            count, rows = run(box, scenario)
        self.assertEqual(rows, count)                                    # no scrolling


class WindowNotes(unittest.TestCase):
    def test_wording(self):
        from ui.app import window_closed
        self.assertEqual(window_closed("Claude Code", "opus"), "Claude Code (opus) window closed.")
        self.assertEqual(window_closed("Claude Code"), "Claude Code window closed.")
        self.assertEqual(window_closed("Claude Code", "opus", 4.6), "Claude Code (opus) window closed after 5 s.")
        self.assertEqual(window_closed("Codex", "", 12), "Codex window closed.")

    def test_a_window_ending_at_once_stays_open_with_its_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env(FAKE_NATIVE_QUICK="1")) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello")                       # the model becomes known
                    await settle(pilot, app, 1)
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "Press Enter to close this window." in window.screen(), timeout=20)
                    await pilot.pause(1.5)
                    still = "claude" in app.windows                       # held open: not over yet
                    window.close()
                    await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                    await pilot.pause(0.3)
                    return still, plain_screen(app), app.shown_model("claude")
                still, screen, model = run(box, scenario)
                rows = box.db.execute("SELECT e.payload FROM turn_events e JOIN turns t ON t.id = e.turn_id "
                                      "WHERE e.kind = 'native'").fetchall()
            said = window.screen()
        self.assertIn("FAKE CLAUDE INTERACTIVE: started and ended", said)    # its own words stay
        self.assertRegex(said, r"Claude Code ended after \d s \(exit 0\)\. Press Enter to close this window\.")
        self.assertTrue(still)
        self.assertRegex(screen, rf"Claude Code \({model}\) window closed after \d s\.")
        self.assertNotIn("what was said there", screen)
        import json
        visit = json.loads(rows[-1]["payload"])
        self.assertLess(visit["ran"], 10)
        self.assertEqual(visit["model"], model)

    def test_old_stored_visits_show_the_short_line(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 1)
                return app.thread.id
            conversation = run(box, first)
            # A visit stored by an older XFRAME: no model, no running time in its record.
            import json
            row = box.db.execute("SELECT * FROM turns ORDER BY id DESC LIMIT 1").fetchone()
            columns = [k for k in row.keys() if k != "id"]
            values = {k: row[k] for k in columns}
            values.update(outcome="native", model=None, started=values["finished"] + 1, finished=values["finished"] + 2)
            cursor = box.db.execute(f"INSERT INTO turns ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                                    [values[k] for k in columns])
            box.db.execute("INSERT INTO turn_events (turn_id, seq, stamp, kind, payload) VALUES (?, 0, ?, 'native', ?)",
                           (cursor.lastrowid, values["finished"], json.dumps({"grew": False, "exit_code": 0})))
            box.db.commit()

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return plain_screen(app)
            screen = run(box, again)
        self.assertIn("Claude Code window closed.", screen)
        self.assertNotIn("nothing was sent there", screen)
        self.assertNotIn("not shown", screen)


if __name__ == "__main__":
    unittest.main()
