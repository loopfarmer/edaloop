"""Text out of a house's own document: a PDF a page at a time, an HTML page with its table cells kept apart, or plain text.

Nothing here keeps the document. It reads the user's copy and hands back text for `recipe.build` to search.
Table cells come back separated by a tab (HTML) or by runs of two or more spaces (`pdftotext -layout`), and
`cells()` splits on either.
"""
from __future__ import annotations

import hashlib
import html
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

_BLOCK = {"p", "div", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article",
          "header", "footer", "dt", "dd", "blockquote", "pre", "hr", "thead", "tbody", "caption"}
_CELL = {"td", "th"}
_SKIP = {"script", "style", "noscript", "svg", "template", "head"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        elif tag in _CELL:
            self.out.append("\t")
        elif tag in _BLOCK:
            self.out.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(raw: str) -> str:
    p = _Text()
    p.feed(raw)
    lines = []
    for line in "".join(p.out).split("\n"):
        cells = [c.strip() for c in line.split("\t")]
        cells = [c for c in cells if c]
        if cells:
            lines.append("\t".join(cells))
    return html.unescape("\n".join(lines))


def pdf_pages(path: Path) -> dict[int, str]:
    if not shutil.which("pdftotext") or not shutil.which("pdfinfo"):
        raise RuntimeError("pdftotext and pdfinfo (poppler) are needed to read a PDF; install poppler")
    info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, check=True).stdout
    n = int(re.search(r"^Pages:\s+(\d+)", info, re.M).group(1))
    out = {}
    for i in range(1, n + 1):
        out[i] = subprocess.run(["pdftotext", "-layout", "-f", str(i), "-l", str(i), str(path), "-"],
                                capture_output=True, text=True, check=True).stdout
    return out


def read_pages(path: Path) -> dict:
    """{page number: text} for a PDF; {None: text} for HTML or text."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return pdf_pages(path)
    raw = path.read_text(errors="replace")
    if suffix in (".html", ".htm") or raw.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        return {None: html_to_text(raw)}
    return {None: raw}


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def cells(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"\t|\s{2,}", line.strip()) if c.strip()]


def squash(text: str) -> str:
    """One line, single spaces, typographic quotes made plain, for prose searches."""
    t = text.replace("”", '"').replace("“", '"').replace("″", '"').replace("’", "'")
    return re.sub(r"\s+", " ", t)
