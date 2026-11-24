"""Real terminal palettes, for screenshots (tools/render_png.py) and the contrast check
(tests/test_contrast.py). Values as published by each theme: foreground, background and
the 16 ANSI colours (0-7 normal, 8-15 bright). Solarized checked against the schemes Tilix
1.9.6 ships (/usr/share/tilix/schemes)."""

TANGO = ["#2E3436", "#CC0000", "#4E9A06", "#C4A000", "#3465A4", "#75507B", "#06989A", "#D3D7CF",
         "#555753", "#EF2929", "#8AE234", "#FCE94F", "#729FCF", "#AD7FA8", "#34E2E2", "#EEEEEC"]
_SOL = {"base03": "#002B36", "base02": "#073642", "base01": "#586E75", "base00": "#657B83",
        "base0": "#839496", "base1": "#93A1A1", "base2": "#EEE8D5", "base3": "#FDF6E3",
        "yellow": "#B58900", "orange": "#CB4B16", "red": "#DC322F", "magenta": "#D33682",
        "violet": "#6C71C4", "blue": "#268BD2", "cyan": "#2AA198", "green": "#859900"}
# Solarized's own 16-colour mapping: bright black (8) is base03, the dark background.
SOLARIZED = [_SOL[k] for k in ("base02", "red", "green", "yellow", "blue", "magenta", "cyan", "base2",
                               "base03", "orange", "base01", "base00", "base0", "violet", "base1", "base3")]

PALETTES = {
    # Ubuntu's terminal profile (GNOME Terminal): aubergine background, Tango colours.
    "aubergine": {"fg": "#FFFFFF", "bg": "#300A24", "ansi": TANGO},
    "solarized-dark": {"fg": _SOL["base0"], "bg": _SOL["base03"], "ansi": SOLARIZED},
    "solarized-light": {"fg": _SOL["base00"], "bg": _SOL["base3"], "ansi": SOLARIZED},
    "dracula": {"fg": "#F8F8F2", "bg": "#282A36",
                "ansi": ["#21222C", "#FF5555", "#50FA7B", "#F1FA8C", "#BD93F9", "#FF79C6", "#8BE9FD", "#F8F8F2",
                         "#6272A4", "#FF6E6E", "#69FF94", "#FFFFA5", "#D6ACFF", "#FF92DF", "#A4FFFF", "#FFFFFF"]},
    "gruvbox-dark": {"fg": "#EBDBB2", "bg": "#282828",
                     "ansi": ["#282828", "#CC241D", "#98971A", "#D79921", "#458588", "#B16286", "#689D6A",
                              "#A89984", "#928374", "#FB4934", "#B8BB26", "#FABD2F", "#83A598", "#D3869B",
                              "#8EC07C", "#EBDBB2"]},
    # Tilix's default profile as its settings schema ships it (com.gexperts.Tilix.gschema.xml,
    # with "use theme colours" off): green on black, Tango colours.
    "tilix-default": {"fg": "#00FF00", "bg": "#000000", "ansi": TANGO},
    # xterm with no resources: black on white, its own bright palette.
    "xterm-default": {"fg": "#000000", "bg": "#FFFFFF",
                      "ansi": ["#000000", "#CD0000", "#00CD00", "#CDCD00", "#0000EE", "#CD00CD", "#00CDCD",
                               "#E5E5E5", "#7F7F7F", "#FF0000", "#00FF00", "#FFFF00", "#5C5CFF", "#FF00FF",
                               "#00FFFF", "#FFFFFF"]},
    # A light GNOME profile: dark text on white, Tango colours.
    "light": {"fg": "#171421", "bg": "#FFFFFF", "ansi": TANGO},
}


def reported(name):
    """What termprobe would read from such a terminal (XFRAME_COLORS)."""
    palette = PALETTES[name]
    return {"fg": palette["fg"].lower(), "bg": palette["bg"].lower(), "1": palette["ansi"][1].lower(),
            "2": palette["ansi"][2].lower(), "3": palette["ansi"][3].lower()}
