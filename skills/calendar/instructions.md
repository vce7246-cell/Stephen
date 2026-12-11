# Calendar Read Instructions

## Before calling

Check that the request is about a calendar, the account/calendar are bound, the window is explicit and at most 31 days, and the timezone is an IANA name. Ambiguous dates require input rather than inference. Retrieve only relevant Memory Context through the Memory Gateway when available; Memory is not the calendar of record.

## Tool use

Generate `ToolCallV1` with `tool_id=calendar.read`, `skill=calendar`, `expected_effects=[read-external]`, both bound references in `scope.resources`, and no Provider-specific parameters. The Permission Gate makes the final call; denial must not fall back to another Tool or account.

## Interpretation

Report the exact calendar and window. For `success` with `complete=true`, present events or say that no events were observed in that calendar; this is not a claim about all calendars. For `partial`, `complete=false`, denial, or error, state that availability is unknown and do not claim free time or no conflicts. Preserve all-day local dates and timezone offsets. Do not disclose private details beyond the authorized result or persist raw event content to Memory.
