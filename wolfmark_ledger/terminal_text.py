"""Make text from pricing pages and review records safe to print.

Plan names, change summaries and conflict notes come from vendor HTML or from
JSON files that a vendor page wrote earlier. A C0 or C1 control character in
that text (ESC, CSI, BEL, backspace, carriage return, ...) can rewrite or hide
review lines in a terminal, so every such character is shown as a visible
``\\xNN`` escape instead. Standard library only.
"""

from __future__ import annotations

import re
from typing import Any, TextIO

_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CONTROLS_EXCEPT_LAYOUT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _visible(match: re.Match) -> str:
    return "\\x%02x" % ord(match.group())


def escape_controls(value: Any) -> str:
    """One untrusted field: every control, newline and tab included, is escaped."""
    return _CONTROLS.sub(_visible, str(value))


def escape_output(text: Any) -> str:
    """Assembled output: newline and tab are layout, every other control is escaped."""
    return _CONTROLS_EXCEPT_LAYOUT.sub(_visible, str(text))


class EscapingWriter:
    """A text stream wrapper that applies ``escape_output`` to everything written."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        self._stream.write(escape_output(text))
        return len(text)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)
