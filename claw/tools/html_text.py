"""HTML to readable text, in time proportional to the input.

The page is chosen by whoever runs the site, so nothing here may backtrack: a
regex that rescans to the end of the page for every unclosed tag lets a few
megabytes of `<script ` hold the event loop for hours.
"""

import re

_RAW_OPEN_RE = re.compile(r"<(script|style)(?=[\s/>])", re.I)
_RAW_CLOSE_RE = {name: re.compile(f"</{name}", re.I) for name in ("script", "style")}
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\n{3,}|[ \t]{2,}")


def html_to_text(html: str) -> str:
    text = _strip_tags(_drop_scripts_and_styles(html))
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return _WS_RE.sub("\n", text).strip()


def _drop_scripts_and_styles(html: str) -> str:
    kept: list[str] = []
    position = 0
    while opening := _RAW_OPEN_RE.search(html, position):
        kept.append(html[position : opening.start()])
        closing = _RAW_CLOSE_RE[opening[1].lower()].search(html, opening.end())
        if closing is None:
            # Never closed: a browser reads the rest as script too. Stopping
            # here is also what keeps this linear.
            return " ".join(kept)
        position = closing.start()
    kept.append(html[position:])
    return " ".join(kept)


def _strip_tags(html: str) -> str:
    # Past the last ">" no tag can match, and each "<" there would rescan to the end.
    end = html.rfind(">") + 1
    return _TAG_RE.sub(" ", html[:end]) + html[end:]
