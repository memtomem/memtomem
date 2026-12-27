"""Write what Python 3.12's `ntpath` and `PureWindowsPath` answer for odd spellings of paths.

    python3.12 native/tools/ntpath_cases.py > native/crates/mm-core/tests/fixtures/ntpath.json
"""

import json
import ntpath
import random
from pathlib import PureWindowsPath

PIECES = [
    "\\", "\\", "\\", "/", "/", ":", ".", "..", "?", "C:", "c:", "D:", "a", "b.md", "x ", "y.",
    "한글", "é:", "UNC", "unc", "server", "share", "\\\\?\\", "\\\\.\\", "\\\\?\\UNC\\", "//?/unc/",
]  # fmt: skip

rng = random.Random(312)


def spelling() -> str:
    return "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 9)))


cases = {spelling() for _ in range(700)}
rows = [
    [
        p,
        list(ntpath.splitroot(p)),
        ntpath.normpath(p),
        list(ntpath.split(p)),
        ntpath.isabs(p),
        str(PureWindowsPath(p)),
        PureWindowsPath(p).anchor,
    ]
    for p in sorted(cases)
]
joins = [[a := spelling(), b := spelling(), ntpath.join(a, b)] for _ in range(500)]
print(json.dumps({"paths": rows, "joins": joins}, ensure_ascii=False, separators=(",", ":")))
