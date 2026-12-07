"""Unit contract of PageEvents: an answer that reaches a dialog already gone is outcome_unknown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from patchright.async_api import Error as PlaywrightError

from surf_agent.backends.bridge_common import BridgeCodedError
from surf_agent.backends.patchright.page_events import PageEvents
from surf_agent.errors import ErrorCode


class GoneDialog:
    type = "confirm"
    message = "Delete it?"
    default_value = ""

    def __init__(self, page: object) -> None:
        self.page = page

    async def accept(self, _text: str | None = None) -> None:
        raise PlaywrightError("Target page, context or browser has been closed")

    async def dismiss(self) -> None:
        raise PlaywrightError("Target page, context or browser has been closed")


@pytest.mark.parametrize("accept", [True, False], ids=["accept", "dismiss"])
def test_an_answer_to_a_dialog_that_is_already_gone_is_outcome_unknown(accept: bool) -> None:
    handlers: dict[str, object] = {}
    context = SimpleNamespace(on=lambda event, handler: handlers.__setitem__(event, handler))
    page = object()
    events = PageEvents(lambda held: "research" if held is page else None, lambda thread: thread)
    events.attach(context)

    async def scenario() -> None:
        await handlers["dialog"](GoneDialog(page))
        await events.answer("research", accept=accept, prompt_text=None)

    with pytest.raises(BridgeCodedError) as failure:
        asyncio.run(scenario())

    assert failure.value.code == ErrorCode.OUTCOME_UNKNOWN
