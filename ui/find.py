"""The saved-turn picker and its cancellable background scan."""

import asyncio
import sqlite3
import threading

import saved_find
from ui.chooser import Choice, Picker
from ui.theme import DIM, PLAIN


class Find:
    find_scan = None
    find_draft = None
    find_preview = False

    async def find_note(self, text):
        self.action_to_bottom()
        await self.note(text)

    def start_find(self, argument):
        self.cancel_find()
        if self.find_draft is not None:
            self.close_chooser()
        try:
            query = saved_find.parse(argument)
        except ValueError as exc:
            self.run_worker(self.find_note(str(exc)))
            return
        if not query.terms:
            self.run_worker(self.find_note("  ".join(saved_find.HELP)))
            return

        self.find_scan = threading.Event()
        self.run_worker(self.show_find(query, self.thread.id, self.find_scan), group="find")
        self.refresh_status()

    def cancel_find(self):
        if self.find_scan is None:
            return False
        self.find_scan.set()
        self.find_scan = None
        return True

    def attach_find_result(self):
        self.follow_input()
        if not self.chooser.is_open or self.chooser.picker.kind != "find":
            return
        choice = self.chooser.current()
        if choice is None:
            return
        try:
            item = saved_find.attachment(self.entry_db, choice.value)
        except (saved_find.QuoteUnavailable, sqlite3.Error):
            self.run_worker(self.find_note(saved_find.UNAVAILABLE))
            return
        self.close_chooser(resume_auto=False)
        if self.find_preview:
            self.remember_target()
        self.set_attachment(item, now=True)

    async def show_find(self, query, conversation, cancelled):
        try:
            database = saved_find.source_database(self.entry_db)
            results = await asyncio.to_thread(saved_find.scan, database, query, conversation, cancelled)
            if self.find_scan is not cancelled or self.leaving or self.thread.id != conversation:
                return
            if not results.hits:
                await self.find_note(results.heading)
                return
            # Keys typed during the scan are still an ordinary draft. Swap in
            # a temporary editor filter only while the picker is on screen.
            if self.chooser_draft is not None:
                self.close_chooser()
            if (not self.chooser.is_open and self.ask is None
                    and (self.composer.text or self.attachment is not None)):
                self.save_draft()
            self.find_draft = self.composer.snapshot(), self.composer.text
            self.composer.set_value("")
            self.open_chooser(Picker("find", results.heading, [
                Choice(hit, [(hit.chat_name, PLAIN), (hit.date, DIM), (hit.speaker, PLAIN)],
                       detail=hit.snippet)
                for hit in results.hits
            ]))
        except sqlite3.Error:
            if self.find_scan is cancelled:
                await self.find_note("Could not read the saved turns. Try /find again.")
        finally:
            cancelled.set()
            if self.find_scan is cancelled:
                self.find_scan = None
                if not self.leaving and self.is_mounted_input():
                    self.refresh_status()
