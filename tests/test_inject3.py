"""Regression cases for skill decisions, receipts and the real terminal."""
import asyncio
import json
import os
from pathlib import Path
import shlex
import signal
import unittest
from unittest.mock import patch

from helpers import Sandbox
import history
import skills
from test_catchup import add_entry, talk
from test_inject1 import HEADER, TASK, block_types, make_skill
from test_p5_send import last_prompt
from test_review import line_mode
from test_route1 import TMUX, terminal, turns
from ui.app import Outgoing
from workspace import Workspace


LONG_NAME = "alpha-archive-inspection-labeled-paper-envelope-counting-in-records"
MOTION = "Use the motion skill."


def keep(name, text):
    if folder := os.environ.get("INJECT3_CAPTURES"):
        Path(folder, name + ".txt").write_text(text)


def deliveries(box):
    return "".join(f"--- {call['agent']} ---\n{call['argv'][-1]}\n\n" for call in box.turn_calls())


class SkillRules(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.ws = Workspace(self.box.db, self.box.workspace)
        self.ws.set_agent("claude")
        self.skill = make_skill(self.box.claude_home, "motion", "Generated animation guidance.")

    def saved(self, kind="user"):
        return [data for event, data in history.turn_events(self.box.db, self.ws.turn_id) if event == kind]

    def prepare(self, message, agent="claude"):
        return asyncio.run(skills.prepare(self.box.db, self.box.workspace, None, agent, message))

    def test_n1_only_affirmative_skill_requests(self):
        cases = (
            (True, MOTION),
            (True, "Please use motion skill now."),
            (True, "Try the motion skill."),
            (True, "Use the motion skill to check these panes."),
            (True, "Use the motion skill to animate the stopwatch."),
            (True, "Use the skill motion for the preview."),
            (True, "Check these panes with the motion skill."),
            (True, "With the motion skill."),
            (True, "This looks broken. Use the motion skill."),
            (True, "/motion"),
            (True, "pls /motion."),
            (True, "What next? /motion"),
            (False, "Do not use the motion skill."),
            (False, "Don't use the motion skill."),
            (False, "Don’t use the motion skill."),
            (False, "Never use the motion skill."),
            (False, "The motion skill is forbidden."),
            (False, "I forbid use of the motion skill."),
            (False, "Work without the motion skill."),
            (False, "Skip the motion skill."),
            (False, "Stop using the motion skill."),
            (False, "Avoid the motion skill."),
            (False, "No motion skill today."),
            (False, "Use plain transitions instead of the motion skill."),
            (False, "Use plain transitions rather than the motion skill."),
            (False, "Use any skill except the motion skill."),
            (False, "What does the motion skill do?"),
            (True, "Could you use the motion skill?"),      # how the owner asks for things
            (False, "Could you explain the motion skill?"),
            (False, "What does the motion skill do"),
            (False, "Use the motion skill later, after I approve."),
            (False, "After I approve, use the motion skill."),
            (False, "Use the motion skill once I approve."),
            (False, "When I approve, use the motion skill."),
            (False, "Use the motion skill if I approve."),
            (False, "The motion skill is interesting."),
            (False, "Use plain transitions since I use the motion skill every day."),
            (False, "Never /motion"),
            (False, "Skip /motion"),
            (False, "Do not use /motion."),
            (False, "See https://example.test/motion for skill details."),
            (False, "Look at [motion](./notes.md) for the skills."),
        )
        for expected, message in cases:
            with self.subTest(message=message):
                hint, _ = self.prepare(message)
                self.assertEqual(bool(hint and hint.kind == "named"), expected)
        for message in ("No motion skill.", "What does the motion skill do?", "Use the motion skill later."):
            with self.subTest(reason=message):
                self.assertEqual(self.prepare(message), (None, "nothing: the owner did not ask to use motion now"))

    def test_n2_failed_and_unfinished_sends_do_not_advance_cadence(self):
        talk(self.ws, TASK)
        for _ in range(4):
            talk(self.ws, "Okay.")
        with patch.object(self.ws.adapter, "send_message", side_effect=OSError("generated failure")):
            with self.assertRaisesRegex(OSError, "generated failure"):
                talk(self.ws, "/motion")
        catalog = skills.INDEX.load(self.box.workspace)
        item = catalog.names["motion"][0]
        log = history.TurnLog(self.box.db, self.ws.session, "claude")
        log.event("user", text="/motion", skill_hint={"kind": "named", "name": "motion"})
        log.event("skill_access", keys=[item.resource])
        log.finish(None, "interrupted")
        talk(self.ws, TASK)
        self.assertEqual(block_types(last_prompt(self.box)), [])
        talk(self.ws, TASK)
        self.assertEqual(block_types(last_prompt(self.box)), ["cue"])

    def test_n3_uses_resolved_skill_files_only(self):
        decoy = make_skill(self.box.workspace / "other", "motion", "Unrelated page.")
        link = self.box.workspace / "alias.md"
        link.symlink_to(self.skill)
        q = lambda path: shlex.quote(str(path))
        cases = (
            ("claude", MOTION, f"cat {q(decoy)}", False),
            ("claude", TASK, f"cat {q(decoy)}", []),
            ("codex", MOTION, f"cat {q(link)}", True),
            ("codex", MOTION, "sh -c " + shlex.quote(f"cat {q(self.skill)}"), True),
            ("codex", MOTION, "bash -lc " + shlex.quote(f"sed -n 1,80p {q(self.skill)}"), True),
        )
        for agent, message, command, expected in cases:
            with self.subTest(command=command, message=message):
                self.ws = Workspace(self.box.db, self.box.workspace)
                self.ws.set_agent(agent)
                with patch.dict(os.environ, {"FAKE_BOOK_LITERAL": json.dumps([(command, str(self.box.workspace))])}):
                    talk(self.ws, message + " [fake:bookliteral]")
                user, = self.saved()
                self.assertEqual(user.get("skill_used"), expected)
                if expected is False:
                    self.assertNotIn("used motion", skills.saved_row(user))
        out = line_mode(self.box, "/skills")
        self.assertIn("cues sent 1 · cues followed by skill use 0", out)
        self.assertIn("motion · claude home · named 1 · used 0", out)

    def test_n4_receiver_wins_when_the_other_catalog_is_full(self):
        claude = make_skill(self.box.workspace / ".claude", "control", "Claude folder copy.")
        codex = make_skill(self.box.workspace / ".agents", "control", "Codex folder copy.")
        for number in range(skills.MAX_ENTRIES - 1):
            make_skill(self.box.workspace / ".claude", f"extra-{number}", "Fills the Claude catalog.")
        hint, _ = self.prepare("Use the control skill.", "codex")
        self.assertIn(f"read “{codex}” first", hint.block)
        self.assertIn("Codex folder copy.", hint.block)
        self.assertNotIn(str(claude), hint.block)

    def test_n4_pins_follow_the_receiver(self):
        claude = make_skill(self.box.workspace / ".claude", "control", "Claude folder copy.")
        codex = make_skill(self.box.codex_home, "control", "Codex home copy.")
        self.assertIn("pinned", line_mode(self.box, "/skills pin control"))
        hint, _ = self.prepare(TASK, "codex")
        self.assertIn(f"control: “{codex}”", hint.block)
        self.assertNotIn(str(claude), hint.block)

    def test_n5_block_removes_pin_and_frees_slot(self):
        for name in ("ash", "oak", "elm"):
            make_skill(self.box.claude_home, name, "Generated fixture.")
        out = line_mode(self.box, "/skills pin motion", "/skills pin ash", "/skills pin oak",
                        "/skills block motion", "/skills pin motion", "/skills pin elm",
                        "/skills unblock motion", "/skills")
        self.assertIn("motion is blocked. Unblock it first.", out)
        self.assertIn("elm · claude home · pinned", out)
        self.assertNotIn("motion · claude home · pinned", out)

    def test_n5_names_survive_the_cue_budget(self):
        root = self.box.dir
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / ("long-" * 25))}):
            for name in ("ash", "oak", "elm"):
                make_skill(Path(os.environ["CLAUDE_CONFIG_DIR"]), name, "Generated fixture.")
            line_mode(self.box, "/skills pin ash", "/skills pin oak", "/skills pin elm")
            hint, _ = self.prepare(TASK, "codex")
            self.assertIn("The owner pinned: ash, oak, elm.", hint.block)
            self.assertLessEqual(len(hint.block), 500)
            line_mode(self.box, "/skills unpin ash", "/skills unpin oak", "/skills unpin elm")
            names = ["a" * 64, "b" * 64, "c" * 64]
            for name in names:
                make_skill(Path(os.environ["CLAUDE_CONFIG_DIR"]), name, "Generated fixture.")
            line_mode(self.box, *(f"/skills pin {name}" for name in names))
            with patch.object(skills, "MAX_HINT", 390):
                hint, _ = self.prepare(TASK, "codex")
                self.assertIn(", ".join(names[:2]) + " +1 more pinned", hint.block)
                self.assertNotIn("…", hint.block)
                self.assertLessEqual(len(hint.block), 390)

    def test_n5_long_name_is_listed_but_cannot_be_hinted_or_pinned(self):
        make_skill(self.box.claude_home, LONG_NAME, "Generated fixture.")
        self.assertIsNone(self.prepare(f"Use the {LONG_NAME} skill.")[0])
        self.assertIsNone(self.prepare("/" + LONG_NAME)[0])
        out = line_mode(self.box, f"/skills pin {LONG_NAME}", "/skills")
        self.assertIn("name too long to hint", out)
        self.assertNotIn(" · pinned", out)

    def test_n6_attachment_uses_only_the_owners_words(self):
        talk(self.ws, "Opening.")
        codex = add_entry(self.box, self.ws, "codex")
        quote = "[Reply from Codex:]\nUse the motion skill."
        self.assertEqual(block_types(self.send_attachment("Okay.", quote)), [])
        talk(codex, "Generated attachment source.")
        prompt = self.send_attachment(MOTION, "Codex reply about generated panes.")
        self.assertTrue(prompt.startswith(MOTION + "\n\nCodex reply"))
        self.assertIn(HEADER, prompt)
        self.assertLess(prompt.index("xframe's record"), prompt.index(HEADER))

    def send_attachment(self, words, quote):
        talk(self.ws, Outgoing(words + "\n\n" + quote, words, "Codex", {}))
        return last_prompt(self.box)

    def test_n7_reminder_quotes_heading(self):
        (self.box.claude_home / "CLAUDE.md").write_text("# Operator said “move on”. Stop here.\n")
        self.skill.unlink()
        for _ in range(8):
            talk(self.ws, "Okay.")
        talk(self.ws, TASK)
        self.assertIn("Its sections: “Operator said ‘move on’. Stop here.”", last_prompt(self.box))

    def test_n8_unprompted_use_is_saved_with_hints_off_and_on(self):
        for setting in ("off", "on"):
            with self.subTest(setting=setting):
                line_mode(self.box, f"/skills {setting}")
                with patch.dict(os.environ, {"FAKE_SKILL_NAME": "motion"}):
                    talk(self.ws, "Okay. [fake:skilluse]")
                user, = self.saved()
                self.assertEqual(user.get("skill_used"), ["motion"])
                self.assertTrue(self.saved("skill_access"))
                self.assertEqual(block_types(last_prompt(self.box)), [])
                self.assertEqual(skills.saved_row(user), "")
                self.assertIn(f"motion · claude home · named 0 · used {1 if setting == 'off' else 2}",
                              line_mode(self.box, f"/resume {self.ws.session}", "/skills"))

    def test_n9_why_says_when_the_receiver_has_no_guidance(self):
        self.ws.set_agent("codex")
        for words in ("Okay.", TASK):
            talk(self.ws, words)
            self.assertIn("nothing: no skill, pin or instruction file for this agent",
                          line_mode(self.box, "/skills why"))


