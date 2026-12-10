"""Replay a night file N times concurrently (fresh session ids) and report accuracy.

usage: python tests/load.py NIGHT.json [BASE_URL] [N]
"""
import asyncio
import contextlib
import io
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay  # noqa: E402


async def main(path, base, n):
    t = time.time()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = await asyncio.gather(*(replay.replay(path, base, uuid.uuid4().hex[:6]) for _ in range(n)))
    checks = sum(c for c, _ in res)
    fails = sum(f for _, f in res)
    print(f"{checks - fails}/{checks} correct across {n} concurrent nights in {time.time() - t:.1f}s")
    if fails:
        print(buf.getvalue()[-3000:])
    return fails


if __name__ == "__main__":
    a = sys.argv[1:]
    sys.exit(1 if asyncio.run(main(a[0], a[1] if len(a) > 1 else "http://127.0.0.1:8000",
                                   int(a[2]) if len(a) > 2 else 20)) else 0)
