"""The API provider picker and its setup questions inside XFrame."""
import asyncio
import http.client
import os
import sqlite3

from textual import work

from agents import profiles
from ui.chooser import Choice, Picker
from ui.theme import PLAIN, DIM, agent_style
from textsafe import one_line
from usage import when_text


SILK = dict(name="silk", runtime="claude", endpoint="https://api.silkcompute.com",
            model="ergo-1.0-cyber", key_env="SILK_API_KEY")
LABELS = {"name": "Profile name", "endpoint": "API base URL", "model": "Model ID",
          "key_env": "Credential environment variable name (for example SILK_API_KEY)"}


def choice(value, label, detail=""):
    return Choice(value, [(label, PLAIN), (detail, DIM)])


def provider_choice(db, action, row, label):
    detail = row["model"]
    key = row.get("id")
    reason = profiles.launch_reason(db, key) if key else profiles.SPENDING_GATE
    if reason == profiles.SPENDING_GATE:
        detail += " · live requests disabled"
    elif reason.startswith("Set "):
        detail += f" · needs {row['key_env']}"
    elif reason == profiles.INVALID_PROFILE:
        detail = reason
    elif reason:
        detail = f"{detail} · {reason}" if isinstance(detail, str) else reason
    if key:
        return Choice((action, row), [(label, agent_style(key)), (detail, DIM)], keep_name_style=True)
    return choice((action, row), label, detail)