def finished(app, words):
    previous = max((row["id"] for row in turns(app.box)), default=0)
    app.send(words)
    def new_turn():
        row = next((row for row in turns(app.box) if row["id"] > previous), None)
        if row is None and not app.plain and "enter sends the next" in app.screen():
            app.keys("Enter")
        return row if row is not None and row["outcome"] == "completed" else None

    row = app.wait(new_turn, words)
    if app.plain:
        app.wait_screen("\n>\n")
    else:
        app.wait(lambda: "esc interrupt" not in app.screen(), "reply finished")
    return row


@unittest.skipUnless(TMUX, "tmux is required")
class TerminalReceipts(unittest.TestCase):
    def test_wide_keys_show_decoy_read_gets_no_use_credit(self):
        with Sandbox(awareness=True) as box:
            make_skill(box.claude_home, "motion", "Generated animation guidance.")
            decoy = make_skill(box.workspace / "other", "motion", "Unrelated page.")
            command = f"cat {shlex.quote(str(decoy))}"
            with patch.dict(os.environ, {"FAKE_BOOK_LITERAL": json.dumps([(command, str(box.workspace))])}), \
                    terminal(box) as app:
                app.send("/claude")
                finished(app, MOTION + " [fake:bookliteral]")
                named = app.wait_screen("Finished the generated reply.")
                keep("146x32-decoy-named", named)
                finished(app, TASK + " [fake:bookliteral]")
                app.send("/skills")
                totals = app.wait_screen("motion · claude home · named 1 · used 0")
                keep("146x32-decoy-totals", totals)
                keep("146x32-decoy-received", deliveries(box))
                self.assertIn("hint: skill motion (named) · none used", named)
                self.assertIn("cue: decide on a skill · none used", totals)
                self.assertIn("cues sent 1 · cues followed by skill use 0", totals)

    def test_narrow_keys_show_refusal_attachment_and_recipient_pins(self):
        with Sandbox(awareness=True) as box:
            make_skill(box.workspace / ".claude", "motion", "Claude animation guidance.")
            local = make_skill(box.workspace / ".agents", "motion", "Codex animation guidance.")
            link = box.workspace / "animation-notes.md"
            link.symlink_to(local)
            for name in ("ash", "oak", LONG_NAME):
                make_skill(box.claude_home, name, "Generated fixture.")
            directory = "elm-" + "catalog-" * 18
            elm = make_skill(box.claude_home, directory, "Generated fixture.")
            elm.write_text(elm.read_text().replace(f"name: {directory}", "name: elm"))
            command = "sh -c " + shlex.quote(f"cat {shlex.quote(str(link))}")
            with patch.dict(os.environ, {"FAKE_BOOK_LITERAL": json.dumps([(command, str(box.workspace))])}), \
                    terminal(box) as app:
                app.tmux("resize-window", "-t", "chat:0", "-x", "90", "-y", "24")
                app.send("/claude")
                finished(app, "Do not use the motion skill.")
                app.send("/skills why")
                keep("90x24-refusal", app.wait_screen("Last addition decision:"))
                for name in ("motion", "ash", "oak"):
                    app.send("/skills pin " + name)
                    app.wait_screen(f"“{name}” pinned.")
                app.send("/skills block oak")
                app.wait_screen("“oak” blocked.")
                app.send("/skills pin oak")
                app.wait(lambda: "Unblock it first." in app.screen() or app.screen().count("“oak” pinned.") == 2,
                         "pin decision")
                keep("90x24-pin-block", app.screen())
                app.send("/skills pin elm")
                app.wait(lambda: "“elm” pinned." in app.screen() or "already has three pins" in app.screen(),
                         "released pin slot")
                app.send("/skills pin " + LONG_NAME)
                app.send("/skills")
                keep("90x24-skill-list", app.wait_screen("cues followed by skill use"))
                app.keys("Tab")
                app.wait_screen("Message Codex")
                app.keys("C-r")
                app.wait_screen("is attached")
                finished(app, MOTION + " [fake:bookliteral]")
                keep("90x24-attached-reply", app.screen())
                finished(app, TASK)
                keep("90x24-receiver-cue", app.screen())
                keep("90x24-receiver-prompts", deliveries(box))
                refusal, named, cue = [call["argv"][-1] for call in box.turn_calls()]
                self.assertEqual(block_types(refusal), [])
                self.assertTrue(named.startswith(MOTION))
                self.assertIn("[Reply from Claude Code", named)
                self.assertIn("Codex animation guidance.", named)
                self.assertIn(f"read “{local}” first", named)
                self.assertIn("The owner pinned: motion, ash, elm.", cue)
                self.assertIn(f"motion: “{local}”", cue)
                self.assertNotIn(str(elm), cue)

    def test_plain_keys_show_unused_agent_baseline_use_and_quoted_reminder(self):
        with Sandbox(awareness=True, FAKE_SKILL_NAME="motion") as box, terminal(box, plain=True) as app:
            motion = make_skill(box.claude_home, "motion", "Generated animation guidance.")
            (box.claude_home / "CLAUDE.md").write_text("# Operator said “move on”. Stop here.\n")
            app.send("/codex")
            finished(app, TASK)
            app.send("/skills why")
            why = app.wait_screen("Last addition decision:")
            keep("plain-no-guidance", why)
            app.send("/claude")
            app.send("/skills off")
            app.wait_screen("Skill hints are off.")
            row = finished(app, "Okay. [fake:skilluse]")
            baseline = app.screen()
            keep("plain-off-use", baseline)
            app.send("/skills")
            keep("plain-off-totals", app.wait_screen("motion · claude home · named 0 · used 1"))
            app.send("/skills on")
            app.wait_screen("Skill hints are on.")
            motion.unlink()
            for _ in range(7):
                finished(app, "Okay.")
            finished(app, TASK)
            keep("plain-quoted-reminder", app.wait_screen("reminder: instruction file sections"))
            keep("plain-received", deliveries(box))
            user = next(data for kind, data in history.turn_events(box.db, row["id"]) if kind == "user")
            self.assertIn("nothing: no skill, pin or instruction file for this agent", why)
            self.assertEqual(user.get("skill_used"), ["motion"])
            self.assertNotIn("hint: skill", baseline)
            self.assertIn("Its sections: “Operator said ‘move on’. Stop here.”", last_prompt(box))

    def test_n2_stopped_named_hints_retry_in_the_same_session(self):
        for label, plain, agent, stop in (
                ("146x32-escape", False, "claude", "Escape"),
                ("90x24-alt-x", False, "codex", "M-x"),
                ("plain-ctrl-c", True, "claude", "C-c"),
                ("146x32-sigterm", False, "claude", signal.SIGTERM),
                ("90x24-kill-9", False, "codex", signal.SIGKILL)):
            with self.subTest(stop=label), Sandbox(awareness=True) as box, terminal(box, plain=plain) as app:
                if label.startswith("90"):
                    app.tmux("resize-window", "-t", "chat:0", "-x", "90", "-y", "24")
                make_skill(box.claude_home if agent == "claude" else box.codex_home,
                           "motion", "Generated animation guidance.")
                app.send("/" + agent)
                opening = finished(app, "Generated opening.")
                app.send(MOTION + " [fake:working]")
                app.wait_screen("run the " + ("parser tests" if agent == "claude" else "tests first"))
                if isinstance(stop, signal.Signals):
                    app.stop(stop)
                    app.start()
                    app.send("/sessions")
                    if not plain:
                        app.wait_screen("saved chats")
                        app.keys("Enter")
                        app.wait_screen("Generated opening.")
                else:
                    app.keys(stop)
                    app.wait(lambda: turns(box)[-1]["outcome"] == "interrupted", "interrupted turn")
                    if plain:
                        app.wait_screen("\n>\n")
                    else:
                        app.wait(lambda: "esc interrupt" not in app.screen(), "stop ready")
                retry = finished(app, MOTION)
                keep(label, app.screen())
                keep(label + "-received", deliveries(box))
                self.assertEqual(retry["native_id"], opening["native_id"])
                self.assertEqual([block_types(call["argv"][-1]) for call in box.turn_calls()[-2:]],
                                 [["named"], ["named"]])

    def test_n2_stopped_cue_and_reminder_retry(self):
        for kind in ("cue", "reminder"):
            with self.subTest(kind=kind), Sandbox(awareness=True) as box, terminal(box) as app:
                app.send("/claude")
                if kind == "cue":
                    make_skill(box.claude_home, "motion", "Generated animation guidance.")
                else:
                    (box.claude_home / "CLAUDE.md").write_text("# Generated reminder heading\n")
                for _ in range(8 if kind == "reminder" else 1):
                    finished(app, "Okay.")
                app.send(TASK + " [fake:working]")
                app.wait_screen("run the parser tests")
                app.keys("Escape")
                app.wait(lambda: turns(box)[-1]["outcome"] == "interrupted", "interrupted turn")
                app.wait(lambda: "esc interrupt" not in app.screen(), "stop ready")
                finished(app, TASK)
                keep("146x32-" + kind + "-retry", app.screen())
                keep("146x32-" + kind + "-received", deliveries(box))
                self.assertEqual([block_types(call["argv"][-1]) for call in box.turn_calls()[-2:]],
                                 [[kind], [kind]])


