"""Masking regressions with generated credentials and private stand-in sessions."""

from contextlib import contextmanager
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unittest

from helpers import ROOT, Sandbox
import history
import redact
from test_app import plain_screen
from test_catchup import add_entry
from test_evidence1 import reply, saved_tool
from test_review import line_mode
from test_step16 import run, turns


MARK = "[redacted: "
JSON_HEADER = r'{\"Authorization\": \"Bearer JSONAUTH81924736\",\"Cookie\":\"s=JSONCOOKIE91573428\"}'
FOLDED = "Authorization:\n  Bearer FOLDAUTH81924736\nCookie:\n  s=FOLDCOOKIE91573428; theme=blue"
PREFIX = "ghp_" + "aB5z" * 9
JOINED = """password='SHELLFIRST8192''SHELLSECOND4736'"""
FIXTURES = (
    (JSON_HEADER, ("JSONAUTH81924736", "JSONCOOKIE91573428")),
    (FOLDED, ("FOLDAUTH81924736", "FOLDCOOKIE91573428")),
    (f"雪{PREFIX}界", (PREFIX,)),
    (JOINED, ("SHELLFIRST8192", "SHELLSECOND4736")),
)
NATIVE_SECRET = "fixture-native-81924736"
NEAR_MISS_LINE = (
    "Authorization-Status:\n  Bearers only\nCookie-Etag:\n  not a cookie\n"
    r'{\"Authorizationx\":\"Bearer short\",\"Cookie-Mode\":\"read only\"}' "\n"
    r"Authorization:\ Bearing\ example" "\n"
)
NEAR_MISSES = NEAR_MISS_LINE * ((2 << 20) // len(NEAR_MISS_LINE) + 1)


def command_for(fixture):
    # The command and the tool result independently contain the fixture.
    label = f'log="{fixture}"' if fixture == JSON_HEADER else f": <<'LABEL'\n{fixture}\nLABEL"
    return f"{label}\ncat <<'RESULT'\n{fixture}\nRESULT\nexit 7"


class Masking(unittest.TestCase):
    def masks(self, raw, expected):
        for mask in (redact.text, redact.terminal, redact.command):
            with self.subTest(mask=mask.__name__, raw=raw):
                self.assertEqual(mask(raw), expected)
                self.assertEqual(mask(expected), expected)

    def test_escaped_json_headers(self):
        for quote in ['"', r'\"', r'\\\"']:
            with self.subTest(quote=quote):
                raw = ('{"Authorization": "Bearer SECRET81924736","Cookie":"s=SECRET91573428",'
                       '"Set-Cookie": "s=SECRET456", "X-Api-Key": "SECRET123",'
                       '"X-Auth-Token":"SECRET234","X-Access-Token":"SECRET345",'
                       '"X-Api-Token":"SECRET567","Token":"SECRET678","next":"plain"}')
                masked = ('{"Authorization": "Bearer [redacted: token]","Cookie":"[redacted: cookie]",'
                          '"Set-Cookie": "[redacted: cookie]", "X-Api-Key": "[redacted: secret]",'
                          '"X-Auth-Token":"[redacted: secret]","X-Access-Token":"[redacted: secret]",'
                          '"X-Api-Token":"[redacted: secret]","Token":"[redacted: secret]","next":"plain"}')
                self.masks(raw.replace('"', quote), masked.replace('"', quote))
                if quote != '"':
                    self.masks('log="' + raw.replace('"', quote) + '"',
                               'log="' + masked.replace('"', quote) + '"')
        self.masks(r'{\"Cookie\":\"a=first\\\"second; b=third\",\"next\":\"plain\"}',
                   r'{\"Cookie\":\"[redacted: cookie]\",\"next\":\"plain\"}')
        raw = json.dumps({"Cookie": "a=fixture\\", "next": "plain"})
        expected = json.dumps({"Cookie": "[redacted: cookie]", "next": "plain"})
        for _ in range(3):
            self.masks(raw, expected)
            raw, expected = json.dumps(raw)[1:-1], json.dumps(expected)[1:-1]

    def test_folded_headers_and_bare_schemes(self):
        self.masks(FOLDED,
                   "Authorization:\n  Bearer [redacted: token]\nCookie:\n  [redacted: cookie]")
        self.masks("Cookie:\ns=FOLDCOOKIE91573428; theme=blue\nnext",
                   "Cookie:\n[redacted: cookie]\nnext")
        self.masks("Authorization:\n\tBasic Q29sZFRlc3Q6Rm9sZGVkQmFzaWM=\n"
                   "X-Api-Token:\n  \"short\"\nBearer FOLDAUTH81924736\n"
                   "Basic Q29sZFRlc3Q6Rm9sZGVkQmFzaWM=",
                   "Authorization:\n\tBasic [redacted: credentials]\n"
                   "X-Api-Token:\n  \"[redacted: secret]\"\nBearer [redacted: token]\n"
                   "Basic [redacted: credentials]")
        self.masks("curl -H 'Authorization:\n Bearer abc' -H 'Cookie:\n s=abc; Path=/' extra",
                   "curl -H 'Authorization:\n Bearer [redacted: token]' -H 'Cookie:\n "
                   "[redacted: cookie]' extra")
        self.masks('Authorization:\n  "Bearer FOLDAUTH81924736"',
                   'Authorization:\n  "Bearer [redacted: token]"')
        self.masks(r"curl -H Authorization:\ Bearer\ FOLDAUTH81924736",
                   r"curl -H Authorization:\ Bearer\ [redacted: token]")
        self.masks(r"curl -H Authorization:Basic\ YTpi extra",
                   r"curl -H Authorization:Basic\ [redacted: credentials] extra")
        self.masks("雪Cookie: sid=FOLDCOOKIE91573428", "雪Cookie: [redacted: cookie]")
        self.masks("Basic YTpi\nBasic math", "Basic [redacted: credentials]\nBasic math")

    def test_provider_prefixes_at_unicode_and_punctuation_edges(self):
        keys = (
            (PREFIX, "github token"), ("sk-" + "Ab1" * 10, "api key"),
            ("sk-ant-" + "Ab1" * 10, "api key"), ("sk-proj-" + "Ab1" * 10, "api key"),
            ("AKIA" + "AB12" * 4, "aws key"), ("ASIA" + "AB12" * 4, "aws key"),
            ("AIza" + "a" * 35, "google api key"), ("npm_" + "a" * 36, "npm token"),
            ("hf_" + "a" * 30, "hugging face token"), ("sk_live_" + "a" * 20, "stripe key"),
            ("glpat-" + "a" * 20, "gitlab token"), ("xoxb-" + "a" * 10, "slack token"),
            ("pypi-" + "a" * 50, "pypi token"), ("SG." + "a" * 16 + "." + "a" * 16, "sendgrid key"),
            ("github_pat_" + "a" * 20, "github token"), ("github_pat_" + "a_b_" * 5, "github token"),
            ("eyJaaaaaaaa.eyJbbbbbbbb.cccccccc", "token"),
            ("https://hooks.slack.com/services/ABCDE/ABCDE/ABCDE", "slack webhook"),
        )
        for key, kind in keys:
            for left, right in (("雪", "界"), ("_", "_"), ("'", "'"), ("[", "]")):
                suffix = "_" if right == "_" and kind in {
                    "api key", "gitlab token", "pypi token", "sendgrid key", "github token", "token",
                } and not key.startswith("ghp_") else ""
                # For these formats, a trailing underscore belongs to the key alphabet.
                self.masks(left + key + right, left + MARK + kind + "]" + right.removesuffix(suffix))

    def test_shell_joined_assignment_values(self):
        self.masks(JOINED + " && echo ready", "password='[redacted: secret]' && echo ready")
        self.masks("""password="abc"'def' next""", 'password="[redacted: secret]" next')
        self.masks("password='[redacted: secret]''remaining' next", "password='[redacted: secret]' next")
        self.masks(r"token=abc\ def ; echo ready", "token=[redacted: secret] ; echo ready")
        self.masks(r"""password=abc"de f"'ghi' && echo ready""", "password=[redacted: secret] && echo ready")
        self.masks("""printf '%s' 'password=fixture_value' 'unchanged argument'""",
                   """printf '%s' 'password=[redacted: secret]' 'unchanged argument'""")
        self.masks("""printf '%s' 'DB_PASSWORD="fixture_value"' 'unchanged argument'""",
                   """printf '%s' 'DB_PASSWORD="[redacted: secret]"' 'unchanged argument'""")

    def test_spaced_code_reference_parts(self):
        references = """
            token_2 v2 build2026 config.token_2 fixtures_build_2026
            fixtures_review_1648 locked20260531 mod2026.release312 tool_18472_backup
            auth2.token456 credentials_1234 session12345 v987654321
            TOKEN836288 XFRAME_2026_TOKEN settings.auth2026_default
            __token_123__ hidden_55555_data azure12345.github12345.token12345
            abcdef fixture_value TOKEN_VALUE token
            secret access_token all_letters lower_name settings.API_KEY
            config_2.ABC7 cache_23456 obj.part2026 temp_config_245_81924736
            2026_build config.2026.stable config_release_1234
        """.split()
        opaque = """
            passw0rd 9f8a7b AbCd12ef passw0rd_value fixtures_2build_2026
            config.tok2en_3 code2026build TOKEN76X2
            12fixtures_name of16the_rest Aa12BB flags_20build
            X7R938p v12beta99 authK26yz A80P84_86
            a82b_1997 has_1part salt18YAndLower signatureX9V
            H68Q9i s890be42c digest.123abc read.h0me_value user98a
            k8293m0d 640981 12ab.55cd a0a0a0 s27F9k3M
            test3ing two_words9z 10token1234 token_1A169
        """.split()
        for value in references:
            self.masks(f"secret = {value}", f"secret = {value}")
        for value in opaque:
            self.masks(f"secret = {value}", "secret = [redacted: secret]")

    def test_left_as_written(self):
        for code in ("return f(secret=secret)", "d = dict(key=value, token=tok)"):
            self.assertEqual(redact.terminal(code), code)
        for value in (
            "secret = fixtures_build_2026",
            "password = input()", "token = config.token_2", "https://example.test:8443/api/v2",
            "git show 1c52ea148cf82ba376d06ccb3944d80a5bdc75a1",
            "session 350e1ea4-44c6-4257-be75-da99fdf277bc",
            "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQ==",
            "/tmp/fixture_build_2026/file.txt", "C:\\example\\fixtures_build_2026.txt",
            "Authorization: disabled\nCookie header missing\nBasic documentation\nBearer samples",
            "return 'Cookie:'\nnext_line = ordinary_value",
            "http_cookie: str = cookie_value",
            "match request:\n    case token:\n        handle(token)",
            'password="[redacted: password]"',
            r'{\"Authorization\":\"Bearer [redacted: api key]\"}',
            "Cookie:\n  [redacted: credentials]", "curl -u user:[redacted: password]",
            r'{\"Authorization-Policy\":\"Bearer samples\",\"CookieName\":\"sid=plain\"}',
        ):
            self.masks(value, value)

    def test_large_tool_output_near_misses(self):
        # Baseline medians were 0.91 s, 1.14 s and 1.45 s on this fixture.
        for mask, limit in ((redact.text, 1.25), (redact.terminal, 1.50), (redact.command, 1.90)):
            with self.subTest(mask=mask.__name__):
                started = time.process_time()             # this process only: a busy machine does not count
                masked = mask(NEAR_MISSES)
                elapsed = time.process_time() - started
                self.assertEqual(masked, NEAR_MISSES)
                self.assertLess(elapsed, limit, f"{mask.__name__} took {elapsed:.3f}s")


class Handoffs(unittest.TestCase):
    def check_handoffs(self, fixture, secrets):
        for source, recipient in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(source=source), Sandbox(FAKE_REVIEW_COMMAND=command_for(fixture)) as box:
                ws, live = reply(box, "Print the generated tool fixture [fake:review]", source)
                tool = saved_tool(box, ws)

                async def reopen(pilot, app):
                    await app.resume_conversation(ws.thread.id)
                    await pilot.pause()
                    return plain_screen(app)

                replay = run(box, reopen, size=(146, 32))
                evidence = line_mode(box, f"/resume {ws.session}", "/evidence")
                other = add_entry(box, ws, recipient)
                previews = (
                    (line_mode(box, f"/resume {ws.session}", "/review show"), "Review instructions"),
                    (line_mode(box, f"/resume {other.session}", "/catchup show"), "xframe catch-up"),
                    (line_mode(box, f"/resume {other.session}", "/fresh show"), "a fresh session"),
                )
                before = len(turns(box))
                for session, command in (
                    (other.session, "/catchup send Carry on from the saved output"),
                    (ws.session, f"/review {recipient}"),
                    (other.session, "/fresh Carry on from the saved output"),
                ):
                    line_mode(box, f"/resume {session}", command)
                packs = turns(box)[before:]
                self.assertEqual([agent for agent, _, _ in packs], [recipient] * 3)
                for (_, _, pack), heading in zip(packs, ("xframe catch-up", "Review instructions", "a fresh session")):
                    self.assertIn(heading, pack)
                surfaces = {
                    "live": live, "saved output": tool["output"], "saved label": tool["summary"],
                    "saved command": tool["shell"], "reopened screen": replay, "evidence": evidence,
                    **{f"preview for {heading}": preview for preview, heading in previews},
                    **{f"sent {head}": pack for (_, _, pack), head in
                       zip(packs, ("catch-up", "review", "fresh"))},
                }
                for preview, heading in previews:
                    self.assertIn(heading, preview)
                for name, surface in surfaces.items():
                    with self.subTest(surface=name):
                        self.assertIn(MARK, surface)
                        for secret in secrets:
                            self.assertNotIn(secret, surface)

    def test_escaped_json_handoffs_both_ways(self):
        self.check_handoffs(*FIXTURES[0])

    def test_folded_header_handoffs_both_ways(self):
        self.check_handoffs(*FIXTURES[1])

    def test_prefixed_key_handoffs_both_ways(self):
        self.check_handoffs(*FIXTURES[2])

    def test_joined_assignment_handoffs_both_ways(self):
        self.check_handoffs(*FIXTURES[3])

    def test_live_tool_labels_match_saved_masking_and_reply_prose_stays_live(self):
        value = "LABEL81924736"
        prose = "PROSE81924736"
        with Sandbox(FAKE_REVIEW_SEARCH=f"API_KEY={value}", FAKE_REVIEW_FIRST=f"API_KEY={prose}") as box:
            ws, live = reply(box, "Check a generated label [fake:review]")
            tool = saved_tool(box, ws)
            logged = dict(history.turn_events(box.db, ws.turn_id))
            self.assertEqual(tool["summary"], "API_KEY=[redacted: secret]")
            self.assertIn(tool["summary"], live)
            self.assertNotIn(value, live)
            self.assertNotIn(prose, live)
            self.assertNotIn(prose, logged["text"]["text"])


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class RealKeys(unittest.TestCase):
    def tmux(self, *args, check=True):
        return subprocess.run(["tmux", "-S", str(self.socket), *args], check=check, text=True,
                              capture_output=True, timeout=15)

    @contextmanager
    def terminal(self, box, plain):
        self.socket = box.dir / "tmux.sock"
        env = {key: value for key, value in os.environ.items()
               if key.startswith(("FAKE_", "XFRAME_")) or key in
               ("PATH", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_RUNTIME_DIR")}
        home = box.dir / "home"
        home.mkdir(exist_ok=True)
        env.update(HOME=str(home), TERM="xterm-256color", XFRAME_PLAIN="1" if plain else "",
                   LANG="C.UTF-8", PYTHONDONTWRITEBYTECODE="1")
        command = 'env -i TMUX="$TMUX" ' + shlex.join([
            *(f"{key}={value}" for key, value in env.items()), sys.executable,
            str(ROOT / "cli.py"), "--db", str(box.db_path),
        ])
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "main", "-x", "146", "-y", "32",
                  "-c", str(box.workspace), command + "; echo XFRAME-EXITED; sleep 30")
        try:
            self.wait("XFRAME " if plain else "Claude Code and Codex. One window. One chat.")
            yield
        finally:
            self.tmux("kill-server", check=False)

    def enter(self, line, window="main:0"):
        self.tmux("send-keys", "-t", window, "-l", line)
        self.tmux("send-keys", "-t", window, "Enter")

    def wait(self, phrase, window="main:0"):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            screen = self.tmux("capture-pane", "-p", "-t", window, check=False).stdout
            found = phrase.search(screen) if isinstance(phrase, re.Pattern) else phrase in screen
            if found:
                return screen
            time.sleep(.07)
        self.fail(f"Did not see {phrase!r} in {window}:\n{screen}")

    def check_header_keys(self, fixture, secrets, marker):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox(FAKE_REVIEW_COMMAND=command_for(fixture)) as box:
                with self.terminal(box, plain):
                    self.enter("Print the fixture [fake:review]")
                    live = self.wait("xframe saw:")
                    self.enter("/evidence")
                    evidence = self.wait("Commands in this reply")
                    self.enter("/exit")
                    self.wait("XFRAME-EXITED")
                with self.terminal(box, False):
                    self.enter("/sessions")
                    self.wait("saved chats")
                    self.tmux("send-keys", "-t", "main:0", "Enter")
                    reopened = self.wait("I read the saved changes.")
                for surface in (live, evidence, reopened):
                    self.assertIn(marker, surface)
                    for secret in secrets:
                        self.assertNotIn(secret, surface)

    def test_real_keys_escaped_json(self):
        self.check_header_keys(*FIXTURES[0], "[redacted: token]")

    def test_real_keys_folded_headers(self):
        self.check_header_keys(*FIXTURES[1], "[redacted: token]")

    def test_real_keys_native_failure_in_full_and_plain(self):
        for plain in (False, True):
            for agent in ("claude", "codex"):
                with self.subTest(plain=plain, agent=agent), Sandbox(
                        agents=(agent,), FAKE_NATIVE_FAIL="1", FAKE_NATIVE_STDERR=f"DB_PASSWORD={NATIVE_SECRET}",
                ) as box, self.terminal(box, plain):
                    self.enter("Start the stand-in [fake:review]")
                    if plain:
                        self.wait("I read the saved changes.")
                    else:
                        self.wait(re.compile(r"Start the stand-in .* · ready"))
                    self.enter("/native")
                    if plain:
                        screen = self.wait("nothing was sent")
                    else:
                        self.wait("Press Enter to close this window.", "main:1")
                        self.tmux("send-keys", "-t", "main:1", "Enter")
                        screen = self.wait("DB_PASSWORD=")
                    self.assertNotIn(NATIVE_SECRET, screen)
                    self.assertIn("DB_PASSWORD=[redacted: secret]", screen)
                    self.assertIn("Error: No conversation found", screen)
