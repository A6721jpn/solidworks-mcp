from dataclasses import asdict, dataclass
import json
from pathlib import Path
from time import perf_counter

from .geometry import equivalent
from .memory import GuardError
from .workflow import FixedHarness, Strategy


@dataclass(frozen=True)
class Tactic:
    flag: str
    stage: str
    cue: str
    lesson: str

    def matches(self, memory, active):
        if self.flag == "active_first":
            return active == memory.folded
        return (active == memory.folded and len(memory.bends) == 5
                and bool(memory.sketch) and "H05_Y" in memory.dimensions)


TACTICS = (
    Tactic("active_first", "readback", "Saved state is one required deliverable",
           "Inspect the reopened state before switching to the other one."),
    Tactic("edit_folded", "edit", "One shared named sketch drives the two sheet states",
           "Set all-configuration controls from the folded state, then verify both on disk."),
)


def switches(report, stage):
    return sum(event["operation"] == "set_configuration" and event["stage"] == stage
               for attempt in report["attempts"] for event in attempt["events"])


def comparable(reference, trial):
    if not trial["ok"] or len(trial["attempts"]) != 1:
        return False
    if (trial["request"], trial["source"]) != (reference["request"], reference["source"]):
        raise GuardError("Probe and reference must use the same job and source")
    return (len(trial["attempts"][0]["repairs"]) <= len(reference["attempts"][0]["repairs"])
            and equivalent(reference["geometry"], trial["geometry"]))


class AdaptiveHarness:
    def __init__(self, tactics=()):
        self.tactics = tuple(tactics)

    @classmethod
    def recall(cls, library: Path):
        data = json.loads(library.read_text(encoding="utf8"))
        if data["version"] != 1:
            raise GuardError("Unsupported experience format")
        flags = {record["flag"] for record in data["lessons"]
                 if not record["confounded"] and
                 max(record["probe"], record["replay"]) < record["reference"]}
        return cls(t for t in TACTICS if t.flag in flags)

    def select(self, memory, active):
        return Strategy(**{t.flag: True for t in self.tactics if t.matches(memory, active)})


def learn(execute, library: Path):
    """execute(label, policy) must run a fresh copy of the same calibration order each time."""
    if library.exists():
        raise GuardError("Use a new versioned library path")
    started = perf_counter()
    reference = execute("reference", FixedHarness())
    if not reference["ok"] or len(reference["attempts"]) != 1:
        raise GuardError("Clean reference required for a behavior comparison")

    proposed = [t for t in TACTICS if switches(reference, t.stage) > 0]
    probes, selected = {}, []
    for tactic in proposed:
        trial = execute(tactic.flag, AdaptiveHarness([tactic]))
        probes[tactic.flag] = trial
        if (comparable(reference, trial)
                and switches(trial, tactic.stage) < switches(reference, tactic.stage)):
            selected.append(tactic)

    replay = execute("compose", AdaptiveHarness(selected))
    lessons = []
    if comparable(reference, replay):
        for tactic in selected:
            count = switches(reference, tactic.stage)
            actual = switches(replay, tactic.stage)
            if actual < count:
                lessons.append(dict(**asdict(tactic), reference=count, replay=actual,
                                    probe=switches(probes[tactic.flag], tactic.stage),
                                    confounded=False))
    if len(lessons) != len(selected):
        lessons = []
    data = dict(version=1, source=reference["source"], lessons=lessons,
                rejected=[t.flag for t in proposed if t.flag not in {e["flag"] for e in lessons}],
                timings={key: r["seconds"] for key, r in
                         {"reference": reference, **probes, "compose": replay}.items()},
                seconds=perf_counter() - started)
    with library.open("x", encoding="utf8") as fp:
        json.dump(data, fp, indent=2)
    return data
