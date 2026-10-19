from __future__ import annotations

import pytest

from app.config import Settings
from app.schemas.calendar import CalendarEvent
from app.schemas.calendar_sync import CalendarSyncInput
from app.services.calendar_sync_service import CalendarSyncService
from tests.fakes import FakeCalendarClient, FakeNotionClient


def make_settings(tmp_path, mode: str = "google_authoritative") -> Settings:
    return Settings(
        events_db={
            "database_id": "events-db",
            "title_property": "Name",
            "start_property": "Date",
            "end_property": "Date",
            "notes_property": "Description",
        },
        calendar={"calendar_id": "primary", "timezone": "America/Denver"},
        calendar_sync={
            "state_path": str(tmp_path / "sync-state.json"),
            "mode": mode,
            "calendar_ids": ["primary"],
            "enabled": False,
        },
    )


def test_google_event_creates_notion_page_and_backlink_idempotently(tmp_path):
    settings = make_settings(tmp_path)
    notion = FakeNotionClient()
    calendar = FakeCalendarClient(
        [
            CalendarEvent(
                id="google-1",
                title="Clinic",
                start="2026-08-20T09:00:00-06:00",
                end="2026-08-20T10:00:00-06:00",
                description="Bring notes",
                html_link="https://calendar.google.com/event?eid=google-1",
            )
        ]
    )
    service = CalendarSyncService(calendar, notion, settings)
    request = CalendarSyncInput(start="2026-08-17", end="2026-11-17")

    first = service.sync(request)

    assert first.notion_pages_created == 1
    assert first.google_events_updated == 1
    page = next(iter(notion.pages.values()))
    assert page["properties"]["Event ID"] == "google-1"
    assert page["properties"]["Date"] == {
        "start": "2026-08-20T09:00:00-06:00",
        "end": "2026-08-20T10:00:00-06:00",
    }
    assert page["url"] in calendar.events[0].description
    assert calendar.events[0].metadata["notion_page_id"] == page["id"]

    second = service.sync(request)
    assert second.notion_pages_created == 0
    assert second.notion_pages_updated == 0
    assert second.google_events_updated == 0


def test_all_day_google_end_is_converted_from_exclusive_to_inclusive(tmp_path):
    settings = make_settings(tmp_path)
    notion = FakeNotionClient()
    calendar = FakeCalendarClient(
        [
            CalendarEvent(
                id="all-day-1",
                title="Conference",
                start="2026-08-20",
                end="2026-08-23",
                all_day=True,
            )
        ]
    )

    CalendarSyncService(calendar, notion, settings).sync(
        CalendarSyncInput(start="2026-08-17", end="2026-11-17")
    )

    page = next(iter(notion.pages.values()))
    assert page["properties"]["Date"] == {"start": "2026-08-20", "end": "2026-08-22"}


def test_two_way_mode_pushes_later_notion_edit_to_google(tmp_path):
    settings = make_settings(tmp_path, mode="two_way")
    notion = FakeNotionClient()
    calendar = FakeCalendarClient(
        [
            CalendarEvent(
                id="google-2",
                title="Original title",
                start="2026-08-21T13:00:00-06:00",
                end="2026-08-21T14:00:00-06:00",
            )
        ]
    )
    service = CalendarSyncService(calendar, notion, settings)
    request = CalendarSyncInput(start="2026-08-17", end="2026-11-17", mode="two_way")
    service.sync(request)
    page = next(iter(notion.pages.values()))
    notion.update_page(page["id"], {"Name": "Edited in Notion"})

    result = service.sync(request)

    assert calendar.events[0].title == "Edited in Notion"
    assert any(item.action == "update_google_from_notion" for item in result.items)


def test_two_way_mode_creates_google_event_for_unlinked_notion_page(tmp_path):
    settings = make_settings(tmp_path, mode="two_way")
    notion = FakeNotionClient()
    page = notion.create_page(
        settings.events_db.database_id,
        {
            "Name": "Created in Notion",
            "Date": {"start": "2026-08-24", "end": None},
            "Description": "All-day note",
        },
    )
    calendar = FakeCalendarClient()

    result = CalendarSyncService(calendar, notion, settings).sync(
        CalendarSyncInput(start="2026-08-17", end="2026-11-17", mode="two_way")
    )

    assert result.google_events_created == 1
    assert calendar.events[0].start == "2026-08-24"
    assert calendar.events[0].end == "2026-08-25"
    assert page["url"] in calendar.events[0].description
    assert notion.pages[page["id"]]["properties"]["Event ID"] == calendar.events[0].id


