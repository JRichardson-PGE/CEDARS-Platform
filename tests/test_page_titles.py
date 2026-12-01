"""Every page's title is plain text: markup in a title block shows up as raw tags in the browser tab and in screen readers."""

import re
from pathlib import Path

TITLE = re.compile(r"{%\s*block title\s*%}(.*?){%\s*endblock", re.S)


def test_title_blocks_hold_no_markup():
    root = Path(__file__).resolve().parent.parent / "cedars"
    bad = []
    for path in root.rglob("*.html"):
        for m in TITLE.finditer(path.read_text(encoding="utf-8")):
            if "<" in m.group(1) or "\n" in m.group(1):
                bad.append(f"{path.relative_to(root)}: {m.group(1)[:60]!r}")
    assert not bad, "Title blocks with markup or line breaks:\n" + "\n".join(bad)
