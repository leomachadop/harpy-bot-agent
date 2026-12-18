#!/usr/bin/env python3
"""Compute the next SemVer release from Conventional Commits.

Used by .github/workflows/release.yml after tests pass on ``main``. The
latest reachable ``vX.Y.Z`` tag is bumped according to the commits since that
tag:

* ``BREAKING CHANGE:`` / ``BREAKING-CHANGE:`` footer or ``!`` before ``:``
  (for example ``feat!:``) -> major
* ``feat:`` / ``feat(scope):`` -> minor
* ``fix:`` / ``perf:`` -> patch
* every other commit type (``docs``, ``chore``, ``ci``, ``refactor``, ...)
  does not trigger a release

When no SemVer tag exists yet the first release is ``v1.0.0`` as long as at
least one releasable commit is present. If there are no releasable commits
the script reports ``should_release=false`` and the workflow skips cleanly.

Outputs written to stdout and, when requested with ``--github-output``, to
the GitHub Actions output file:

    should_release=true|false
    version=1.0.0        (without the leading "v"; empty when skipped)
    tag=v1.0.0           (empty when skipped)
    major_minor=1.0      (empty when skipped)
    previous_tag=v0.9.0  (empty when no previous tag)
"""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path
from typing import Iterable, Sequence

TAG_RE = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")
HEADER_RE = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]*)\))?(?P<breaking>!)?:\s+\S")
BREAKING_FOOTER_RE = re.compile(r"^BREAKING[ -]CHANGE:\s+\S", re.MULTILINE)

MAJOR = "major"
MINOR = "minor"
PATCH = "patch"

_RANK = {PATCH: 1, MINOR: 2, MAJOR: 3}
_MINOR_TYPES = {"feat"}
_PATCH_TYPES = {"fix", "perf"}


def bump_for_commit(subject: str, body: str = "") -> str | None:
    """Return the SemVer bump requested by a single commit, or None."""
    match = HEADER_RE.match(subject.strip())
    if not match:
        return None
    if match.group("breaking") or BREAKING_FOOTER_RE.search(body or ""):
        return MAJOR
    commit_type = match.group("type").lower()
    if commit_type in _MINOR_TYPES:
        return MINOR
    if commit_type in _PATCH_TYPES:
        return PATCH
    return None


def bump_for_commits(commits: Iterable[tuple[str, str]]) -> str | None:
    """Return the highest bump across all commits, or None if none qualify."""
    highest: str | None = None
    for subject, body in commits:
        bump = bump_for_commit(subject, body)
        if bump is not None and (highest is None or _RANK[bump] > _RANK[highest]):
            highest = bump
    return highest


def parse_tag(tag: str) -> tuple[int, int, int] | None:
    """Parse a ``vX.Y.Z`` tag into a numeric tuple, or None."""
    match = TAG_RE.match(tag.strip())
    if not match:
        return None
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
    )


def compute_next_version(last_tag: str | None, bump: str | None) -> str | None:
    """Return the next version without the leading ``v``, or None to skip."""
    if bump is None:
        return None
    if last_tag is None:
        return "1.0.0"
    parsed = parse_tag(last_tag)
    if parsed is None:
        raise ValueError("last_tag must match vX.Y.Z")
    major, minor, patch = parsed
    if bump == MAJOR:
        return f"{major + 1}.0.0"
    if bump == MINOR:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout


def latest_semver_tag(repo: Path) -> str | None:
    """Return the highest ``vX.Y.Z`` tag reachable from HEAD, or None."""
    output = _git(repo, "tag", "--list", "v*", "--merged", "HEAD")
    candidates: list[tuple[tuple[int, int, int], str]] = []
    for line in output.splitlines():
        tag = line.strip()
        parsed = parse_tag(tag)
        if parsed is not None:
            candidates.append((parsed, tag))
    if not candidates:
        return None
    return max(candidates)[1]


def commits_since(repo: Path, last_tag: str | None) -> list[tuple[str, str]]:
    """Return ``(subject, body)`` pairs for commits since ``last_tag``."""
    revision_range = f"{last_tag}..HEAD" if last_tag else "HEAD"
    output = _git(repo, "log", "-z", "--format=%s%x1f%b", revision_range)
    commits: list[tuple[str, str]] = []
    for record in output.split("\0"):
        if not record:
            continue
        subject, _, body = record.partition("\x1f")
        commits.append((subject, body))
    return commits


def build_outputs(repo: Path) -> tuple[dict[str, str], str | None, str | None]:
    """Compute GitHub Actions outputs plus the bump and previous tag."""
    last_tag = latest_semver_tag(repo)
    bump = bump_for_commits(commits_since(repo, last_tag))
    version = compute_next_version(last_tag, bump)
    outputs = {
        "should_release": "true" if version is not None else "false",
        "version": version or "",
        "tag": f"v{version}" if version else "",
        "major_minor": ".".join(version.split(".")[:2]) if version else "",
        "previous_tag": last_tag or "",
    }
    return outputs, bump, last_tag


def _write_github_output(path: str, outputs: dict[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".", help="Git repository path (default: current directory)")
    parser.add_argument(
        "--github-output",
        default=None,
        help="Append outputs to this GitHub Actions output file ($GITHUB_OUTPUT)",
    )
    args = parser.parse_args(argv)

    outputs, bump, last_tag = build_outputs(Path(args.repo).resolve())

    for key, value in outputs.items():
        print(f"{key}={value}")
    if args.github_output:
        _write_github_output(args.github_output, outputs)

    if outputs["should_release"] == "true":
        base = last_tag or "(no previous tag)"
        print(f"Next release: {outputs['tag']} ({bump} bump since {base})")
    else:
        base = last_tag or "the initial commit"
        print(f"No releasable commits since {base} - skipping release")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
