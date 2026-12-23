"""Vercel entrypoint.

Vercel looks for a FastAPI instance named `app` at a supported entrypoint and
serves the whole application as one function on Fluid compute.

The sys.path lines exist because this repository uses a src layout and Vercel
installs from requirements.txt without installing the project itself. Adding both
directories is more predictable here than trying to get an editable install to
work inside the build.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    from saas.app import app  # noqa: E402
except Exception as exc:  # noqa: BLE001
    # Without this, an import error shows up only as Vercel's opaque
    # FUNCTION_INVOCATION_FAILED page. Show the reason instead; it names a
    # module or setting, never a secret value.
    import traceback

    traceback.print_exc()
    _reason = f"{type(exc).__name__}: {exc}"[:500]

    async def app(scope, receive, send):  # type: ignore[no-redef]
        if scope["type"] != "http":
            return
        body = ("CodeSkate could not start.\n\n" + _reason).encode()
        await send({"type": "http.response.start", "status": 500,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
        await send({"type": "http.response.body", "body": body})

__all__ = ["app"]
