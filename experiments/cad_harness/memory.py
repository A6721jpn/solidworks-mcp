"""Design records for a family of three-arm sheet parts. All inputs are in mm."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from math import isclose, isfinite
from pathlib import Path


class GuardError(Exception):
    """A mismatched source or session must never be retried."""


class Rejected(Exception):
    """A disposable result failed a manufacturing or workflow check."""


def fingerprint(path: Path) -> str:
    with path.open("rb") as source:
        return sha256(source.read()).hexdigest()


@dataclass(frozen=True)
class Revision:
    center: float
    sides: float
    hole_y: float


@dataclass(frozen=True)
class Memory:
    digest: str
    dimensions: dict[str, float]
    bends: tuple[str, ...]
    flat: str
    folded: str
    pattern: str
    sketch: str
    thickness: float
    intent: str
    allow_pattern_repair: bool = False

    @classmethod
    def capture(cls, source, dimensions, snapshot, **conditions):
        controls = {r["name"]: r["value_mm"] for r in dimensions
                    if r["owner"] == conditions["sketch"] and not r["driven"]}
        bends = tuple(sorted(f["name"] for f in snapshot["features"] if f["type"] == "SM3dBend"))
        return cls(fingerprint(source), controls, bends, **conditions)

    def save(self, path: Path):
        with path.open("x", encoding="utf8") as fp:
            json.dump(asdict(self), fp, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: Path):
        fields = json.loads(path.read_text(encoding="utf8"))
        fields["bends"] = tuple(fields["bends"])
        return cls(**fields)

    def plan(self, request: Revision) -> dict[str, float]:
        if not self.intent or len(self.bends) != 5 or self.flat == self.folded:
            raise GuardError("Design intent, five named bends and distinct configurations required")
        if not all(isfinite(x) and x > 0 for x in asdict(request).values()):
            raise GuardError("Invalid requested dimensions")
        changes = {"H05_Y": request.hole_y}
        if "BAND_WIDTH" in self.dimensions:
            if request.center != request.sides:
                raise GuardError("A shared control cannot express independent widths")
            changes["BAND_WIDTH"] = request.center
        else:
            changes.update(CENTER_BAND_WIDTH=request.center, SIDE_BAND_WIDTH=request.sides)
        needed = {"TOTAL_LENGTH", "TOP_Y", "BAND_PITCH", "ROOT_HEIGHT", "CORNER_R", *changes}
        needed.update(f"H{i:02}_{axis}" for i in range(1, 13)
                      for axis in ("Y",) + (("X",) if i <= 4 or i >= 9 else ()))
        if not needed <= self.dimensions.keys():
            raise GuardError("Missing design controls")
        return changes

    def validate_controls(self, rows, changes):
        actual = {r["full_name"]: r["display_value"] for r in rows
                  if not r["driven"] and r["kind"] == "linear"}
        for key, value in (self.dimensions | changes).items():
            if not isclose(actual.get(f"{key}@{self.sketch}", float("nan")),
                           value, abs_tol=0.00001, rel_tol=0):
                raise Rejected(f"Unexpected dimension {key}")

    def holes(self, request: Revision):
        for i in range(1, 13):
            x = self.dimensions.get(f"H{i:02}_X", 0)
            y = request.hole_y if i == 5 else self.dimensions[f"H{i:02}_Y"]
            yield (-x if i < 5 else x), -y