class OwnerPhrasing(unittest.TestCase):
    """The owner writes casually: polite questions and mid-sentence requests are requests,
    and a refusal typed without an apostrophe is still a refusal."""

    ASKS = ("use the motion skill", "pls use web-recipe skill on this", "/web-recipe", "ok now /motion",
            "with the web-recipe skill check the login", "use the motion skill, do not touch the css file",
            "i said use the web-recipe skill ok", "go ahead and use web-recipe", "run web-recipe on the staging site",
            "do this with the motion skill", "do it with the web-recipe skill",
            "could you use the web-recipe skill on the login page", "can you run /web-recipe on this",
            "ok so now use the motion skill for the button", "also use web-recipe", "could you use the motion skill?",
            "Use the Motion skill.")
    REFUSES = ("dont use the motion skill", "Don't use the motion skill.", "do not use web-recipe",
               "never use the motion skill here", "why did you not use the web-recipe skill",
               "what does the web-recipe skill do", "is the motion skill any good?", "skip web-recipe for now",
               "use the motion skill later after i say so", "use the web-recipe skill once i approve",
               "no need for the web-recipe skill", "you forgot the motion skill last time",
               "the motion of the page is weird", "stop using the web-recipe skill", "without web-recipe this time",
               "i dont want web-recipe", "can you explain the motion skill", "could you not use the web-recipe skill",
               "did you use the motion skill", "do you use the motion skill for this",
               "why did you use the web-recipe skill", "i am fed up with the motion skill",
               "you should not have to use the motion skill", "i did not say use the web-recipe skill",
               "i didnt use the web-recipe skill", "cant use the motion skill here", "please dont run web-recipe",
               "i use the motion skill every day", "we use web-recipe at work", "you use the motion skill too much")

    # Cold round 7: take-backs, postponements, questions and statements the first rule let through.
    ROUND7_ASKS = ("please review the generated notes with /web-recipe.", "check the header using /motion",
                   "dont use the motion skill, use the web-recipe skill",
                   "use the web-recipe skill. actually no, use the motion skill",
                   "dont use the motion skill. use the web-recipe skill",
                   "use the motion skill but not for the footer")
    ROUND7_REFUSES = ("use the motion skill. actually no", "use the motion skill, wait no dont use it",
                      "use the web-recipe skill, wait scratch that", "/motion actually no",
                      "use the motion skill. on second thought never mind",
                      "go ahead and use the motion skill but only once i approve",
                      "could you explain how to use the web-recipe skill?",
                      "you always use the motion skill first", "i usually use the web-recipe skill for this",
                      'the string "/motion" is in the example',
                      "do not, under any circumstances, use the motion skill",
                      "use the motion skill for the header.\n\nactually, no. do not use the motion skill",
                      "use the motion skill but actually dont use it", "use the web-recipe skill for this. actually, dont",
                      "use the motion skill tomorrow", "use the web-recipe skill, but later",
                      "i saw /motion in the docs", "we have a command called /web-recipe",
                      "write /motion in the example text", 'copy this literally: "use the motion skill"',
                      "explain what `use the web-recipe skill` means", "i used to use the motion skill",
                      "i might use the web-recipe skill myself", "wait for me to use the motion skill")

    def test_round7_last_word_wins(self):
        import skills
        from pathlib import Path
        with Sandbox() as box:
            for name in ("motion", "web-recipe"):
                folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "skills" / name
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Generated {name} skill.\n---\n")
            catalog = skills.Index().load(box.workspace)
            for expected, group in ((True, self.ROUND7_ASKS), (False, self.ROUND7_REFUSES)):
                for message in group:
                    with self.subTest(message=message):
                        addition, _ = skills.select(catalog, message, "claude", skills.Session(), set())
                        self.assertEqual(getattr(addition, "kind", None) == "named", expected)
            wanted = {"dont use the motion skill, use the web-recipe skill": "web-recipe",
                      "use the web-recipe skill. actually no, use the motion skill": "motion",
                      "dont use the motion skill. use the web-recipe skill": "web-recipe"}
            for message, name in wanted.items():
                with self.subTest(message=message):
                    addition, _ = skills.select(catalog, message, "claude", skills.Session(), set())
                    self.assertEqual(addition.item.name, name)

    def test_casual_requests_hint_and_casual_refusals_do_not(self):
        import skills
        from pathlib import Path
        with Sandbox() as box:
            for name in ("motion", "web-recipe"):
                folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "skills" / name
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Generated {name} skill.\n---\n")
            catalog = skills.Index().load(box.workspace)
            for expected, group in ((True, self.ASKS), (False, self.REFUSES)):
                for message in group:
                    with self.subTest(message=message):
                        addition, _ = skills.select(catalog, message, "claude", skills.Session(), set())
                        self.assertEqual(getattr(addition, "kind", None) == "named", expected)


