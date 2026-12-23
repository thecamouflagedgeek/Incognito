from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, field_validator

from app.chain.signals import (SNARK_SCALAR_FIELD, challenge_scope_text, complaint_scope_text,
                               issue_ticket, sdk_argument, submission_scope)
from app.chain.zk_service import EnrollmentRejected

PROOF_DEPTH = 16


class EnrollIn(BaseModel):
    commitment: int

    @field_validator('commitment')
    @classmethod
    def valid_commitment(cls, value):
        if not 0 < value < SNARK_SCALAR_FIELD:
            raise ValueError('invalid commitment')
        return value


def complaint_scope_texts(today: date) -> list[str]:
    """Today's and yesterday's scope (UTC), so a proof made just before midnight still verifies."""
    return [complaint_scope_text(today), complaint_scope_text(today - timedelta(days=1))]


def build_router(enroll_guard: Callable, case_guard: Callable) -> APIRouter:
    router = APIRouter()

    def svc(request: Request):
        return request.app.state.chain

    @router.get("/zk/group")
    def group(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        g = svc(request).zk.group()
        return {"chain_mode": "live" if svc(request).zk.live else "offline", "group_id": g.group_id,
                "depth": PROOF_DEPTH, "members": [str(m) for m in g.members],
                "root": str(g.root), "onchain_root": str(g.onchain_root)}

    @router.get("/zk/scopes/complaint")
    def complaint_scope(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        if svc(request).zk.live:
            ticket = issue_ticket(request.app.state.ticket_key, "complaint")
            text = submission_scope(ticket)
            return {"scope_text": text, "sdk_argument": sdk_argument(text, svc(request).settings.signal_mode),
                    "client_nonce": ticket, "expires_in": 300, "chain_mode": "live"}
        texts = complaint_scope_texts(datetime.now(timezone.utc).date())
        return {"chain_mode": "offline", "scope_text": texts[0], "sdk_argument": sdk_argument(texts[0], svc(request).settings.signal_mode),
                "valid_scope_texts": texts}

    @router.get("/zk/scopes/challenge")
    def challenge_scope(request: Request, response: Response, case_id: str, member_id: str):
        response.headers['Cache-Control'] = 'no-store'
        text = challenge_scope_text(case_id, member_id)
        result = {"scope_text": text, "sdk_argument": sdk_argument(text, svc(request).settings.signal_mode),
                  "chain_mode": "offline"}
        if svc(request).zk.live:
            result.update(client_nonce=issue_ticket(request.app.state.ticket_key, text), expires_in=300,
                          chain_mode="live")
        return result

    @router.post("/zk/enroll")
    def enroll(request: Request, body: EnrollIn, _guard=Depends(enroll_guard)):
        try:
            m = svc(request).zk.enroll(body.commitment)
        except EnrollmentRejected as exc:
            raise HTTPException(status_code=409, detail={"reason": exc.reason})
        return {"index": m.index, "root": str(m.root), "tx_hash": m.tx_hash}

    @router.get("/audit/cases/{case_id}/verify", dependencies=[Depends(case_guard)])
    def verify(request: Request, case_id: str):
        return asdict(svc(request).verifier.verify(case_id))

    @router.get("/audit/cases/{case_id}/receipts", dependencies=[Depends(case_guard)])
    def receipts(request: Request, case_id: str):
        return [asdict(r) for r in svc(request).verifier.receipts(case_id)]

    return router
