import pytest
from memtomem.web.routes.context_skills import _parse_skill_description


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("---\nname: x\ndescription: Plain text\n---\nBody\n", "Plain text"),
        ('---\ndescription: "Double quoted"\n---\nBody\n', "Double quoted"),
        ("---\ndescription: 'Single quoted'\n---\nBody\n", "Single quoted"),
        ("---\nDescription: Capital key\n---\nBody\n", "Capital key"),
        ("---\ndescription: Use when: asked\n---\nBody\n", "Use when: asked"),
        ("---\ndescription:\n---\nFirst body line\n", "First body line"),
        ('---\ndescription: ""\n---\nFirst body line\n', "First body line"),
        ("---\nname: x\n---\n# Heading\n\nFirst body line\n", "First body line"),
        (
            "---\nname: x\nmetadata:\n  description: nested\n---\nFirst body line\n",
            "First body line",
        ),
        ("# Heading\n\n  First body line  \nSecond\n", "First body line"),
        ("\ufeff---\ndescription: With BOM\n---\nBody\n", "With BOM"),
        ("---\nname: x\n---\n# Only a heading\n", ""),
        ("", ""),
    ],
)
def test_parse_skill_description(content: str, expected: str) -> None:
    assert _parse_skill_description(content) == expected
