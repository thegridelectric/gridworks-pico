"""Run the test API on the bench: `uv run python -m pico_testapi --port 8765`.
Posts are printed as they arrive; behaviour is set by POSTing a Behavior
body to `/_behavior`."""

import argparse
import asyncio
import json
from datetime import UTC, datetime

from aiohttp import web

from pico_testapi.server import PicoApi


async def serve(port: int) -> None:
    api = PicoApi()
    runner = web.AppRunner(api.app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"pico test API listening on :{port}", flush=True)
    seen = 0
    try:
        while True:
            await asyncio.sleep(0.2)
            for r in api.received[seen:]:
                stamp = datetime.fromtimestamp(r.at_s, UTC).strftime("%H:%M:%S.%f")[:-3]
                verdict = r.refused or ("dropped" if r.status == 0 else "")
                print(
                    f"{stamp} {r.status:>3} {r.actor or '-'}/{r.route} "
                    f"{r.type_name}:{r.version} {verdict} {json.dumps(r.payload)}",
                    flush=True,
                )
            seen = len(api.received)
    finally:
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    asyncio.run(serve(parser.parse_args().port))


if __name__ == "__main__":
    main()
