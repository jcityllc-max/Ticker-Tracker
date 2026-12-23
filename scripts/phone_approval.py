"""Phone approval for live orders via ntfy (https://ntfy.sh): push notification with
Approve / Reject buttons. Standard library only.

How it works
- The script publishes to NTFY_TOPIC (your phone subscribes to it in the ntfy app).
- Each approval request carries a random one-time code. The Approve / Reject buttons post
  "APPROVE <code>" / "REJECT <code>" to NTFY_REPLY_TOPIC, which the script polls.
- Only an exact reply with the current code counts, so stale taps and old messages never
  approve anything. No reply before the timeout = REJECTED (default deny).
- Typing STOP into the reply topic from the ntfy app stops new entries and flattens
  positions this session opened.

Environment (keep these private; whoever knows the topics can see and answer prompts):
  NTFY_TOPIC         topic your phone subscribes to
  NTFY_REPLY_TOPIC   topic the buttons post to (script listens)
  NTFY_SERVER        default https://ntfy.sh
  NTFY_TOKEN         optional access token (ntfy account with reserved topics)

Run `python3 scripts/robinhood_executor.py --setup-phone` to generate topic names.
"""

import json
import os
import secrets
import time
import urllib.error
import urllib.request

DEFAULT_SERVER = "https://ntfy.sh"
# ntfy.sh limits each client to a burst of ~60 requests, then ~1 every 5 s; it answered 429 Too Many Requests on
# Dec 23 2026 (an ANT approval never reached the phone). Keep the request rate under that refill rate.
REPLY_POLL_S = 5.0        # while an approval waits: check the reply topic every 5 s (was 2 s)
CMD_EVERY_S = 20.0        # STOP typed on the phone: checked at most every 20 s (the session polls every 5 s)
RATE_WAITS = (5, 10, 20)  # a refused (429) notification is sent again after these waits; a 429 means it was not accepted


def _is_429(e: Exception) -> bool:
    return isinstance(e, urllib.error.HTTPError) and e.code == 429


def _http(method: str, url: str, body: bytes | None = None, headers: dict | None = None,
          timeout: float = 15) -> bytes:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def new_topic_names() -> tuple[str, str]:
    base = "tt-" + secrets.token_urlsafe(12).replace("_", "x").replace("-", "y").lower()
    return base, base + "-reply"


class PhoneApprover:
    def __init__(self, topic: str, reply_topic: str, server: str = DEFAULT_SERVER,
                 token: str | None = None, http=_http, clock=time.time, sleep=time.sleep):
        if not topic or not reply_topic or topic == reply_topic:
            raise ValueError("NTFY_TOPIC and NTFY_REPLY_TOPIC must both be set and different")
        self.topic, self.reply_topic = topic, reply_topic
        self.server = server.rstrip("/")
        self.token = token
        self.http, self.clock, self.sleep = http, clock, sleep
        self._cmd_since = int(self.clock())
        self._cmd_at = None

    @classmethod
    def from_env(cls, **kw) -> "PhoneApprover":
        return cls(os.getenv("NTFY_TOPIC", ""), os.getenv("NTFY_REPLY_TOPIC", ""),
                   os.getenv("NTFY_SERVER", DEFAULT_SERVER), os.getenv("NTFY_TOKEN") or None, **kw)

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        h.update(extra or {})
        return h

    def notify(self, title: str, message: str, priority: int = 3, tags: list[str] | None = None,
               actions: list[dict] | None = None) -> None:
        payload = {"topic": self.topic, "title": title, "message": message, "priority": priority}
        if tags:
            payload["tags"] = tags
        if actions:
            payload["actions"] = actions
        body = json.dumps(payload).encode()
        for wait in (*RATE_WAITS, None):
            try:
                self.http("POST", self.server + "/", body, self._headers())
                return
            except Exception as e:
                if wait is None or not _is_429(e):
                    raise
                self.sleep(wait)

    def _replies(self, since: int) -> list[dict]:
        raw = self.http("GET", f"{self.server}/{self.reply_topic}/json?poll=1&since={since}",
                        None, self._headers()).decode("utf-8", "replace")
        out = []
        for line in raw.splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("event") == "message":
                out.append(msg)
        return out

    def request(self, title: str, message: str, timeout_s: float = 60, poll_s: float = REPLY_POLL_S) -> str:
        """Ask for approval. Returns 'APPROVED', 'REJECTED' or 'TIMEOUT' (treat as rejected)."""
        code = secrets.token_hex(4)
        reply_url = f"{self.server}/{self.reply_topic}"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        def button(label: str, word: str) -> dict:
            b = {"action": "http", "label": label, "url": reply_url, "method": "POST",
                 "body": f"{word} {code}", "clear": True}
            if headers:
                b["headers"] = headers
            return b
        since = int(self.clock()) - 1
        self.notify(title, f"{message}\n\nCode {code}. Expires in {int(timeout_s)}s. No answer = skipped.",
                    priority=5, tags=["rotating_light"], actions=[button("Approve", "APPROVE"),
                                                                  button("Reject", "REJECT")])
        deadline = self.clock() + timeout_s
        while self.clock() < deadline:
            try:
                for msg in self._replies(since):
                    text = (msg.get("message") or "").strip().upper()
                    if text == f"APPROVE {code}".upper():
                        return "APPROVED"
                    if text == f"REJECT {code}".upper():
                        return "REJECTED"
            except Exception as e:  # network blip: keep polling until the deadline
                if _is_429(e):
                    self.sleep(poll_s)  # rate-limited: wait twice as long before the next check
            self.sleep(poll_s)
        try:
            self.notify(title, f"Expired (code {code}); not sent.", priority=2, tags=["hourglass"])
        except Exception:
            pass
        return "TIMEOUT"

    def poll_commands(self) -> list[str]:
        """Free-text commands typed into the reply topic since the last call (e.g. STOP), at most every CMD_EVERY_S."""
        now = self.clock()
        if self._cmd_at is not None and now - self._cmd_at < CMD_EVERY_S:
            return []
        self._cmd_at = now
        try:
            msgs = self._replies(self._cmd_since)
        except Exception:
            return []
        if msgs:
            self._cmd_since = max(int(m.get("time", self._cmd_since)) for m in msgs) + 1
        return [(m.get("message") or "").strip().upper() for m in msgs
                if not (m.get("message") or "").strip().upper().startswith(("APPROVE ", "REJECT "))]
