"""Persistent external provider definitions and their immutable agent identities."""
from contextlib import closing
from datetime import datetime
import private_files
import asyncio
import fcntl
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
import uuid

import agents
from agents.base import AgentAdapter, Capabilities, Status, Turn, no, yes
from agents.claude import Claude
from agents.codex import AppServerTurn, Codex
import sessions
import redact
import trust
from sessions import ProtocolError

SPENDING_GATE = "Live requests are disabled because XFrame cannot enforce a spending limit yet."
KEY_CHANGED = "the key changed: make a new revision in F2"
KEY_BINDING_ERROR = "cannot check this provider's key binding. Check its state directory."
INVALID_PROFILE = "this provider's saved settings are invalid. Edit the profile in F2."
FIELDS = ("runtime", "endpoint", "model", "key_env")
_local_fixture = None  # Owned HTTPServer in the isolated compatibility-check process.


def is_profile_id(key):
    return isinstance(key, str) and re.fullmatch(r"provider-[0-9a-f]{32}", key) is not None


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS provider_profiles (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, runtime TEXT NOT NULL,
        endpoint TEXT NOT NULL, model TEXT NOT NULL, key_env TEXT NOT NULL,
        active INTEGER NOT NULL CHECK(active IN (0, 1)))""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS active_provider_name ON provider_profiles(name) WHERE active=1")
    db.execute("""CREATE TABLE IF NOT EXISTS live_provider_approvals (
        profile_id TEXT PRIMARY KEY REFERENCES provider_profiles(id))""")


def _validate(name, values):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", name):
        raise ValueError("Use a lowercase provider name with letters, digits or hyphens.")
    if values["runtime"] not in ("claude", "codex"):
        raise ValueError("Choose the claude or codex runtime.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,159}", values["model"]):
        raise ValueError("Invalid model name.")
    if not re.fullmatch(r"[A-Z_][A-Z_0-9]{0,95}", values["key_env"]):
        raise ValueError("Supply an environment variable name for the credential.")
    if (values["key_env"].startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "OPENAI_", "CODEX_", "LD_", "XDG_"))
            or values["key_env"] in {"PATH", "HOME", "USER", "SHELL", "LANG", "TERM", "TMPDIR", "TZ",
                                     "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
            or values["key_env"].startswith("LC_")):
        raise ValueError("Use a dedicated provider credential variable, such as SILK_API_KEY.")
    address = values["endpoint"]
    if any(redact.text(text) != text for text in (address, values["model"], name)):
        raise ValueError("Put credentials in the environment, outside the endpoint, name and model.")
    try:
        url = urlsplit(address)
        url.port  # Validate syntax and range before storing the URL.
    except ValueError:
        raise ValueError("Invalid endpoint address or port.") from None
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or len(address) > 2048 or not address.isascii() or not address.isprintable()
            or any(c in address for c in (' ', '\\', '?', '#'))
            or not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")))):
        raise ValueError("Use an HTTPS base URL without credentials, query or fragment, or HTTP on loopback.")


def saved_profiles(db):
    return [dict(row) for row in db.execute(
        """SELECT id,name,runtime,endpoint,model,key_env, profile_id IS NOT NULL AS live_enabled
        FROM provider_profiles LEFT JOIN live_provider_approvals ON profile_id=id
        WHERE active=1 ORDER BY name""")]


