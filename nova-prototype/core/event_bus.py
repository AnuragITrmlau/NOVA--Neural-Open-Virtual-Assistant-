"""
NOVA in-process event bus (ROS-style topics, no external broker).

publish() only enqueues, so callers (HTTP handlers, the router) never wait on a subscriber.
One daemon worker delivers events in publish order; a failing handler never affects the others.
"""
import queue
import threading
import time
from typing import Callable, Dict, List, Optional

SYS_TELEMETRY = "sys.telemetry"
NET_STATUS = "net.status"
ACTION_COMPLETED = "action.completed"
SAFETY_TRIGGERED = "safety.triggered"

Handler = Callable[[str, dict], None]


class EventBus:
    def __init__(self, max_pending: int = 1000):
        self._handlers: Dict[str, List[Handler]] = {}
        self._lock = threading.Lock()
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=max_pending)
        self._worker: Optional[threading.Thread] = None

    def subscribe(self, topic: str, handler: Handler) -> Callable[[], None]:
        """Register handler(topic, payload) and return a function that unsubscribes it."""
        with self._lock:
            self._handlers.setdefault(topic, []).append(handler)

        def unsubscribe() -> None:
            with self._lock:
                if handler in self._handlers.get(topic, []):
                    self._handlers[topic].remove(handler)

        return unsubscribe

    def publish(self, topic: str, payload: Optional[dict] = None) -> bool:
        """Queue an event without blocking. Returns False if the queue is full and it was dropped."""
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="nova-event-bus", daemon=True)
                self._worker.start()
        try:
            self._queue.put_nowait((topic, {"ts": time.time(), **(payload or {})}))
            return True
        except queue.Full:
            print(f"[EventBus] Queue full, dropped event on '{topic}'.", flush=True)
            return False

    def _run(self) -> None:
        while True:
            topic, payload = self._queue.get()
            with self._lock:
                handlers = list(self._handlers.get(topic, []))
            for handler in handlers:
                try:
                    handler(topic, payload)
                except Exception as exc:
                    print(f"[EventBus] Handler error on '{topic}': {exc}", flush=True)


_BUS = EventBus()
subscribe = _BUS.subscribe
publish = _BUS.publish
