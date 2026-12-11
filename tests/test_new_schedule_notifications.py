"""Tests for new schedule appearance notifications and cache isolation."""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from bot.database.connection import DatabaseConnectionManager
from bot.database.repository import DatabaseRepository
from bot.database.schema import init_db
from bot.models.enums import DSORegion, IntervalStatus
from bot.models.schedule import RegionalScheduleResponse, SubgroupSchedule, TimelineInterval
from bot.services.notifier import NotifierService, format_new_schedule_message
from bot.services.scraper import ScraperCascade

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def _make_slots(off_indices: Optional[List[int]] = None) -> List[TimelineInterval]:
    off_set = set(off_indices or [])
    slots: List[TimelineInterval] = []
    for i in range(48):
        sh, sm = divmod(i * 30, 60)
        eh, em = divmod((i + 1) * 30, 60)
        end_str = "24:00" if eh == 24 else f"{eh:02d}:{em:02d}"
        slots.append(
            TimelineInterval(
                slot_index=i,
                start_time=f"{sh:02d}:{sm:02d}",
                end_time=end_str,
                status=IntervalStatus.OFF if i in off_set else IntervalStatus.ON,
            )
        )
    return slots


def _make_regional_response(
    region: str,
    date_str: str,
    available_dates: Optional[List[str]] = None,
    off_indices: Optional[List[int]] = None,
    data_source: str = "github_mirror",
    stale: bool = False,
) -> RegionalScheduleResponse:
    return RegionalScheduleResponse(
        region_id=region,
        region_name=region,
        date=date_str,
        updated_at=f"{date_str}T12:00:00+02:00",
        is_emergency=False,
        emergency_message=None,
        data_source=data_source,
        stale=stale,
        available_dates=available_dates if available_dates is not None else [date_str],
        groups={
            "GPV1.1": SubgroupSchedule(
                group_id=1,
                subgroup_id="1.1",
                slots=_make_slots(off_indices),
            )
        },
    )


class _DummyBot:
    def __init__(self) -> None:
        self.sent_messages: List[Dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})


class _MockScraper:
    def __init__(self) -> None:
        self.schedules: Dict[tuple, RegionalScheduleResponse] = {}

    def set_schedule(
        self,
        region: str,
        resp: RegionalScheduleResponse,
        target_date: Optional[str] = None,
    ) -> None:
        self.schedules[(region, target_date)] = resp

    async def get_schedule(
        self,
        region: str,
        group: Optional[str] = None,
        target_date: Optional[str] = None,
    ) -> Optional[RegionalScheduleResponse]:
        return self.schedules.get((region, target_date))


