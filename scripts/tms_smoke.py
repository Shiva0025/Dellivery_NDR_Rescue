"""Read-only smoke test against the real TMS sandbox: walk every page of the NDR feed under the rate limiter.

Usage: TMS_API_KEY=... python -m scripts.tms_smoke
"""

import asyncio
import os
import time
from collections import Counter

from app.logging_setup import configure_logging
from app.tms import TMSClient


async def main() -> None:
    configure_logging()
    key = os.environ["TMS_API_KEY"]
    started = time.monotonic()
    async with TMSClient(key, os.environ.get("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net")) as tms:
        events = await tms.list_ndrs("open")
        ids = {e["ndr_id"] for e in events}
        print(f"open NDRs: {len(events)} (unique {len(ids)}) in {time.monotonic() - started:.1f}s")
        print("by reason:", dict(Counter(e["reason_code"] for e in events)))
        pin = await tms.check_pincode("41102")
        print("pincode 41102 ->", pin)


if __name__ == "__main__":
    asyncio.run(main())
