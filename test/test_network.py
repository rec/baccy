import base64
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Barrier, Event
from typing import BinaryIO, cast

import pytest

from baccy.backup import run_backup
from baccy.models import Settings
from baccy.network import NetworkDiscovery, NetworkRecsSource


@pytest.fixture
def monitored_network(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[..., subprocess.CompletedProcess[bytes]]], NetworkDiscovery]:
    def configure(
        run: Callable[..., subprocess.CompletedProcess[bytes]],
    ) -> NetworkDiscovery:
        def capture(
            command: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            result = run(command, **kwargs)
            if result.stdout and (output := kwargs.get('stdout')) is not None:
                cast(BinaryIO, output).write(result.stdout)
            return result

        class Monitor:
            def __init__(
                self, command: list[str], stop: Event, recording_tracks_allowed: int
            ) -> None:
                self.run = capture

            def __enter__(self) -> 'Monitor':
                return self

            def __exit__(self, *args: object) -> None:
                pass

        monkeypatch.setattr('baccy.network.RecsMonitor', Monitor)
        return NetworkDiscovery(run)

    return configure


def test_network_discovery_tries_each_new_node_once(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (192.168.1.3) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        return subprocess.CompletedProcess(command, 1, b'', b'permission denied')

    discovery = NetworkDiscovery(run)

    assert discovery.discover() == []
    assert discovery.discover() == []
    assert len([command for command in calls if command[0] == 'ssh']) == 1


def test_network_discovery_normalizes_unpadded_mac_addresses() -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (server.local) at 0:9:b0:4:72:df on en0\n', b''
            )
        return subprocess.CompletedProcess(command, 0, b'', b'')

    sources = NetworkDiscovery(run).discover()

    assert sources[0].mac == '00:09:b0:04:72:df'
    assert sources[0].name == 'network-0009b00472df'


def test_network_discovery_logs_verbose_host_results(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command,
                0,
                (
                    b'? (recs.local) at aa:bb:cc:dd:ee:ff on en0\n'
                    b'? (other.local) at 00:11:22:33:44:55 on en0\n'
                    b'? (offline.local) at 66:77:88:99:aa:bb on en0\n'
                ),
                b'',
            )
        if command[-2] == 'recs.local':
            return subprocess.CompletedProcess(command, 0, b'', b'')
        if command[-2] == 'offline.local':
            return subprocess.CompletedProcess(command, 255, b'', b'connection refused')
        return subprocess.CompletedProcess(command, 1, b'', b'')

    caplog.set_level(logging.INFO, logger='baccy.network')

    sources = NetworkDiscovery(run, verbose=True, sleep=lambda delay: None).discover()

    assert [source.host for source in sources] == ['recs.local']
    assert 'network host recs.local (aa:bb:cc:dd:ee:ff) has recs' in caplog.text
    assert (
        'network host other.local (00:11:22:33:44:55) has no recs directory'
        in caplog.text
    )
    assert (
        'network SSH failed for offline.local (66:77:88:99:aa:bb): connection refused'
        in caplog.text
    )


def test_network_discovery_retries_connection_failures() -> None:
    calls = 0
    delays: list[float] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        calls += 1
        if calls < 3:
            return subprocess.CompletedProcess(command, 255, b'', b'connection refused')
        return subprocess.CompletedProcess(command, 0, b'', b'')

    sources = NetworkDiscovery(run, sleep=delays.append).discover()

    assert [source.host for source in sources] == ['pi.local']
    assert calls == 3
    assert delays == [2.0, 4.0]


def test_network_discovery_does_not_retry_authentication_rejection() -> None:
    calls = 0
    delays: list[float] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        calls += 1
        return subprocess.CompletedProcess(command, 255, b'', b'Permission denied')

    assert NetworkDiscovery(run, sleep=delays.append).discover() == []
    assert calls == 1
    assert delays == []


def test_failed_new_host_probe_is_non_failing_result(tmp_path: Path) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (other.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        return subprocess.CompletedProcess(command, 255, b'', b'Permission denied')

    summary = run_backup(
        Settings(backup_root=tmp_path / 'backup', discover_removable=False),
        dry_run=True,
        network=NetworkDiscovery(run),
    )

    assert summary.failed == summary.unavailable == 0
    assert [(r.source, r.status, r.detail) for r in summary.results] == [
        (
            'network-aabbccddeeff',
            'diagnostic',
            'SSH probe of other.local failed: Permission denied',
        )
    ]


def test_network_discovery_rechecks_ssh_machines_without_recs() -> None:
    attempts = 0

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal attempts
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        attempts += 1
        return subprocess.CompletedProcess(command, 1 if attempts == 1 else 0, b'', b'')

    discovery = NetworkDiscovery(run)

    assert discovery.discover() == []
    assert [m.host for m in discovery.machines.values()] == ['pi.local']
    assert [source.host for source in discovery.discover()] == ['pi.local']
    assert attempts == 2


def test_network_discovery_reports_disappeared_source() -> None:
    visible = True

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            output = b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n' if visible else b''
            return subprocess.CompletedProcess(command, 0, output, b'')
        return subprocess.CompletedProcess(command, 0, b'', b'')

    discovery = NetworkDiscovery(run)
    assert len(discovery.discover()) == 1
    visible = False

    assert discovery.discover() == []
    assert [source.name for source in discovery.unavailable_sources] == [
        'network-aabbccddeeff'
    ]


def test_network_recs_dry_run_does_not_write(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    listings: list[str] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (192.168.1.3) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        remote_command = command[-1]
        if remote_command == 'test -d "$HOME/recs"':
            return subprocess.CompletedProcess(command, 0, b'', b'')
        listings.append(remote_command)
        return subprocess.CompletedProcess(
            command,
            0,
            b'./session/recording.toml\x001\x0013\x00',
            b'',
        )

    destination = tmp_path / 'backup'
    result = run_backup(
        Settings(backup_root=destination, discover_removable=False),
        dry_run=True,
        network=monitored_network(run),
    )

    assert result.discovered == 1
    assert result.would_copy == 1
    assert result.results[0].source == 'network-aabbccddeeff'
    assert not destination.exists()
    assert 'stat -c %Y "$path" 2>/dev/null || stat -f %m "$path"' in listings[0]


def test_network_recs_backup_skips_unchanged_files(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    metadata_commands: list[str] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (192.168.1.3) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        remote_command = command[-1]
        if remote_command == 'test -d "$HOME/recs"':
            return subprocess.CompletedProcess(command, 0, b'', b'')
        if 'find . -type f' in remote_command:
            return subprocess.CompletedProcess(
                command,
                0,
                b'./session/recording.toml\x001\x0016\x00',
                b'',
            )
        if 'mtime=$(stat' in remote_command:
            metadata_commands.append(remote_command)
            return subprocess.CompletedProcess(command, 0, b'1 16', b'')
        output = kwargs['stdout']
        cast(BinaryIO, output).write(b'format = "recs"\n')
        return subprocess.CompletedProcess(command, 0, b'', b'')

    destination = tmp_path / 'backup'
    settings = Settings(backup_root=destination, discover_removable=False)
    network = monitored_network(run)

    first = run_backup(settings, network=network)
    second = run_backup(settings, network=network)

    assert first.copied == 1
    assert second.unchanged == 1
    assert (
        destination / 'audio' / 'session' / 'recording.toml'
    ).read_text() == 'format = "recs"\n'
    assert metadata_commands
    assert all(
        'stat -c %Y "$file" 2>/dev/null || stat -f %m "$file"' in command
        for command in metadata_commands
    )


@pytest.mark.parametrize('collision', [False, True])
def test_network_backup_reads_extra_roots_without_overwriting_collisions(
    tmp_path: Path, collision: bool, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    reads: list[str] = []
    root = Path('/mnt/recordings with spaces/recs')
    old = 'project/old/session-record.jsonl'
    new = old if collision else 'project/new/session-record.jsonl'

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        remote = command[-1]
        if command[0] == 'arp':
            output = b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n'
        elif remote == 'test -d "$HOME/recs"':
            output = b''
        elif 'find . -type f' in remote:
            path = new if "cd '/mnt/recordings with spaces/recs'" in remote else old
            output = path.encode() + b'\x001\x005\x00'
        elif 'mtime=$(stat' in remote:
            output = b'1 5'
        else:
            reads.append(remote)
            cast(BinaryIO, kwargs['stdout']).write(b'bytes')
            output = b''
        return subprocess.CompletedProcess(command, 0, output, b'')

    settings = Settings(
        backup_root=tmp_path / 'backup',
        discover_removable=False,
        network_paths={'aa:bb:cc:dd:ee:ff': [root]},
    )
    network = monitored_network(run)
    first = run_backup(settings, network=network)

    if collision:
        assert first.deferred == 2
        assert first.copied == 0
        assert reads == []
    else:
        assert first.copied == 2
        assert (settings.backup_root / 'audio' / new).read_bytes() == b'bytes'
        encoded = base64.b64encode((root / new).as_posix().encode()).decode()
        assert encoded in reads[0]
        assert run_backup(settings, network=network).unchanged == 2


def test_network_copy_defers_same_size_remote_change(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        remote_command = command[-1]
        if remote_command == 'test -d "$HOME/recs"':
            return subprocess.CompletedProcess(command, 0, b'', b'')
        if 'find . -type f' in remote_command:
            return subprocess.CompletedProcess(
                command, 0, b'./project/audio.flac\x001\x005\x00', b''
            )
        if 'mtime=$(stat' in remote_command:
            return subprocess.CompletedProcess(command, 0, b'2 5', b'')
        cast(BinaryIO, kwargs['stdout']).write(b'audio')
        return subprocess.CompletedProcess(command, 0, b'', b'')

    backup = tmp_path / 'backup'
    result = run_backup(
        Settings(backup_root=backup, discover_removable=False),
        network=monitored_network(run),
    )

    assert result.deferred == 1
    assert not (backup / 'audio' / 'project' / 'audio.flac').exists()


def test_network_discovery_ignores_multicast_and_broadcast_nodes() -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            (
                b'? (239.0.0.250) at 01:00:5e:00:00:fa on en0\n'
                b'? (192.168.1.255) at ff:ff:ff:ff:ff:ff on en0\n'
            ),
            b'',
        )

    assert NetworkDiscovery(run).discover() == []
    assert calls == [['arp', '-an']]


def test_network_discovery_requires_known_host_key() -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0\n', b''
            )
        return subprocess.CompletedProcess(command, 0, b'', b'')

    NetworkDiscovery(run).discover()

    assert calls[1] == [
        'ssh',
        '-o',
        'BatchMode=yes',
        '-o',
        'ConnectTimeout=1',
        '-o',
        'StrictHostKeyChecking=yes',
        'pi.local',
        'test -d "$HOME/recs"',
    ]


def test_network_discovery_probes_new_hosts_in_parallel() -> None:
    barrier = Barrier(2)

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command,
                0,
                (
                    b'? (first.local) at aa:bb:cc:dd:ee:01 on en0\n'
                    b'? (second.local) at aa:bb:cc:dd:ee:02 on en0\n'
                ),
                b'',
            )
        barrier.wait(timeout=1)
        return subprocess.CompletedProcess(command, 0, b'', b'')

    sources = NetworkDiscovery(run).discover()

    assert [source.host for source in sources] == ['first.local', 'second.local']


def test_network_recs_backup_is_available_for_project_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = NetworkRecsSource(mac='aa:bb:cc:dd:ee:ff', host='pi.local')
    session = tmp_path / 'backup' / 'audio' / 'project' / 'session'
    session.mkdir(parents=True)
    (session / 'audio.flac').write_bytes(b'audio')
    (session / 'session-record.jsonl').write_text(
        '{"type":"file_started","media_type":"audio","stream_id":"mic",'
        '"timestamp":"2026-09-20T12:00:00Z","format":"flac",'
        '"source":"device","source_channels":[1],"path":"audio.flac"}\n'
        '{"type":"file_finished","media_type":"audio","stream_id":"mic",'
        '"path":"audio.flac","frame_count":48000,"sample_rate":48000}\n'
    )
    uploads: list[bytes] = []

    def upload(plan: object, path: Path) -> bool:
        uploads.append(path.read_bytes())
        return True

    class Discovery:
        def __init__(self) -> None:
            self.run = subprocess.run
            self.verbose = False
            self.stopping = Event()

        def discover(self) -> list[NetworkRecsSource]:
            return [source]

    monkeypatch.setattr(
        'baccy.backup.backup_network_source', lambda *args, **kwargs: []
    )
    monkeypatch.setattr('baccy.transport.upload', upload)
    result = run_backup(
        Settings(
            backup_root=tmp_path / 'backup',
            discover_removable=False,
            uploads=[
                {
                    'name': 'archive',
                    'match': 'True',
                    'encoding': {'format': 'source'},
                    'destination': 'ssh:user@host:/srv/recs',
                }
            ],
        ),
        network=cast(NetworkDiscovery, Discovery()),
    )

    assert result.uploaded == 1
    assert uploads == [b'audio']


def test_stalled_ssh_probe_recovers_after_departure() -> None:
    nodes = iter(
        [
            b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0',
            b'',
            b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0',
        ]
    )
    probes = 0

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal probes
        if command[0] == 'arp':
            return subprocess.CompletedProcess(command, 0, next(nodes), b'')
        probes += 1
        if probes == 1:
            raise subprocess.TimeoutExpired(command, 4)
        return subprocess.CompletedProcess(command, 0, b'', b'')

    discovery = NetworkDiscovery(run)
    assert discovery.discover() == []
    assert 'timed out' in discovery.probe_failures[0][1]
    assert discovery.discover() == []
    assert discovery.discover()[0].host == 'pi.local'


@pytest.mark.parametrize('listing', [b'\x001\x001\x00', b'./file\x001\x00bad\x00'])
def test_invalid_listing_reports_host_failure(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery], listing: bytes
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        data = (
            b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0'
            if command[0] == 'arp'
            else listing
        )
        return subprocess.CompletedProcess(command, 0, data, b'')

    result = run_backup(
        Settings(backup_root=tmp_path, discover_removable=False),
        dry_run=True,
        network=monitored_network(run),
    )
    assert result.failed == 1


def test_large_network_listing_crosses_read_boundaries(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    total = 16385

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'arp':
            return subprocess.CompletedProcess(
                command, 0, b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0', b''
            )
        if 'find . -type f' in command[-1]:
            output = cast(BinaryIO, kwargs['stdout'])
            for index in range(total):
                output.write(f'./project/{index}.flac\x001\x005\x00'.encode())
        return subprocess.CompletedProcess(command, 0, b'', b'')

    result = run_backup(
        Settings(backup_root=tmp_path, discover_removable=False),
        dry_run=True,
        network=monitored_network(run),
    )
    assert result.would_copy == total


def test_network_backup_defers_active_audio_even_below_track_limit(
    tmp_path: Path, monitored_network: Callable[..., NetworkDiscovery]
) -> None:
    journal = b'{"type":"file_started","stream_id":"mic","path":"audio.flac"}\n'

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        data = b''
        if command[0] == 'arp':
            data = b'? (pi.local) at aa:bb:cc:dd:ee:ff on en0'
        elif 'find . -type f' in command[-1]:
            data = (
                b'./p/s/audio.flac\x001\x005\x00./p/s/session-record.jsonl\x001\x00'
                + str(len(journal)).encode()
                + b'\x00'
            )
        elif 'mtime=$(stat' in command[-1]:
            data = f'1 {len(journal)}'.encode()
        elif 'exec cat' in command[-1]:
            assert (
                base64.b64encode(b'recs/p/s/session-record.jsonl').decode()
                in command[-1]
            )
            cast(BinaryIO, kwargs['stdout']).write(journal)
        return subprocess.CompletedProcess(command, 0, data, b'')

    result = run_backup(
        Settings(backup_root=tmp_path, discover_removable=False),
        network=monitored_network(run),
    )
    assert result.copied == result.deferred == 1
    assert not (tmp_path / 'audio/p/s/audio.flac').exists()
