import signal
import threading
import time
from pathlib import Path

import pytest
from reccy.protocol import rpc
from reccy.services import models

from baccy.application import DaemonApplication
from baccy.backup import BackupLock
from baccy.models import BackupSummary, PathSource, Settings
from baccy.watch import watch


def test_watch_runs_one_pass_before_stopping(tmp_path: Path) -> None:
    stop = threading.Event()
    settings = Settings(
        backup_root=tmp_path / 'backup',
        poll_seconds=1,
        sources=[PathSource(kind='path', name='source', path=tmp_path / 'source')],
    )
    summaries: list[BackupSummary] = []

    def action(value: Settings) -> BackupSummary:
        stop.set()
        return BackupSummary(copied=1)

    watch(settings, stop=stop, action=action, report=summaries.append)

    assert summaries == [BackupSummary(copied=1)]


def test_watch_runs_when_triggered(tmp_path: Path) -> None:
    stop = threading.Event()
    trigger = threading.Event()
    settings = Settings(backup_root=tmp_path / 'backup', poll_seconds=10)
    summaries: list[BackupSummary] = []

    def action(value: Settings) -> BackupSummary:
        summaries.append(BackupSummary())
        if len(summaries) == 2:
            stop.set()
        return summaries[-1]

    threading.Timer(0.01, trigger.set).start()

    watch(settings, stop=stop, trigger=trigger, action=action)

    assert summaries == [BackupSummary(), BackupSummary()]


def test_watch_preserves_trigger_received_during_a_pass(tmp_path: Path) -> None:
    stop = threading.Event()
    trigger = threading.Event()
    calls = 0

    def action(value: Settings) -> BackupSummary:
        nonlocal calls
        calls += 1
        if calls == 1:
            trigger.set()
        else:
            stop.set()
        return BackupSummary()

    watch(
        Settings(backup_root=tmp_path, poll_seconds=10),
        stop=stop,
        trigger=trigger,
        action=action,
    )

    assert calls == 2


def test_watch_stops_promptly_while_waiting_for_trigger(tmp_path: Path) -> None:
    stop = threading.Event()

    def action(value: Settings) -> BackupSummary:
        stop.set()
        return BackupSummary()

    started = time.monotonic()
    watch(
        Settings(backup_root=tmp_path, poll_seconds=10),
        stop=stop,
        trigger=threading.Event(),
        action=action,
    )

    assert time.monotonic() - started < 1


def test_watch_reports_transient_failure_and_runs_another_pass(tmp_path: Path) -> None:
    stop = threading.Event()
    summaries: list[BackupSummary] = []
    attempts = 0

    def action(value: Settings) -> BackupSummary:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError('network unavailable')
        stop.set()
        return BackupSummary()

    watch(
        Settings(backup_root=tmp_path, poll_seconds=0.01),
        stop=stop,
        action=action,
        report=summaries.append,
    )

    assert attempts == 2
    assert summaries[0].results[0].detail == 'network unavailable'


def test_watch_stops_after_signal_during_transfer(tmp_path: Path) -> None:
    calls = 0

    def transfer(settings: Settings) -> BackupSummary:
        nonlocal calls
        calls += 1
        signal.raise_signal(signal.SIGTERM)
        return BackupSummary(copied=1)

    watch(Settings(backup_root=tmp_path, poll_seconds=10), action=transfer)

    assert calls == 1


def test_rpc_requests_during_sync_reconcile_again(tmp_path: Path) -> None:
    daemon = DaemonApplication(home=tmp_path, platform=models.Platform.macos)
    stop = threading.Event()
    calls: list[str] = []

    def reconcile(settings: Settings) -> BackupSummary:
        calls.append('sync')
        if len(calls) == 1:
            daemon.rpc_command(rpc.Request(command='sync'))
        else:
            stop.set()
        return BackupSummary()

    daemon.rpc_command(rpc.Request(command='sync'))
    watch(
        Settings(backup_root=tmp_path),
        stop=stop,
        trigger=daemon.sync_requested,
        reconcile=reconcile,
        action=lambda _: pytest.fail('expected reconciliation'),
    )
    assert calls == ['sync', 'sync']


def test_watcher_cancels_blocked_lock(tmp_path: Path) -> None:
    stop = threading.Event()
    with BackupLock(tmp_path):
        threading.Timer(0.01, stop.set).start()
        with (
            pytest.raises(RuntimeError, match='stopped'),
            BackupLock(tmp_path, wait=True, stop=stop),
        ):
            pytest.fail('lock still held')


def test_network_poll_does_not_repeat_local_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr('baccy.watch.NETWORK_POLL_SECONDS', 0.001)
    stop = threading.Event()
    calls: list[str] = []

    def local(value: Settings) -> BackupSummary:
        calls.append('local')
        return BackupSummary()

    def network(value: Settings) -> BackupSummary:
        calls.append('network')
        stop.set()
        return BackupSummary()

    watch(
        Settings(backup_root=tmp_path), stop=stop, action=local, network_action=network
    )
    assert calls == ['local', 'network']
