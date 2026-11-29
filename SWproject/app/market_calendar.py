"""거래소 휴장일·조기 폐장(국장 XKRX, 미장 NYSE).

휴장일은 holidays 패키지의 거래소 달력(holidays.financial_holidays)을 씁니다(매년 패키지를 올리면 다음 해 날짜가 들어옴).
미국 조기 폐장(13:00 뉴욕)은 NYSE 관례로 계산합니다: 추수감사절 다음 날, 크리스마스이브(평일·휴장 아님), 7월 3일(평일·휴장 아님).
쓰는 곳: 장중 확인 여부·마감 무렵 시각(app/managed_live), 다음 장 날짜(예약 주문), 장 마감 뒤 자동 기록·요약.
달력이 틀려도 큰 사고가 없도록 실제 거래 여부는 여전히 '오늘 봉이 있는지'로도 확인합니다.
"""
from __future__ import annotations

from datetime import date, time, timedelta
from functools import lru_cache

import holidays

EXCHANGES = {"KR": "XKRX", "US": "NYSE"}
REGULAR_CLOSE = {"KR": time(15, 30), "US": time(16, 0)}
US_EARLY_CLOSE = time(13, 0)


@lru_cache(maxsize=16)
def _calendar(market: str, year: int) -> frozenset[date]:
    try:
        return frozenset(holidays.financial_holidays(EXCHANGES[market.upper()], years=[year]).keys())
    except Exception:  # 패키지가 그 해를 모르면 주말만 쉬는 것으로
        return frozenset()


def is_holiday(market: str, day: date) -> bool:
    return day in _calendar(market.upper(), day.year)


def is_trading_day(market: str, day: date) -> bool:
    return day.weekday() < 5 and not is_holiday(market, day)


def is_early_close(market: str, day: date) -> bool:
    if market.upper() != "US" or not is_trading_day(market, day):
        return False
    if day.month == 11 and day.weekday() == 4 and 22 <= day.day <= 29 and is_holiday("US", day - timedelta(days=1)):
        return True  # 추수감사절(11월 넷째 목요일) 다음 날
    return (day.month, day.day) in {(12, 24), (7, 3)}


def close_time(market: str, day: date) -> time:
    """그날 정규장 마감 시각(그 시장 현지 시각)."""
    return US_EARLY_CLOSE if is_early_close(market, day) else REGULAR_CLOSE[market.upper()]


def next_trading_day(market: str, day: date, include: bool = False) -> date:
    """day 다음(include=True면 day 포함) 첫 거래일."""
    current = day if include else day + timedelta(days=1)
    for _ in range(30):
        if is_trading_day(market, current):
            return current
        current += timedelta(days=1)
    return current


def previous_trading_day(market: str, day: date, include: bool = False) -> date:
    current = day if include else day - timedelta(days=1)
    for _ in range(30):
        if is_trading_day(market, current):
            return current
        current -= timedelta(days=1)
    return current