class TestNewScheduleNotifications(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="test_new_sched_", suffix=".db")
        os.close(fd)
        self.cm = DatabaseConnectionManager(self.db_path)
        self.repo = DatabaseRepository(self.cm)

        async def _setup_db() -> None:
            async with self.cm.get_connection() as conn:
                await init_db(conn)
            await self.repo.users.upsert_user(user_id=101, chat_id=101, first_name="Alice")
            await self.repo.slots.upsert_slot(
                user_id=101,
                slot_number=1,
                alias="Дім",
                region_code=DSORegion.KYIV,
                group_id=1,
                subgroup_id="1.1",
            )
            await self.repo.settings.upsert_settings(
                user_id=101,
                notify_schedule_change=True,
                silent_hours_start=23,
                silent_hours_end=7,
            )

        asyncio.run(_setup_db())

    def tearDown(self) -> None:
        for p in [self.db_path, f"{self.db_path}-wal", f"{self.db_path}-shm"]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def test_format_new_schedule_message(self) -> None:
        msg_tmw = format_new_schedule_message(
            subgroup_id="1.1",
            schedule_date="2026-12-11",
            is_tomorrow=True,
            alias="Дім",
            outage_hours=4.0,
        )
        self.assertIn("на завтра (2026-12-11)", msg_tmw)
        self.assertIn("[Дім: Черга 1.1]", msg_tmw)
        self.assertIn("4 год", msg_tmw)

        msg_zero = format_new_schedule_message(
            subgroup_id="2.1",
            schedule_date="2026-12-11",
            is_tomorrow=False,
            outage_hours=0.0,
        )
        self.assertIn("на 2026-12-11", msg_zero)
        self.assertIn("Відключень не заплановано", msg_zero)

    def test_tomorrow_schedule_appearance_notifies_once_and_not_repeated_at_midnight(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            today = "2026-12-10"
            tomorrow = "2026-12-11"
            now_day = datetime(2026, 12, 10, 14, 0, tzinfo=KYIV_TZ)

            # 1. Initial poll: only today is available -> seeds cache silently
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", today, available_dates=[today], off_indices=[2, 3]),
            )
            sent1 = await notifier.check_schedule_diffs(now_day)
            self.assertEqual(sent1, 0)
            self.assertEqual(len(bot.sent_messages), 0)

            # 2. Later in the day: tomorrow's schedule appears in available_dates
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", today, available_dates=[today, tomorrow], off_indices=[2, 3]),
            )
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[today, tomorrow], off_indices=[10, 11, 12, 13]),
                target_date=tomorrow,
            )
            sent2 = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 18, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent2, 1)
            self.assertEqual(len(bot.sent_messages), 1)
            self.assertIn("на завтра (2026-12-11)", bot.sent_messages[0]["text"])
            self.assertIn("2 год", bot.sent_messages[0]["text"])

            # 3. Subsequent poll with same tomorrow schedule -> no duplicate
            sent3 = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 18, 10, tzinfo=KYIV_TZ))
            self.assertEqual(sent3, 0)

            # 4. Next morning (2026-12-11 becomes today): already notified for 2026-12-11 -> no duplicate
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[tomorrow], off_indices=[10, 11, 12, 13]),
            )
            sent4 = await notifier.check_schedule_diffs(datetime(2026, 12, 11, 8, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent4, 0)

        asyncio.run(_run())

    def test_new_calendar_day_schedule_notifies_when_not_previously_notified(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            day1 = "2026-12-10"
            day2 = "2026-12-11"

            scraper.set_schedule("kyiv", _make_regional_response("kyiv", day1, available_dates=[day1]))
            await notifier.check_schedule_diffs(datetime(2026, 12, 10, 12, 0, tzinfo=KYIV_TZ))
            self.assertEqual(len(bot.sent_messages), 0)

            # Day 2 appears directly as today's schedule without having been published as tomorrow
            scraper.set_schedule("kyiv", _make_regional_response("kyiv", day2, available_dates=[day2], off_indices=[4, 5]))
            sent = await notifier.check_schedule_diffs(datetime(2026, 12, 11, 8, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent, 1)
            self.assertIn("на 2026-12-11", bot.sent_messages[0]["text"])
            self.assertNotIn("на завтра", bot.sent_messages[0]["text"])

        asyncio.run(_run())

    def test_respects_notify_schedule_change_false_and_silent_hours(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            today = "2026-12-10"
            tomorrow = "2026-12-11"
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", today, available_dates=[today, tomorrow]),
            )
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[today, tomorrow]),
                target_date=tomorrow,
            )

            # During silent hours (23:30) -> suppressed
            sent_silent = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 23, 30, tzinfo=KYIV_TZ))
            self.assertEqual(sent_silent, 0)

            # Reset tomorrow cache and disable notify_schedule_change
            await self.repo.settings.update_settings(101, notify_schedule_change=False)
            async with self.cm.get_connection() as conn:
                await conn.execute("DELETE FROM schedule_cache WHERE region_code = 'notif:kyiv:tomorrow';")
                await conn.commit()

            sent_disabled = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 18, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent_disabled, 0)

        asyncio.run(_run())

    def test_mock_and_stale_schedules_do_not_notify(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            today = "2026-12-10"
            tomorrow = "2026-12-11"
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", today, available_dates=[today, tomorrow], data_source="mock", stale=True),
            )
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[today, tomorrow], data_source="mock", stale=True),
                target_date=tomorrow,
            )
            sent = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 18, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent, 0)

        asyncio.run(_run())

    def test_scraper_target_date_does_not_overwrite_today_cache(self) -> None:
        async def _run() -> None:
            cascade = ScraperCascade(db_conn=self.cm, enable_direct_scrape=True)
            today_resp = _make_regional_response("kyiv", "2026-12-10", available_dates=["2026-12-10", "2026-12-11"])
            tmw_resp = _make_regional_response("kyiv", "2026-12-11", available_dates=["2026-12-10", "2026-12-11"])

            async def _mock_tier1(reg: str) -> RegionalScheduleResponse:
                return today_resp

            async def _mock_tier2(reg: str, target_date: Optional[str] = None) -> RegionalScheduleResponse:
                return tmw_resp if target_date == "2026-12-11" else today_resp

            cascade._fetch_tier1_direct = _mock_tier1  # type: ignore[method-assign]
            cascade._fetch_tier2_mirror = _mock_tier2  # type: ignore[method-assign]

            # Fetch today -> saves 2026-12-10 to schedule_cache["kyiv"]
            await cascade.get_schedule("kyiv")
            cached = await self.repo.cache.get_cache("kyiv")
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual(cached.schedule_date, "2026-12-10")

            # Fetch tomorrow via Tier 2 (force Tier 1 to fail or bypass)
            cascade.enable_direct_scrape = False
            await cascade.get_schedule("kyiv", target_date="2026-12-11")
            cached_after = await self.repo.cache.get_cache("kyiv")
            self.assertIsNotNone(cached_after)
            assert cached_after is not None
            self.assertEqual(cached_after.schedule_date, "2026-12-10")

        asyncio.run(_run())

    def test_multiple_revisions_starting_at_same_slot_both_notify(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            today = "2026-12-11"
            scraper.set_schedule("kyiv", _make_regional_response("kyiv", today, off_indices=[]))
            await notifier.check_schedule_diffs(datetime(2026, 12, 11, 9, 0, tzinfo=KYIV_TZ))
            self.assertEqual(len(bot.sent_messages), 0)

            # Revision 1: 14:00-15:00 (slots 28, 29) turned OFF
            scraper.set_schedule("kyiv", _make_regional_response("kyiv", today, off_indices=[28, 29]))
            sent1 = await notifier.check_schedule_diffs(datetime(2026, 12, 11, 10, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent1, 1)
            self.assertIn("з 14:00 до 15:00", bot.sent_messages[0]["text"])

            # Revision 2: 14:00-16:00 (slots 28..31) turned OFF -> starts at same slot 28!
            scraper.set_schedule("kyiv", _make_regional_response("kyiv", today, off_indices=[28, 29, 30, 31]))
            sent2 = await notifier.check_schedule_diffs(datetime(2026, 12, 11, 11, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent2, 1)
            self.assertEqual(len(bot.sent_messages), 2)
            self.assertIn("з 15:00 до 16:00", bot.sent_messages[1]["text"])

        asyncio.run(_run())

    def test_tomorrow_schedule_revision_notifies_with_tomorrow_label(self) -> None:
        async def _run() -> None:
            bot = _DummyBot()
            scraper = _MockScraper()
            notifier = NotifierService(bot=bot, db=self.repo, scraper=scraper)

            today = "2026-12-10"
            tomorrow = "2026-12-11"
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", today, available_dates=[today, tomorrow]),
            )
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[today, tomorrow], off_indices=[10, 11]),
                target_date=tomorrow,
            )
            await notifier.check_schedule_diffs(datetime(2026, 12, 10, 18, 0, tzinfo=KYIV_TZ))
            self.assertEqual(len(bot.sent_messages), 1)

            # Tomorrow's schedule is revised
            scraper.set_schedule(
                "kyiv",
                _make_regional_response("kyiv", tomorrow, available_dates=[today, tomorrow], off_indices=[10, 11, 12, 13]),
                target_date=tomorrow,
            )
            sent = await notifier.check_schedule_diffs(datetime(2026, 12, 10, 19, 0, tzinfo=KYIV_TZ))
            self.assertEqual(sent, 1)
            self.assertEqual(len(bot.sent_messages), 2)
            self.assertIn("на завтра (2026-12-11) змінено", bot.sent_messages[1]["text"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
