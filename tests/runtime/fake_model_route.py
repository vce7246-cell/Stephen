"""Synthetic route metadata for authorization tests; no model transport."""


class FakeModelRoute:
    def __init__(self, endpoint, model, api_key, *, assistant_snapshot=None,
                 json_object_planning=False, json_object_response=False, json_object_project=False):
        self.endpoint, self.model, self.api_key = endpoint, model, api_key
        self.assistant_snapshot = assistant_snapshot

    def complete(self, *args, **kwargs):
        raise AssertionError("route authorization tests must not call a model")
