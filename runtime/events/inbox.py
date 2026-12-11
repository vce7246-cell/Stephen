from datetime import datetime

from runtime.database.repositories import Repository


class EventInbox:
    def __init__(self, repository: Repository):
        self.repository = repository

    def claim(self, now: datetime):
        return self.repository.claim_event(now)

    def dispatch(self, event_id: str) -> None:
        self.repository.dispatch_event(event_id)
