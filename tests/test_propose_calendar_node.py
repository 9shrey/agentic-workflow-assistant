"""propose_calendar_node must schedule follow-ups in the future, at the
preferred time, and off weekends when contact memory says so."""

from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.agent import nodes
from app.agent.nodes import _next_follow_up_slot, _parse_clock_time, propose_calendar_node
from app.agent.state import AgentState
from app.schemas.tool_schemas import PendingInvoice

THURSDAY = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
FRIDAY = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
MONDAY_AFTER = date(2026, 12, 21)


class TestParseClockTime:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("10:00 AM", time(10, 0)),
            ("2:30 PM", time(14, 30)),
            ("14:30", time(14, 30)),
            (" 9:15 am ", time(9, 15)),
        ],
    )
    def test_readable_values(self, value: str, expected: time):
        assert _parse_clock_time(value) == expected

    @pytest.mark.parametrize("value", [None, "", "soon", "25:00"])
    def test_unreadable_values_give_none(self, value):
        assert _parse_clock_time(value) is None


class TestNextFollowUpSlot:
    def test_next_day_at_the_given_time_for_thirty_minutes(self):
        start, end = _next_follow_up_slot(THURSDAY, time(10, 0), skip_weekends=False)
        assert start == datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
        assert end - start == timedelta(minutes=30)

    def test_friday_moves_to_monday_when_weekends_are_off(self):
        start, _ = _next_follow_up_slot(FRIDAY, time(10, 0), skip_weekends=True)
        assert start.date() == MONDAY_AFTER

    def test_saturday_moves_to_monday_when_weekends_are_off(self):
        start, _ = _next_follow_up_slot(SATURDAY, time(10, 0), skip_weekends=True)
        assert start.date() == MONDAY_AFTER

    def test_friday_goes_to_saturday_when_weekends_are_allowed(self):
        start, _ = _next_follow_up_slot(FRIDAY, time(10, 0), skip_weekends=False)
        assert start.date() == date(2026, 12, 19)

    def test_now_in_another_timezone_is_converted_to_utc_first(self):
        # 23:30 Thursday at UTC-5 is already 04:30 Friday in UTC.
        now = datetime(2026, 12, 17, 23, 30, tzinfo=timezone(timedelta(hours=-5)))
        start, _ = _next_follow_up_slot(now, time(10, 0), skip_weekends=False)
        assert start.date() == date(2026, 12, 19)


def _invoice(urgency: str = "high") -> PendingInvoice:
    return PendingInvoice(
        vendor="Test Vendor",
        vendor_email="ap@example.com",
        amount="$900",
        invoice_number="INV-9",
        thread_id="thread-9",
        urgency=urgency,
    )


def _parse_start(event) -> datetime:
    return datetime.strptime(event.start_time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class TestProposeCalendarNode:
    @pytest.fixture
    def memory(self, monkeypatch) -> dict:
        """Contact memory as a plain dict, so these tests never touch the DB."""
        saved: dict = {}
        monkeypatch.setattr(nodes, "read_contact_memory", lambda key, db: saved.get(key))
        return saved

    def _events(self, *invoices: PendingInvoice):
        state = AgentState(workflow_id="wf-calendar-test", pending_invoices=list(invoices))
        return propose_calendar_node(state, db=None)["proposed_calendar_events"]

    def test_follow_up_is_scheduled_in_the_future(self, memory: dict):
        [event] = self._events(_invoice())
        assert _parse_start(event) > datetime.now(timezone.utc)

    def test_saved_follow_up_time_is_used(self, memory: dict):
        memory["preference:followup_time"] = {"value": "2:30 PM"}
        [event] = self._events(_invoice())
        assert _parse_start(event).time() == time(14, 30)

    def test_unreadable_follow_up_time_falls_back_to_ten_am(self, memory: dict):
        memory["preference:followup_time"] = {"value": "after lunch"}
        [event] = self._events(_invoice())
        assert _parse_start(event).time() == time(10, 0)

    def test_weekend_policy_keeps_follow_ups_on_weekdays(self, memory: dict):
        memory["preference:weekend_policy"] = {"value": "do_not_follow_up"}
        [event] = self._events(_invoice())
        assert _parse_start(event).weekday() < 5

    def test_only_high_urgency_invoices_get_a_follow_up(self, memory: dict):
        assert self._events(_invoice(urgency="medium")) == []
