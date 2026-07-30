"""Tests for the event system.

Two properties matter more than the rest, and both are security- or
reliability-critical:

* **Redaction happens in the bus**, not in each sink. A sink is arbitrary
  third-party code, so a credential reaching one is a leak with no bound.
* **A failing sink is disabled, never propagated.** Losing telemetry is a
  nuisance; losing the analysis because a dashboard was down is not.
"""

from __future__ import annotations

import io
import json
import threading

import pytest

from vibewithai.core.logging import REDACTED
from vibewithai.events import (
    CallbackSink,
    Event,
    EventBus,
    EventKind,
    EventSink,
    JSONSink,
    NullSink,
    collect,
    get_event_bus,
    reset_event_bus,
    subscribe,
)


@pytest.fixture(autouse=True)
def _clean_bus():
    """Keep the process-wide bus empty between tests."""
    reset_event_bus()
    yield
    reset_event_bus()


@pytest.fixture
def bus() -> EventBus:
    """An isolated bus."""
    return EventBus()


class TestEvent:
    def test_to_dict_flattens_detail(self):
        event = Event(EventKind.SCAN_END, "check", {"files": 12})
        payload = event.to_dict()
        assert payload["kind"] == "scan_end"
        assert payload["command"] == "check"
        assert payload["files"] == 12

    def test_to_dict_is_json_serialisable(self):
        event = Event(EventKind.AI_END, "review", {"tokens": 100})
        assert json.loads(json.dumps(event.to_dict(), default=str))["tokens"] == 100

    def test_is_immutable(self):
        event = Event(EventKind.WARNING, "check")
        with pytest.raises(AttributeError):
            event.kind = EventKind.RETRY  # type: ignore[misc]

    def test_str_is_a_compact_single_line(self):
        rendered = str(Event(EventKind.SCAN_END, "check", {"files": 3}))
        assert "scan_end" in rendered
        assert "\n" not in rendered

    def test_timestamps_are_monotonic_not_wall_clock(self):
        # A system clock adjustment mid-run must not produce a negative span.
        first = Event(EventKind.SCAN_START, "check")
        second = Event(EventKind.SCAN_END, "check")
        assert second.timestamp >= first.timestamp


class TestEventKind:
    def test_start_and_end_kinds_are_identifiable(self):
        assert EventKind.SCAN_START.is_start
        assert EventKind.SCAN_END.is_end
        assert not EventKind.WARNING.is_start
        assert not EventKind.WARNING.is_end

    def test_every_start_kind_has_a_matching_end(self):
        from vibewithai.events import _END_FOR

        for kind in EventKind:
            if kind.is_start:
                assert kind in _END_FOR, f"{kind} opens a span that never closes"


class TestDispatch:
    def test_emits_to_a_subscribed_sink(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        bus.emit(EventKind.COMMAND_START, "check")
        assert [e.kind for e in seen] == [EventKind.COMMAND_START]

    def test_emits_to_every_sink(self, bus):
        a, b = [], []
        bus.subscribe(CallbackSink(a.append))
        bus.subscribe(CallbackSink(b.append))
        bus.emit(EventKind.WARNING, "check")
        assert len(a) == len(b) == 1

    def test_emitting_with_no_sinks_costs_nothing(self, bus):
        assert bus.emit(EventKind.WARNING, "check") is None

    def test_unsubscribe_stops_delivery(self, bus):
        seen: list[Event] = []
        handle = bus.subscribe(CallbackSink(seen.append))
        assert bus.unsubscribe(handle) is True
        bus.emit(EventKind.WARNING, "check")
        assert seen == []

    def test_unsubscribing_an_unknown_sink_is_not_an_error(self, bus):
        assert bus.unsubscribe(NullSink()) is False

    def test_active_reports_whether_anyone_is_listening(self, bus):
        assert not bus.active
        bus.subscribe(NullSink())
        assert bus.active

    def test_a_callback_sink_can_filter_by_kind(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append, kinds={EventKind.FALLBACK}))
        bus.emit(EventKind.WARNING, "check")
        bus.emit(EventKind.FALLBACK, "check")
        assert [e.kind for e in seen] == [EventKind.FALLBACK]


