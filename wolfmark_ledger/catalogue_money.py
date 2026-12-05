"""Currency-aware money parsing and the HTML text helpers the parsers share.

Vendors print prices in their own currency. Nothing here converts: a CNY price
stays CNY, an ambiguous symbol becomes an unrecorded currency rather than a
guessed one, and a parser that cannot read a page returns no plans instead of a
plausible-looking one.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any, Optional

#: Symbol → currency. Only unambiguous symbols are mapped. A bare ¥ is used for
#: both JPY and CNY, so it is deliberately absent: see ``_money``.
SYMBOLS = {
    "$": "USD", "US$": "USD", "USD": "USD",
    "£": "GBP", "GBP": "GBP",
    "€": "EUR", "EUR": "EUR",
    "CN¥": "CNY", "RMB": "CNY",
    "A$": "AUD", "C$": "CAD", "CHF": "CHF", "₹": "INR",
}

_YEN = "¥"

#: Regex source for one price token, shared by the card parsers so a page that
#: prices in yuan is read the same way as one that prices in dollars.
MONEY_TOKEN = r"(?<![A-Za-z])(?:US\$|CN¥|RMB|A\$|C\$|CHF|USD|GBP|EUR|₹|\$|£|€|¥)\s?[0-9][0-9,]*(?:\.[0-9]+)?"

#: ``$1,234.56`` / ``US$20`` / ``CN¥ 49`` / ``£9.99`` / ``RMB99``
_MONEY = re.compile(
    r"(?<![A-Za-z])(US\$|CN¥|RMB|A\$|C\$|CHF|USD|GBP|EUR|₹|\$|£|€)\s?"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)"
)
_YEN_RE = re.compile(r"(" + _YEN + r")\s?([0-9][0-9,]*(?:\.[0-9]+)?)")
_BARE = re.compile(r"(?<![A-Za-z0-9])([0-9][0-9,]*(?:\.[0-9]+)?)")

_WS = re.compile(r"\s+")
MAX_HTML_CHARS = 2 * 1024 * 1024


class _Text(HTMLParser):
    """Visible text of a fragment. Script and style bodies are skipped, and a
    stray ``<`` in inline JavaScript cannot swallow the rest of the page."""

    SKIP = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        name = str(tag).lower()
        if name in self.SKIP:
            self.skip_stack.append(name)

    def handle_endtag(self, tag):
        name = str(tag).lower()
        if name in self.skip_stack:
            if self.skip_stack[-1] == name:
                self.skip_stack.pop()

    def handle_data(self, data):
        if not self.skip_stack:
            self.parts.append(data)


def text_of(html: str) -> str:
    """Visible text of a fragment, whitespace collapsed."""
    raw = str(html or "")
    if len(raw) > MAX_HTML_CHARS:
        return ""
    parser = _Text()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:  # malformed markup is data, not a crash
        return ""
    text = " ".join(parser.parts)
    return _WS.sub(" ", text).strip()


def money(text: str) -> Optional[dict[str, Any]]:
    """First price in ``text`` as ``{amount, currency}``.

    ``currency`` is ``None`` when the page prints a symbol that means more than
    one currency (a bare ``¥``). The caller must treat that as "amount known,
    currency unresolved" and refuse to compare it with a recorded price, rather
    than assuming the most convenient currency.
    """
    raw = str(text or "")
    match = _MONEY.search(raw)
    if match:
        symbol, digits = match.group(1), match.group(2)
        return {"amount": _amount(digits), "currency": SYMBOLS.get(symbol, symbol)}
    yen = _YEN_RE.search(raw)
    if yen:
        return {"amount": _amount(yen.group(2)), "currency": None, "ambiguous_currency": "¥"}
    return None


def _amount(digits: str) -> float:
    return float(str(digits).replace(",", ""))


def amounts_in(text: str) -> list[str]:
    """Price-shaped strings, for reporting unparsed movement to a human."""
    raw = str(text or "")
    found = [_MONEY_PREFIXED(m) for m in _MONEY.finditer(raw)]
    found += [_YEN_PREFIXED(m) for m in _YEN_RE.finditer(raw)]
    return [f for f in found if f]


def _MONEY_PREFIXED(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(2)}"


def _YEN_PREFIXED(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(2)}"


class _TableRows:
    def __init__(self) -> None:
        self.rows: list[list[str]] = []
        self.row: Optional[list[str]] = None
        self.cell: Optional[list[str]] = None


class _Rows(HTMLParser):
    SKIP = _Text.SKIP

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # Keep each table's row and cell state separate. The root state also
        # accepts bare <tr> fragments used by saved vendor excerpts.
        self.tables = [_TableRows()]
        self.table_stack = [self.tables[0]]
        self.skip_stack: list[str] = []

    def _finish_cell(self) -> None:
        table = self.table_stack[-1]
        if table.row is not None and table.cell is not None:
            table.row.append(_WS.sub(" ", " ".join(table.cell)).strip())
            table.cell = None

    def _discard_row(self) -> None:
        table = self.table_stack[-1]
        table.row = None
        table.cell = None

    def _finish_row(self) -> None:
        table = self.table_stack[-1]
        self._finish_cell()
        if table.row:
            table.rows.append(table.row)
        self._discard_row()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        name = str(tag).lower()
        if self.skip_stack:
            if name in self.SKIP:
                self.skip_stack.append(name)
            return
        if name in self.SKIP:
            self.skip_stack.append(name)
            return
        if name == "table":
            table = _TableRows()
            self.tables.append(table)
            self.table_stack.append(table)
            return
        table = self.table_stack[-1]
        if name == "tr":
            # HTML permits a row to end when the next row starts.
            self._finish_row()
            table.row = []
        elif name in ("td", "th"):
            if table.row is not None:
                self._finish_cell()
                table.cell = []

    def handle_endtag(self, tag: str) -> None:
        name = str(tag).lower()
        if self.skip_stack:
            if name in self.skip_stack and self.skip_stack[-1] == name:
                self.skip_stack.pop()
            return
        if name == "table":
            if len(self.table_stack) > 1:
                # A table end is a truncation boundary: do not certify a row
                # whose cells or row were cut off by malformed markup.
                self._discard_row()
                self.table_stack.pop()
            else:
                self._discard_row()
            return
        table = self.table_stack[-1]
        if table.row is None:
            return
        if name in ("td", "th"):
            self._finish_cell()
        elif name == "tr":
            self._finish_row()

    def handle_data(self, data: str) -> None:
        table = self.table_stack[-1]
        if table.row is not None and table.cell is not None and not self.skip_stack:
            table.cell.append(data)


def html_tables(html: str) -> list[list[list[str]]]:
    """Rows grouped by HTML table, so nested and unrelated cells stay separate."""
    raw = str(html or "")
    if len(raw) > MAX_HTML_CHARS:
        return []
    parser = _Rows()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        return []
    return [table.rows for table in parser.tables if table.rows]


def html_rows(html: str) -> list[list[str]]:
    """Cell text of every ``<tr>`` in the fragment, grouped by table order."""
    return [row for table in html_tables(html) for row in table]


def table_by_headers(html: str, headers: list[str]) -> list[list[str]]:
    """Rows of the first table whose header cell set contains every header."""
    for rows in html_tables(html):
        for index, row in enumerate(rows):
            joined = " ".join(c.lower() for c in row)
            if all(h.lower() in joined for h in headers):
                return rows[index:]
    return []


def slug(text: str) -> str:
    """Vendor label → catalogue id fragment ("Max 10×" → "max-10x")."""
    return re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower().replace("×", "x")).strip("-")
