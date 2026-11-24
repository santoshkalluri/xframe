"""Bottom-aligned task editor for interactive terminal sessions."""

import os

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from terminal_ui import COMMANDS, fit, styled, symbol

_history = InMemoryHistory()


def read_task(mode, agent, active):
    # Use the terminal's default background and keep the prompt on its normal screen.
    color = "" if "NO_COLOR" in os.environ else "ansicyan"
    target = agent or "an agent"
    hint = f"Message {target}" if active or mode == "embedded" else "Start a conversation"
    placeholder = ConditionalProcessor(
        AfterInput([("class:placeholder", hint)]),
        Condition(lambda: not editor.text),
    )
    editor = TextArea(
        height=1, multiline=False, wrap_lines=False, history=_history,
        prompt=[(color, "  " + symbol("❯", ">") + " ")], input_processors=[placeholder],
    )
    palette_open = Condition(lambda: editor.text.startswith("/"))
    selected = 0

    def matches():
        query = editor.text[1:].lower().strip()
        direct = [command for command in COMMANDS if command[1:].startswith(query)]
        direct.sort(key=lambda command: command[1:] != query)
        return direct + [command for command, label in COMMANDS.items()
                         if command not in direct and query in label.lower()]

    def reset_selection(_):
        nonlocal selected
        selected = 0

    editor.buffer.on_text_changed += reset_selection

    def menu():
        options = matches()
        size = app.output.get_size()
        count = min(len(options), max(1, min(5, size.rows - 8)))
        start = max(0, selected - count + 1)
        header = f"  Commands   {selected + 1}/{len(options)}" if options else "  No matching commands"
        lines = [("bold", header + "\n")]
        width = max(1, size.columns - 4)
        for i in range(start, start + count):
            command = options[i]
            marker = symbol("›", ">") if i == selected else " "
            label = f"{marker} {command:<12}{COMMANDS[command]}"
            lines.append((color + " bold" if i == selected else "", "  " + fit(label, width)[0] + "\n"))
        lines.append(("class:placeholder", "  Type to filter   ↑↓ select   Enter open   Esc close"
                      if symbol("↑", "") and width >= 54 else "  Type to filter   Esc close"))
        return lines

    def footer():
        width = max(1, app.output.get_size().columns - 4)
        parts = ["Embedded chat" if mode == "embedded" else "Native terminal"]
        if agent:
            parts.append(agent)
        if active:
            parts.append(active[:8])
        status = "  " + symbol("·", "/") + "  "
        left, occupied = fit(status.join(parts), width)
        action = "/ for commands" if width < 72 else "/ for commands   /sessions   " + ("/native" if mode == "embedded" else "/agents")
        if width - occupied - len(action) < 2:
            action = "/ for commands"
        gap = width - occupied - len(action)
        right = [("", " " * gap), (color, action)] if gap >= 2 and not palette_open() else []
        rule = symbol("─", "-") * width
        return [("class:placeholder", "  " + rule + "\n"), ("bold", "  " + left), *right]

    keys = KeyBindings()

    @keys.add("tab", filter=Condition(lambda: not editor.text))
    def open_menu(event):
        editor.buffer.insert_text("/")

    @keys.add("up", filter=palette_open)
    @keys.add("down", filter=palette_open)
    def move(event):
        nonlocal selected
        options = matches()
        if options:
            step = 1 if event.key_sequence[-1].key == "down" else -1
            selected = (selected + step) % len(options)

    @keys.add("escape", filter=palette_open)
    def cancel(event):
        editor.text = ""

    @keys.add("enter")
    def submit(event):
        value = editor.text.strip()
        if palette_open():
            options = matches()
            if not options:
                return
            value = options[selected]
        if value:
            editor.buffer.append_to_history()
            event.app.exit(result=value)

    @keys.add("c-d", filter=Condition(lambda: not editor.text))
    @keys.add("c-c")
    def leave(event):
        event.app.exit(exception=EOFError())

    body = HSplit([
        Window(height=Dimension(min=0, preferred=0, weight=1)),
        ConditionalContainer(Window(FormattedTextControl(menu), dont_extend_height=True, wrap_lines=False),
                             filter=palette_open),
        Window(FormattedTextControl(footer), height=2),
        editor,
    ])
    app = Application(layout=Layout(body, focused_element=editor), key_bindings=keys,
                      full_screen=False, erase_when_done=True, mouse_support=False,
                      style=Style.from_dict({"placeholder": "dim"}))
    value = app.run()
    print("  " + styled(symbol("❯", ">"), "36") + " " + value)
    return value
