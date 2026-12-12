"""Two-config revision skill and shared job runner. Use only with a dedicated session."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from shutil import copyfile
from time import perf_counter
from typing import Callable

from .geometry import inspect_step
from .memory import GuardError, Memory, Rejected, Revision, fingerprint


@dataclass(frozen=True)
class Session:
    root: Path
    dispatch: Callable
    close_owned: Callable
    inspect: Callable = inspect_step


@dataclass(frozen=True)
class Strategy:
    active_first: bool = False
    edit_folded: bool = False


class FixedHarness:
    def select(self, memory, active):
        return Strategy()


class SheetRevision:
    def __init__(self, session, path, memory, request):
        self.session = session
        self.path = path
        self.memory = memory
        self.request = request
        self.guard = {"expected_document_path": str(path)}
        self.events = []
        self.repairs = []
        self.stage = "prepare"
        self.active = None

    def call(self, operation, **args):
        start = perf_counter()
        result = self.session.dispatch(operation, args)
        ok = bool(result.get("ok"))
        self.events.append(dict(stage=self.stage, operation=operation, ok=ok,
                                seconds=perf_counter() - start))
        if result.get("dialog"):
            raise GuardError("An unexpected dialog needs inspection")
        if not ok:
            raise Rejected(f"{operation} failed: {result.get('message', '')}")
        return result["data"]

    def documents(self):
        return self.call("list_open_documents")["documents"]

    def owned(self, docs):
        if (len(docs) != 1 or Path(docs[0]["path"]).resolve() != self.path
                or not docs[0]["active"]):
            raise GuardError("The active document must be the only loaded test copy")
        return docs[0]

    @contextmanager
    def opened(self):
        if self.documents():
            raise GuardError("The isolated session must start empty")
        try:
            self.call("open_document", path=str(self.path))
            self.owned(self.documents())
            data = self.call("list_configurations")
            self.active = data["active_configuration"]
            if set(data["configurations"]) != {self.memory.flat, self.memory.folded}:
                raise GuardError("An all-configurations update requires exactly the two known states")
            yield
        finally:
            docs = self.documents()
            if docs:
                row = self.owned(docs)
                self.session.close_owned(self.path, row)
            if self.documents():
                raise GuardError("The private copy did not close")
            self.active = None

    def switch(self, target):
        if self.active != target:
            data = self.call("set_configuration", name=target, **self.guard)
            if data["active_configuration"] != target:
                raise Rejected("Configuration switch failed")
            self.active = target

    def check_controls(self, changes):
        data = self.call("inspect_sketch", sketch_name=self.memory.sketch,
                         include_relations=False, include_equations=False, **self.guard)
        self.memory.validate_controls(data["dimensions"], changes)
        return data["native_sketch_status"]

    def snapshot(self):
        snap = self.call("model_snapshot", format="json", include_dimensions=False)["snapshot"]
        if Path(snap["doc"]["path"]).resolve() != self.path:
            raise GuardError("Lost document ownership")
        if snap["problems"] or snap["bodies"] != 1:
            raise Rejected("Rebuild problems or unexpected solid count")
        bends = sorted(f["name"] for f in snap["features"]
                       if f["type"] == "SM3dBend" and not f.get("suppressed"))
        if tuple(bends) != self.memory.bends:
            raise Rejected("The five active bends were not preserved")
        return snap

    def check_pattern(self, *, repair=False):
        snap = self.snapshot()
        patterns = [f for f in snap["features"]
                    if f["type"] == "FlatPattern" and f["name"] == self.memory.pattern]
        if len(patterns) != 1:
            raise GuardError("Flat pattern does not resolve uniquely")
        folded = self.active == self.memory.folded
        if bool(patterns[0].get("suppressed")) == folded:
            return snap
        if not (repair and self.memory.allow_pattern_repair):
            raise Rejected("Incorrect flat pattern state")
        start = perf_counter()
        self.call("set_configuration_features", configuration=self.active,
                  feature_names=[self.memory.pattern], suppressed=folded, **self.guard)
        self.call("rebuild_document")
        checked = self.check_pattern()
        self.repairs.append(dict(configuration=self.active, seconds=perf_counter() - start))
        return checked

    def run(self, policy, changes):
        m = self.memory
        with self.opened():
            strategy = policy.select(m, self.active)
            status = self.check_controls({})
            self.check_pattern(repair=True)
            self.stage = "edit"
            self.switch(m.folded if strategy.edit_folded else m.flat)
            updates = [dict(full_name=f"{name}@{m.sketch}", value_mm=value)
                       for name, value in changes.items()]
            self.call("set_dimensions", updates=updates, configuration_scope="all", **self.guard)
            self.switch(m.folded)
            self.check_pattern(repair=True)
            self.owned(self.documents())
            if Path(self.call("save_active_document")["path"]).resolve() != self.path:
                raise GuardError("Unexpected save destination")

        self.stage = "readback"
        results, sizes = {}, {}
        with self.opened():
            if self.active != m.folded:
                raise Rejected("The saved part did not reopen in delivery configuration")
            order = (m.folded, m.flat) if strategy.active_first else (m.flat, m.folded)
            for name in order:
                self.switch(name)
                snap = self.check_pattern()
                if self.check_controls(changes) != status:
                    raise Rejected("Unexpected change to sketch definition status")
                tag = "flat" if name == m.flat else "folded"
                step = self.path.with_suffix(f".{tag}.step")
                self.call("export_document", path=str(step), overwrite=False)
                results[tag] = self.session.inspect(step, m, self.request,
                                                   folded=name == m.folded,
                                                   native_volume=snap["volume_mm3"])
                sizes[tag] = step.stat().st_size
        if abs(results["flat"]["volume"] - results["folded"]["volume"]) > 0.03:
            raise Rejected("Sheet volume changed between configurations")
        return dict(strategy=asdict(strategy), geometry=results, step_bytes=sizes,
                    part_bytes=self.path.stat().st_size, sketch_status=status)


def run_job(session: Session, source: Path, record: Path, request: Revision, policy, folder: Path):
    start = perf_counter()
    folder = folder.resolve()
    if (not folder.is_relative_to(session.root.resolve()) or folder.exists()
            or source.suffix.lower() != ".sldprt"):
        raise GuardError("Use a fresh folder inside the isolated workspace")
    memory = Memory.load(record)
    changes = memory.plan(request)
    if fingerprint(source) != memory.digest:
        raise GuardError("Design memory does not match this revision")
    folder.mkdir(parents=True, exist_ok=False)
    report = dict(source=memory.digest, request=asdict(request), attempts=[], ok=False)
    try:
        for number in (1, 2):
            t = perf_counter()
            copy = folder / f"revision-{number}.SLDPRT"
            copyfile(source, copy)
            if fingerprint(copy) != memory.digest:
                raise GuardError("Test copy differs from recorded source")
            task = SheetRevision(session, copy, memory, request)
            attempt = dict(events=task.events, repairs=task.repairs)
            report["attempts"].append(attempt)
            try:
                result = task.run(policy if number == 1 else FixedHarness(), changes)
            except Rejected as exc:
                attempt["error"] = str(exc)
            else:
                report.update(result, ok=True)
                break
            finally:
                attempt["seconds"] = perf_counter() - t
    finally:
        if fingerprint(source) != memory.digest:
            raise GuardError("The source changed during the job")
    report["seconds"] = perf_counter() - start
    return report
