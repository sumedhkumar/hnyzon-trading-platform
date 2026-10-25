"""Strict semantic versions for skills (FR-M4-01): ``MAJOR.MINOR.PATCH`` only, no pre-release tags."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.core.errors import HnyzonError

_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class InvalidVersionError(HnyzonError):
    code = "invalid_version"


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, text: str) -> SemVer:
        m = _RE.match(str(text).strip())
        if m is None:
            raise InvalidVersionError(
                f"{text!r} is not a MAJOR.MINOR.PATCH version", missing_input="version"
            )
        return cls(int(m[1]), int(m[2]), int(m[3]))

    def bump(self, part: Literal["major", "minor", "patch"]) -> SemVer:
        if part == "major":
            return SemVer(self.major + 1, 0, 0)
        if part == "minor":
            return SemVer(self.major, self.minor + 1, 0)
        return SemVer(self.major, self.minor, self.patch + 1)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"
