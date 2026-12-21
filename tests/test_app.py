import logging

import httpx

from app.logging_setup import PIIMaskingFilter, mask_pii
from app.main import app


async def test_healthz_reports_db_ok():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok" and r.json()["db"] is True


def test_mask_pii_masks_phone_pincode_email_and_keys():
    text = "call 9167021521 or +91 9876543210, pin 560038, mail a.b@x.com key tms_FAKEKEY0000000000000"
    masked = mask_pii(text)
    for leaked in ("9167021521", "9876543210", "560038", "a.b@x.com", "tms_FAKEKEY"):
        assert leaked not in masked
    assert "<PHONE>" in masked and "<PIN>" in masked and "<EMAIL>" in masked and "<SECRET>" in masked


def test_mask_pii_leaves_awbs_and_short_numbers_alone():
    assert mask_pii("awb DLV5090100001 slot 2 attempt 3") == "awb DLV5090100001 slot 2 attempt 3"


def test_log_filter_masks_formatted_args():
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "customer %s at %s", ("9167021521", "400013"), None)
    PIIMaskingFilter().filter(record)
    assert record.getMessage() == "customer <PHONE> at <PIN>"
