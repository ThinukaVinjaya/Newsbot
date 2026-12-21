from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import main
from services.security_monitor_service import SecurityCancellation


def test_pipeline_terminal_state_separates_partial_and_fatal_failures():
    assert main._terminal_state(False, False) == "SUCCESS"
    assert main._terminal_state(False, True) == "PARTIAL_FAILURE"
    assert main._terminal_state(True, True) == "FAILED"


def _settings(max_wait):
    return SimpleNamespace(
        monitor_lock_max_wait_seconds=max_wait,
        monitor_lock_retry_initial_delay_seconds=5,
        monitor_lock_retry_max_delay_seconds=20,
    )


def _fake_clock(monkeypatch):
    clock = [0.0]
    sleeps = []
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(main.time, "sleep", sleep)
    monkeypatch.setattr(main.random, "uniform", lambda _start, _end: 0.0)
    return clock, sleeps


def test_monitor_lock_retry_succeeds_after_previous_lease_expires(monkeypatch):
    clock, sleeps = _fake_clock(monkeypatch)

    class Database:
        attempts = 0

        def acquire_execution_lock(self, key, owner_id):
            assert key == "monitor"
            assert owner_id == "execution-1"
            self.attempts += 1
            return None if self.attempts == 1 else "lock-token"

        def get_execution_lock_status(self, _key):
            return {
                "remaining_lease_seconds": max(0, 5 - clock[0]),
                "owner_id": "previous-execution",
            }

    database = Database()
    token, wait_seconds, attempts = main._acquire_monitor_lock(
        database,
        "execution-1",
        _settings(20),
    )

    assert token == "lock-token"
    assert wait_seconds == 5
    assert attempts == 2
    assert clock[0] == 5
    assert sleeps == [5]


def test_monitor_lock_retry_stops_at_configured_wait_timeout(monkeypatch):
    clock, sleeps = _fake_clock(monkeypatch)

    class Database:
        attempts = 0

        def acquire_execution_lock(self, _key, owner_id):
            assert owner_id == "execution-2"
            self.attempts += 1
            return None

        def get_execution_lock_status(self, _key):
            return {
                "remaining_lease_seconds": max(0, 60 - clock[0]),
                "owner_id": "active-execution",
            }

    database = Database()
    token, wait_seconds, attempts = main._acquire_monitor_lock(
        database,
        "execution-2",
        _settings(8),
    )

    assert token is None
    assert wait_seconds == 8
    assert attempts == 3
    assert clock[0] == 8
    assert sleeps == [5, 3]


def test_monitor_lock_backoff_doubles_and_caps_delay(monkeypatch):
    clock, sleeps = _fake_clock(monkeypatch)

    class Database:
        def acquire_execution_lock(self, _key, owner_id):
            return None

        def get_execution_lock_status(self, _key):
            return {
                "remaining_lease_seconds": 100,
                "owner_id": "busy-run",
            }

    token, wait_seconds, attempts = main._acquire_monitor_lock(
        Database(),
        "execution-3",
        _settings(50),
    )

    assert token is None
    assert wait_seconds == 50
    assert attempts == 5
    assert sleeps == [5, 10, 20, 15]
    assert clock[0] == 50


def test_monitor_lock_jitter_does_not_exceed_maximum_delay(monkeypatch):
    clock, sleeps = _fake_clock(monkeypatch)
    monkeypatch.setattr(main.random, "uniform", lambda _start, end: end)

    class Database:
        def acquire_execution_lock(self, _key, owner_id):
            return None

        def get_execution_lock_status(self, _key):
            return {"remaining_lease_seconds": 100}

    _token, wait_seconds, _attempts = main._acquire_monitor_lock(
        Database(),
        "execution-4",
        _settings(45),
    )

    assert wait_seconds == 45
    assert sleeps == [5.5, 11, 20, 8.5]
    assert all(delay <= 20 for delay in sleeps)
    assert clock[0] == 45


def test_pipeline_workers_stop_before_monitor_lock_release():
    cancellation = SecurityCancellation(60)
    started = Event()
    stopped = Event()

    def worker():
        started.set()
        cancellation.event.wait()
        stopped.set()

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(worker)
    assert started.wait(timeout=1)

    main._shutdown_pipeline_workers(executor, (future,), cancellation)

    released = []
    if future.done():
        released.append("lock")
    assert stopped.is_set()
    assert released == ["lock"]
    assert cancellation.requested_at is not None
