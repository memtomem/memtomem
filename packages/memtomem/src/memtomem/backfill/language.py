"""The language a person works in, as an English name that a model understands."""

from __future__ import annotations

import locale
import os
import sys

#: Code -> name. English is left out: histories are mostly in it already.
LANGUAGES = {
    "ar": "Arabic",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "es": "Spanish",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ru": "Russian",
    "sv": "Swedish",
    "th": "Thai",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "vi": "Vietnamese",
    "zh": "Chinese",
}
_TRADITIONAL = frozenset({"tw", "hk", "mo", "hant"})


def language_name(code: str) -> str | None:
    """``ko``, ``ko_KR.UTF-8``, ``zh-TW`` or ``Korean`` as a name; ``None`` if it is not known."""
    # A locale is ``ko_KR.UTF-8@modifier``; Windows also says ``Korean_Korea.949``.
    parts = code.split(".")[0].split("@")[0].replace("-", "_").lower().split("_")
    first = parts[0]
    names = {name.lower(): name for name in LANGUAGES.values()}
    name = LANGUAGES.get({"nb": "no", "nn": "no"}.get(first, first)) or names.get(first)
    if name == "Chinese" and _TRADITIONAL.intersection(parts[1:]):
        return "Traditional Chinese"
    return name


def person_language() -> str:
    """The language of this person's locale, or empty for English and what is not known."""
    if sys.platform == "win32":
        code = locale.getlocale()[0] or ""
    else:
        # The first one that is set decides, as it does for every other program.
        variables = ("LC_ALL", "LC_MESSAGES", "LANG")
        code = next((value for v in variables if (value := os.environ.get(v))), "")
    return language_name(code) or ""
