from __future__ import annotations

import re
from collections import deque
from threading import Lock
from time import monotonic

from orbix.profile_store import ProfileAccessError, TabProfileAccess, TabProfileFoundation


class ProfileOnboarding:
    """Limit browser claim attempts before invoking the existing claim transaction."""

    def __init__(self, store: TabProfileFoundation) -> None:
        self._store = store
        self._attempts: deque[float] = deque()
        self._lock = Lock()

    def redeem(self, profile_id: object, code: object) -> TabProfileAccess:
        with self._lock:
            now = monotonic()
            while self._attempts and now - self._attempts[0] >= 60:
                self._attempts.popleft()
            if len(self._attempts) >= 5:
                raise ProfileAccessError("Profile access is unavailable.")
            self._attempts.append(now)
        if (
            not isinstance(profile_id, str) or not 1 <= len(profile_id) <= 200
            or not isinstance(code, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", code) is None
        ):
            raise ProfileAccessError("Profile access is unavailable.")
        try:
            return self._store.claim(profile_id, code)
        except ProfileAccessError:
            raise ProfileAccessError("Profile access is unavailable.") from None
