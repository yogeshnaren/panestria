"""A sign-in to ChatGPT through the vendor's own `codex app-server`: a page and a short code for it.

Codex asks its vendor for the code, waits until the owner has typed it there, and writes the sign-in into its state
folder by itself. Panestria does not see the sign-in. It asks Codex only which kind of account it is, and keeps nothing
of the answer. No message goes to a model.
"""

from __future__ import annotations

import re
import time
from typing import Any

from panestria.brokers.harness.agent_thread import AgentLaunch, AgentThread, ThreadProtocolError, _name, _object
from panestria.brokers.harness.codex_threads import say_hello
from panestria.contracts.threads import SignInPage

# What the owner opens, and types there. Anything else is not shown.
_PAGE = re.compile(r"https://auth\.openai\.com/[A-Za-z0-9/_-]{1,100}")
_CODE = re.compile(r"[A-Z0-9]+(-[A-Z0-9]+)*")


class CodexSignIn(AgentThread):
    """Call `begin` once, then `finish`. No thread is opened with it."""

    def __init__(self, launch: AgentLaunch, *, answer_seconds: float = 30.0) -> None:
        self._results: dict[str, bool] = {}  # Of each sign-in, by its id. The first word counts.
        self._login = ""
        super().__init__(launch, answer_seconds=answer_seconds)

    def begin(self) -> SignInPage:
        say_hello(self)
        answer = self._ask("account/login/start", {"type": "chatgptDeviceCode"})
        if "error" in answer:
            raise ThreadProtocolError("sign_in_not_offered")
        offer = _object(answer.get("result"))
        page, code = offer.get("verificationUrl"), offer.get("userCode")
        if not isinstance(page, str) or not _PAGE.fullmatch(page):
            raise ThreadProtocolError("sign_in_page_invalid")
        if not isinstance(code, str) or len(code) > 20 or not _CODE.fullmatch(code):
            raise ThreadProtocolError("sign_in_code_invalid")
        self._login = _name(offer.get("loginId"))
        return SignInPage(page=page, code=code)

    def finish(self, seconds: float) -> None:
        """Wait until the owner has signed in. Codex has written the sign-in before it says so."""
        until = time.monotonic() + seconds
        with self._changed:
            while self._login not in self._results:
                if self._stop_reason:
                    raise ThreadProtocolError(self._stop_reason)
                if not self._changed.wait(max(0.0, until - time.monotonic())) and time.monotonic() >= until:
                    raise ThreadProtocolError("sign_in_not_finished")
            if not self._results[self._login]:
                raise ThreadProtocolError("sign_in_refused")
        account = _object(self._ask("account/read", {}).get("result")).get("account")
        if _object(account).get("type") != "chatgpt":
            raise ThreadProtocolError("sign_in_of_another_kind")

    def _opened(self, answer: dict[str, Any], expected: str | None) -> None:
        raise ThreadProtocolError("thread_not_wanted")

    def _notice(self, method: str, params: dict[str, Any]) -> None:
        if method == "account/login/completed":
            with self._changed:
                self._results.setdefault(_name(params.get("loginId")), params.get("success") is True)
                self._changed.notify_all()

    def _request(self, number: int | str, method: str, params: dict[str, Any]) -> None:
        raise ThreadProtocolError("request_not_wanted")
