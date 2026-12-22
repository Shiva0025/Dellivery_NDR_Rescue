"""The live eval harness: a network blip on the harness machine must not be scored as a wrong answer."""

import httpx
import pytest

from eval import run_eval


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _sleep(_seconds):
        return None
    monkeypatch.setattr(run_eval.asyncio, "sleep", _sleep)


def flaky_client(script: list):
    """Each request takes the next item: an exception to raise or a status code to answer with."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return httpx.Response(step, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://x"), calls


async def test_a_request_that_never_left_is_sent_again():
    http, calls = flaky_client([httpx.ConnectError("Temporary failure in name resolution"),
                                httpx.ConnectTimeout("t"), 200])
    r = await run_eval.send(http, "POST", "/v1/sandbox/ndr", json={})
    assert r.status_code == 200 and calls == ["POST"] * 3


async def test_a_request_that_may_have_arrived_is_not_repeated():
    # A read timeout means the app may have taken the customer's message: sending it again would be a new turn.
    http, calls = flaky_client([httpx.ReadTimeout("slow"), 200])
    with pytest.raises(httpx.ReadTimeout):
        await run_eval.send(http, "POST", "/api/eval/conversations/x/messages", json={"text": "yes"})
    assert calls == ["POST"]


async def test_statuses_are_retried_only_where_the_caller_says_it_is_safe():
    http, calls = flaky_client([503, 200])
    assert (await run_eval.send(http, "POST", "/api/eval/conversations", retry_statuses=(503,))).status_code == 200
    http, calls = flaky_client([503, 200])
    assert (await run_eval.send(http, "POST", "/api/eval/conversations/x/messages")).status_code == 503
    assert calls == ["POST"]


def row(i: int, ok: bool, observed: str) -> dict:
    return {"id": f"C{i:03d}", "language": "en", "reason_code": "R", "gold": "reattempt", "expected": "reattempt",
            "observed": observed, "ok": ok, "problems": [] if ok else [f"{observed}: boom"], "turns": ["hi"],
            "replies": [], "llm_calls": 0, "llm_cost_inr": 0.0, "latency_s": [0.1]}


def test_report_lists_conversations_that_could_not_run_without_scoring_them():
    results = [row(1, True, "reattempt"), row(2, True, "reattempt"), row(3, False, "error"),
               row(4, False, "network_error")]
    md = run_eval.report(results, {"samples": "s", "started": "now", "minutes": 1.0, "tenants": 1,
                                   "base_url": "http://app", "throttled": 0})
    assert "## Accuracy: 2/3 = 66.7%" in md  # the app error counts against the agent, the network error does not
    assert "1 of 4 conversations could not be run" in md
    assert "## Failures (1)" in md and "## Not run (1)" in md and "C004" in md.split("## Not run")[1]
