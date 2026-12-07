"""What goes into a release: the version has its CHANGELOG section, and the
wheel holds only ``dev_insights`` (no ``scripts``, ``examples`` or ``tests``).
"""

import ast
import fnmatch
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# folders that only exist in a working copy (build output, virtualenvs)
NOT_IN_GIT = {"build", "dist", "venv", "env"}


def _pyproject():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        return f.read()


def _version():
    return re.search(r'^version = "([^"]+)"$', _pyproject(), re.M).group(1)


def test_changelog_has_a_section_for_the_package_version():
    # the release workflow refuses a tag without it
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
        changelog = f.read()
    assert re.search(rf"^## \[{re.escape(_version())}\] - ", changelog, re.M)


def _excluded_patterns():
    match = re.search(
        r"^\[tool\.setuptools\.packages\.find\]\n(?:#.*\n)*exclude = (\[.*\])$",
        _pyproject(),
        re.M,
    )
    return ast.literal_eval(match.group(1))


def _has_python(folder):
    for _, _, files in os.walk(folder):
        if any(name.endswith(".py") for name in files):
            return True
    return False


def test_wheel_gets_only_dev_insights():
    # packages.find looks for namespace packages too: any top-level folder
    # with Python files goes in the wheel unless it is excluded
    patterns = _excluded_patterns()
    shipped = []
    for name in sorted(os.listdir(ROOT)):
        path = os.path.join(ROOT, name)
        if (
            not os.path.isdir(path)
            or name.startswith((".", "_"))
            or name.endswith(".egg-info")
            or name in NOT_IN_GIT
            or not name.isidentifier()
            or not _has_python(path)
        ):
            continue
        if not any(fnmatch.fnmatch(name, p) for p in patterns):
            shipped.append(name)
    assert shipped == ["dev_insights"]
    assert "scripts*" in patterns and "examples*" in patterns
