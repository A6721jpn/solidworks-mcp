"""Compare read-only MCP calls to two servers on the same saved part."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


CASES = {
    "document": ("get_active_document_info", {}),
    "snapshot": ("model_snapshot", {"format": "json"}),
    "planes": ("list_reference_planes", {}),
    "dimensions": ("list_dimensions", {}),
    "faces": ("list_faces", {"limit": 5}),
    "top_faces": ("list_faces", {"normal": [0, 0, 1], "limit": 5}),
    "edges": ("list_edges", {"limit": 5}),
    "straight_edges": ("list_edges", {"curve_type": "line", "limit": 5}),
    "default_edges": ("list_edges", {}),
}


async def connect(stack, launcher):
    launcher = launcher.resolve(strict=True)
    # The SDK otherwise forwards only a small allowlist of environment variables.
    env = {k: v for k, v in os.environ.items() if k.startswith("SW_MCP_")}
    env.update(SW_MCP_AUTO_DISMISS_DIALOGS="0", SW_MCP_REFS="1", SW_MCP_COMPACT="1")
    params = StdioServerParameters(command=sys.executable, args=[str(launcher)], env=env, cwd=launcher.parent)
    streams = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(*streams))
    await session.initialize()
    catalog = await session.list_tools()
    return session, catalog.tools


async def read(session, name, args):
    started = time.perf_counter()
    response = await session.call_tool(name, args, read_timeout_seconds=timedelta(minutes=4))
    elapsed = (time.perf_counter() - started) * 1000
    if response.isError or len(response.content) != 1 or response.content[0].type != "text":
        raise RuntimeError(f"{name} failed or returned unexpected content")
    text = response.content[0].text
    result = json.loads(text)
    if not result.get("ok") or "dialog" in result:
        raise RuntimeError(f"{name} failed: {result.get('message')}")
    timing = result.pop("timing_ms")
    data = result["data"]
    if name == "model_snapshot":
        data["snapshot"].pop("taken_at")
    if name in {"list_faces", "list_edges"}:
        key = name[5:]
        count = min(args.get("limit", 80 if key == "edges" else 60), data["matched"])
        if len(data[key]) != count or not 0 <= count <= data["matched"] <= data["total_" + key]:
            raise ValueError(f"{name} returned inconsistent counts")
        if not all(row.get("ref") for row in data[key]):
            raise ValueError(f"{name} returned incomplete references")
    digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return data, {"ms": round(elapsed, 3), "server_ms": timing["total"], "bytes": len(text.encode()), "sha256": digest}


async def run(args):
    async with AsyncExitStack() as stack:
        sessions = {}
        sessions["before"], tools = await connect(stack, args.before)
        sessions["after"], other = await connect(stack, args.after)
        if tools != other:
            raise ValueError("Tool catalogs differ")
        report = {"tools": len(tools), "pairs": args.pairs, "setup": [], "warmup": {}, "cases": {}, "errors": []}
        try:
            for session in sessions.values():
                info, sample = await read(session, *CASES["document"])
                report["setup"].append(sample)
                if Path(info["document"]["path"]) != args.document or info["document"]["document_type"] != "part":
                    raise ValueError("Open the specified disposable part first")
            expected = {}
            for case in args.cases:
                report["cases"][case] = {"before": [], "after": []}
                report["warmup"][case] = {}
            for pair in range(args.pairs + 1):
                for case in args.cases:
                    order = ("before", "after") if pair % 2 else ("after", "before")
                    for side in order:
                        data, sample = await read(sessions[side], *CASES[case])
                        if case == "document" and Path(data["document"]["path"]) != args.document:
                            raise ValueError("Active document changed")
                        if case == "snapshot":
                            snap = data["snapshot"]
                            if Path(snap["doc"]["path"]) != args.document or not snap.get("volume_mm3"):
                                raise ValueError("Expected a nonempty solid part")
                        if case in {"faces", "edges", "straight_edges", "top_faces", "default_edges"}:
                            if not data["matched"]:
                                raise ValueError(f"The fixture has no matches for {case}")
                        if expected.setdefault(case, sample["sha256"]) != sample["sha256"]:
                            raise ValueError(f"Output changed in {case} ({side}, pair {pair})")
                        if pair:
                            report["cases"][case][side].append(sample)
                        else:
                            report["warmup"][case][side] = sample
                print(f"Completed round {pair} of {args.pairs} (round 0 warms up)", flush=True)
            for case, rows in report["cases"].items():
                for side, samples in rows.items():
                    times = [s["ms"] for s in samples]
                    print(case, side, statistics.median(times), min(times), max(times))
        except Exception as exc:
            report["errors"].append(str(exc))
            raise
        finally:
            args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "document", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--cases", choices=list(CASES), nargs="+", default=list(CASES))
    parser.add_argument("--pairs", type=int, default=5)
    args = parser.parse_args()
    if args.pairs < 1 or not args.document.is_file() or args.output.exists():
        parser.error("Supply a saved part, a positive pair count and a new report path")
    if len(args.cases) != len(set(args.cases)):
        parser.error("Specify each case at most once")
    args.document = args.document.resolve()
    asyncio.run(run(args))
