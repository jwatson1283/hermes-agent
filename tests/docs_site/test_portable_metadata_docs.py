"""Creating-skills must teach the portable metadata shape separately from the native one.

The native SKILL.md example nests `metadata.hermes.*`; portable Agent Plugins v1
packages reject nested metadata with `metadata must map string keys to string
values` and drop the skill. If the portable example disappears, or someone copies
the native block into it, a submitter silently ships zero skills.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "apps" / "docs" / "content" / "en" / "developer-guide" / "creating-skills.md"


def _portable_section() -> str:
    text = DOC.read_text(encoding="utf-8")
    assert "### Portable packages" in text, "creating-skills.md lost its portable-packages section"
    return text.split("### Portable packages", 1)[1]


def _first_yaml_example(section: str) -> dict:
    blocks = re.findall(r"```yaml\n(.*?)```", section, re.DOTALL)
    assert blocks, "portable section has no YAML example"
    documents = list(yaml.safe_load_all(blocks[0]))
    assert documents, "portable YAML example is empty"
    frontmatter = documents[0]
    assert isinstance(frontmatter, dict) and "metadata" in frontmatter
    return frontmatter


def test_portable_example_uses_flat_string_metadata():
    metadata = _first_yaml_example(_portable_section())["metadata"]
    assert isinstance(metadata, dict) and metadata
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())
    assert "hermes" not in metadata, "portable example must not nest metadata.hermes"


def test_native_metadata_is_marked_native_only():
    text = DOC.read_text(encoding="utf-8")
    assert "native-only" in text
    section = _portable_section()
    assert "metadata must map string keys to string values" in section
    assert "Do not nest it in a portable package" in section