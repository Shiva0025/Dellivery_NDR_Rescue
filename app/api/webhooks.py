"""TMS webhook receiver: POST /api/webhooks/tms/{token}, registered with POST /v1/webhooks at start-up.

The webhook is only a speed-up (the TMS team says it drops events; the poller is the source of
truth). The body only tells us which AWB to look at: the NDR is then read from the TMS with our own
key, so a forged call cannot inject data. The secret path token stops strangers from making us spend
our TMS request budget, and is masked in the logs.
"""

import hmac
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.api.eval import get_services
from app.ingest import awb_from_webhook, ingest_awb, webhook_token

log = logging.getLogger("api.webhooks")

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


@router.post("/tms/{token}", status_code=202)
async def tms_webhook(token: str, request: Request, background: BackgroundTasks) -> dict[str, Any]:
    svc = get_services(request)
    s = svc.settings
    if not s.tms_api_key or not hmac.compare_digest(token, webhook_token(s.session_secret)):
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        body = await request.json()
    except ValueError:
        body = None
    awb = awb_from_webhook(body)
    if awb is None:
        return {"accepted": False}
    # Answer the TMS at once; the lookup and the opener happen after the response.
    background.add_task(ingest_awb, svc, s.tms_api_key, awb, source="webhook")
    return {"accepted": True}
