"""Which Controller Input messages count, and the latest reading.

Messages reach here already checked against the schema by the shared subscriber.
offer() runs on paho's thread, so it only decides and stores: converting and sending
happen in the sending loop, which asks for the latest reading every 20 ms.
"""

import threading
import time
from collections import namedtuple

# No accepted message for this long means the ROV is sent neutral. It also ends the
# driving session, so another can take over.
STOP_AFTER_S = 0.5

# Ignored messages are logged at most this often for each reason, with a count.
LOG_EVERY_S = 5

# Different reasons remembered before old ones are forgotten.
MAX_REASONS = 1000

# How many sessions' last seq are remembered. The web app makes a new session on
# every page load, so this only stops the list growing without end.
MAX_SESSIONS = 100

# Why a message was ignored here. Fixed texts, so they can be counted, like the
# subscriber's.
TEST_INPUT = "test input, which isn't allowed in the settings"
ANOTHER_SESSION = "from another session while one is driving"
NOT_NEWER = "seq isn't higher than the last one accepted from that session"

Reading = namedtuple("Reading", "session_id axes buttons")


class IgnoredLog:
    """Logs ignored messages at most once every LOG_EVERY_S for each reason, with a
    count. Safe to call from any thread.

    once and many are the line's wording; many can use {count} and {seconds}.
    """

    def __init__(
        self,
        log,
        clock=time.monotonic,
        once="Ignored a message: ",
        many="Ignored {count} messages in the last {seconds:.0f} s: ",
    ):
        self._log = log
        self._clock = clock
        self._once = once
        self._many = many
        self._lock = threading.Lock()
        self._waiting = {}  # reason -> [count, latest detail]
        self._logged_at = {}  # reason -> when it was last logged

    def add(self, reason: str, detail: str = ""):
        with self._lock:
            entry = self._waiting.setdefault(reason, [0, ""])
            entry[0] += 1
            entry[1] = detail
            lines = self._due(self._clock(), only=reason)
        self._write(lines)

    def flush(self):
        """Logs counts that are waiting and due. The sending loop calls it, so that a
        count is logged even if no more messages are ignored for that reason."""
        with self._lock:
            lines = self._due(self._clock())
        self._write(lines)

    def _due(self, now: float, only: str | None = None) -> list:
        lines = []
        for reason in [only] if only else list(self._waiting):
            count, detail = self._waiting.get(reason, (0, ""))
            logged_at = self._logged_at.get(reason)
            if count == 0 or (logged_at is not None and now - logged_at < LOG_EVERY_S):
                continue
            detail = f" ({detail})" if detail else ""
            if logged_at is None or count == 1:
                start = self._once
            else:
                start = self._many.format(count=count, seconds=now - logged_at)
            lines.append(f"{start}{reason}{detail}")
            self._logged_at[reason] = now
            del self._waiting[reason]
        if len(self._logged_at) > MAX_REASONS:
            # Only free text, such as an error, can make this many.
            for reason, logged_at in list(self._logged_at.items()):
                if now - logged_at >= LOG_EVERY_S and reason not in self._waiting:
                    del self._logged_at[reason]
        return lines

    def _write(self, lines: list):
        # Outside the lock: logging can be slow.
        for line in lines:
            self._log(line)


class InputGate:
    """Decides which messages count, and keeps the latest accepted reading.

    A message is accepted only if its source is allowed, its session is the one
    driving or nobody is driving, and its seq is higher than the last one accepted
    from that session. Ignored messages don't count as fresh input.
    """

    def __init__(
        self,
        allow_test_input: bool,
        ignored: IgnoredLog,
        clock=time.monotonic,
    ):
        self._allow_test_input = allow_test_input
        self._ignored = ignored
        self._clock = clock
        self._lock = threading.Lock()
        self._latest = None
        self._accepted_at = None
        self._last_seq = {}  # session_id -> last accepted seq, oldest first

    def offer(self, topic: str, message: dict):
        """A message that matches the schema. Called on paho's thread."""
        if message["source"] != "gamepad" and not self._allow_test_input:
            self._ignored.add(TEST_INPUT)
            return
        session, seq = message["session_id"], message["seq"]
        with self._lock:
            if self._driving() and session != self._latest.session_id:
                reason = ANOTHER_SESSION
            elif session in self._last_seq and seq <= self._last_seq[session]:
                reason = NOT_NEWER
            else:
                reason = None
                self._latest = Reading(session, message["axes"], message["buttons"])
                self._accepted_at = self._clock()
                self._last_seq.pop(session, None)
                self._last_seq[session] = seq
                if len(self._last_seq) > MAX_SESSIONS:
                    del self._last_seq[next(iter(self._last_seq))]
        if reason:
            self._ignored.add(reason)

    def rejected(self, topic: str, reason: str, detail: str):
        """A message the subscriber ignored. Called on paho's thread."""
        self._ignored.add(reason, detail)

    def reading(self) -> Reading | None:
        """The latest accepted reading, or None if there was none in the last
        STOP_AFTER_S."""
        with self._lock:
            return self._latest if self._driving() else None

    def _driving(self) -> bool:
        return (
            self._latest is not None
            and self._clock() - self._accepted_at < STOP_AFTER_S
        )
