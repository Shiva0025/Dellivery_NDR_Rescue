"""Logging with a last-line PII filter (M6).

Code should never log customer data in the first place. This filter catches mistakes: it masks
Indian mobile numbers, 6-digit pincodes, e-mail addresses and TMS/API keys in every log record.
"""

import logging
import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # The webhook URL carries a secret path token; uvicorn's access log would print it.
    (re.compile(r"(/api/webhooks/tms/)[A-Za-z0-9_\-]+"), r"\1<TOKEN>"),
    (re.compile(r"\b(?:tms|sk-ant|gho)_[A-Za-z0-9_\-]{8,}"), "<SECRET>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<EMAIL>"),
    # Letter-or-digit lookarounds: digits inside an identifier such as AWB DLV7123456789 are not a
    # phone or a pincode. Script-aware, so Devanagari/Tamil text next to a number still masks it.
    (re.compile(r"(?<![A-Za-z0-9])(?:\+?91[\s-]?)?[6-9]\d{9}(?![A-Za-z0-9])"), "<PHONE>"),
    (re.compile(r"(?<![A-Za-z0-9])[1-9]\d{5}(?![A-Za-z0-9])"), "<PIN>"),
]


def mask_pii(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class PIIMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string should not kill logging
            return True
        record.msg = mask_pii(message)
        record.args = None
        return True


class PIIMaskingFormatter(logging.Formatter):
    """Masks the whole formatted line, so exception tracebacks (which can quote local values) and
    third-party messages are covered too, not just our own `record.msg`."""

    def format(self, record: logging.LogRecord) -> str:
        return mask_pii(super().format(record))


# uvicorn installs its own handlers (propagate=False), which would bypass the root handler's masking.
_THIRD_PARTY_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi", "sqlalchemy", "alembic")


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(PIIMaskingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(PIIMaskingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in _THIRD_PARTY_LOGGERS:
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    # httpx logs full URLs, which include AWBs and pincodes. Keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)
