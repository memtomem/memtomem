"""Prints src/scripts_table.rs: letters by script, as `reranker/language.py` tells them apart."""

import unicodedata


def script(char: str) -> str | None:
    if not char.isalpha() or unicodedata.category(char) == "Lm":
        return None
    name = unicodedata.name(char, "").partition(" ")[0]
    return {"": None, "LATIN": None, "GREEK": "GREEK"}.get(name, "OTHER")


runs: list[list] = []
previous = None
for code in range(0x110000):
    current = None if 0xD800 <= code <= 0xDFFF else script(chr(code))
    if current is not None and current == previous:
        runs[-1][1] = code
    elif current is not None:
        runs.append([code, code, current])
    previous = current

print("//! Letters by script, from CPython's `unicodedata`.")
print("//! Written by `tests/python/scripts_table.py`.")
for name in ("GREEK", "OTHER"):
    print(f"\n#[rustfmt::skip]\npub const {name}: &[(u32, u32)] = &[")
    line = "   "
    for first, last, kind in runs:
        if kind != name:
            continue
        item = f" ({first:#x}, {last:#x}),"
        if len(line) + len(item) > 100:
            print(line)
            line = "   "
        line += item
    print(line)
    print("];")
