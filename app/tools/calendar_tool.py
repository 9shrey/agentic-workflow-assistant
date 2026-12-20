"""Real Google Calendar API integration for event creation.

Only used when GOOGLE_API_ENABLED=true, and only for follow-ups a human has
approved. Errors are raised, never hidden behind a made-up event.
"""

from sqlalchemy.orm import Session

from app.config import settings
from app.schemas.tool_schemas import CalendarEventInput, CalendarEventOutput
from app.services.google_auth_service import (
    GoogleAuthorizationRequired,
    get_calendar_service,
)


def real_create_calendar_event(input_data: CalendarEventInput, db: Session) -> CalendarEventOutput:
    """Create an event on the user's primary Google Calendar.

    Attendees are listed on the event but not emailed an invitation
    (sendUpdates="none"): the workflow never sends mail on the user's behalf.
    """
    service = get_calendar_service()
    if service is None:
        raise GoogleAuthorizationRequired(
            "Calendar access is enabled (GOOGLE_API_ENABLED=true) but there is no "
            f"valid OAuth token at {settings.google_token_path}"
        )

    event_body = {
        "summary": input_data.summary,
        "description": input_data.description,
        "start": {
            "dateTime": input_data.start_time,
            "timeZone": input_data.timezone,
        },
        "end": {
            "dateTime": input_data.end_time,
            "timeZone": input_data.timezone,
        },
        "attendees": [{"email": a} for a in input_data.attendees],
    }

    event = (
        service.events()
        .insert(calendarId="primary", body=event_body, sendUpdates="none")
        .execute()
    )

    return CalendarEventOutput(
        event_id=event["id"],
        summary=input_data.summary,
        start_time=input_data.start_time,
        end_time=input_data.end_time,
        attendees=input_data.attendees,
    )
