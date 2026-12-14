"""A file-based CLI over the same registry and dispatcher as MCP."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .server import TOOL_SPECS, dispatch


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List the actual imported MCP catalog without CAD access")
    call = commands.add_parser("call", help="Call one registered tool through the MCP dispatcher")
    call.add_argument("tool")
    call.add_argument("--arguments-file", type=Path, required=True)
    lint = commands.add_parser("lint-documents", help="Check live document window cleanup without changing CAD")
    lint.add_argument("--arguments-file", type=Path, help="JSON with baseline_document_keys and keep")
    lint.add_argument("--workspace-root", help="Workspace used to identify disposable paths under scratch/")
    seams = commands.add_parser("lint-seams", help="Check required G1/G2 seams in a saved native part")
    delivery = commands.add_parser("deliver-part", help="Publish a saved part after design and seam checks pass (include review_id alongside seams)")
    for command in (seams, delivery):
        command.add_argument("model", type=Path, help="Saved SLDPRT file to verify from disk")
        command.add_argument("--arguments-file", type=Path, required=True, help="JSON specifying required seams and tolerances")
    delivery.add_argument("destination", type=Path, help="New SLDPRT path in an existing delivery directory")
    args = parser.parse_args()
    if args.command in ("lint-seams", "deliver-part"):
        from .sw_seam_gate import check_saved_seams, deliver_part

        try:
            spec = json.loads(args.arguments_file.read_text(encoding="utf-8-sig"))
            payload = (deliver_part(args.model, args.destination, spec) if args.command == "deliver-part"
                       else check_saved_seams(args.model, spec))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        return 0 if payload["ok"] else 1
    if args.command == "list":
        payload = [spec._asdict() for spec in TOOL_SPECS]
        ok = True
    else:
        try:
            arguments = json.loads(args.arguments_file.read_text(encoding="utf-8-sig")) if args.arguments_file else {}
            if not isinstance(arguments, dict):
                raise ValueError("Arguments file must contain a JSON object.")
            if args.command == "lint-documents":
                if args.workspace_root:
                    arguments["workspace_root"] = args.workspace_root
                payload = dispatch("lint_open_documents", arguments)
            else:
                payload = dispatch(args.tool, arguments)
        except (OSError, ValueError) as exc:
            payload = {"ok": False, "message": str(exc)}
        ok = payload.get("ok", False)
    print(json.dumps(payload, ensure_ascii=False, default=str))
    if args.command == "lint-documents" and payload.get("data", {}).get("status") == "violations":
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