def manage(db, action, name=None, new_revision=False, expected_id=None, **fields):
    initialize(db)
    if action == "list":
        return saved_profiles(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT * FROM provider_profiles WHERE name=? AND active=1", (name,)).fetchone()
        if expected_id is not None and (previous is None or previous["id"] != expected_id):
            raise ValueError("The profile changed in another window. Open the provider menu again.")
        if previous is not None and action == "add":
            raise ValueError("Provider already exists.")
        if previous is None and action in ("edit", "remove"):
            raise ValueError("Unknown provider.")
        if action == "remove":
            db.execute("UPDATE provider_profiles SET active=0 WHERE id=?", (previous["id"],))
            return []
        values = {key: fields.get(key) if fields.get(key) is not None else
                  (previous[key] if previous is not None else "") for key in FIELDS}
        _validate(name, values)
        if previous is not None:
            if not new_revision and all(previous[key] == values[key] for key in FIELDS):
                row = {key: previous[key] for key in ("id", "name", *FIELDS)}
                row["live_enabled"] = bool(active_record(db, row["id"])["live_enabled"])
                return [row]
            db.execute("UPDATE provider_profiles SET active=0 WHERE id=?", (previous["id"],))
        record = {"id": "provider-" + uuid.uuid4().hex, "name": name, **values}
        db.execute("INSERT INTO provider_profiles VALUES (:id,:name,:runtime,:endpoint,:model,:key_env,1)", record)
        return [record]


def enable_live(db, key):
    """Record approval for this revision only. Edits receive a different identity."""
    initialize(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not active_record(db, key):
            raise ValueError("Choose an active provider revision.")
        db.execute("INSERT OR IGNORE INTO live_provider_approvals VALUES (?)", (key,))


def spending_block(endpoint, live_enabled=False):
    if live_enabled:
        return ""
    if _local_fixture is not None and _local_fixture.fileno() >= 0:
        host, port = _local_fixture.server_address
        if host == "127.0.0.1" and endpoint == f"http://{host}:{port}/v1":
            return ""
    return SPENDING_GATE


def profile_problem(row):
    try:
        _validate(row["name"], row)
    except (AttributeError, TypeError, ValueError):
        return INVALID_PROFILE
    return ""


def credential_problem(directory, key_env, *, bind=False):
    """Check a saved binding. Only a launch can create the first binding."""
    secret = os.environ.get(key_env)
    if not secret:
        return f"Set {key_env} before opening XFrame."
    path = directory / "credential.binding"
    try:
        if bind:
            private_files.directory(directory)
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if bind else os.O_RDONLY
        try:
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path, flags, 0o600)
        except FileNotFoundError:
            if not bind:
                return ""
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return KEY_BINDING_ERROR
        with os.fdopen(fd, "a+b" if bind else "rb") as handle:
            if bind:
                os.fchmod(handle.fileno(), 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX if bind else fcntl.LOCK_SH)
            handle.seek(0)
            saved = handle.read(65)
            if len(saved) not in (0, 64):
                return KEY_BINDING_ERROR
            if saved:
                fingerprint = hmac.digest(saved[:32], os.fsencode(secret), hashlib.sha256)
                if not hmac.compare_digest(saved[32:], fingerprint):
                    return KEY_CHANGED
            elif bind:
                salt = os.urandom(32)
                fingerprint = hmac.digest(salt, os.fsencode(secret), hashlib.sha256)
                handle.write(salt + fingerprint)
                handle.flush()
                os.fsync(handle.fileno())
    except (OSError, ValueError):
        return KEY_BINDING_ERROR
    return ""


def read_silk_balance(secret):
    """Read USD credits from Silk's account API without sending a model request."""
    with closing(http.client.HTTPSConnection("api.silkcompute.com", timeout=5)) as conn:
        conn.request("GET", "/v1/balance",
                     headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise OSError("Silk balance lookup failed.")
        raw = response.read(16385)
    if len(raw) > 16384:
        raise ValueError("Unexpected Silk balance response.")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("currency") != "usd":
        raise ValueError("Expected a Silk balance in USD.")
    prepaid = data.get("balance")
    plan = data.get("plan")
    if plan is not None and not isinstance(plan, dict):
        raise ValueError("Unexpected Silk plan.")
    remaining = plan.get("remaining") if plan is not None else None
    amounts = (prepaid, remaining) if plan is not None else (prepaid,)
    for amount in amounts:
        if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
            raise ValueError("Invalid Silk balance.")
    reset = None
    if plan and isinstance(plan.get("resets_at"), str):
        date = datetime.fromisoformat(plan["resets_at"])
        if date.tzinfo is not None:
            reset = date.timestamp()
    return prepaid, remaining, reset


class Provider:
    retired = False
    shows_usage_left = AgentAdapter.shows_usage_left

    def __init__(self, row):
        super().__init__()
        self.id = row["id"]
        if not is_profile_id(self.id):
            raise ValueError("Invalid stored provider identity.")
        self.profile_problem = profile_problem(row)
        self.name = row["name"] if isinstance(row["name"], str) else "Invalid provider"
        self.command_name = "provider-" + self.name
        self.endpoint = row["endpoint"].rstrip("/") if not self.profile_problem else ""
        self.profile_model = row["model"] if not self.profile_problem else ""
        self.key_env = row["key_env"] if isinstance(row["key_env"], str) else ""
        self.runtime = row["runtime"]
        self.live_enabled = "live_enabled" in row.keys() and bool(row["live_enabled"])
        self.directory = sessions.state_dir() / "providers" / self.id
        self.colour_place = 0

    def block_reason(self, *, bind=False):
        return (self.profile_problem or spending_block(self.endpoint, self.live_enabled)
                or credential_problem(self.directory, self.key_env, bind=bind))

    def process_env(self):
        reason = self.block_reason(bind=True)
        if reason:
            raise ProtocolError(reason)
        secret = os.environ.get(self.key_env)
        if not secret:
            raise ProtocolError(f"Set the credential in {self.key_env} before using {self.name}.")
        # The native runtime gets one selected credential and its own persistent home.
        # Turn.process_env adds the wake turn ID at launch, after this filter.
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "TMPDIR", "XDG_RUNTIME_DIR", "XFRAME_FIND_DB",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        }}
        env["HOME"] = str(self.directory)
        env.update(self.native_env(secret))
        return env

    def process_path(self):
        # The profile inherits PATH. Listing programs doesn't need to bind credentials.
        return os.get_exec_path()

    def output_secret(self):
        return os.environ.get(self.key_env, "")

    def clean_output(self, value):
        return redact.provider_key(value, self.output_secret())

    def probe_now(self, path=None, near=None):
        try:
            return super().probe_now(path, near)
        except ProtocolError as exc:
            return {"error": self.clean_output(str(exc))}

    def capabilities(self, db=None, probe=True):
        if self.retired:
            return Capabilities(self.id, self.name, no("this profile revision was retired"))
        reason = self.block_reason()
        if not reason:
            caps = super().capabilities(db, probe)
            if caps:
                caps.native = no("provider credentials are isolated to controller-managed turns")
            return caps
        denied = no(reason)
        return Capabilities(self.id, self.name, yes(), sessions=denied, interactive=denied,
                            native=denied, model_aliases=(self.profile_model,))

    def get_status(self, db, workspace, probe=True, view=None):
        if self.retired:
            return Status(self.id, self.name, False, "", [], [], state="retired profile",
                          reason="Select an active provider.", model=self.profile_model)
        reason = self.block_reason()
        if reason:
            state = ("spending blocked" if reason == SPENDING_GATE else
                     "API key required" if reason.startswith("Set ") else "provider blocked")
            return Status(self.id, self.name, True, "", [], [], state=state,
                          reason=reason, model=self.profile_model, model_source="provider profile")
        return super().get_status(db, workspace, probe, view)

    def check(self, workspace=None):
        if self.block_reason():
            return {}
        try:
            return super().check(workspace)
        except (AttributeError, IndexError, KeyError, OSError, ProtocolError, TypeError, ValueError):
            facts = {"error": "cannot start: the provider's runtime check failed"}
            self._facts[self.detect()] = facts
            self._checked = True
            return facts

    def current_model(self, db, *, use_choices=True):
        return self.profile_model, "", "provider profile"

    @property
    def short_name(self):
        return self.name

    def model_rows(self, aliases):
        return [self.profile_model]

    def folder_view(self, folder):
        if self.block_reason():
            return {}
        return super().folder_view(folder)

    def project_files(self, path):
        if self.block_reason():
            return []
        return super().project_files(path)

    def open_native(self, native_id, fresh, model=None, effort=None):
        raise ProtocolError(self.block_reason() or "Send messages from XFrame to use this provider.")

    def will_ask(self, path):
        if self.live_enabled:
            recorded = agents.get(self.runtime).recorded_trust() or ()
            if trust.real(path) in {trust.real(folder) for folder in recorded}:
                return False
        return super().will_ask(path)

    def start_session(self, workspace, title):
        self.process_env()
        return super().start_session(workspace, title)

    def send_message(self, native_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        self.process_env()
        if model and model != self.profile_model:
            raise ProtocolError("Edit the provider to select a different model.")
        return super().send_message(native_id, fresh, prompt, workspace, lock_fds, self.profile_model, effort)


class ClaudeProfile(Provider, Claude):
    def turn_type(self):
        return ClaudeProfileTurn

    def parser(self, native_id, workspace):
        parser = super().parser(native_id, workspace)
        parser.permission_notice = "Claude denied a tool request. XFrame can ask about workspace file changes in chat."
        return parser

    def account(self, workspace=None):
        return {"logged_in": None, "method": "provider key", "billed": True}

    def _config_dir(self):
        return self.directory / ".claude"

    def _state_file(self):
        return self._config_dir() / ".claude.json"

    def scan_versions(self, config_dir=None):
        return super().scan_versions(self._config_dir())

    def native_env(self, secret):
        # Claude Code appends /v1/messages to its base URL.
        base = self.endpoint.removesuffix("/v1")
        return {"CLAUDE_CONFIG_DIR": str(self._config_dir()), "ANTHROPIC_API_KEY": secret,
                "ANTHROPIC_BASE_URL": base, "ANTHROPIC_MODEL": self.profile_model,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}


async def ask_for_file_change(turn, tool, path):
    prompt = asyncio.create_task(turn.permission_handler(turn.adapter.name, tool, path))
    stop = asyncio.create_task(turn._stop.wait())
    try:
        done, _ = await asyncio.wait((prompt, stop), timeout=45, return_when=asyncio.FIRST_COMPLETED)
        return stop not in done and prompt in done and prompt.result() is True
    finally:
        prompt.cancel()
        stop.cancel()
        await asyncio.gather(prompt, stop, return_exceptions=True)


def workspace_path(folder, path):
    if not isinstance(path, str) or not path or not path.isprintable():
        return None
    try:
        workspace = Path(folder).resolve(strict=True)
        resolved = (workspace / path).resolve()
        relative = resolved.relative_to(workspace)
    except (OSError, ValueError, RuntimeError):
        return None
    if not relative.parts or any(part.startswith(".") for part in relative.parts):
        return None
    return resolved, relative


class ClaudeProfileTurn(Turn):
    permission_handler = None

    def argv(self):
        argv = super().argv()
        if self.permission_handler:
            argv += ["--permission-mode", "default", "--permission-prompt-tool", "stdio"]
        return argv

    async def receive_control(self, event):
        if not self.permission_handler:
            return False
        request_id = event.get("request_id")
        if not isinstance(request_id, str):
            return True
        request = event.get("request")
        result = {"behavior": "deny", "message": "This tool call was not approved in XFrame."}
        if isinstance(request, dict) and request.get("subtype") == "can_use_tool":
            tool, args = request.get("tool_name"), request.get("input")
            if tool in ("Write", "Edit") and isinstance(args, dict):
                target = workspace_path(self.workspace, args.get("file_path"))
                if target:
                    resolved, relative = target
                    if (await ask_for_file_change(self, tool, str(relative))
                            and workspace_path(self.workspace, args.get("file_path")) == target):
                        result = {"behavior": "allow", "updatedInput": {**args, "file_path": str(resolved)}}
        if self.interrupted:
            return True
        payload = {"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": result}}
        try:
            self.process.stdin.write((json.dumps(payload) + "\n").encode())
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        return True


