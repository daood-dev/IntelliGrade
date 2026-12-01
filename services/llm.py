"""Provider-neutral LLM client used by the AI agents.

Supports Google Gemini (generateContent API), Anthropic (Messages API) and any OpenAI-compatible chat
endpoint, with single-turn completions and a tool-use loop. API keys come only from environment variables and are never logged. Every call is
recorded in ``llm_calls`` (no prompt text is stored) and a daily call cap protects against runaway cost.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

import requests

log = logging.getLogger("intelligrade.llm")


class LLMError(Exception):
    """Raised for any provider/config/budget problem. Messages never contain secrets."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status   # HTTP status when the provider answered with an error


def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def ensure_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS llm_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT, agent_key TEXT, provider TEXT, model TEXT,
        ok INTEGER NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
        error TEXT, created_at TEXT NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_llm_calls_created ON llm_calls(created_at)")


def parse_json_object(text):
    """Extract the first JSON object from model output (tolerates ``` fences and chatter)."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("The model did not return JSON.")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise LLMError("The model returned malformed JSON.") from exc
    if not isinstance(data, dict):
        raise LLMError("The model returned an unexpected JSON shape.")
    return data


class LLMClient:
    def __init__(self, db=None):
        self.db = db  # optional factory for usage logging + daily cap
        self._pending = []          # usage rows not yet written (e.g. while the DB is busy with an agent's transaction)
        self._lock = threading.Lock()

    # ---- configuration (read at call time so env changes apply immediately)
    @staticmethod
    def _gemini_key():
        return _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")

    @property
    def provider(self):
        if _env("AI_AGENTS_ENABLED", "true").lower() != "true":
            return ""
        forced = _env("LLM_PROVIDER").lower()
        if forced == "gemini":
            return "gemini" if self._gemini_key() else ""
        if forced == "anthropic":
            return "anthropic" if _env("ANTHROPIC_API_KEY") else ""
        if forced == "openai":
            return "openai" if _env("OPENAI_API_KEY") else ""
        if forced:
            return ""
        if self._gemini_key():
            return "gemini"
        if _env("ANTHROPIC_API_KEY"):
            return "anthropic"
        if _env("OPENAI_API_KEY"):
            return "openai"
        return ""

    @property
    def model(self):
        if self.provider == "gemini":
            return _env("GEMINI_MODEL", "gemini-flash-latest")
        if self.provider == "anthropic":
            return _env("ANTHROPIC_MODEL", "claude-haiku-5-5")
        if self.provider == "openai":
            return _env("OPENAI_MODEL", "gpt-4o-mini")
        return ""

    def available(self):
        return bool(self.provider)

    @property
    def daily_limit(self):
        try:
            return max(1, int(_env("AI_DAILY_CALL_LIMIT", "300")))
        except ValueError:
            return 300

    def calls_today(self):
        if not self.db:
            return 0
        today = datetime.now().strftime("%Y-%m-%d")
        with self.db() as con:
            stored = con.execute("SELECT COUNT(*) FROM llm_calls WHERE created_at>=?", (today,)).fetchone()[0]
        with self._lock:
            return stored + len(self._pending)

    # ---- internals
    def _record(self, agent, ok, tin=0, tout=0, error=None):
        """Queue a usage row (no prompt text) and try to write it; if the DB is busy it is flushed later."""
        if not self.db:
            return
        row = (agent, self.provider, self.model, 1 if ok else 0, tin or 0, tout or 0,
               (error or None) and error[:200], datetime.now().isoformat(timespec="seconds"))
        with self._lock:
            self._pending.append(row)
        self.flush()

    def flush(self):
        if not self.db:
            return
        with self._lock:
            batch = list(self._pending)
        if not batch:
            return
        try:
            with self.db() as con:
                con.execute("PRAGMA busy_timeout=300")   # never stall an AI call waiting on a busy database
                con.executemany("""INSERT INTO llm_calls(agent_key,provider,model,ok,input_tokens,output_tokens,error,created_at)
                    VALUES(?,?,?,?,?,?,?,?)""", batch)
            with self._lock:
                del self._pending[:len(batch)]
        except sqlite3.OperationalError:
            pass  # database busy; the rows stay queued and are written on the next flush
        except Exception:
            log.exception("Could not record LLM usage")

    def _scrub(self, text):
        """Remove any configured API key from text that may be shown to a user."""
        for key in (self._gemini_key(), _env("ANTHROPIC_API_KEY"), _env("OPENAI_API_KEY")):
            if key:
                text = text.replace(key, "***")
        return text

    def _post(self, url, headers, payload):
        """POST with sensible timeouts and one automatic retry for transient failures (timeouts, 429, 5xx)."""
        read_timeout = float(_env("AI_TIMEOUT_SECONDS", "60"))
        delay = float(_env("AI_RETRY_DELAY_SECONDS", "0.8"))
        for attempt in (1, 2):
            try:
                response = requests.post(url, headers=headers, json=payload, timeout=(10.0, read_timeout))
                if response.status_code in (429, 500, 502, 503, 504) and attempt == 1:
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                return response.json()
            except requests.HTTPError as exc:
                status = getattr(exc.response, "status_code", None)
                detail = ""
                try:
                    detail = str((exc.response.json().get("error") or {}).get("message", ""))[:160]
                except Exception:
                    pass
                message = f"AI provider returned HTTP {status}" + (f": {self._scrub(detail)}" if detail else ".")
                raise LLMError(message, status) from None
            except requests.ReadTimeout:
                if attempt == 1:
                    time.sleep(delay)
                    continue
                raise LLMError(f"The AI provider took too long to answer (no reply after {read_timeout:g} seconds). "
                               "Try again, or set a faster model or lower thinking level in .env.") from None
            except requests.ConnectionError:
                if attempt == 1:
                    time.sleep(delay)
                    continue
                raise LLMError("Could not connect to the AI provider. Check the internet connection, VPN/proxy and firewall.") from None
            except Exception as exc:
                raise LLMError(f"AI provider request failed ({type(exc).__name__}).") from None

    def _call(self, system, messages, tools, max_tokens, agent, json_mode=False):
        provider = self.provider
        if not provider:
            raise LLMError("No AI provider is configured.")
        if self.db and self.calls_today() >= self.daily_limit:
            raise LLMError("The daily AI call limit has been reached.")
        try:
            if provider == "gemini":
                out = self._gemini(system, messages, tools, max_tokens, json_mode)
            elif provider == "anthropic":
                out = self._anthropic(system, messages, tools, max_tokens)
            else:
                out = self._openai(system, messages, tools, max_tokens, json_mode)
        except LLMError as exc:
            self._record(agent, False, error=str(exc))
            raise
        except (KeyError, IndexError, TypeError, ValueError):
            self._record(agent, False, error="Unexpected response shape")
            raise LLMError("The AI provider returned an unexpected response.") from None
        self._record(agent, True, out["tin"], out["tout"])
        return out

    def _openai(self, system, messages, tools, max_tokens, json_mode):
        payload = {"model": self.model, "temperature": 0.2, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": system}] + messages}
        if tools:
            payload["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                                   "parameters": t["parameters"]}} for t in tools]
        if json_mode and not tools:
            payload["response_format"] = {"type": "json_object"}
        data = self._post(_env("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/chat/completions",
                          {"Authorization": "Bearer " + _env("OPENAI_API_KEY"), "Content-Type": "application/json"}, payload)
        message = data["choices"][0]["message"]
        calls = []
        for call in message.get("tool_calls") or []:
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append({"id": call["id"], "name": call["function"]["name"], "input": args if isinstance(args, dict) else {}})
        usage = data.get("usage") or {}
        return {"text": message.get("content") or "", "calls": calls, "assistant": message,
                "tin": usage.get("prompt_tokens", 0), "tout": usage.get("completion_tokens", 0)}

    @staticmethod
    def _gemini_contents(messages):
        """Convert plain {'role','content'} chat messages to Gemini 'contents'; pass native turns through untouched."""
        contents = []
        for m in messages:
            if "parts" in m:
                contents.append(m)
            else:
                contents.append({"role": "model" if m["role"] == "assistant" else "user",
                                 "parts": [{"text": m["content"]}]})
        return contents

    def _thinking_config(self):
        """Return (thinkingConfig or None, explicit). Gemini 3+ use thinkingLevel; Gemini 2.x use thinkingBudget.

        Newer models think deeply by default, which makes simple lookups slow, so unless the admin chose
        otherwise we ask for 'low'. Sending both fields at once is a 400 error, so only one is ever sent."""
        level = _env("GEMINI_THINKING_LEVEL").lower()
        budget = _env("GEMINI_THINKING_BUDGET")
        if level in ("minimal", "low", "medium", "high"):
            return {"thinkingLevel": level}, True
        if budget.lstrip("-").isdigit():
            return {"thinkingBudget": int(budget)}, True
        match = re.search(r"gemini-(\d+)", self.model)
        if match and int(match.group(1)) < 3:
            return None, False            # 2.x models: leave Google's default behaviour alone
        return {"thinkingLevel": "low"}, False

    def _gemini(self, system, messages, tools, max_tokens, json_mode):
        # Thinking models spend part of the output budget on reasoning, so never ask for a tiny limit.
        config = {"temperature": 0.2, "maxOutputTokens": max(max_tokens, 1024)}
        thinking, explicit_thinking = self._thinking_config()
        if thinking:
            config["thinkingConfig"] = thinking
        payload = {"contents": self._gemini_contents(messages),
                   "systemInstruction": {"parts": [{"text": system}]}, "generationConfig": config}
        if tools:
            declarations = []
            for t in tools:
                decl = {"name": t["name"], "description": t["description"]}
                if (t.get("parameters") or {}).get("properties"):   # Gemini rejects an empty parameters object
                    decl["parameters"] = t["parameters"]
                declarations.append(decl)
            payload["tools"] = [{"functionDeclarations": declarations}]
        elif json_mode:
            config["responseMimeType"] = "application/json"
        model = self.model.removeprefix("models/")
        base = _env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        url = f"{base}/models/{model}:generateContent"                     # key goes in a header, never the URL
        headers = {"x-goog-api-key": self._gemini_key(), "Content-Type": "application/json"}
        try:
            data = self._post(url, headers, payload)
        except LLMError as exc:
            if exc.status == 400 and thinking and not explicit_thinking:
                config.pop("thinkingConfig", None)       # this model rejects our automatic thinking hint: retry without it
                data = self._post(url, headers, payload)
            else:
                raise
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        if not parts:
            reason = (candidates[0].get("finishReason") if candidates else (data.get("promptFeedback") or {}).get("blockReason"))
            raise LLMError(f"The AI provider returned no answer ({reason or 'empty response'}).")
        text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
        calls = [{"id": p["functionCall"].get("id") or f"call_{i}", "gemini_id": p["functionCall"].get("id"),
                  "name": p["functionCall"]["name"], "input": p["functionCall"].get("args") or {}}
                 for i, p in enumerate(parts) if "functionCall" in p]
        usage = data.get("usageMetadata") or {}
        # `parts` are returned to the model verbatim next turn: that preserves Gemini thought signatures.
        return {"text": text, "calls": calls, "assistant": {"role": "model", "parts": parts},
                "tin": usage.get("promptTokenCount", 0),
                "tout": (usage.get("candidatesTokenCount", 0) or 0) + (usage.get("thoughtsTokenCount", 0) or 0)}

    def _anthropic(self, system, messages, tools, max_tokens):
        payload = {"model": self.model, "max_tokens": max_tokens, "system": system, "messages": messages}
        if tools:
            payload["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]
        data = self._post(_env("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages",
                          {"x-api-key": _env("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01",
                           "content-type": "application/json"}, payload)
        blocks = data["content"]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        calls = [{"id": b["id"], "name": b["name"], "input": b.get("input") or {}} for b in blocks if b.get("type") == "tool_use"]
        usage = data.get("usage") or {}
        return {"text": text, "calls": calls, "assistant": {"role": "assistant", "content": blocks},
                "tin": usage.get("input_tokens", 0), "tout": usage.get("output_tokens", 0)}

    # ---- public API
    def complete(self, system, user, max_tokens=700, agent="", json_mode=False):
        """Single-turn completion; returns the model's text."""
        return self._call(system, [{"role": "user", "content": user}], None, max_tokens, agent, json_mode)["text"].strip()

    def complete_json(self, system, user, max_tokens=700, agent=""):
        return parse_json_object(self.complete(system, user, max_tokens, agent, json_mode=True))

    def run_tools(self, system, messages, tools, execute, max_steps=6, max_tokens=900, agent=""):
        """Agent loop: let the model call `tools` (executed by `execute(name, args)`) until it answers.

        Returns (answer_text, number_of_tool_calls)."""
        msgs = self._gemini_contents(messages) if self.provider == "gemini" else [dict(m) for m in messages]
        used = 0
        for _ in range(max_steps):
            out = self._call(system, msgs, tools, max_tokens, agent)
            if not out["calls"]:
                return out["text"].strip(), used
            if self.provider == "gemini":
                msgs.append(out["assistant"])
                responses = []
                for call in out["calls"]:
                    used += 1
                    raw = self._execute(execute, call)
                    try:
                        body = {"result": json.loads(raw)}
                    except ValueError:          # output was truncated to the size cap
                        body = {"result": raw}
                    reply = {"name": call["name"], "response": body}
                    if call.get("gemini_id"):
                        reply["id"] = call["gemini_id"]
                    responses.append({"functionResponse": reply})
                msgs.append({"role": "user", "parts": responses})
            elif self.provider == "anthropic":
                msgs.append(out["assistant"])
                results = []
                for call in out["calls"]:
                    used += 1
                    results.append({"type": "tool_result", "tool_use_id": call["id"],
                                    "content": self._execute(execute, call)})
                msgs.append({"role": "user", "content": results})
            else:
                msgs.append({"role": "assistant", "content": out["assistant"].get("content"),
                             "tool_calls": out["assistant"]["tool_calls"]})
                for call in out["calls"]:
                    used += 1
                    msgs.append({"role": "tool", "tool_call_id": call["id"], "content": self._execute(execute, call)})
        return "I could not finish that request within the allowed number of steps. Please try a narrower question.", used

    @staticmethod
    def _execute(execute, call):
        try:
            return json.dumps(execute(call["name"], call["input"]), default=str)[:8000]
        except Exception as exc:
            return json.dumps({"error": f"Tool failed: {exc}"[:300]})
