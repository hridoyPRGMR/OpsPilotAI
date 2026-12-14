import asyncio
import os
import sys


def main() -> None:
    """Console entry point: ``uv run opspilot-ai-engine``.

    psycopg's async driver cannot run on Windows' default ProactorEventLoop, so the server
    is started on a SelectorEventLoop there. On Linux (Docker) this is plain uvicorn.
    """
    import uvicorn

    config = uvicorn.Config(
        "opspilot_ai_engine.main:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        proxy_headers=True,
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())
