"""In-place edits of config.json that keep the user's formatting and comments.

Only used to drop schedule rules whose `expires` has passed (`remove_expired_rules`).
The file is JSONC, so it isn't re-serialised: the rule objects are cut out of the text.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from datetime import datetime, tzinfo
from pathlib import Path

from inkydash import jsonc
from inkydash.config import Config


def expired_rules(config: Config, now: datetime, tz: tzinfo) -> list[str]:
    return [r.name for r in config.schedule if (exp := r.expires_at(tz)) is not None and now >= exp]


def _tokens(text: str) -> Iterator[tuple[str, int, int]]:
    """Structural tokens outside strings and comments: (kind, start, end); kind is the
    character for {}[],: and "str" for a string (start/end include the quotes)."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            yield "str", i, j + 1
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            if c in "{}[],:":
                yield c, i, i + 1
            i += 1


def _schedule_elements(text: str) -> list[tuple[int, int]]:
    """(start, end) of each object in the top-level "schedule" array."""
    toks = list(_tokens(text))
    depth = 0
    for k, (kind, s, e) in enumerate(toks):
        if kind in "{[":
            depth += 1
        elif kind in "}]":
            depth -= 1
        elif (kind == "str" and depth == 1 and text[s:e] == '"schedule"'
              and k + 2 < len(toks) and toks[k + 1][0] == ":" and toks[k + 2][0] == "["):
            out: list[tuple[int, int]] = []
            d, start = 0, 0
            for kind2, s2, e2 in toks[k + 3:]:
                if kind2 in "{[":
                    if d == 0:
                        start = s2
                    d += 1
                elif kind2 in "}]":
                    if d == 0:
                        return out          # end of the schedule array
                    d -= 1
                    if d == 0:
                        out.append((start, e2))
            return out
    return []


def remove_rules(text: str, names: set[str]) -> str:
    """`text` without the schedule rules named `names`, everything else untouched."""
    elems = _schedule_elements(text)
    drop = []
    for s, e in elems:
        try:
            drop.append(jsonc.loads(text[s:e]).get("name") in names)
        except ValueError:
            drop.append(False)
    # each run of neighbouring removed rules i..j is one cut, together with one separator
    cuts: list[tuple[int, int]] = []
    i, n = 0, len(elems)
    while i < n:
        if not drop[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and drop[j + 1]:
            j += 1
        if i > 0:
            cuts.append((elems[i - 1][1], elems[j][1]))   # from the end of the previous kept rule
        elif j + 1 < n:
            cuts.append((elems[0][0], elems[j + 1][0]))   # up to the start of the next kept rule
        else:
            cuts.append((elems[0][0], elems[j][1]))       # all of them
        i = j + 1
    for s, e in reversed(cuts):
        text = text[:s] + text[e:]
    return text


def remove_expired_rules(path: Path, config: Config, now: datetime, tz: tzinfo) -> list[str]:
    """Delete expired rules from the file at `path`. Keeps a timestamped backup next to it
    and writes atomically. Returns the names removed (empty when nothing had expired)."""
    from inkydash.config import parse_config

    names = expired_rules(config, now, tz)
    if not names:
        return []
    text = path.read_text(encoding="utf-8")
    new = remove_rules(text, set(names))
    # check the result before touching the file: same config, minus exactly those rules
    before = [r.get("name") for r in jsonc.loads(text).get("schedule", [])]
    after_data = jsonc.loads(new)
    after = [r.get("name") for r in after_data.get("schedule", [])]
    if after != [n for n in before if n not in names]:
        raise ValueError(f"could not remove {names} cleanly from {path}")
    parse_config(after_data, path)

    stamp = now.astimezone(tz).strftime("%Y%m%d-%H%M")
    shutil.copy2(path, path.with_name(f"{path.name}.{stamp}.bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return names
