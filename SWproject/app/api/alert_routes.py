"""종목 소식 알림 설정·목록 API(app/stock_alerts.py). 로그인한 사용자 자기 것만."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .. import notify
from ..stock_alerts import SOURCE_LABELS, collect_targets, get_feed, load_settings, save_settings
from .account_routes import check_request, current_user, require_write_header

router = APIRouter(prefix="/api/v1/alerts", tags=["alerts"])
checked = [Depends(check_request)]
checked_write = [Depends(check_request), Depends(require_write_header)]


class Sources(BaseModel):
    real: bool = True
    watch: bool = True
    virtual: bool = True


class Channels(BaseModel):
    discord: bool = True
    web: bool = True


class AlertSettingsInput(BaseModel):
    enabled: bool = False
    sources: Sources = Sources()
    channels: Channels = Channels()
    realtime: bool = True
    daily_open: bool = True
    daily_close: bool = True
    price: bool = True
    exit: bool = True


async def _view(username: str, settings: dict) -> dict:
    targets, notes = await collect_targets(username, {**settings, "sources": {"real": True, "watch": True, "virtual": True}})
    chosen = [source for source, on in settings["sources"].items() if on]
    return {
        "settings": settings,
        "discord_available": notify.enabled("alerts"),
        "source_labels": SOURCE_LABELS,
        # 어떤 종목이 알림 대상인지(출처를 끈 종목도 보여 주되 표시)
        "targets": [{**target, "active": any(source in chosen for source in target["sources"])} for target in targets],
        "notes": notes,
    }


@router.get("/settings", dependencies=checked)
async def get_alert_settings(user: dict = Depends(current_user)):
    return await _view(user["username"], await load_settings(user["username"]))


@router.post("/settings", dependencies=checked_write)
async def set_alert_settings(payload: AlertSettingsInput, user: dict = Depends(current_user)):
    settings = await save_settings(user["username"], payload.model_dump())
    return await _view(user["username"], settings)


@router.get("", dependencies=checked)
async def alert_feed(user: dict = Depends(current_user)):
    return {"items": await get_feed(user["username"])}
