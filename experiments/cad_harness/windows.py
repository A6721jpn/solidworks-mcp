"""Windows-only adapter for an empty, dedicated, hidden SOLIDWORKS process."""
from contextlib import contextmanager
import gc
import os
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from .memory import GuardError
from .workflow import Session


@contextmanager
def isolated(pid: int, root: Path, observer=None):
    """Use inside a fresh, single-threaded runner. The caller owns the application."""
    import pythoncom
    import pywintypes
    import win32com.client.dynamic

    root = root.resolve(strict=True)
    if pid <= 0 or not root.is_dir():
        raise GuardError("An explicit private session and existing experiment root are required")
    pythoncom.CoInitialize()
    try:
        rot = pythoncom.GetRunningObjectTable()
        ctx = pythoncom.CreateBindCtx(0)
        for name in rot:
            try:
                display = name.GetDisplayName(ctx, None)
            except pywintypes.com_error:
                continue
            if display == f"SolidWorks_PID_{pid}":
                target = rot.GetObject(name)
                break
        else:
            raise GuardError("The private SOLIDWORKS process is not registered")
        app = win32com.client.dynamic.Dispatch(target.QueryInterface(pythoncom.IID_IDispatch))
        app._FlagAsMethod("GetProcessID", "GetDocuments", "CloseDoc")

        def check():
            if app is None or app.GetProcessID() != pid or app.Visible:
                raise GuardError("Lost the hidden test session")

        check()
        if app.GetDocuments():
            raise GuardError("The selected process already contains documents")
        app_id = pywintypes.IID("SldWorks.Application")

        def pinned(clsid):
            if clsid != app_id:
                raise GuardError("Unexpected COM server request in the isolated process")
            return target

        env = {"SW_MCP_OUTPUT_ROOT": str(root), "SW_MCP_AUTO_DISMISS_DIALOGS": "0",
               "SW_MCP_AUTO_DIFF": "1", "SW_MCP_REFS": "1", "SW_MCP_COMPACT": "1"}
        with patch.dict(os.environ, env), patch.object(pythoncom, "GetActiveObject", pinned):
            from solidworks_mcp import server, sw_core
            if Path(server.__file__).resolve().parents[1] != Path(__file__).resolve().parents[2]:
                raise GuardError("The MCP server must come from the experiment checkout")

            selected = sw_core.running_app()
            selected._FlagAsMethod("GetProcessID")
            if selected.GetProcessID() != pid:
                raise GuardError("MCP resolved a different application")

            def dispatch(name, arguments):
                check()
                started = perf_counter()
                result = server.dispatch(name, arguments)
                if observer:
                    observer(name, started, result)
                return result

            def close_owned(path, row):
                check()
                if (not path.is_relative_to(root) or row["visible"]
                        or Path(row["path"]).resolve() != path or not row["active"]):
                    raise GuardError("Not an owned hidden test copy")
                started = perf_counter()
                app.CloseDoc(row["title"])
                if observer:
                    observer("release owned hidden part", started, None)

            yield Session(root, dispatch, close_owned)
            check()
            if app.GetDocuments():
                raise GuardError("Documents remain in the private session")
    finally:
        app = selected = target = name = ctx = rot = None
        gc.collect()
        pythoncom.CoUninitialize()