class CodexProfile(Provider, Codex):
    def turn_type(self):
        return CodexProfileTurn

    def check(self, workspace=None):
        facts = super().check(workspace)
        if not self.block_reason() and not facts.get("error"):
            # account/read describes subscription login. An external Responses endpoint
            # authenticates its own requests with the selected environment credential.
            self._account = {"logged_in": None, "method": "provider key"}
        return facts

    def _home(self):
        return self.directory / ".codex"

    def native_env(self, secret):
        return {"CODEX_HOME": str(self._home()), "XFRAME_PROVIDER_KEY": secret}

    def provider_options(self):
        # Top-level CLI overrides take precedence over workspace config. No key in argv.
        base = self.endpoint if urlsplit(self.endpoint).path else self.endpoint + "/v1"
        settings = {"model_provider": "xframe", "model": self.profile_model,
                    "model_providers.xframe.name": self.name, "model_providers.xframe.base_url": base,
                    "model_providers.xframe.env_key": "XFRAME_PROVIDER_KEY",
                    "model_providers.xframe.wire_api": "responses",
                    "model_providers.xframe.supports_websockets": False}
        return [item for key, value in settings.items() for item in ("-c", f"{key}={json.dumps(value)}")]

    def server_command(self):
        return [self.executable, *self.provider_options(), "app-server"]

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        binary, *args = super().turn_argv(native_id, fresh, prompt, model, effort)
        return [binary, *self.provider_options(), *args]

    def read_usage(self, workspace=None):
        return []  # Subscription rate limits belong to a different account.


