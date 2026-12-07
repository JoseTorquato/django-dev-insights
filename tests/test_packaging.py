"""What goes into a release: the version has its CHANGELOG section, and the
wheel holds only ``dev_insights`` (no ``scripts``, ``examples`` or ``tests``).
"""

import ast
import datetime
import fnmatch
import importlib.util
import os
import re
from pathlib import PurePosixPath

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# folders that only exist in a working copy (build output, virtualenvs)
NOT_IN_GIT = {"build", "dist", "venv", "env"}


def _pyproject():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        return f.read()


def _version():
    return re.search(r'^version = "([^"]+)"$', _pyproject(), re.M).group(1)


def release_date(changelog, version):
    """The date of ``## [version] - YYYY-MM-DD``, as the release workflow
    reads it: ``None`` without the section, ``ValueError`` when the date is
    not a real one (the ``YYYY-MM-DD`` placeholder)."""
    match = re.search(rf"^## \[{re.escape(version)}\] - (.*?)\s*$", changelog, re.M)
    if not match:
        return None
    return datetime.date.fromisoformat(match.group(1))


def test_changelog_has_a_dated_section_for_the_package_version():
    # the release workflow refuses a tag without it, or with the placeholder
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
        changelog = f.read()
    version = _version()
    try:
        date = release_date(changelog, version)
    except ValueError:
        pytest.fail(
            f"the CHANGELOG section '## [{version}]' has no real date (still "
            "YYYY-MM-DD?): set the release date before merging the release"
        )
    assert date is not None, f"CHANGELOG.md has no '## [{version}] - <date>' section"


def test_a_placeholder_date_is_refused():
    with pytest.raises(ValueError):
        release_date("## [9.9.9] - YYYY-MM-DD\n", "9.9.9")
    assert release_date("## [9.9.9] - 2026-12-31\n", "9.9.9") == datetime.date(
        2026, 12, 31
    )
    assert release_date("## [9.9.90] - 2026-12-31\n", "9.9.9") is None


def _check_package():
    spec = importlib.util.spec_from_file_location(
        "check_package", os.path.join(ROOT, "scripts", "check_package.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Dist:
    def __init__(self, top_level, record):
        self.top_level = top_level
        self.files = [PurePosixPath(p) for p in record]

    def read_text(self, name):
        return self.top_level if name == "top_level.txt" else None


def test_top_level_names_fall_back_to_record():
    top_level_names = _check_package().top_level_names
    record = [
        "dev_insights/__init__.py",
        "dev_insights/mcp_server.py",
        "django_dev_insights-0.5.0.dist-info/RECORD",
        "../../Scripts/django-dev-insights-mcp.exe",
    ]
    assert top_level_names(_Dist("dev_insights\n", record)) == (
        ["dev_insights"],
        "top_level.txt",
    )
    assert top_level_names(_Dist(None, record)) == (["dev_insights"], "RECORD")
    # the 0.4.0 wheel: a top-level scripts package
    bad = record + ["scripts/check_package.py", "scripts/__pycache__/x.pyc"]
    assert top_level_names(_Dist(None, bad))[0] == ["dev_insights", "scripts"]
    assert top_level_names(_Dist(None, record + ["helper.py"]))[0] == [
        "dev_insights",
        "helper",
    ]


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
