from dataclasses import dataclass
import json
from pathlib import Path
from time import perf_counter

from .geometry import equivalent
from .learning import AdaptiveHarness
from .memory import GuardError, Memory, Revision, fingerprint
from .workflow import FixedHarness, run_job


@dataclass(frozen=True)
class Case:
    source: Path
    memory: Path
    request: Revision
    adaptive_first: bool


def compare(session, cases, library, folder, on_result=None):
    digest = fingerprint(library)
    calibration_source = json.loads(library.read_text(encoding="utf8"))["source"]
    folder = folder.resolve()
    if not folder.is_relative_to(session.root.resolve()):
        raise GuardError("Comparison must stay in the isolated workspace")
    folder.mkdir(exist_ok=False)
    pairs = []
    for index, case in enumerate(cases, 1):
        if Memory.load(case.memory).digest == calibration_source:
            raise GuardError("The source was used during calibration")
        order = "BA" if case.adaptive_first else "AB"
        results = {}
        for arm in order:
            if fingerprint(library) != digest:
                raise GuardError("Experience changed during evaluation")
            start = perf_counter()
            policy = FixedHarness() if arm == "A" else AdaptiveHarness.recall(library)
            target = folder / f"pair-{index:02}-{arm}"
            report = run_job(session, case.source, case.memory, case.request, policy, target)
            report["seconds"] = perf_counter() - start
            report.update(pair=index, arm=arm, order=order)
            results[arm] = report
            with (target / "report.json").open("x", encoding="utf8") as fp:
                json.dump(report, fp, indent=2)
            if on_result:
                on_result(report)
        a, b = results["A"], results["B"]
        matched = (a["ok"] and b["ok"] and a["source"] == b["source"]
                   and a["request"] == b["request"] and equivalent(a["geometry"], b["geometry"]))
        pairs.append(dict(pair=index, order=order, matched=matched,
                          A=a["seconds"], B=b["seconds"]))
    if fingerprint(library) != digest:
        raise GuardError("Experience changed during evaluation")
    with (folder / "pairs.json").open("x", encoding="utf8") as fp:
        json.dump(dict(library=digest, pairs=pairs), fp, indent=2)
    return pairs
