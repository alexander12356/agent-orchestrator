"""Exercise the backend's Pi RPC configuration without creating a task."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from app.config import settings
from app.pi_route import pi_workflow


async def main():
    if settings.pi_enabled:
        raise SystemExit("Smoke requires Pi opt-in to be off")
    with TemporaryDirectory(prefix="orchestrator-pi-") as directory:
        checkout = Path(directory) / "checkout"
        checkout.mkdir(mode=0o755)
        (checkout / "marker.txt").write_text("backend-rpc-ok\n", encoding="utf-8")
        value = await pi_workflow.model(
            -1, checkout,
            'Read marker.txt with the read tool. Return only raw JSON {"marker":"<file text without newline>"}.',
        )
        if value != {"marker": "backend-rpc-ok"}:
            raise ValueError("Unexpected smoke result")
    print(f"Backend Pi RPC smoke OK (backend uid={os.geteuid()}, opt-in off)")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        raise SystemExit(f"Backend Pi RPC smoke failed: {type(exc).__name__}") from None
