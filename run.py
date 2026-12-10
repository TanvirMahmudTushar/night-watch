"""Production entry point: uses ./vendor (Linux wheels shipped in the deploy zip) when present."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.join(HERE, "vendor")
if os.path.isdir(VENDOR):
    sys.path.insert(0, VENDOR)
sys.path.insert(0, HERE)

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")),
                workers=1, log_level=os.getenv("UVICORN_LOG_LEVEL", "warning"),
                timeout_keep_alive=30, backlog=4096)
