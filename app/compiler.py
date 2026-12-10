"""English rule text -> compiled rule, via an OpenAI-compatible LLM.

* Cached by exact rule text (in memory + JSON file), so a text is compiled
  once and always means the same thing afterwards.
* Concurrent compiles of the same text share one in-flight request.
* Provider chain (Groq, Cerebras, OpenRouter, Gemini, OpenAI, ... whichever
  keys are configured): on 429 / error the next provider is tried.
* Every model answer is validated structurally; invalid answers are retried
  with the error fed back.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx

from .keywords import ALIASES, DECISIONS, EVENT_FIELDS, KNOWN_FACTS, OPERATORS, REASONS
from .prompt import SYSTEM_PROMPT

log = logging.getLogger("nightwatch.compiler")

PROVIDERS_DEF = [
    # env key,            base url,                                           default model
    ("GROQ_API_KEY", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    ("CEREBRAS_API_KEY", "https://api.cerebras.ai/v1", "gpt-oss-120b"),
    ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1", "openai/gpt-oss-120b"),
    ("GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.5-flash"),
    ("OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-4.1"),
]
DEFAULT_MODELS = {"GROQ": "openai/gpt-oss-120b,openai/gpt-oss-20b",
                  "GEMINI": "gemini-3.5-flash,gemini-3.5-flash-lite"}
LINT_ATTEMPTS = 2     # attempts on which a lint finding triggers a retry
HEDGE_S = float(os.getenv("HEDGE_S", "4.0"))  # start a parallel request on the next provider after this
CHUNK = int(os.getenv("CHUNK", "40"))  # rules per LLM request: one call per ruleset saves RPM/TPM quota
OVERALL_S = 45.0     # keep trying this long in the background


class Provider:
    def __init__(self, name: str, base: str, key: str, model: str):
        self.name, self.base, self.key, self.model = name, base, key, model
        self.cooldown_until = 0.0
        self.sem = asyncio.Semaphore(int(os.getenv("LLM_CONCURRENCY", "8")))

    def available(self) -> bool:
        return time.monotonic() >= self.cooldown_until


MODEL_RANK = [x.strip() for x in os.getenv(
    "MODEL_RANK", "gpt-oss-120b,gemini-3.5-flash,gemini-3.5-flash-lite,gpt-oss-20b").split(",") if x.strip()]


def _quality(p: "Provider") -> int:
    """Accuracy-first ordering (from tests/compile_eval.py); unknown models go last."""
    for i, m in enumerate(MODEL_RANK):
        if p.model.endswith(m):
            return i
    return len(MODEL_RANK)


def load_providers() -> list[Provider]:
    out = []
    order = [x.strip().upper() for x in os.getenv("LLM_ORDER", "cerebras,groq,openrouter,gemini,openai").split(",")]
    rank = {f"{name}_API_KEY": i for i, name in enumerate(order)}
    for env, base, model in sorted(PROVIDERS_DEF, key=lambda d: rank.get(d[0], 99)):
        prefix = env.replace("_API_KEY", "")
        # <PREFIX>_API_KEYS: comma list of keys (one per team account); plus the single key
        keys = [k.strip() for k in (os.getenv(prefix + "_API_KEYS") or "").split(",") if k.strip()]
        if os.getenv(env) and os.getenv(env).strip() not in keys:
            keys.insert(0, os.getenv(env).strip())
        if not keys:
            continue
        # <PREFIX>_MODELS: comma list, best first; each key x model has its own rate-limit bucket
        models = os.getenv(prefix + "_MODELS") or os.getenv(prefix + "_MODEL") or DEFAULT_MODELS.get(prefix, model)
        for tier, m in enumerate(x.strip() for x in models.split(",") if x.strip()):
            for i, key in enumerate(keys):
                p = Provider(f"{prefix.lower()}{i + 1}:{m}", os.getenv(prefix + "_BASE_URL", base), key, m)
                out.append(p)
    out.sort(key=_quality)  # accuracy first; stable, so family order breaks ties
    return out


# --------------------------------------------------------------------------- #
# validation / normalisation of a compiled rule
# --------------------------------------------------------------------------- #
class BadRule(Exception):
    pass


def _norm_value(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_norm_value(x) for x in v]
    return v


def norm_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise BadRule(f"condition must be an object, got {c!r}")
    for k in ("all", "any"):
        if k in c:
            kids = c[k]
            if not isinstance(kids, list):
                raise BadRule(f"'{k}' must be a list")
            return {k: [norm_cond(x, depth + 1) for x in kids]}
    if "not" in c:
        return {"not": norm_cond(c["not"], depth + 1)}
    if "fact" in c:
        fact, op = c.get("fact"), c.get("op")
        if not isinstance(fact, str) or not fact:
            raise BadRule("leaf needs a fact name")
        fact = ALIASES.get(fact.strip(), fact.strip())
        if fact not in KNOWN_FACTS and not fact.startswith("undefined."):
            if "event." + fact in EVENT_FIELDS:          # "agent_id" -> "event.agent_id"
                fact = "event." + fact
            elif "f." + fact in KNOWN_FACTS:             # "out_count_10m" -> "f.out_count_10m"
                fact = "f." + fact
            fact = ALIASES.get(fact, fact)
        if op not in OPERATORS:
            raise BadRule(f"unknown operator {op!r}")
        value = _norm_value(c.get("value"))
        if op in ("in", "not_in", "contains_any") and not isinstance(value, list):
            raise BadRule(f"operator {op} needs an array value")
        if op in ("gt", "gte", "lt", "lte") and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise BadRule(f"operator {op} needs a number")
        if op == "is_missing":
            value = None
        return {"fact": fact, "op": op, "value": value}
    raise BadRule(f"unrecognised condition {c!r}")


def norm_rule(r: dict) -> dict:
    if not isinstance(r, dict):
        raise BadRule("rule must be an object")
    then = r.get("then")
    if not isinstance(then, dict):
        raise BadRule("missing 'then'")
    dec = str(then.get("decision", "")).upper()
    reason = str(then.get("reason", "NONE")).upper()
    if dec not in DECISIONS:
        raise BadRule(f"bad decision {dec}")
    if reason not in REASONS:
        raise BadRule(f"bad reason {reason}")
    freeze = then.get("freeze", False) is True and dec == "DECLINE"
    stop = r.get("stop")
    if not isinstance(stop, bool):
        raise BadRule("'stop' must be boolean")
    return {"when": norm_cond(r.get("when")),
            "then": {"decision": dec, "reason": reason, "freeze": freeze},
            "stop": stop}


def _extract_json(text: str):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).rstrip("`").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


# --------------------------------------------------------------------------- #
# lint: every number and quoted text of the English must survive translation
# --------------------------------------------------------------------------- #
_QUOTE_RE = re.compile(r'"([^"]*)"|\u201c([^\u201d]*)\u201d')
_NUM_RE = re.compile(r"(?<![\w.-])-?\d+(?!\w)")
# numbers that are part of a keyword's own definition (said in the text, not a value)
_IMPLIED = {"f.small_card_10m": {100}, "f.dev_big_60m": {10000}, "txn.amount_pct_of_monthly_avg": {100}}


def _walk(cond, facts: list, values: list):
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                _walk(c, facts, values)
            return
    if "not" in cond:
        _walk(cond["not"], facts, values)
        return
    facts.append(cond.get("fact", ""))
    v = cond.get("value")
    values.extend(v if isinstance(v, list) else [v])


def lint(text: str, rule: dict) -> list[str]:
    facts, values = [], []
    _walk(rule["when"], facts, values)
    strs = [v for v in values if isinstance(v, str)]
    nums = {v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)}
    in_names = {int(x) for f in facts for x in re.findall(r"\d+", f)}
    implied = set().union(*(_IMPLIED.get(f, set()) for f in facts)) if facts else set()
    issues = []
    for f in facts:
        if f not in KNOWN_FACTS and not f.startswith("undefined."):
            issues.append(f'fact "{f}" is not a keyword; use an exact keyword from the table, or '
                          f'"undefined.<name>" if the text describes something the table does not define')
    quoted = [a or b for a, b in _QUOTE_RE.findall(text)]
    for q in quoted:
        if q not in strs:
            issues.append(f'the quoted text "{q}" must appear exactly (same case, spacing, script) as a string value')
    bare = _QUOTE_RE.sub(" ", text)
    for n in {int(x) for x in _NUM_RE.findall(bare)}:
        if n in nums or n in in_names or n in implied or any(str(n) in sv for sv in strs):
            continue
        issues.append(f"the number {n} in the text is not used by any condition (as a value, or as the window "
                      f"of the keyword / undefined fact it belongs to)")
    return issues


# --------------------------------------------------------------------------- #
class Compiler:
    def __init__(self, cache_path: str | None = None):
        self.providers = load_providers()
        self.cache_path = Path(cache_path or os.getenv("COMPILE_CACHE", "compile_cache.json"))
        self.cache: dict[str, dict] = {}
        self.inflight: dict[str, asyncio.Future] = {}
        self.client: httpx.AsyncClient | None = None
        self._rr = 0
        self._load_cache()
        log.info("compiler: providers=%s cached=%d", [p.name for p in self.providers], len(self.cache))

    # ---- cache ---------------------------------------------------------- #
    @staticmethod
    def key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _load_cache(self):
        for p in (Path(__file__).with_name("seed_cache.json"), Path("/home/data/nightwatch/compile_cache.json"),
                  self.cache_path):
            try:
                if p.exists():
                    data = json.loads(p.read_text(encoding="utf-8"))
                    for k, v in data.items():
                        try:
                            self.cache[k] = norm_rule(v["rule"])
                        except Exception:
                            pass
            except Exception:
                log.exception("could not read cache %s", p)

    def _save_cache(self, texts: dict[str, str]):
        import tempfile
        candidates = [self.cache_path, Path("/home/data/nightwatch/compile_cache.json"),
                      Path(tempfile.gettempdir()) / "nightwatch_compile_cache.json"]
        for path in candidates:
            try:
                existing = {}
                if path.exists():
                    existing = json.loads(path.read_text(encoding="utf-8"))
                for k, text in texts.items():
                    if k in self.cache:
                        existing[k] = {"text": text, "rule": self.cache[k]}
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(path)
                if path != self.cache_path:
                    log.warning("cache path %s not writable; using %s", self.cache_path, path)
                    self.cache_path = path
                return
            except Exception as e:
                log.warning("could not write cache %s: %r", path, e)

    async def warmup(self):
        """Open DNS/TLS connections to every provider up front (GET /models costs no tokens)."""
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0),
                                            limits=httpx.Limits(max_connections=64))
        seen = {}
        for p in self.providers:
            seen.setdefault((p.base, p.key), p)

        async def one(p):
            try:
                t0 = time.monotonic()
                r = await self.client.get(f"{p.base}/models", headers={"Authorization": f"Bearer {p.key}"}, timeout=10)
                log.info("warmup %s: HTTP %s in %.2fs", p.name, r.status_code, time.monotonic() - t0)
                if r.status_code in (401, 403):
                    p.cooldown_until = time.monotonic() + 600.0
                    log.warning("provider %s rejected (HTTP %s): check key / region", p.name, r.status_code)
            except Exception as e:
                log.warning("warmup %s failed: %r", p.name, e)
        await asyncio.gather(*(one(p) for p in seen.values()))

    # ---- public API ----------------------------------------------------- #
    def compile_ruleset(self, raw: dict) -> asyncio.Task:
        """Start compiling; the task resolves to {rule_id: compiled} (maybe partial) or None."""
        return asyncio.get_running_loop().create_task(self._compile_ruleset(raw))

    async def _compile_ruleset(self, raw: dict):
        rules = [r for r in (raw.get("rules") or []) if isinstance(r, dict) and isinstance(r.get("text"), str)]
        # only enabled rules matter for answers; compile them first
        rules.sort(key=lambda r: (r.get("enabled") is not True,))
        result: dict[str, dict] = {}
        todo: list[dict] = []
        waits: list[tuple[str, asyncio.Future]] = []
        for r in rules:
            k = self.key(r["text"])
            if k in self.cache:
                result[r["id"]] = self.cache[k]
            elif k in self.inflight:
                waits.append((r["id"], self.inflight[k]))
            else:
                todo.append(r)
        mine: dict[str, asyncio.Future] = {}
        loop = asyncio.get_running_loop()
        for r in todo:
            k = self.key(r["text"])
            if k not in self.inflight:
                f = loop.create_future()
                self.inflight[k] = f
                mine[k] = f
        try:
            if todo:
                chunks = [todo[i:i + CHUNK] for i in range(0, len(todo), CHUNK)]
                outs = await asyncio.gather(*(self._compile_chunk(c) for c in chunks), return_exceptions=True)
                newly = {}
                for chunk, out in zip(chunks, outs):
                    if isinstance(out, Exception):
                        log.error("chunk failed: %r", out)
                        continue
                    for r in chunk:
                        comp = out.get(r["id"])
                        if comp is not None:
                            k = self.key(r["text"])
                            self.cache[k] = comp
                            newly[k] = r["text"]
                            result[r["id"]] = comp
                if newly:
                    self._save_cache(newly)
        finally:
            for r in todo:
                k = self.key(r["text"])
                f = mine.pop(k, None)
                if f is not None:
                    self.inflight.pop(k, None)
                    if not f.done():
                        f.set_result(self.cache.get(k))
        for rid, f in waits:
            try:
                comp = await f
            except Exception:
                comp = None
            if comp is not None:
                result[rid] = comp
        if rules and not result:
            return None
        return result

    # ---- LLM ------------------------------------------------------------ #
    async def _compile_chunk(self, chunk: list[dict]) -> dict[str, dict]:
        payload = [{"id": r["id"], "text": r["text"]} for r in chunk]
        user = ("Compile each of these rules. Return {\"rules\": [...]} with one compiled rule per id.\n"
                + json.dumps(payload, ensure_ascii=False, indent=1))
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]
        deadline = time.monotonic() + OVERALL_S
        result: dict[str, dict] = {}
        last_err = None
        attempt = 0
        pending_lint: dict[str, dict] = {}  # best answer so far for rules that failed lint
        while time.monotonic() < deadline and len(result) < len(chunk):
            attempt += 1
            try:
                text = await self._call_llm(messages, deadline)
            except Exception as e:  # all providers failed this round
                last_err = e
                soonest = min((p.cooldown_until for p in self.providers), default=0.0) - time.monotonic()
                await asyncio.sleep(min(max(soonest, 0.5), 10.0))
                continue
            errors = []
            try:
                data = _extract_json(text)
                items = data.get("rules") if isinstance(data, dict) else data
                if isinstance(data, dict) and items is None and "when" in data and len(chunk) == 1:
                    items = [dict(data, id=chunk[0]["id"])]
                if not isinstance(items, list):
                    raise BadRule("top-level 'rules' array missing")
                by_id = {str(it.get("id")): it for it in items if isinstance(it, dict)}
                for r in chunk:
                    if r["id"] in result:
                        continue
                    it = by_id.get(r["id"])
                    if it is None and len(chunk) == 1 and len(items) == 1:
                        it = items[0]
                    if it is None:
                        errors.append(f"rule {r['id']}: missing from output")
                        continue
                    try:
                        comp = norm_rule(it)
                    except BadRule as e:
                        errors.append(f"rule {r['id']}: {e}")
                        continue
                    issues = lint(r["text"], comp) if attempt <= LINT_ATTEMPTS else []
                    if issues:
                        errors.append(f"rule {r['id']}: " + "; ".join(issues))
                        pending_lint[r["id"]] = comp
                    else:
                        result[r["id"]] = comp
            except Exception as e:
                errors.append(f"output is not valid JSON: {e}")
            if errors and len(result) < len(chunk):
                last_err = "; ".join(errors)
                log.warning("compile attempt %d invalid: %s", attempt, last_err)
                messages = messages[:2] + [
                    {"role": "assistant", "content": text[:6000]},
                    {"role": "user", "content": "That output was invalid: " + last_err
                     + ". Return the corrected complete JSON object for ALL the rules."},
                ]
        for rid, comp in pending_lint.items():  # lint is advisory: never lose a valid rule over it
            result.setdefault(rid, comp)
        if len(result) < len(chunk):
            log.error("compile incomplete (%d/%d): %s", len(result), len(chunk), last_err)
        return result

    async def _call_llm(self, messages: list, deadline: float) -> str:
        if not self.providers:
            raise RuntimeError("no LLM provider configured")
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0),
                                            limits=httpx.Limits(max_connections=64))
        # Best model first; spread load round-robin over keys serving the same model.
        self._rr += 1
        groups: dict = {}
        for p in self.providers:
            groups.setdefault((p.base, p.model), []).append(p)
        order = []
        for g in groups.values():
            k = self._rr % len(g)
            order.extend(g[k:] + g[:k])
        order.sort(key=lambda p: not p.available())
        errs: list[str] = []
        tasks: dict[asyncio.Task, Provider] = {}
        queue = list(order)

        def launch() -> bool:
            while queue:
                p = queue.pop(0)
                if not p.available() and (tasks or queue or errs):
                    errs.append(f"{p.name}: cooling down")
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    queue.clear()
                    return False
                tasks[asyncio.ensure_future(self._post_guarded(p, messages, remaining))] = p
                return True
            return False

        launch()
        try:
            while tasks:
                # hedge: if nothing answers within HEDGE_S, race the next provider too
                done, _ = await asyncio.wait(tasks, timeout=HEDGE_S if queue else None,
                                             return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    launch()
                    continue
                for t in done:
                    p = tasks.pop(t)
                    try:
                        return t.result()
                    except Exception as e:
                        errs.append(f"{p.name}: {e!r}"[:300])
                        log.warning("llm %s failed: %s", p.name, errs[-1])
                if not tasks:
                    launch()
        finally:
            for t in tasks:
                t.cancel()
        raise RuntimeError("all providers failed: " + " | ".join(errs))

    async def _post_guarded(self, p: Provider, messages: list, remaining: float) -> str:
        async with p.sem:
            return await self._post(p, messages, remaining)

    async def _post(self, p: Provider, messages: list, remaining: float) -> str:
        body = {
            "model": p.model,
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        if "gpt-oss" in p.model:
            body["reasoning_effort"] = os.getenv("REASONING_EFFORT", "low")
            body["seed"] = 7
        elif "gemini" in p.model:
            body["reasoning_effort"] = os.getenv("GEMINI_REASONING_EFFORT", "low")
        t0 = time.monotonic()
        r = await self.client.post(
            f"{p.base}/chat/completions", json=body,
            headers={"Authorization": f"Bearer {p.key}", "Content-Type": "application/json"},
            timeout=httpx.Timeout(min(30.0, max(1.0, remaining)), connect=5.0),
        )
        if r.status_code == 429 or r.status_code >= 500:
            ra = r.headers.get("retry-after")
            m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", r.text)
            try:
                wait = float(ra) if ra else 1.5
                if m:
                    wait = int(m.group(1) or 0) * 60 + float(m.group(2))
            except ValueError:
                wait = 1.5
            p.cooldown_until = time.monotonic() + min(wait, 30.0)
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code in (401, 403, 404):  # bad key / retired model: stop wasting time on it
            p.cooldown_until = time.monotonic() + 600.0
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {' '.join(r.text[:300].split())}")
        data = r.json()
        content = data["choices"][0]["message"].get("content") or ""
        log.info("llm %s %.2fs usage=%s", p.name, time.monotonic() - t0, data.get("usage"))
        return content
