"""Logging with a last-line PII filter (M6).

Code should never log customer data in the first place. This filter catches mistakes: it masks
Indian mobile numbers, 6-digit pincodes, e-mail addresses and TMS/API keys in every log record.
"""

import logging
import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:tms|sk-ant|gho)_[A-Za-z0-9_\-]{8,}"), "<SECRET>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<EMAIL>"),
    (re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"), "<PHONE>"),
    (re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)"), "<PIN>"),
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


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(PIIMaskingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx logs full URLs, which include AWBs and pincodes. Keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)