def test_all_calendars_mode_skips_read_only_calendars(tmp_path):
    settings = make_settings(tmp_path)
    settings.calendar_sync.calendar_ids = ["*"]

    class AccessAwareCalendar(FakeCalendarClient):
        def __init__(self):
            super().__init__()
            self.queried: list[str] = []

        def list_calendars(self):
            return [
                {"id": "owned", "name": "Owned", "access_role": "owner"},
                {"id": "shared-write", "name": "Shared write", "access_role": "writer"},
                {"id": "read-only", "name": "Read only", "access_role": "reader"},
                {"id": "free-busy", "name": "Free/busy", "access_role": "freeBusyReader"},
            ]

        def list_events(self, calendar_id, time_min, time_max, calendar_name=None):
            self.queried.append(calendar_id)
            return []

    calendar = AccessAwareCalendar()
    CalendarSyncService(calendar, FakeNotionClient(), settings).sync(
        CalendarSyncInput(start="2026-08-17", end="2026-11-17")
    )

    assert calendar.queried == ["owned", "shared-write"]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "selected,names,expected_id,error",
    [
        ("Work", {"primary": "Personal", "work-id": "Work"}, "work-id", None),
        (None, {"primary": "Personal", "work-id": "Work"}, "primary", None),
        ("Other", {"primary": "Personal", "work-id": "Work"}, None, "does not match"),
        ("Work", {"primary": "Work", "work-id": "Work"}, None, "multiple calendars"),
    ],
)
def test_two_way_routes_new_notion_event_by_calendar_name(tmp_path, dry_run, selected, names, expected_id, error):
    settings = make_settings(tmp_path, mode="two_way")
    notion = FakeNotionClient()
    page = notion.create_page(
        settings.events_db.database_id,
        {"Name": "New event", "Date": {"start": "2026-08-24"}, "Calendar Name": selected},
    )

    class NamedCalendars(FakeCalendarClient):
        def get_calendar_name(self, calendar_id):
            return names[calendar_id]

        def create_event(self, calendar_id, payload):
            assert calendar_id == expected_id
            return super().create_event(calendar_id, payload)

    calendar = NamedCalendars()
    result = CalendarSyncService(calendar, notion, settings).sync(
        CalendarSyncInput(
            start="2026-08-17", end="2026-11-17", calendar_ids=list(names), dry_run=dry_run,
        )
    )

    if error:
        assert result.google_events_created == 0
        assert error in result.errors[0]
        assert "Event ID" not in notion.pages[page["id"]]["properties"]
    else:
        assert not result.errors
        assert result.google_events_created == 1
        assert result.items[0].calendar_id == expected_id
        if not dry_run:
            assert calendar.events[0].calendar_id == expected_id
            assert notion.pages[page["id"]]["properties"]["Calendar Name"] == names[expected_id]
    assert len(calendar.events) == (0 if dry_run or error else 1)


@pytest.mark.parametrize("establish_baseline", [False, True])
def test_two_way_google_wins_without_baseline_or_when_both_sides_change(tmp_path, establish_baseline):
    settings = make_settings(tmp_path, mode="two_way")
    notion = FakeNotionClient()
    calendar = FakeCalendarClient([
        CalendarEvent(id="conflict", title="Original", start="2026-08-24", end="2026-08-25")
    ])
    service = CalendarSyncService(calendar, notion, settings)
    request = CalendarSyncInput(start="2026-08-17", end="2026-11-17")
    if establish_baseline:
        service.sync(request)
        page = next(iter(notion.pages.values()))
    else:
        page = notion.create_page(settings.events_db.database_id, {
            "Name": "Original", "Date": {"start": "2026-08-24"}, "Event ID": "conflict",
        })
    notion.update_page(page["id"], {"Name": "Notion edit", "Location": "Notion-only location"})
    calendar.events[0].title = "Google edit"

    result = service.sync(request)

    assert not result.errors
    assert calendar.events[0].title == "Google edit"
    assert notion.pages[page["id"]]["properties"]["Name"] == "Google edit"
    assert notion.pages[page["id"]]["properties"]["Location"] is None
    assert not any(item.action == "update_google_from_notion" for item in result.items)