class LinkedHomeSkills(unittest.TestCase):
    """The owner keeps most skills as links from the agent's home to one shared folder."""

    def test_a_link_in_the_agents_home_counts_inside_the_owners_home_only(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import skills
        import trust
        with Sandbox() as box, tempfile.TemporaryDirectory() as tmp:
            home = Path(trust.real(tmp)) / "home"
            for place, name in ((home / "shared", "linked-draw"), (Path(trust.real(tmp)) / "elsewhere", "far-away")):
                folder = place / name
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Generated {name} skill.\n---\n")
                for agent_home in (os.environ["CLAUDE_CONFIG_DIR"], os.environ["CODEX_HOME"]):
                    (Path(agent_home) / "skills").mkdir(parents=True, exist_ok=True)
                    (Path(agent_home) / "skills" / name).symlink_to(folder, target_is_directory=True)
            project = Path(box.workspace) / ".claude" / "skills"
            project.mkdir(parents=True)
            (project / "project-link").symlink_to(home / "shared" / "linked-draw", target_is_directory=True)
            with patch.object(skills, "owner_home", lambda: home, create=True):
                catalog = skills.Index().load(box.workspace)
                found = {(item.agent, item.name) for item in catalog.entries}
                self.assertEqual(found, {("claude", "linked-draw"), ("codex", "linked-draw")})
                for agent in ("claude", "codex"):
                    addition, _ = skills.select(catalog, "use the linked-draw skill and draw a router", agent,
                                                skills.Session(), set())
                    self.assertEqual(addition.kind, "named")
                    self.assertIn("linked-draw", addition.block)
                    if agent == "codex":        # Codex is pointed at the file, Claude Code at the skill's name
                        self.assertIn(str(home / "shared" / "linked-draw" / "SKILL.md"), addition.block)
