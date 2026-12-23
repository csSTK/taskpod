"""requirements.txt, the packages the image installs, belongs to pyproject.toml."""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
UPDATE = "run the command at the top of requirements.txt in orchestrator/"


def locked() -> dict[str, str]:
    """Name to version; every entry must be pinned and have hashes."""
    text = re.sub(r"(?m)^ *#.*\n", "", (ROOT / "requirements.txt").read_text())
    found = {}
    for entry in re.split(r"\n(?=\S)", text.strip()):
        m = re.match(r"([\w.-]+)==([^ ;]+)", entry)
        assert m and "--hash=sha256:" in entry, entry[:200]
        found[canonicalize_name(m[1])] = m[2]
    return found


def test_every_dependency_is_locked_at_an_allowed_version():
    versions = locked()
    for line in [*PROJECT["project"]["dependencies"], *PROJECT["build-system"]["requires"]]:
        need = Requirement(line)
        version = versions.get(canonicalize_name(need.name))
        assert version and need.specifier.contains(version), f"{line} is locked at {version}: {UPDATE}"


def test_the_locked_build_backend_is_the_one_the_project_names():
    assert PROJECT["project"]["optional-dependencies"]["build"] == PROJECT["build-system"]["requires"]
