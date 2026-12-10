# Night Watch — real-time fraud rule engine (BYTE CITY AI Hackathon, Mission 01)

One HTTP service that streams a bank's night through a live, spoken-English fraud ruleset:
it puts every event back in order, keeps an exact ledger (balances, holds, freezes, analyst verdicts),
turns each English rule into an exact rule with an LLM, evaluates it deterministically and answers
every `/decide` synchronously.

| Endpoint | Behaviour |
|---|---|
| `GET /health` | `{"status":"ok"}` |
| `POST /decide` | one event in, one decision out (Problem Statement §7–§8) |

## Architecture

```
POST /decide ─► validate (400 codes) ─► Engine ─► Session (per session_id)
                                                   ├─ sequencer: buffer by seq, gap timer, duplicates,
                                                   │  STALE_SEQ / PAYLOAD_MISMATCH, one drain loop
                                                   ├─ pipeline: credit → frozen → funds → rules →
                                                   │  hold capacity → freeze → apply & store
                                                   ├─ FactContext: 8 built-ins + 47 history features
                                                   └─ RulesetHandle ─► Compiler (LLM, cached)
```

* **Only translation uses AI.** Everything that is graded for exactness is plain deterministic code:
  ordering, idempotency, ledger, holds, capacity, verdicts, features, operators, missing-value semantics.
  The LLM's single job is English → rule JSON, and its output is validated against the keyword table
  before it is used.
* **No LLM latency on the hot path.** The answer to `SESSION_START` / `RULES_UPDATE` is always
  the plain `ACK`, so the service acknowledges at once and compiles in the background. The first money
  event that needs the rules awaits the compilation (bounded to its own 8 s budget). Identical rule texts
  share one in-flight compilation and are cached by text (memory + JSON file), so a text is compiled
  once and always means the same thing afterwards.
* **Provider chain.** Any OpenAI-compatible endpoint. Keys present in the environment are used in
  order (Cerebras / Groq / OpenRouter / Gemini / OpenAI). A 429 or 5xx puts that provider in cooldown
  and the next one is tried. Invalid model output is retried with the validation error fed back.
* **Ordering.** Events are processed strictly in `seq` order per session. A later event waits while
  `next_seq` is missing. If it is still missing `gap_timeout_ms` after the gap was first seen, that seq is
  given up (its late copy gets `409 STALE_SEQ`). Duplicates replay the stored answer byte for byte, and a
  duplicate of an event that is still buffered waits for the same answer. Sessions run concurrently on
  one asyncio loop, so no locks are needed and no races are possible.

### Interpretation notes
* Several matched rules: the final decision is the most severe matched decision (DECLINE > HOLD > APPROVE).
  `reason_codes` are the reasons of the matched rules whose decision is the winning one (organisers'
  clarification), in evaluation order, without duplicates and without `NONE` when a real reason is present.
* Gap handling waits `gap_timeout_ms` + 1.5 s before giving up, then gives up every missing seq below the first
  buffered event at once. A late copy of a dropped event arrives at least 4 s after its slot was given up, so it
  still gets `STALE_SEQ`, while events that the network merely delayed are no longer lost.