class CodexProfileTurn(AppServerTurn):
    permission_handler = None
    reports_plan_credits = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.file_previews = {}

    def turn_options(self):
        if not self.permission_handler:
            return {}
        return {"approvalPolicy": "on-request", "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False}}

    def can_fallback(self):
        return self.permission_handler is None

    def observe_item(self, method, params):
        if not self.permission_handler:
            return
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            item_id = item.get("id")
            if item.get("type") != "fileChange" or not isinstance(item_id, str):
                return
            if method == "item/started":
                self.file_previews[item_id] = item.get("changes")
            else:
                self.file_previews.pop(item_id, None)
        elif method == "item/fileChange/patchUpdated":
            item_id = params.get("itemId")
            if isinstance(item_id, str) and item_id in self.file_previews:
                self.file_previews[item_id] = params.get("changes")

    def patch_paths(self, changes):
        if not isinstance(changes, list) or not 1 <= len(changes) <= 12:
            return None
        paths = []
        for change in changes:
            kind = change.get("kind") if isinstance(change, dict) else None
            if not isinstance(kind, dict) or kind.get("type") not in ("add", "update") or kind.get("move_path"):
                return None
            path = change.get("path")
            entry = workspace_path(self.workspace, path)
            if not entry:
                return None
            resolved, relative = entry
            # Codex applies its original patch. A symlink could point somewhere other
            # than the path shown in the approval, so require the unchanged spelling.
            candidate = Path(self.workspace).resolve() / path
            if candidate != resolved:
                return None
            paths.append(str(relative))
        return tuple(dict.fromkeys(paths))

    async def answer_server_request(self, method, params):
        if not self.permission_handler:
            return await super().answer_server_request(method, params)
        if method == "item/fileChange/requestApproval":
            item_id = params.get("itemId")
            if (isinstance(item_id, str) and self._turn_id and params.get("threadId") == self.session_id
                    and params.get("turnId") == self._turn_id and params.get("grantRoot") is None):
                preview = self.file_previews.pop(item_id, None)
                paths = self.patch_paths(preview)
                if paths:
                    summary = paths[0] if len(paths) == 1 else ", ".join(json.dumps(path, ensure_ascii=False)
                                                                       for path in paths)
                    if await ask_for_file_change(self, "Edit", summary) and self.patch_paths(preview) == paths:
                        return {"result": {"decision": "accept"}}, ""
            return {"result": {"decision": "decline"}}, f"{self.adapter.name}'s file change was denied."
        answer, _ = await super().answer_server_request(method, params)
        return answer, f"{self.adapter.name} requested approval for an action outside XFrame's file approval flow."


def unload():
    AgentAdapter.profile_key_names = frozenset()
    for key in agents.ids():
        if isinstance(agents.get(key), Provider):
            agents.unregister(key)


def load(db, keep=(), *, read_only=False):
    if read_only and not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_profiles'").fetchone():
        return
    rows = saved_profiles(db) if read_only else manage(db, "list")
    unload()
    AgentAdapter.profile_key_names = frozenset(key for key, in db.execute(
        "SELECT DISTINCT key_env FROM provider_profiles") if isinstance(key, str))
    places = {name: place for place, (name,) in enumerate(db.execute(
        "SELECT name FROM provider_profiles GROUP BY name ORDER BY MIN(rowid)"))}
    for row in rows:
        if not is_profile_id(row["id"]):
            continue
        adapter = ClaudeProfile if row["runtime"] == "claude" else CodexProfile
        entry = adapter(row)
        entry.colour_place = places[row["name"]]
        agents.register(entry)
    # Keep the last selection visible if another window retired it. The next message
    # must require an explicit switch, even when a subscription CLI is installed.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        saved = sessions.setting(db, "last_agent")
        for key in {saved, *keep}:
            if not is_profile_id(key) or agents.known(key):
                continue
            old = db.execute("SELECT * FROM provider_profiles WHERE id=? AND active=0", (key,)).fetchone()
            if old:
                adapter = (ClaudeProfile if old["runtime"] == "claude" else CodexProfile)(old)
                adapter.colour_place = places[old["name"]]
                adapter.name += " (retired)"
                adapter.retired = True
                adapter.command_name = "retired-" + key[-8:]
                agents.register(adapter)


def active_record(db, key):
    return db.execute("""SELECT provider_profiles.*,profile_id IS NOT NULL AS live_enabled
        FROM provider_profiles LEFT JOIN live_provider_approvals ON profile_id=id
        WHERE id=? AND active=1""", (key,)).fetchone()


def launch_reason(db, key):
    if not is_profile_id(key):
        return INVALID_PROFILE
    row = active_record(db, key)
    if not row:
        return "This provider revision has been retired. Choose an active provider for new work."
    return (profile_problem(row) or spending_block(row["endpoint"].rstrip("/"), row["live_enabled"])
            or credential_problem(sessions.state_dir() / "providers" / key, row["key_env"]))


def usage_records(db, name):
    """Include retired revisions and turns that ended without reporting usage."""
    initialize(db)
    if not db.execute("SELECT 1 FROM provider_profiles WHERE name=?", (name,)).fetchone():
        raise ValueError("Unknown provider.")
    return [dict(row) for row in db.execute("""
        SELECT p.id AS profile, p.runtime, p.model AS configured_model, t.id AS turn,
               t.model AS reported_model, t.outcome,
               json_extract(e.payload, '$.tokens_in') AS tokens_in,
               json_extract(e.payload, '$.tokens_out') AS tokens_out,
               json_extract(e.payload, '$.cost') AS reported_cost_usd
        FROM provider_profiles p JOIN turns t ON t.agent=p.id
        LEFT JOIN turn_events e ON e.id=(
            SELECT id FROM turn_events WHERE turn_id=t.id AND kind='result' ORDER BY seq DESC LIMIT 1)
        WHERE p.name=? ORDER BY t.id""", (name,))]


def command_args(commands):
    provider = commands.add_parser("provider", help="Manage native API provider profiles")
    actions = provider.add_subparsers(dest="provider_action", required=True)
    actions.add_parser("list")
    actions.add_parser("usage", help="Show recorded usage for this profile across revisions").add_argument("name")
    actions.add_parser("check-local", help="Test this runtime and model name with a local fixture").add_argument("name")
    for action in ("add", "edit", "remove"):
        parser = actions.add_parser(action)
        parser.add_argument("name")
        if action != "remove":
            if action == "edit":
                parser.add_argument("--new-revision", action="store_true", help="Bind a replacement credential")
            parser.add_argument("--runtime", choices=("claude", "codex"), required=action == "add")
            parser.add_argument("--endpoint", required=action == "add")
            parser.add_argument("--model", required=action == "add")
            parser.add_argument("--key-env", required=action == "add", help="Credential environment variable name")