class TestRedaction:
    def test_credential_shaped_values_are_masked(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        bus.emit(EventKind.AI_START, "review", api_key="sk-proj-realkeyvalue123456")
        assert seen[0].detail["api_key"] == REDACTED

    def test_a_secret_inside_a_message_is_masked(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        bus.emit(EventKind.WARNING, "check", note="failed with sk-ant-api03-abcdefghijklmnop")
        assert "sk-ant-api03" not in seen[0].detail["note"]

    def test_redaction_happens_before_any_sink_sees_the_event(self, bus):
        # A sink must not be able to opt out: it is arbitrary third-party code
        # and may ship the event straight to a vendor.
        captured: list[str] = []

        class Nosy:
            def emit(self, event: Event) -> None:
                captured.append(str(event.detail))

        bus.subscribe(Nosy())
        bus.emit(EventKind.AI_START, "review", token="ghp_realtokenvalue123456")
        assert "ghp_realtoken" not in captured[0]

    def test_ordinary_values_are_untouched(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        bus.emit(EventKind.SCAN_END, "check", files=42, provider="openai")
        assert seen[0].detail == {"files": 42, "provider": "openai"}


class TestFailureIsolation:
    def test_a_raising_sink_does_not_propagate(self, bus):
        class Broken:
            def emit(self, event: Event) -> None:
                msg = "the dashboard is down"
                raise RuntimeError(msg)

        bus.subscribe(Broken())
        bus.emit(EventKind.WARNING, "check")  # must not raise

    def test_a_raising_sink_is_disabled_after_one_failure(self, bus):
        calls: list[int] = []

        class Broken:
            def emit(self, event: Event) -> None:
                calls.append(1)
                msg = "boom"
                raise RuntimeError(msg)

        bus.subscribe(Broken())
        for _ in range(5):
            bus.emit(EventKind.WARNING, "check")
        assert len(calls) == 1, "a broken sink kept being called"

    def test_one_broken_sink_does_not_starve_the_others(self, bus):
        good: list[Event] = []

        class Broken:
            def emit(self, event: Event) -> None:
                msg = "boom"
                raise RuntimeError(msg)

        bus.subscribe(Broken())
        bus.subscribe(CallbackSink(good.append))
        bus.emit(EventKind.WARNING, "check")
        assert len(good) == 1


class TestSpans:
    def test_a_span_emits_both_ends(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        with bus.span(EventKind.SCAN_START, "check"):
            pass
        assert [e.kind for e in seen] == [EventKind.SCAN_START, EventKind.SCAN_END]

    def test_the_end_event_carries_a_duration(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        with bus.span(EventKind.ANALYSIS_START, "check"):
            pass
        assert seen[-1].detail["duration"] >= 0

    def test_detail_added_during_the_span_reaches_the_end_event(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        with bus.span(EventKind.SCAN_START, "check") as span:
            span.update(files=17)
        assert seen[-1].detail["files"] == 17

    def test_the_end_event_is_emitted_even_when_the_block_raises(self, bus):
        seen: list[Event] = []
        bus.subscribe(CallbackSink(seen.append))
        with pytest.raises(RuntimeError), bus.span(EventKind.AI_START, "review"):
            msg = "provider exploded"
            raise RuntimeError(msg)
        assert seen[-1].kind is EventKind.AI_END


class TestSinks:
    def test_null_sink_discards(self):
        NullSink().emit(Event(EventKind.WARNING, "check"))

    def test_json_sink_writes_one_object_per_line(self):
        stream = io.StringIO()
        sink = JSONSink(stream)
        sink.emit(Event(EventKind.SCAN_END, "check", {"files": 3}))
        sink.emit(Event(EventKind.COMMAND_END, "check"))

        lines = stream.getvalue().strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["files"] == 3

    def test_every_sink_satisfies_the_protocol(self):
        for sink in (NullSink(), CallbackSink(lambda _e: None), JSONSink(io.StringIO())):
            assert isinstance(sink, EventSink)


class TestProcessWideBus:
    def test_subscribe_accepts_a_plain_function(self):
        seen: list[Event] = []
        subscribe(seen.append)
        get_event_bus().emit(EventKind.WARNING, "check")
        assert len(seen) == 1

    def test_collect_captures_events_in_a_block(self):
        with collect() as captured:
            get_event_bus().emit(EventKind.WARNING, "check", note="x")
        assert [e.kind for e in captured] == [EventKind.WARNING]

    def test_collect_unsubscribes_on_exit(self):
        with collect() as captured:
            pass
        get_event_bus().emit(EventKind.WARNING, "check")
        assert captured == []

    def test_collect_can_filter(self):
        with collect(kinds={EventKind.RETRY}) as captured:
            get_event_bus().emit(EventKind.WARNING, "check")
            get_event_bus().emit(EventKind.RETRY, "check")
        assert [e.kind for e in captured] == [EventKind.RETRY]


class TestThreadSafety:
    def test_concurrent_emission_loses_nothing(self, bus):
        # Analysis runs across a thread pool, so events are emitted concurrently.
        seen: list[Event] = []
        lock = threading.Lock()

        def record(event: Event) -> None:
            with lock:
                seen.append(event)

        bus.subscribe(CallbackSink(record))
        threads = [
            threading.Thread(target=lambda: bus.emit(EventKind.CACHE_HIT, "check"))
            for _ in range(20)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(seen) == 20


class TestEngineEmission:
    def test_a_command_emits_a_recognisable_lifecycle(self, project):
        from vibewithai.commands import check
        from vibewithai.config import Config

        config = Config.default(project_root=project).with_overrides(offline=True)
        with collect() as captured:
            check(config=config)

        kinds = [e.kind for e in captured]
        assert kinds[0] is EventKind.COMMAND_START
        assert kinds[-1] is EventKind.COMMAND_END
        for expected in (
            EventKind.SCOPE_RESOLVED,
            EventKind.SCAN_START,
            EventKind.SCAN_END,
            EventKind.ANALYSIS_START,
            EventKind.ANALYSIS_END,
        ):
            assert expected in kinds, f"{expected} was never emitted"

    def test_scan_events_report_what_was_scanned(self, project):
        from vibewithai.commands import check
        from vibewithai.config import Config

        config = Config.default(project_root=project).with_overrides(offline=True)
        with collect(kinds={EventKind.SCAN_END}) as captured:
            check(config=config)
        assert captured[0].detail["files"] > 0

    def test_a_general_question_emits_no_scan(self, project):
        from vibewithai.commands import ask
        from vibewithai.config import Config

        config = Config.default(project_root=project)
        with collect() as captured:
            ask("What is Python?", config=config)

        kinds = {e.kind for e in captured}
        assert EventKind.SCAN_START not in kinds
        assert EventKind.SCOPE_RESOLVED in kinds

    def test_the_engine_never_imports_rich(self):
        # Rendering lives in sinks. If the engine imported rich, it could not be
        # reused by a server, a notebook or an editor plugin.
        import inspect
        from pathlib import Path

        from vibewithai.commands import engine

        source = Path(inspect.getfile(engine)).read_text(encoding="utf-8")
        assert "rich" not in source