* Payload identity for duplicates ignores `received_at` (a network stamp). Every other field must match.
* `facts` holds every feature and built-in fact read by any enabled, compiled rule of the live ruleset
  (`event.*` fields and undefined names are left out).

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
echo "CEREBRAS_API_KEY=..." > .env                    # and/or GROQ_API_KEY, GEMINI_API_KEY, ...
uvicorn app.main:app --port 8000
python tests/replay.py tests/night0.json              # replays Night 0 the way the grader does
python -m pytest -q tests                            # scenario tests (no LLM needed)
```

Environment variables: `GROQ_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`,
`OPENAI_API_KEY` (any subset; `<PROVIDER>_API_KEYS` takes a comma list of the team's own keys, and load is
spread round-robin over keys serving the same model), `LLM_ORDER` (e.g. `cerebras,groq`), `<PROVIDER>_MODELS` (comma list; every
model is a separate provider with its own rate-limit bucket, default for Groq:
`openai/gpt-oss-120b,openai/gpt-oss-20b`, for Gemini `gemini-3.5-flash,gemini-3.5-flash-lite`), `REASONING_EFFORT` (default `low`), `COMPILE_CACHE` (cache file path).

### Compile accuracy
`python tests/compile_eval.py` compiles 18 hand-written rule texts covering every convention (nested groups,
`not`, empty lists, strict types such as "the number 1", undefined facts, quoted Bangla text, enum words) and
compares them exactly with the expected rules. `gpt-oss-120b` at `low` reasoning effort scores 18/18, about 1–2 s per ruleset.

### Judge simulator
`python tests/judge.py <BASE_URL> [NIGHTS] [SEED]` grades a running service the way the hidden grader does.
Each night uses the 18 unseen rule texts above with random priorities, disabled rules and a mid-night
`RULES_UPDATE`, so the server has to compile them itself. Expected answers come from an in-process oracle
that runs the same engine on the hand-written gold rules, in seq order, with dropped events skipped.
Delivery is messy on purpose: `SESSION_START` alone, out-of-order waves (stagger up to 100 ms), duplicates,
dropped events whose late copies arrive 7 s later (`409 STALE_SEQ`), broken variants sent before the real
event (`400`), payload mismatches (`409`), and many nights at once. Every graded field is compared: status,
decision, reason codes, matched rules, actions, balance and each facts value.
Set `JUDGE_SALT="<sentence>"` to append a harmless sentence to every rule text and force a cold compile.
Against the live Korea Central URL: 672/672 checks over 14 concurrent nights, p99 latency 3.5 s.

Lessons from these runs:
* Cerebras allows 5 requests and 30K tokens per minute on this key, and one compile costs about 5–7K tokens.
  So a whole ruleset goes in a single request (`CHUNK`, default 40), and a 429 is retried after 1.5 s.
* A deploy or app-setting change makes Azure recycle the container (sometimes twice, a few minutes apart),
  and in-memory sessions are lost. Never redeploy while a night is running.

## Deploy (Azure App Service, Linux, Python 3.12, single instance)

Live: `https://nightwatch-bytecity.azurewebsites.net` (Korea Central, B1, Always On).

```bash
az webapp create -g <rg> -p <plan> -n <app> --runtime "PYTHON:3.12"
az webapp config set -g <rg> -n <app> --always-on true --startup-file "python run.py"
az webapp config appsettings set -g <rg> -n <app> --settings SCM_DO_BUILD_DURING_DEPLOYMENT=false \
    ENABLE_ORYX_BUILD=false CEREBRAS_API_KEY=...
APP=<app> ./deploy.sh
```
`deploy.sh` ships the committed tree plus Linux wheels in `vendor/` (no server-side build, so a deploy takes
about a minute and cannot fail on a build step), restarts the app and waits for `/health`. State is in memory, so
run exactly **one** instance with one worker.

**Pick the region carefully.** LLM providers geo-block some regions: from Azure *East Asia* (Hong Kong), Groq
answers `403` and Gemini answers `User location is not supported`. At startup the service warms every provider
(`GET /models`, no tokens) and logs any rejection, so a blocked region shows up in `GET /debug/log` immediately.

## Tech stack
Python 3.12 · FastAPI + Uvicorn (asyncio) · httpx · Azure App Service (B1, Always On, Korea Central).

## AI disclosure
* **Runtime model:** `gpt-oss-120b` served by Cerebras. It is used only to translate rule texts into rule JSON
  (18/18 on `tests/compile_eval.py`). Other OpenAI-compatible providers (Groq, Gemini, OpenRouter, OpenAI) are
  supported as optional fallbacks by setting their keys, but none are configured in production.
* **Coding assistant:** Claude Code (Anthropic) helped write and test this code.
