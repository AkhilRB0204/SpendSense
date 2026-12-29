"""Run SpendSense for load testing: one uvicorn worker, local database only, Claude mocked.

    venv/bin/python -m loadtest.serve            # from backend/

- The database must be local (see localonly.py); the default is the Docker Postgres in
  performance.md.
- Claude Haiku is never called. ANTHROPIC_API_KEY is removed, the Anthropic client is replaced
  with one that raises, and the assistant's LLM step is a fake that sleeps for a Haiku-like
  latency (FAKE_LLM_MIN..FAKE_LLM_MAX seconds, default 0.4-1.2) and returns canned text. The
  rest of the assistant path (parsing, SQL, the financial snapshot) runs for real.
- Rate limits are switched off: every Locust user comes from 127.0.0.1, so per-IP limits would
  only measure 429s. They're tested separately in tests/test_negative.py.
"""
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from loadtest.localonly import require_local_database  # noqa: E402

URL = require_local_database()

import uvicorn  # noqa: E402

import mainmenu  # noqa: E402
from ai import llm  # noqa: E402

LO, HI = float(os.getenv("FAKE_LLM_MIN", "0.4")), float(os.getenv("FAKE_LLM_MAX", "1.2"))


def _no_real_client():
    raise RuntimeError("Load tests never call the real Anthropic API")


def fake_llm_reply(query, financial_context=None, history=None, computed=None, **kwargs):
    time.sleep(random.uniform(LO, HI))   # blocking, like the real SDK call it stands in for
    return "Here's what I found: " + (computed or {}).get("response", "")[:400]


llm._get_client = _no_real_client
mainmenu.llm_enabled = lambda: True
mainmenu.generate_llm_reply = fake_llm_reply
mainmenu.limiter.enabled = False

if __name__ == "__main__":
    print(f"SpendSense load-test server on http://127.0.0.1:8765 (db: {URL.split('@')[-1]}, "
          f"fake Haiku {LO}-{HI}s, rate limits off)", flush=True)
    uvicorn.run(mainmenu.app, host="127.0.0.1", port=int(os.getenv("PORT", "8765")), workers=1,
                log_level=os.getenv("LOG_LEVEL", "warning"), access_log=False)