class ProviderMenu:
    SILK_BALANCE_SECONDS = 120

    async def prompt_provider_permission(self, name, tool, path):
        if self.ask is not None or self.chooser.is_open or self.leaving:
            return False
        answer = asyncio.get_running_loop().create_future()
        deny, allow = (answer, False), (answer, True)
        title = f"{name} requests {tool} in the workspace"
        # Keep the full path in the transcript even when the menu is narrow.
        await self.note(f"{title} · {one_line(path, len(path))}")
        if self.ask is not None or self.chooser.is_open or self.leaving:
            return False
        picker = Picker("provider-permission", title,
                        [choice(deny, "Deny"), choice(allow, "Allow once", path)],
                        keeps_input=True, on_escape=deny)
        if self.switch_mode:
            self.end_switch_mode()
        self.composer.focus()
        self.open_chooser(picker)
        try:
            return await answer
        finally:
            if self.chooser.picker is picker:
                self.close_chooser()

    def start_provider_balance(self):
        self.refresh_silk_balance()
        self.set_interval(self.SILK_BALANCE_SECONDS, self.refresh_silk_balance)

    @work(group="silk-balance", exclusive=True)
    async def refresh_silk_balance(self):
        try:
            rows = profiles.manage(self.ws.db, "list")
        except sqlite3.Error:
            return
        row = next((row for row in rows
                    if row["name"] == SILK["name"] and row["live_enabled"]
                    and isinstance(row["endpoint"], str)
                    and row["endpoint"].rstrip("/").removesuffix("/v1") == SILK["endpoint"]), None)
        if not row or profiles.launch_reason(self.ws.db, row["id"]):
            self.silk_balance = None
            return
        key = row["id"]
        old = getattr(self, "silk_balance", None)
        try:
            reading = await asyncio.to_thread(profiles.read_silk_balance, os.environ[row["key_env"]])
        except (KeyError, OSError, ValueError, OverflowError, http.client.HTTPException):
            reading = old[1] if old and old[0] == key else None
            failed = True
        else:
            failed = False
        self.silk_balance = key, reading, failed
        self.refresh_status()

    def status_with_balance(self, status):
        balance = getattr(self, "silk_balance", None)
        if not balance or balance[0] != status.id:
            return status
        _, reading, failed = balance
        if reading is None:
            status.credit_balance = status.usage_note = "balance unavailable"
            return status
        prepaid, remaining, reset = reading
        detail = f"${prepaid:,.2f} prepaid"
        if remaining is None:
            status.credit_balance = detail
        else:
            status.credit_balance = f"${remaining:,.2f} plan left"
            detail = f"{status.credit_balance} · {detail}"
            if reset:
                detail += f" · resets {when_text(reset)}"
        if failed:
            status.credit_balance += " (last known)"
            detail += " · refresh failed, last known balance"
        status.usage_note = detail
        return status

    def action_providers(self):
        if self.ask is not None:
            return
        if self.switch_mode:
            self.end_switch_mode()
        self.composer.focus()
        rows = profiles.manage(self.ws.db, "list")
        options = []
        for row in rows:
            silk = row["name"] == SILK["name"] and row["endpoint"] == SILK["endpoint"]
            options.append(provider_choice(self.ws.db, "use", row, "Silk Compute" if silk else row["name"]))
        if not any(row["name"] == "silk" for row in rows):
            options.insert(0, provider_choice(self.ws.db, "preset", SILK, "Silk Compute"))
        options.append(choice(("add", None), "Add custom provider"))
        if rows:
            options.extend((choice(("edit", None), "Edit provider"), choice(("remove", None), "Remove provider")))
        self.open_chooser(Picker("providers", "API providers", options, separate_filter=True))

    def refresh_providers(self):
        profiles.load(self.ws.db, keep={pane.agent for pane in self.panes.values()})
        self.refresh_facts()

    async def provider_picked(self, kind, value):
        if kind == "provider-runtime":
            runtime, context = value
            context["fields"]["runtime"] = runtime
            self.provider_question(context)
            return
        action, row = value
        if action in ("edit", "remove") and row is None:
            options = [provider_choice(self.ws.db, action, p, p["name"])
                       for p in profiles.manage(self.ws.db, "list")]
            self.open_chooser(Picker("providers", f"{action.capitalize()} provider", options, separate_filter=True))
            return
        if action == "remove":
            options = [choice(("cancel", None), "Keep profile"), choice(("confirm-remove", row), "Remove profile")]
            self.open_chooser(Picker("providers", f"Remove {row['name']}?", options, keeps_input=True))
            return
        if action == "cancel":
            return
        if action in ("add", "edit"):
            context = {"action": action, "fields": dict(row or {}), "draft": self.composer.snapshot(),
                       "remaining": list(LABELS) if action == "add" else ["endpoint", "model", "key_env"]}
            runtimes = ["claude", "codex"]
            if row and row["runtime"] == "codex":
                runtimes.reverse()
            labels = {"claude": "Claude Code", "codex": "Codex"}
            options = [choice((r, context), labels[r]) for r in runtimes]
            self.open_chooser(Picker("provider-runtime", "Native runtime", options, keeps_input=True))
            return
        try:
            if action == "confirm-remove":
                profiles.manage(self.ws.db, "remove", row["name"], expected_id=row["id"])
                self.refresh_providers()
                await self.note(f"Removed {row['name']}.")
                return
            if action == "preset":
                row, = profiles.manage(self.ws.db, "add", **row)
            self.refresh_providers()
            if not profiles.is_profile_id(row["id"]):
                await self.note(profiles.INVALID_PROFILE)
                return
            if not profiles.active_record(self.ws.db, row["id"]):
                await self.note("This provider changed. Press F2 to select its current profile.")
                return
            if self.pane.agent != row["id"]:
                await self.switch_agent(row["id"])
            if self.pane.agent == row["id"]:
                await self.provider_blocked(self.pane)
        except (ValueError, sqlite3.Error) as exc:
            await self.note(str(exc))

    def provider_question(self, context):
        field = context["remaining"][0]
        self.start_ask("provider-field", LABELS[field], context)
        self.composer.set_value(context["fields"].get(field, ""))

    async def provider_answer(self, context, value):
        field = context["remaining"][0]
        if not value:
            await self.note(f"{LABELS[field]} is required. Esc cancels setup.")
            self.provider_question(context)
            return
        context["fields"][field] = value
        context["remaining"].pop(0)
        if context["remaining"]:
            self.provider_question(context)
            return
        fields = context["fields"]
        old = fields.get("id")
        changed_key = old is not None and profiles.launch_reason(self.ws.db, old) == profiles.KEY_CHANGED
        try:
            row, = profiles.manage(self.ws.db, context["action"], fields["name"], expected_id=old,
                                   new_revision=changed_key,
                                   **{key: fields[key] for key in profiles.FIELDS})
        except (ValueError, sqlite3.Error) as exc:
            self.composer.restore(context["draft"])
            await self.note(str(exc))
            return
        self.composer.restore(context["draft"])
        await self.provider_picked("providers", ("use", row))
