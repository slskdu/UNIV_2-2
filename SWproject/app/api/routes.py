from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse

from ..config import get_settings
from ..analytics import analyze_rankings, build_detailed_insights
from ..ai_summary import brief_summary, create_summary
from ..market_insights import interpret_market
from ..news import fetch_related_news
from ..redis_client import load_rankings

router = APIRouter(prefix="/api/v1", tags=["market"])
page_router = APIRouter(tags=["web"])
settings = get_settings()

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def load_page() -> str:
    """시장 분석 화면: app/web/market_trend.html에 같은 폴더의 .css·.js를 끼워 한 페이지로(서버 시작 때 한 번).
    화면을 고칠 때는 이 세 파일을 고치면 됩니다(11-29 routes.py 안의 1,800줄 문자열에서 분리)."""
    html = (WEB_DIR / "market_trend.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "market_trend.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "market_trend.js").read_text(encoding="utf-8")
    return html.replace("{{CSS}}", css, 1).replace("{{JS}}", js, 1)


MARKET_TREND_PAGE = load_page()


@router.get("/market-trend")
async def market_trend(
    market: Literal["all", "kr", "us"] = Query("all")
):
    """외부 API를 호출하지 않고 Redis의 최신 랭킹 데이터만 반환합니다."""
    if market == "all":
        kr_data, us_data = await load_rankings("kr"), await load_rankings("us")
        data = {
            name: {
                "kr": kr_data[name],
                "us": us_data[name],
            }
            for name in kr_data
        }
    else:
        data = await load_rankings(market)
    if not any(
        value is not None and (
            not isinstance(value, dict)
            or any(part is not None for part in value.values())
        )
        for value in data.values()
    ):
        raise HTTPException(status_code=503, detail="아직 수집된 랭킹 데이터가 없습니다.")

    return {
        "data": data,
        "source": "redis",
        "cache_ttl_seconds": settings.cache_ttl_seconds,
    }


@router.get("/market-analysis")
async def market_analysis(
    market: Literal["all", "kr", "us"] = Query("all"),
    ai: bool = Query(False),
):
    if market == "all":
        kr_data, us_data = await load_rankings("kr"), await load_rankings("us")
        data = {
            name: {"kr": kr_data[name], "us": us_data[name]}
            for name in kr_data
        }
    else:
        data = await load_rankings(market)
    analysis = analyze_rankings(data, market)
    if analysis["stock_count"] == 0:
        raise HTTPException(status_code=503, detail="분석할 랭킹 데이터가 없습니다.")
    if ai:
        try:
            insights = build_detailed_insights(data, market, analysis)
            news_targets = insights.pop("news_targets")
            analysis["insights"] = insights
            analysis["related_articles"] = await fetch_related_news(news_targets)
            analysis["interpretation"] = interpret_market(
                insights,
                analysis["related_articles"],
            )
            analysis["brief_summary"] = brief_summary(analysis)
            analysis["ai_summary"] = await create_summary(analysis)
        except Exception:
            analysis["ai_summary"] = "AI 요약을 생성하지 못했습니다. 수치 기반 분석을 확인해 주세요."
    return analysis


@page_router.get("/market-trend", response_class=HTMLResponse)
async def market_trend_page():
    return HTMLResponse(MARKET_TREND_PAGE)