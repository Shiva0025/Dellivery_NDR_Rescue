"""Live updates for the console and the web chat, without touching the database while idle.

A SQLAlchemy hook collects the conversation and NDR ids of every Conversation, Message,
TimelineEvent and OutboxWrite row in a flush, and publishes them to an in-memory feed after the
commit. Every writer (eval API, web chat, poller, webhook, scheduler, console actions) goes through a
session, so none of them has to remember to publish. A rolled-back transaction publishes nothing.

Server-sent-event streams wait on the feed. While nothing changes they only send a comment line
every HEARTBEAT seconds: no SQL, so an open console tab does not keep the free database awake.
Browsers refetch what changed; the feed carries ids only, never message text.

One process holds the feed (single instance, ARCHITECTURE.md section 8).
"""

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import Conversation, Message, OutboxWrite, TimelineEvent

HEARTBEAT = 20.0


class ChangeFeed:
    def __init__(self, keep: int = 1000) -> None:
        self.seq = 0
        self._recent: deque[tuple[int, frozenset[str], frozenset[str]]] = deque(maxlen=keep)
        self._waiters: set[asyncio.Event] = set()

    def publish(self, conversations: set[str], ndrs: set[str]) -> None:
        if not conversations and not ndrs:
            return
        self.seq += 1
        self._recent.append((self.seq, frozenset(conversations), frozenset(ndrs)))
        for waiter in list(self._waiters):
            waiter.set()

    def since(self, seq: int) -> tuple[int, set[str], set[str], bool]:
        """Everything published after `seq`: (latest seq, conversation ids, NDR ids, complete).
        complete=False when older entries were dropped; the caller should then refetch everything."""
        convs: set[str] = set()
        ndrs: set[str] = set()
        complete = not self._recent or self._recent[0][0] <= seq + 1
        for s, c, n in self._recent:
            if s > seq:
                convs |= c
                ndrs |= n
        return self.seq, convs, ndrs, complete

    @contextlib.contextmanager
    def subscribe(self) -> Iterator[asyncio.Event]:
        waiter = asyncio.Event()
        self._waiters.add(waiter)
        try:
            yield waiter
        finally:
            self._waiters.discard(waiter)


feed = ChangeFeed()


def _ids(obj: object) -> tuple[str | None, str | None]:
    if isinstance(obj, Conversation):
        return (str(obj.id) if obj.id else None), obj.ndr_id
    if isinstance(obj, Message):
        return (str(obj.conversation_id) if obj.conversation_id else None), None
    if isinstance(obj, (TimelineEvent, OutboxWrite)):
        return None, obj.ndr_id
    return None, None


@event.listens_for(Session, "after_flush")
def _collect(session: Session, _flush_context: object) -> None:
    pending = session.info.setdefault("changes", (set(), set()))
    for obj in list(session.new) + list(session.dirty):
        conv_id, ndr_id = _ids(obj)
        if conv_id:
            pending[0].add(conv_id)
        if ndr_id:
            pending[1].add(ndr_id)


@event.listens_for(Session, "after_commit")
def _publish(session: Session) -> None:
    convs, ndrs = session.info.pop("changes", (set(), set()))
    feed.publish(convs, ndrs)


@event.listens_for(Session, "after_soft_rollback")
def _discard(session: Session, _previous_transaction: object) -> None:
    session.info.pop("changes", None)


async def sse_stream(is_disconnected: Callable[[], object], match: Callable[[set[str], set[str]], bool] | None = None,
                     heartbeat: float = HEARTBEAT) -> AsyncIterator[str]:
    """Server-sent events: `event: change` with the ids that changed (only those `match` accepts)."""
    seq = feed.seq
    with feed.subscribe() as waiter:
        yield "retry: 3000\n\n"
        while True:
            if await is_disconnected():  # type: ignore[misc]
                return
            try:
                await asyncio.wait_for(waiter.wait(), heartbeat)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            waiter.clear()
            seq, convs, ndrs, complete = feed.since(seq)
            if not complete or match is None or match(convs, ndrs):
                data = {"conversations": sorted(convs), "ndrs": sorted(ndrs), "complete": complete}
                yield f"event: change\ndata: {json.dumps(data)}\n\n"
