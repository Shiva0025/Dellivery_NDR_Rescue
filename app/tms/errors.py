"""Typed TMS failures, so callers can tell 'retry later' apart from 'never retry'."""


class TMSError(Exception):
    pass


class TMSAuthError(TMSError):
    """401: the API key is missing or invalid. Retrying will not help."""


class TMSRejected(TMSError):
    """A 4xx other than 429: the request itself is wrong (BAD_DATE, NOT_SERVICEABLE, ...). Never retried."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class TMSUnavailable(TMSError):
    """Retries ran out on 5xx, 429 or network errors.

    maybe_committed=True means at least one attempt may have reached the TMS: a write might have
    landed even though no acknowledgement came back. The caller must reconcile by reading the
    shipment before trying again.
    """

    def __init__(self, message: str, *, maybe_committed: bool):
        super().__init__(message)
        self.maybe_committed = maybe_committed
