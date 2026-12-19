"""Authenticated bookkeeping of executed trades, never broker orders."""
import hmac
import os
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.platform_core import manual_inbox as inbox
from src.platform_core.live_manual_trade import Trade, preview
from src.platform_core.live_publication import AccountConflict

router = APIRouter(prefix="/api/strategy-entries")


def available():
    key = os.getenv("TM_INVESTMENT_TOKEN", "")
    return (inbox.enabled() and key.isascii() and len(key) >= 32 and
            all(os.getenv(k) for k in ("TM_INVESTMENT_ORIGIN", "LIVE_CONFIG", "LIVE_PORTFOLIO")))


def authorize(request, post=False):
    if not available():
        raise HTTPException(403, "策略成交录入未启用")
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), ("Bearer "+os.environ["TM_INVESTMENT_TOKEN"]).encode()):
        raise HTTPException(401, "访问令牌无效")
    if post and (request.headers.get("origin") != os.environ["TM_INVESTMENT_ORIGIN"] or
                 request.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
        raise HTTPException(403, "只允许已配置的同源 JSON 请求")


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: str = Field(max_length=10)
    edit_id: str | None = Field(default=None, pattern=r"^[0-9]{1,12}:[0-9a-f]{64}$")
    event: Literal["BUY", "SELL", "INTERNAL_TRANSFER_IN"]
    code: str = Field(min_length=1, max_length=32)
    quantity: str = Field(max_length=12)
    price: str = Field(max_length=20)
    fee: str = Field(max_length=16)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-f]{32}$")


@router.get("/status")
def status():
    return {"enabled": available()}


@router.get("/requests")
def requests(request: Request):
    authorize(request)
    pid = os.environ["LIVE_PORTFOLIO"]
    return {"portfolio": pid, "requests": inbox.recent(pid)}


@router.get("/trades")
def trades(request: Request):
    authorize(request)
    from src.platform_core.live_publication import read_view
    from src.platform_core.live_trade_edit import editable
    p = inbox.account()
    try:
        with read_view(p.portfolio_dir):
            return {"trades": editable((p.portfolio_dir / "execution_ledger.csv").read_bytes())}
    except (AccountConflict, FileNotFoundError) as exc:
        raise HTTPException(409, "无法取得一致的成交流水：" + str(exc)) from exc


@router.post("/preview")
def prepare(request: Request, draft: Draft):
    authorize(request, True)
    p = inbox.account()
    t = Trade(**draft.model_dump())
    try:
        result = preview(p, t)
    except AccountConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(422, "无法预演：请检查数值、账户文件和成交日的完整收盘行情") from exc
    return {"id": inbox.draft(p, t, result), "summary": result}


@router.post("/confirm")
def confirm(request: Request, confirmation: Confirmation):
    authorize(request, True)
    try:
        return inbox.confirm(os.environ["LIVE_PORTFOLIO"], confirmation.id)
    except AccountConflict as exc:
        raise HTTPException(409, str(exc)) from exc
