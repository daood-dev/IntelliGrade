from collections import defaultdict

class EventBus:
    """Small in-process event dispatcher for demonstrating event-driven architecture."""
    def __init__(self):
        self._handlers = defaultdict(list)

    def subscribe(self, event_name, handler):
        self._handlers[event_name].append(handler)

    def publish(self, event_name, payload):
        for handler in self._handlers[event_name]:
            try:
                handler(payload)
            except Exception as exc:
                # Event handlers should not break the main request flow.
                print(f"Event handler failed for {event_name}: {exc}")

event_bus = EventBus()
