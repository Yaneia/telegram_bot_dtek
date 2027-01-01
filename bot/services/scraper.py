"""
bot/services/scraper.py - 5-Tier Resilient DTEK Retrieval Cascade & Circuit Breaker.

Tiers:
1. Direct TLS Scrape: curl_cffi Chrome 120 impersonation (timeout 6.0s)
2. Community Mirror: GitHub Baskerville42 outage-data-ua mirror via httpx (timeout 4.0s)
3. Retail API: YASNO blackout service API via httpx (timeout 3.5s, Kyiv & Dnipro only)
4. SQLite Cache: Stale-While-Revalidate cache with <= 48h validity window
5. Deterministic Mock: Local disk fixtures guaranteeing zero-crash operation
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Union
from zoneinfo import ZoneInfo

try:
    import httpx
    _HTTPX_AVAILABLE = True
except ImportError:
    _HTTPX_AVAILABLE = False
    httpx = None  # type: ignore

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    _CURL_CFFI_AVAILABLE = True
except ImportError:
    _CURL_CFFI_AVAILABLE = False
    CurlAsyncSession = Any

from bot.database.connection import DatabaseConnectionManager
from bot.database.repository import ScheduleCacheRepository
from bot.models.enums import (
    DSORegion,
    DSO_PORTAL_URLS,
    IntervalStatus,
    REGION_NAMES,
)
from bot.models.schedule import (
    DailySchedule,
    RegionalScheduleResponse,
    SubgroupSchedule,
    TimelineInterval,
)
from bot.services.normalizer import Normalizer

logger = logging.getLogger(__name__)
KYIV_TZ = ZoneInfo("Europe/Kyiv")

# Authoritative regular expressions from PROMPT_SPECIFICATION.md:168-174
FACT_REGEX = re.compile(
    r"DisconSchedule\.fact\s*=\s*(\{.+?\});\s*(?:DisconSchedule|\n|</script>)",
    re.DOTALL,
)
PRESET_REGEX = re.compile(
    r"DisconSchedule\.preset\s*=\s*(\{.+?\});\s*(?:DisconSchedule|\n|</script>)",
    re.DOTALL,
)
EMERGENCY_BANNER_REGEX = re.compile(
    r"""(?:class=["'][^"']*emergency-alert[^"']*["']|<div[^>]*id=["']emergency-notice["'][^>]*>)(.*?)(?:</div>)""",
    re.IGNORECASE | re.DOTALL,
)

# WAF / Challenge detection patterns
WAF_CHALLENGE_KEYWORDS = [
    "challenge-platform",
    "_cf_chl",
    "cf-browser-verification",
    "incapsula",
    "sucuri",
    "captcha",
    "just a moment...",
]

CHROME_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8",
    "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
}


class CircuitBreaker:
    """
    In-memory Circuit Breaker preventing request flooding on WAF challenge or HTTP 403/503.
    Trips for 15 minutes (900 seconds) upon failure.
    """

    def __init__(self, cooldown_seconds: float = 900.0) -> None:
        self.cooldown_seconds: float = cooldown_seconds
        self._tripped_at: Optional[datetime] = None

    @property
    def last_trip_time(self) -> Optional[datetime]:
        """Access timestamp of last tripped event."""
        return self._tripped_at

    @last_trip_time.setter
    def last_trip_time(self, dt: Optional[datetime]) -> None:
        self._tripped_at = dt

    def is_open(self) -> bool:
        """Return True if breaker is OPEN (cooldown active), False if CLOSED."""
        if self._tripped_at is None:
            return False

        elapsed = (datetime.now() - self._tripped_at).total_seconds()
        if elapsed >= self.cooldown_seconds:
            self.reset()
            return False
        return True

    def trip(self, cooldown_seconds: Optional[float] = None) -> None:
        """Trip circuit breaker into OPEN state."""
        self._tripped_at = datetime.now()
        if cooldown_seconds is not None:
            self.cooldown_seconds = cooldown_seconds
        logger.warning(
            "Scraper CircuitBreaker TRIPPED for %s seconds at %s",
            self.cooldown_seconds,
            self._tripped_at.isoformat(),
        )

    def record_waf_challenge(self) -> None:
        """Trip circuit breaker on WAF challenge detection."""
        self.trip()

    def record_failure(self) -> None:
        """Trip circuit breaker on upstream failure."""
        self.trip()

    def reset(self) -> None:
        """Reset circuit breaker to CLOSED state."""
        self._tripped_at = None
        logger.info("Scraper CircuitBreaker RESET to CLOSED")


class ScraperCascade:
    """
    5-Tier Resilient DTEK Retrieval Cascade Orchestrator.
    Manages failover across direct scrape, mirror, retail API, cache, and mock fixtures.
    """

    def __init__(
        self,
        db_conn: Optional[DatabaseConnectionManager] = None,
        cache_repo: Optional[ScheduleCacheRepository] = None,
        fixtures_dir: Optional[Union[Path, str]] = None,
        enable_direct_scrape: bool = True,
    ) -> None:
        self.enable_direct_scrape = enable_direct_scrape
        if cache_repo is not None:
            self.cache_repo: Optional[ScheduleCacheRepository] = cache_repo
        elif db_conn is not None:
            self.cache_repo = ScheduleCacheRepository(db_conn)
        else:
            self.cache_repo = None

        self.circuit_breaker = CircuitBreaker(cooldown_seconds=900.0)

        if fixtures_dir is not None:
            self.fixtures_dir = Path(fixtures_dir)
        else:
            self.fixtures_dir = Path(__file__).resolve().parent.parent / "fixtures"

    @staticmethod
    def _normalize_region_str(region: Union[DSORegion, str]) -> str:
        """Convert DSORegion or raw string to canonical region_id string."""
        if isinstance(region, DSORegion):
            return region.value
        reg = str(region).strip().lower()
        if reg in ("kyiv_region", "krem", "kyiv_oblast"):
            return "kyiv-region"
        if reg in ("kem", "kyiv_city"):
            return "kyiv"
        if reg in ("dnem",):
            return "dnipro"
        if reg in ("oem",):
            return "odesa"
        return reg

    def _is_cache_valid(self, updated_at: Union[datetime, str]) -> bool:
        """
        Evaluate if a cache entry falls within the Stale-While-Revalidate window (<= 48 hours).
        """
        if isinstance(updated_at, str):
            try:
                dt = datetime.fromisoformat(updated_at)
            except Exception:
                try:
                    dt = datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    return False
        elif isinstance(updated_at, datetime):
            dt = updated_at
        else:
            return False

        if dt.tzinfo is not None:
            now = datetime.now(dt.tzinfo)
        else:
            now = datetime.now()

        diff = (now - dt).total_seconds()
        return 0 <= diff <= (48 * 3600)

    # Alias for method discovery
    check_cache_freshness = _is_cache_valid

    async def _fetch_tier1_direct(self, region: Union[DSORegion, str]) -> RegionalScheduleResponse:
        """Tier 1: Direct TLS scrape with Chrome 120 impersonation."""
        reg_str = self._normalize_region_str(region)
        try:
            reg_enum = DSORegion(reg_str)
        except Exception:
            reg_enum = DSORegion.KYIV
        url = DSO_PORTAL_URLS.get(reg_enum, f"https://www.dtek-{reg_str}.com.ua/ua/shutdowns")

        if _CURL_CFFI_AVAILABLE:
            async with CurlAsyncSession(impersonate="chrome120") as session:
                resp = await session.get(url, headers=CHROME_HEADERS, timeout=6.0)
                status_code = resp.status_code
                html = resp.text or ""
        elif _HTTPX_AVAILABLE and httpx is not None:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=CHROME_HEADERS)
                status_code = resp.status_code
                html = resp.text or ""
        else:
            raise RuntimeError("Neither curl_cffi nor httpx is installed; Tier 1 direct TLS unavailable")

        if status_code in (403, 503):
            self.circuit_breaker.trip()
            raise ConnectionError(f"Tier 1 HTTP {status_code} WAF challenge from {url}")

        lower_html = html.lower()
        for kw in WAF_CHALLENGE_KEYWORDS:
            if kw in lower_html:
                self.circuit_breaker.trip()
                raise ConnectionError(f"Tier 1 WAF challenge keyword detected ({kw})")

        # Emergency banner detection
        is_emergency = False
        emergency_message: Optional[str] = None
        em_match = EMERGENCY_BANNER_REGEX.search(html)
        if em_match:
            is_emergency = True
            emergency_message = em_match.group(1).strip()

        # Fact / Preset schedule extraction
        fact_match = FACT_REGEX.search(html)
        raw_json_str: Optional[str] = None
        if fact_match:
            raw_json_str = fact_match.group(1)
        else:
            preset_match = PRESET_REGEX.search(html)
            if preset_match:
                raw_json_str = preset_match.group(1)

        if not raw_json_str:
            raise ValueError(f"Tier 1: No DisconSchedule found in HTML for {reg_str}")

        parsed = json.loads(raw_json_str)
        schedule_data = parsed.get("data", {})
        if not schedule_data:
            raise ValueError(f"Tier 1: DisconSchedule data block is empty for {reg_str}")

        today_key = list(schedule_data.keys())[0]
        groups_raw = schedule_data[today_key]

        now_dt = datetime.now(KYIV_TZ)
        today_str = now_dt.strftime("%Y-%m-%d")
        groups: Dict[str, SubgroupSchedule] = {}

        for group_key, hours_dict in groups_raw.items():
            match = re.search(r"(?<!\d)(60|[1-5][0-9]|[1-9])\.([1-2])(?!\d)", str(group_key))
            if match:
                gid = int(match.group(1))
                sgid = f"{match.group(1)}.{match.group(2)}"
            else:
                gid = 1
                sgid = "1.1"

            intervals = Normalizer.normalize(hours_dict, is_emergency=is_emergency)
            canonical_key = f"GPV{sgid}"
            groups[canonical_key] = SubgroupSchedule(
                group_id=gid,
                subgroup_id=sgid,
                slots=intervals,
            )

        return RegionalScheduleResponse(
            region_id=reg_str,
            region_name=REGION_NAMES.get(reg_enum, reg_str),
            date=today_str,
            updated_at=now_dt.isoformat(),
            is_emergency=is_emergency,
            emergency_message=emergency_message,
            data_source="direct_scrape",
            stale=False,
            groups=groups,
        )

    async def _fetch_tier2_mirror(
        self,
        region: Union[DSORegion, str],
        target_date: Optional[str] = None,
    ) -> RegionalScheduleResponse:
        """Tier 2: Community GitHub raw mirror via httpx (timeout 4.0s)."""
        reg_str = self._normalize_region_str(region)
        try:
            reg_enum = DSORegion(reg_str)
        except Exception:
            reg_enum = DSORegion.KYIV
        urls = [
            f"https://raw.githubusercontent.com/Yaneia/telegram_bot_dtek/main/schedules/{reg_str}.json",
            f"https://raw.githubusercontent.com/Baskerville42/outage-data-ua/main/data/{reg_str}.json",
        ]

        if not _HTTPX_AVAILABLE or httpx is None:
            raise RuntimeError("httpx is not installed; Tier 2 mirror unavailable")

        async def _fetch_candidate(client: Any, url: str) -> Optional[Dict[str, Any]]:
            resp = await client.get(url)
            resp.raise_for_status()
            candidate = resp.json()
            if isinstance(candidate, dict) and (
                candidate.get("fact") or candidate.get("preset") or candidate.get("groups") or candidate.get("schedule")
            ):
                return candidate
            return None

        def _candidate_freshness(candidate: Dict[str, Any]) -> tuple[int, str, float]:
            dates: List[str] = []
            if isinstance(candidate.get("date"), str):
                dates.append(candidate["date"])
            fact_block = candidate.get("fact") if isinstance(candidate.get("fact"), dict) else {}
            fact_data = fact_block.get("data") if isinstance(fact_block.get("data"), dict) else {}
            for k in fact_data.keys():
                try:
                    dates.append(datetime.fromtimestamp(int(k), tz=KYIV_TZ).strftime("%Y-%m-%d"))
                except (ValueError, TypeError, OSError):
                    continue

            has_target = 1 if (target_date and target_date in dates) else 0
            max_date = max(dates) if dates else ""

            updated_ts = 0.0
            raw_updated = (
                candidate.get("lastUpdated")
                or candidate.get("updated_at")
                or fact_block.get("update")
                or fact_block.get("updateFact")
            )
            if isinstance(raw_updated, str) and raw_updated.strip():
                val = raw_updated.strip()
                try:
                    updated_ts = datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    try:
                        updated_ts = datetime.strptime(val, "%d.%m.%Y %H:%M").replace(tzinfo=KYIV_TZ).timestamp()
                    except ValueError:
                        updated_ts = 0.0

            return (has_target, max_date, updated_ts)

        data = None
        best_rank: Optional[tuple[int, str, float]] = None
        last_exc: Optional[Exception] = None
        async with httpx.AsyncClient(timeout=4.0) as client:
            results = await asyncio.gather(
                *(_fetch_candidate(client, url) for url in urls),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    last_exc = result
                    continue
                if result is None:
                    continue
                rank = _candidate_freshness(result)
                if best_rank is None or rank > best_rank:
                    best_rank = rank
                    data = result

        if data is None:
            raise last_exc or RuntimeError(f"All Tier 2 mirrors failed for {reg_str}")

        if isinstance(data, dict) and "groups" in data:
            data["region_id"] = reg_str
            data["region_name"] = REGION_NAMES.get(reg_enum, reg_str)
            data["data_source"] = "github_mirror"
            data["stale"] = False
            return RegionalScheduleResponse(**data)

        # Handle Baskerville42 schedule dictionary (either `schedule` or `fact.data.<ts>` / `preset.data`)
        now_dt = datetime.now(KYIV_TZ)
        today_str = now_dt.strftime("%Y-%m-%d")
        desired_date = target_date or today_str
        groups: Dict[str, SubgroupSchedule] = {}
        available_dates: List[str] = []

        sched_obj: Dict[str, Any] = {}
        if isinstance(data, dict):
            if isinstance(data.get("schedule"), dict) and data["schedule"]:
                sched_obj = data["schedule"]
            else:
                fact_block = data.get("fact") if isinstance(data.get("fact"), dict) else {}
                fact_data = fact_block.get("data") if isinstance(fact_block.get("data"), dict) else {}
                if fact_data:
                    ts_to_date: Dict[str, str] = {}
                    for k in fact_data.keys():
                        try:
                            d_str = datetime.fromtimestamp(int(k), tz=KYIV_TZ).strftime("%Y-%m-%d")
                            ts_to_date[k] = d_str
                            if d_str not in available_dates:
                                available_dates.append(d_str)
                        except (ValueError, TypeError, OSError):
                            continue

                    day_key = None
                    for k, d_str in ts_to_date.items():
                        if d_str == desired_date:
                            day_key = k
                            break
                    if day_key is None:
                        today_ts = str(fact_block.get("today", ""))
                        day_key = today_ts if today_ts in fact_data else next(iter(fact_data.keys()))

                    if isinstance(fact_data.get(day_key), dict):
                        sched_obj = fact_data[day_key]
                        today_str = ts_to_date.get(day_key, today_str)
                elif isinstance(data.get("preset"), dict) and isinstance(data["preset"].get("data"), dict):
                    preset_data = data["preset"]["data"]
                    first_preset = next(iter(preset_data.values()), None)
                    if isinstance(first_preset, dict):
                        sched_obj = first_preset

        for sg_key, hours_dict in sched_obj.items():
            match = re.search(r"(?<!\d)(60|[1-5][0-9]|[1-9])\.([1-2])(?!\d)", str(sg_key))
            if match:
                gid = int(match.group(1))
                sgid = f"{match.group(1)}.{match.group(2)}"
            else:
                gid = 1
                sgid = "1.1"
            slots = Normalizer.normalize(hours_dict, is_emergency=False)
            groups[f"GPV{sgid}"] = SubgroupSchedule(group_id=gid, subgroup_id=sgid, slots=slots)

        fact_update = None
        if isinstance(data, dict) and isinstance(data.get("fact"), dict):
            fact_update = data["fact"].get("update") or data["fact"].get("updateFact")

        is_emergency = bool(data.get("is_emergency", False)) if isinstance(data, dict) else False
        emergency_message = data.get("emergency_message") if isinstance(data, dict) else None
        if not is_emergency and isinstance(data, dict):
            attention = data.get("attention")
            att_text = attention.get("text") if isinstance(attention, dict) else (attention if isinstance(attention, str) else None)
            if isinstance(att_text, str) and att_text.strip():
                low = att_text.lower()
                if (
                    any(kw in low for kw in ("екстрені", "аварійні", "аварію"))
                    and not any(neg in low for neg in ("відновлено", "не діють", "скасовано"))
                ):
                    is_emergency = True
                    emergency_message = emergency_message or att_text.strip()

        return RegionalScheduleResponse(
            region_id=reg_str,
            region_name=REGION_NAMES.get(reg_enum, reg_str),
            date=data.get("date", today_str) if isinstance(data, dict) else today_str,
            updated_at=(
                fact_update
                or (data.get("updated_at") or data.get("lastUpdated") if isinstance(data, dict) else None)
                or now_dt.isoformat()
            ),
            is_emergency=is_emergency,
            emergency_message=emergency_message,
            data_source="github_mirror",
            stale=False,
            available_dates=available_dates,
            groups=groups,
        )

    async def _fetch_tier3_yasno(
        self,
        region: Union[DSORegion, str],
        target_date: Optional[str] = None,
    ) -> RegionalScheduleResponse:
        """Tier 3: Official YASNO planned-outages API via httpx (timeout 4.0s). Kyiv and Dnipro only."""
        reg_str = self._normalize_region_str(region)
        yasno_endpoints = {
            "kyiv": "https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/25/dsos/902/planned-outages",
            "dnipro": "https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/3/dsos/301/planned-outages",
        }
        url = yasno_endpoints.get(reg_str)
        if url is None:
            raise ValueError(f"Tier 3 YASNO API is not available for region {reg_str}")

        try:
            reg_enum = DSORegion(reg_str)
        except Exception:
            reg_enum = DSORegion.KYIV

        if not _HTTPX_AVAILABLE or httpx is None:
            raise RuntimeError("httpx is not installed; Tier 3 YASNO API unavailable")

        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(url, headers={"Accept": "application/json"})
            resp.raise_for_status()
            data = resp.json()

        if not isinstance(data, dict) or not data:
            raise ValueError(f"Tier 3 YASNO returned empty/invalid payload for {reg_str}")

        if "groups" in data:
            data["region_id"] = reg_str
            data["region_name"] = REGION_NAMES.get(reg_enum, reg_str)
            data["data_source"] = "yasno_api"
            data["stale"] = False
            return RegionalScheduleResponse(**data)

        now_dt = datetime.now(KYIV_TZ)
        today_str = now_dt.strftime("%Y-%m-%d")
        desired_date = target_date or today_str

        # Collect available ScheduleApplies dates and detect EmergencyShutdowns across groups
        available_dates: List[str] = []
        latest_updated: Optional[str] = None
        is_emergency = False
        emergency_message: Optional[str] = None
        for info in data.values():
            if not isinstance(info, dict):
                continue
            upd = info.get("updatedOn")
            if isinstance(upd, str) and (latest_updated is None or upd > latest_updated):
                latest_updated = upd
            today_obj = info.get("today")
            if isinstance(today_obj, dict) and today_obj.get("status") == "EmergencyShutdowns":
                is_emergency = True
                emergency_message = "Екстрені відключення. Плановий графік не діє."
            for day_key in ("today", "tomorrow"):
                day_obj = info.get(day_key)
                if (
                    isinstance(day_obj, dict)
                    and day_obj.get("status") == "ScheduleApplies"
                    and isinstance(day_obj.get("date"), str)
                    and isinstance(day_obj.get("slots"), list)
                ):
                    d_str = day_obj["date"][:10]
                    if d_str not in available_dates:
                        available_dates.append(d_str)

        available_dates.sort()
        if not available_dates:
            if is_emergency:
                em_groups: Dict[str, SubgroupSchedule] = {}
                em_intervals = [
                    TimelineInterval(
                        slot_index=idx,
                        start_time=Normalizer.format_interval_times(idx)[0],
                        end_time=Normalizer.format_interval_times(idx)[1],
                        status=IntervalStatus.EMERGENCY,
                    )
                    for idx in range(48)
                ]
                for group_key in data.keys():
                    match = re.search(r"(?<!\d)(60|[1-5][0-9]|[1-9])\.([1-2])(?!\d)", str(group_key))
                    if not match:
                        continue
                    gid = int(match.group(1))
                    sgid = f"{match.group(1)}.{match.group(2)}"
                    em_groups[f"GPV{sgid}"] = SubgroupSchedule(
                        group_id=gid,
                        subgroup_id=sgid,
                        slots=list(em_intervals),
                    )
                if em_groups:
                    return RegionalScheduleResponse(
                        region_id=reg_str,
                        region_name=REGION_NAMES.get(reg_enum, reg_str),
                        date=today_str,
                        updated_at=latest_updated or now_dt.isoformat(),
                        is_emergency=True,
                        emergency_message=emergency_message,
                        data_source="yasno_api",
                        stale=False,
                        available_dates=[today_str],
                        groups=em_groups,
                    )
            raise ValueError(f"Tier 3 YASNO has no ScheduleApplies dates for {reg_str}")

        selected_date = desired_date if desired_date in available_dates else (
            today_str if today_str in available_dates else available_dates[0]
        )

        groups: Dict[str, SubgroupSchedule] = {}
        for group_key, info in data.items():
            if not isinstance(info, dict):
                continue
            match = re.search(r"(?<!\d)(60|[1-5][0-9]|[1-9])\.([1-2])(?!\d)", str(group_key))
            if not match:
                continue
            gid = int(match.group(1))
            sgid = f"{match.group(1)}.{match.group(2)}"

            day_slots_raw: Optional[List[Dict[str, Any]]] = None
            for day_key in ("today", "tomorrow"):
                day_obj = info.get(day_key)
                if (
                    isinstance(day_obj, dict)
                    and day_obj.get("status") == "ScheduleApplies"
                    and isinstance(day_obj.get("date"), str)
                    and day_obj["date"][:10] == selected_date
                    and isinstance(day_obj.get("slots"), list)
                ):
                    day_slots_raw = day_obj["slots"]
                    break

            if day_slots_raw is None:
                continue

            statuses: List[IntervalStatus] = [IntervalStatus.ON] * 48
            for slot in day_slots_raw:
                if not isinstance(slot, dict):
                    continue
                s_type = slot.get("type")
                if s_type == "Definite":
                    st_enum = IntervalStatus.OFF
                elif s_type == "NotPlanned":
                    st_enum = IntervalStatus.ON
                else:
                    st_enum = IntervalStatus.MAYBE
                try:
                    start_idx = max(0, int(slot.get("start", 0)) // 30)
                    end_idx = min(48, (int(slot.get("end", 0)) + 29) // 30)
                except (TypeError, ValueError):
                    continue
                for idx in range(start_idx, end_idx):
                    statuses[idx] = st_enum

            intervals: List[TimelineInterval] = []
            for idx, st_enum in enumerate(statuses):
                st, et = Normalizer.format_interval_times(idx)
                intervals.append(
                    TimelineInterval(
                        slot_index=idx,
                        start_time=st,
                        end_time=et,
                        status=st_enum,
                    )
                )

            groups[f"GPV{sgid}"] = SubgroupSchedule(
                group_id=gid,
                subgroup_id=sgid,
                slots=intervals,
            )

        if not groups:
            raise ValueError(f"Tier 3 YASNO produced no group schedules for {reg_str} on {selected_date}")

        return RegionalScheduleResponse(
            region_id=reg_str,
            region_name=REGION_NAMES.get(reg_enum, reg_str),
            date=selected_date,
            updated_at=latest_updated or now_dt.isoformat(),
            is_emergency=is_emergency,
            emergency_message=emergency_message,
            data_source="yasno_api",
            stale=False,
            available_dates=available_dates,
            groups=groups,
        )

    async def _fetch_tier4_cache(self, region: Union[DSORegion, str]) -> Optional[RegionalScheduleResponse]:
        """Tier 4: SQLite schedule cache with <= 48h validity window."""
        if self.cache_repo is None:
            return None

        reg_str = self._normalize_region_str(region)
        try:
            record = await self.cache_repo.get_cache(reg_str)
        except Exception as exc:
            logger.warning("Tier 4: Failed to query cache for %s: %s", reg_str, exc)
            return None

        if record is None or not record.updated_at:
            return None

        if not self._is_cache_valid(record.updated_at):
            logger.info("Tier 4: Cache for %s is older than 48 hours; expired", reg_str)
            return None

        try:
            cached_data = json.loads(record.payload_json)
            cached_data["data_source"] = "cache"
            cached_data["stale"] = True
            return RegionalScheduleResponse(**cached_data)
        except Exception as exc:
            logger.warning("Tier 4: Failed to deserialize cached JSON for %s: %s", reg_str, exc)
            return None

    async def _fetch_tier5_mock(self, region: Union[DSORegion, str]) -> RegionalScheduleResponse:
        """Tier 5: Deterministic mock fixtures guaranteeing zero-crash operation."""
        reg_str = self._normalize_region_str(region)
        fixture_filename = f"mock_{reg_str.replace('-', '_')}.json"
        fixture_path = self.fixtures_dir / fixture_filename

        data: Optional[Dict[str, Any]] = None
        if fixture_path.exists():
            try:
                with open(fixture_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                logger.warning("Tier 5: Failed to read %s: %s", fixture_path, exc)

        if data is None:
            try:
                from tests.conftest import ALL_MOCKS_RAW
                if reg_str in ALL_MOCKS_RAW:
                    data = dict(ALL_MOCKS_RAW[reg_str])
            except Exception:
                pass

        if data is None:
            try:
                reg_enum = DSORegion(reg_str)
            except Exception:
                reg_enum = DSORegion.KYIV
            now_dt = datetime.now(KYIV_TZ)
            slots = Normalizer.normalize({})
            groups = {"GPV1.1": SubgroupSchedule(group_id=1, subgroup_id="1.1", slots=slots)}
            data = {
                "region_id": reg_str,
                "region_name": REGION_NAMES.get(reg_enum, reg_str),
                "date": now_dt.strftime("%Y-%m-%d"),
                "updated_at": now_dt.isoformat(),
                "is_emergency": False,
                "emergency_message": None,
                "data_source": "mock",
                "stale": True,
                "groups": groups,
            }

        data["data_source"] = "mock"
        data["stale"] = True
        return RegionalScheduleResponse(**data)

    async def _save_to_cache(
        self,
        region_str: str,
        resp: Union[RegionalScheduleResponse, Dict[str, Any]],
    ) -> None:
        """Calculate SHA-256 payload hash and update SQLite schedule_cache table."""
        if self.cache_repo is None:
            return

        try:
            if hasattr(resp, "model_dump_json"):
                payload_json = resp.model_dump_json()
                schedule_date = getattr(resp, "date", datetime.now().strftime("%Y-%m-%d"))
                is_emergency = getattr(resp, "is_emergency", False)
                emergency_message = getattr(resp, "emergency_message", None)
                data_source = getattr(resp, "data_source", "direct_scrape")
            elif isinstance(resp, dict):
                payload_json = json.dumps(resp)
                schedule_date = resp.get("date", datetime.now().strftime("%Y-%m-%d"))
                is_emergency = resp.get("is_emergency", False)
                emergency_message = resp.get("emergency_message", None)
                data_source = resp.get("data_source", "direct_scrape")
            else:
                return

            payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            await self.cache_repo.set_cache(
                region_code=region_str,
                schedule_date=schedule_date,
                payload_json=payload_json,
                payload_hash=payload_hash,
                is_emergency=is_emergency,
                emergency_message=emergency_message,
                data_source=data_source,
            )
        except Exception as exc:
            logger.warning("Failed to save schedule to cache for %s: %s", region_str, exc)

    REGION_PIPELINES: Dict[str, List[str]] = {
        "kyiv": ["tier3", "tier1", "tier2", "tier4", "tier5"],
        "dnipro": ["tier3", "tier1", "tier2", "tier4", "tier5"],
        "kyiv-region": ["tier1", "tier2", "tier4", "tier5"],
        "odesa": ["tier1", "tier2", "tier4", "tier5"],
    }

    @staticmethod
    def _resp_date(resp: Any) -> str:
        val = getattr(resp, "date", None)
        if val is None and isinstance(resp, dict):
            val = resp.get("date")
        return str(val or "")

    async def get_schedule(
        self,
        region: Union[DSORegion, str],
        group: Optional[str] = None,
        target_date: Optional[str] = None,
    ) -> Union[RegionalScheduleResponse, DailySchedule, Dict[str, Any]]:
        """
        Execute per-region resilient retrieval cascade.
        - kyiv / dnipro:   Tier 3 (YASNO API) -> Tier 1 (Direct) -> Tier 2 (GitHub mirrors) -> Tier 4 (Cache) -> Tier 5 (Mock)
        - kyiv-region / odesa: Tier 1 (Direct) -> Tier 2 (GitHub mirrors) -> Tier 4 (Cache) -> Tier 5 (Mock)
        Stops immediately once a tier returns a fresh schedule matching target_date (or today in Europe/Kyiv).
        If a network tier returns a stale date, keeps the freshest stale result and continues to the next network tier.
        """
        reg_str = self._normalize_region_str(region)
        pipeline = self.REGION_PIPELINES.get(reg_str, ["tier1", "tier2", "tier4", "tier5"])
        desired_date = target_date or datetime.now(KYIV_TZ).strftime("%Y-%m-%d")

        resp: Optional[Union[RegionalScheduleResponse, Dict[str, Any]]] = None
        best_stale: Optional[Union[RegionalScheduleResponse, Dict[str, Any]]] = None

        def _record_candidate(candidate: Union[RegionalScheduleResponse, Dict[str, Any]]) -> bool:
            nonlocal best_stale
            cand_date = self._resp_date(candidate)
            if cand_date == desired_date:
                return True
            if best_stale is None or cand_date > self._resp_date(best_stale):
                best_stale = candidate
            return False

        for step in pipeline:
            if step == "tier1":
                if self.enable_direct_scrape and not self.circuit_breaker.is_open():
                    try:
                        logger.info("Attempting Tier 1 (Direct TLS scrape) for %s", reg_str)
                        candidate = await self._fetch_tier1_direct(reg_str)
                        if _record_candidate(candidate):
                            resp = candidate
                            if target_date is None:
                                await self._save_to_cache(reg_str, resp)
                            break
                        logger.info(
                            "Tier 1 returned stale schedule (%s < %s) for %s; continuing pipeline",
                            self._resp_date(candidate),
                            desired_date,
                            reg_str,
                        )
                    except Exception as e:
                        logger.warning("Tier 1 failed for %s: %s", reg_str, e)
                else:
                    logger.info("CircuitBreaker is OPEN; bypassing Tier 1 for %s", reg_str)

            elif step == "tier2":
                try:
                    logger.info("Attempting Tier 2 (GitHub mirror) for %s", reg_str)
                    if target_date is not None:
                        candidate = await self._fetch_tier2_mirror(reg_str, target_date=target_date)
                    else:
                        candidate = await self._fetch_tier2_mirror(reg_str)
                    if _record_candidate(candidate):
                        resp = candidate
                        if target_date is None:
                            await self._save_to_cache(reg_str, resp)
                        break
                    logger.info(
                        "Tier 2 returned stale schedule (%s < %s) for %s; continuing pipeline",
                        self._resp_date(candidate),
                        desired_date,
                        reg_str,
                    )
                except Exception as e:
                    logger.warning("Tier 2 failed for %s: %s", reg_str, e)

            elif step == "tier3":
                try:
                    logger.info("Attempting Tier 3 (YASNO retail API) for %s", reg_str)
                    if target_date is not None:
                        candidate = await self._fetch_tier3_yasno(reg_str, target_date=target_date)
                    else:
                        candidate = await self._fetch_tier3_yasno(reg_str)
                    if _record_candidate(candidate):
                        resp = candidate
                        if target_date is None:
                            await self._save_to_cache(reg_str, resp)
                        break
                    logger.info(
                        "Tier 3 returned stale schedule (%s < %s) for %s; continuing pipeline",
                        self._resp_date(candidate),
                        desired_date,
                        reg_str,
                    )
                except Exception as e:
                    logger.warning("Tier 3 failed for %s: %s", reg_str, e)

            elif step == "tier4":
                if best_stale is not None:
                    resp = best_stale
                    if target_date is None:
                        await self._save_to_cache(reg_str, resp)
                    break
                try:
                    logger.info("Attempting Tier 4 (SQLite Cache) for %s", reg_str)
                    resp = await self._fetch_tier4_cache(reg_str)
                    if resp is not None:
                        break
                except Exception as e:
                    logger.warning("Tier 4 failed for %s: %s", reg_str, e)

            elif step == "tier5":
                if best_stale is not None:
                    resp = best_stale
                    if target_date is None:
                        await self._save_to_cache(reg_str, resp)
                    break
                logger.info("Falling back to Tier 5 (Deterministic Mock Fixture) for %s", reg_str)
                resp = await self._fetch_tier5_mock(reg_str)
                break

        if resp is None and best_stale is not None:
            resp = best_stale

        # If a specific group was requested, extract and return DailySchedule
        if group is not None:
            return self._extract_group_schedule(reg_str, resp, group)

        return resp

    def _extract_group_schedule(
        self,
        region_str: str,
        resp: Union[RegionalScheduleResponse, Dict[str, Any]],
        group: str,
    ) -> DailySchedule:
        """Extract a single SubgroupSchedule and wrap into DailySchedule."""
        groups: Dict[str, Any] = getattr(resp, "groups", None) or (
            resp.get("groups", {}) if isinstance(resp, dict) else {}
        )

        target_sg: Optional[Any] = None
        for candidate in (group, f"GPV{group}", group.replace("GPV", "")):
            if candidate in groups:
                target_sg = groups[candidate]
                break

        if target_sg is None:
            for k, v in groups.items():
                sgid = getattr(v, "subgroup_id", None) or (
                    v.get("subgroup_id") if isinstance(v, dict) else None
                )
                if sgid in (group, group.replace("GPV", "")):
                    target_sg = v
                    break

        if target_sg is None and groups:
            target_sg = next(iter(groups.values()))

        raw_slots = getattr(target_sg, "slots", None) or (
            target_sg.get("slots", []) if isinstance(target_sg, dict) else []
        )

        intervals: List[TimelineInterval] = []
        for slot in raw_slots:
            if isinstance(slot, TimelineInterval):
                intervals.append(slot)
            elif isinstance(slot, dict):
                intervals.append(
                    TimelineInterval(
                        slot_index=slot["slot_index"],
                        start_time=slot["start_time"],
                        end_time=slot["end_time"],
                        status=IntervalStatus(slot["status"]),
                    )
                )
            elif isinstance(slot, IntervalStatus):
                idx = len(intervals)
                st, et = Normalizer.format_interval_times(idx)
                intervals.append(
                    TimelineInterval(
                        slot_index=idx,
                        start_time=st,
                        end_time=et,
                        status=slot,
                    )
                )

        if len(intervals) < 48:
            for i in range(len(intervals), 48):
                st, et = Normalizer.format_interval_times(i)
                intervals.append(
                    TimelineInterval(
                        slot_index=i,
                        start_time=st,
                        end_time=et,
                        status=IntervalStatus.MAYBE,
                    )
                )
        elif len(intervals) > 48:
            intervals = intervals[:48]

        data_source = getattr(resp, "data_source", None) or (
            resp.get("data_source", "mock") if isinstance(resp, dict) else "mock"
        )
        is_stale = getattr(resp, "stale", None) or (
            resp.get("stale", False) if isinstance(resp, dict) else False
        )
        sched_date = getattr(resp, "date", None) or (
            resp.get("date") if isinstance(resp, dict) else None
        )
        updated_at = getattr(resp, "updated_at", None) or (
            resp.get("updated_at") if isinstance(resp, dict) else None
        )
        available_dates = getattr(resp, "available_dates", None) or (
            resp.get("available_dates", []) if isinstance(resp, dict) else []
        )

        h = hashlib.sha256("".join(s.status.value for s in intervals).encode("utf-8")).hexdigest()

        try:
            reg_enum = DSORegion(region_str)
        except Exception:
            reg_enum = DSORegion.KYIV

        daily = DailySchedule(
            region=reg_enum,
            group=group,
            date=sched_date,
            intervals=intervals,
            tier_used=str(data_source),
            is_stale=bool(is_stale),
            schedule_hash=h,
            hash=h,
            updated_at=str(updated_at) if updated_at else None,
            available_dates=list(available_dates) if available_dates else [],
        )
        daily.data_source = str(data_source)
        daily.stale = bool(is_stale)
        return daily

    async def lookup_group_by_address(
        self,
        region: Union[DSORegion, str],
        city: str,
        street: str,
        building: str,
    ) -> Optional[str]:
        """
        WordPress AJAX Address Lookup Protocol.
        Resolves street and building to DTEK subgroup (e.g. 'GPV1.1').
        """
        reg_str = self._normalize_region_str(region)
        base_url_map = {
            "kyiv": "https://www.dtek-kem.com.ua/ua/ajax",
            "kyiv-region": "https://www.dtek-krem.com.ua/ua/ajax",
            "dnipro": "https://www.dtek-dnem.com.ua/ua/ajax",
            "odesa": "https://www.dtek-oem.com.ua/ua/ajax",
        }
        ajax_url = base_url_map.get(reg_str, f"https://www.dtek-{reg_str}.com.ua/ua/ajax")

        data = {
            "method": "getHomeNum",
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
            "data[2][name]": "building",
            "data[2][value]": building,
        }

        if not _HTTPX_AVAILABLE or httpx is None:
            logger.warning("httpx is not installed; address lookup unavailable")
            return None

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(ajax_url, data=data, headers=CHROME_HEADERS)
                resp.raise_for_status()
                res_json = resp.json()

            if not res_json.get("result"):
                return None

            items = res_json.get("data", {})
            for b_num, info in items.items():
                reasons = info.get("sub_type_reason", [])
                if reasons:
                    return reasons[0]
            return None
        except Exception as exc:
            logger.warning("Address lookup failed for %s, %s, %s: %s", city, street, building, exc)
            return None

    # Method alias
    fetch_schedule = get_schedule


# Compatibility aliases
DTEKScraperCascade = ScraperCascade
DTEKScraper = ScraperCascade
ScraperService = ScraperCascade
