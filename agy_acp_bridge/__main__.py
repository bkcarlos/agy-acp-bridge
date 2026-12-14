from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .admin import AdminServer
from .config import BridgeConfig
from .server import AgyBridgeServer


async def _run() -> None:
    config = BridgeConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = AgyBridgeServer(config)
    await server.start()

    admin_server: AdminServer | None = None
    if config.admin_port > 0:
        admin_server = AdminServer(server)
        await admin_server.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        if admin_server is not None:
            await admin_server.close()
        await server.close()


def main() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
