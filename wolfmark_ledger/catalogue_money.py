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

# ``[^<>]`` rather than ``[^>]``: a run of ``<`` with no ``>`` after it must not
# be rescanned from every ``<``.
_TAG = re.compile(r"<[^<>]+>")
_WS = re.compile(r"\s+")


class _Text(HTMLParser):
    """Visible text of a fragment. Script and style bodies are skipped, and a
    stray ``<`` in inline JavaScript cannot swallow the rest of the page."""

    SKIP = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = False

    def handle_starttag(self, tag, attrs):
        if str(tag).lower() in self.SKIP:
            self.skipping = True

    def handle_endtag(self, tag):
        if str(tag).lower() in self.SKIP:
            self.skipping = False

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def text_of(html: str) -> str:
    """Visible text of a fragment, whitespace collapsed."""
    raw = str(html or "")
    parser = _Text()
    try:
        parser.feed(raw)
        parser.close()
        text = " ".join(parser.parts)
    except Exception:  # malformed markup is data, not a crash
        text = ""
    if not text.strip():
        # A fragment that begins inside a <script> never leaves it. Fall back to
        # a blunt strip rather than returning nothing.
        text = _TAG.sub(" ", raw)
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


class _Rows(HTMLParser):
    """Cell text of every table row, read in one pass over the markup.

    A cell still open when its row closes, and a row still open when the
    fragment ends, are dropped: nothing searches ahead for a closer. A ``<tr>``
    or cell opened inside an open one is content of the outer one, so a nested
    table reads as text of the cell that holds it.
    """

    SKIP = _Text.SKIP

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.row: Optional[list[str]] = None
        self.cell: Optional[list[str]] = None
        self.skipping = False

    def handle_starttag(self, tag, attrs):
        name = str(tag).lower()
        if name in self.SKIP:
            self.skipping = True
        elif name == "tr":
            if self.row is None:
                self.row = []
        elif name in ("td", "th"):
            if self.row is not None and self.cell is None:
                self.cell = []

    def handle_endtag(self, tag):
        name = str(tag).lower()
        if name in self.SKIP:
            self.skipping = False
        elif name in ("td", "th"):
            if self.row is not None and self.cell is not None:
                self.row.append(_WS.sub(" ", " ".join(self.cell)).strip())
                self.cell = None
        elif name == "tr":
            if self.row:
                self.rows.append(self.row)
            self.row = None
            self.cell = None

    def handle_data(self, data):
        if self.cell is not None and not self.skipping:
            self.cell.append(data)


def html_rows(html: str) -> list[list[str]]:
    """Cell text of every ``<tr>`` in the fragment."""
    parser = _Rows()
    try:
        parser.feed(str(html or ""))
        parser.close()
    except Exception:  # malformed markup is data, not a crash
        pass
    return parser.rows


def table_by_headers(html: str, headers: list[str]) -> list[list[str]]:
    """Rows of the first table whose header cell set contains every header."""
    rows = html_rows(html)
    for index, row in enumerate(rows):
        joined = " ".join(c.lower() for c in row)
        if all(h.lower() in joined for h in headers):
            return rows[index:]
    return []


def slug(text: str) -> str:
    """Vendor label → catalogue id fragment ("Max 10×" → "max-10x")."""
    return re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower().replace("×", "x")).strip("-")
