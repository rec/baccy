import base64
import logging
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel, Field

from .catalog import Catalog
from .copy import (
    commit_snapshot,
    destination_state,
    ensure_destination_parent,
    matches_destination,
    sha256,
)
from .models import Candidate, FileResult, NetworkSource, ResolvedSource
from .recs_monitor import BackupPaused, RecsMonitor

_ARP_NODE = re.compile(
    r'\((?P<host>[^)]+)\) at (?P<mac>(?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2}) ',
    re.IGNORECASE,
)
_SSH_OPTIONS = [
    '-o',
    'BatchMode=yes',
    '-o',
    'ConnectTimeout=1',
    '-o',
    'StrictHostKeyChecking=yes',
]
_COMMAND_TIMEOUT_SECONDS = 4 * 60 * 60
_LIST_RECS_FILES = (
    "find . -type f -exec sh -c '\n"
    'for path do\n'
    '    mtime=$(stat -c %Y "$path" 2>/dev/null || stat -f %m "$path") || exit\n'
    '    size=$(wc -c < "$path") || exit\n'
    '    printf "%s\\0%s\\0%s\\0" "$path" "$mtime" "$size"\n'
    'done\n'
    "' sh {} +"
)
_LOGGER = logging.getLogger(__name__)


class NetworkMachine(BaseModel, frozen=True):
    mac: str
    host: str

    @property
    def name(self) -> str:
        return f'network-{self.mac.replace(":", "").casefold()}'


class NetworkRecsSource(NetworkMachine):
    extra_roots: list[Path] = Field(default_factory=list)


class RemoteFile(BaseModel, frozen=True):
    relative_path: Path
    size: int
    mtime_ns: int
    root: Path = Path('recs')


class NetworkDiscovery:
    def __init__(
        self,
        run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
        verbose: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.run = run
        self.verbose = verbose
        self.sleep = sleep
        self.stopping = threading.Event()
        self.seen: set[str] = set()
        self.machines: dict[str, NetworkMachine] = {}
        self.new_machines: list[NetworkMachine] = []
        self.sources: dict[str, NetworkRecsSource] = {}
        self.unavailable_sources: list[NetworkRecsSource] = []
        self.probe_failures: list[tuple[NetworkMachine, str]] = []

    def discover(self) -> list[NetworkRecsSource]:
        self.new_machines = []
        self.probe_failures = []
        active: list[NetworkRecsSource] = []
        pending: list[tuple[str, str]] = []
        nodes = _network_nodes(self.run)
        present = {mac for mac, _ in nodes}
        self.unavailable_sources = [
            source for mac, source in self.sources.items() if mac not in present
        ]
        for mac, host in nodes:
            if (source := self.sources.get(mac)) is not None:
                active.append(source.model_copy(update={'host': host}))
                self.sources[mac] = active[-1]
                self.machines[mac] = NetworkMachine(mac=mac, host=host)
                continue
            if mac in self.machines:
                self.machines[mac] = NetworkMachine(mac=mac, host=host)
                pending.append((mac, host))
                continue
            if mac in self.seen:
                continue
            self.seen.add(mac)
            self._log('network host %s (%s) discovered', host, mac)
            pending.append((mac, host))
        if pending:
            with ThreadPoolExecutor(max_workers=min(len(pending), 8)) as executor:
                probes = [
                    (mac, host, executor.submit(self._probe_recs, host, mac))
                    for mac, host in pending
                ]
                for mac, host, probe in probes:
                    result = probe.result()
                    if result.returncode != 255 and not _is_authentication_failure(
                        result
                    ):
                        machine = NetworkMachine(mac=mac, host=host)
                        self.machines[mac] = machine
                        self.new_machines.append(machine)
                        self._log('network SSH accepted for %s (%s)', host, mac)
                    if result.returncode == 0:
                        source = NetworkRecsSource(mac=mac, host=host)
                        self.sources[mac] = source
                        active.append(source)
                        self._log('network host %s (%s) has recs', host, mac)
                    elif _is_authentication_failure(result):
                        detail = result.stderr.decode(errors='replace').strip()
                        self.probe_failures.append(
                            (NetworkMachine(mac=mac, host=host), detail)
                        )
                        self._log(
                            'network SSH authentication rejected for %s (%s): %s',
                            host,
                            mac,
                            detail,
                        )
                    elif result.returncode == 255:
                        detail = result.stderr.decode(errors='replace').strip()
                        self.probe_failures.append(
                            (NetworkMachine(mac=mac, host=host), detail)
                        )
                        self._log(
                            'network SSH failed for %s (%s): %s', host, mac, detail
                        )
                    else:
                        self._log(
                            'network host %s (%s) has no recs directory', host, mac
                        )
        return active

    def _probe_recs(self, host: str, mac: str) -> subprocess.CompletedProcess[bytes]:
        result = _ssh(self.run, host, 'test -d "$HOME/recs"')
        for delay in (2.0, 4.0):
            if not _is_connection_failure(result):
                break
            self._log(
                'network SSH unavailable for %s (%s); retrying in %s seconds',
                host,
                mac,
                int(delay),
            )
            self.sleep(delay)
            result = _ssh(self.run, host, 'test -d "$HOME/recs"')
        return result

    def _log(self, message: str, *values: object) -> None:
        if self.verbose:
            _LOGGER.info(message, *values)


def backup_network_source(
    source: NetworkRecsSource,
    backup_root: Path,
    catalog: Catalog,
    dry_run: bool,
    *,
    recording_tracks_allowed: int,
    stop: threading.Event | None = None,
) -> list[FileResult]:
    try:
        with RecsMonitor(
            [
                'ssh',
                *_SSH_OPTIONS,
                '-o',
                'ServerAliveInterval=5',
                '-o',
                'ServerAliveCountMax=2',
                source.host,
                'exec recs watch --recording-tracks-count',
            ],
            threading.Event() if stop is None else stop,
            recording_tracks_allowed,
        ) as monitor:
            return _backup_network_source(
                source, backup_root, catalog, dry_run, monitor.run
            )
    except (BackupPaused, OSError) as error:
        return [FileResult(source=source.name, status='deferred', detail=str(error))]


def _backup_network_source(
    source: NetworkRecsSource,
    backup_root: Path,
    catalog: Catalog,
    dry_run: bool,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> list[FileResult]:
    files: list[RemoteFile] = []
    results: list[FileResult] = []
    for root in dict.fromkeys([*source.extra_roots, Path('recs')]):
        try:
            with catalog.without_archive_lock():
                files.extend(_recs_files(run, source.host, root))
        except OSError as error:
            detail = f'{root}: {error}'
            if not dry_run:
                catalog.append(
                    {
                        'source': source.name,
                        'relative_path': '.',
                        'result': 'failed',
                        'detail': detail,
                    }
                )
            results.append(
                FileResult(source=source.name, status='failed', detail=detail)
            )
    counts = Counter(f.relative_path for f in files)
    for file in files:
        if counts[file.relative_path] > 1:
            results.append(
                FileResult(
                    source=source.name,
                    relative_path=file.relative_path,
                    status='deferred',
                    detail='relative path occurs in multiple remote roots',
                )
            )
            continue
        try:
            result = _backup_remote_file(
                source, file, backup_root, catalog, dry_run, run
            )
        except BackupPaused as error:
            results.append(
                FileResult(
                    source=source.name,
                    relative_path=file.relative_path,
                    status='deferred',
                    detail=str(error),
                )
            )
            break
        except OSError as error:
            result = FileResult(
                source=source.name,
                relative_path=file.relative_path,
                status='failed',
                detail=str(error),
            )
            if not dry_run:
                catalog.append(
                    {
                        'source': source.name,
                        'relative_path': file.relative_path.as_posix(),
                        'result': 'failed',
                        'detail': str(error),
                    }
                )
        results.append(result)
    return results


def _network_nodes(
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> list[tuple[str, str]]:
    result = run(['arp', '-an'], capture_output=True, check=False)
    if result.returncode != 0:
        return []
    nodes: dict[str, str] = {}
    for match in _ARP_NODE.finditer(result.stdout.decode(errors='replace')):
        mac = ':'.join(f'{int(part, 16):02x}' for part in match['mac'].split(':'))
        if mac == 'ff:ff:ff:ff:ff:ff' or mac.startswith('01:00:5e:'):
            continue
        nodes[mac] = match['host']
    return sorted(nodes.items())


def _is_authentication_failure(result: subprocess.CompletedProcess[bytes]) -> bool:
    return b'permission denied' in result.stderr.lower()


def _is_connection_failure(result: subprocess.CompletedProcess[bytes]) -> bool:
    detail = result.stderr.lower()
    return any(
        value in detail
        for value in (
            b'connection refused',
            b'connection timed out',
            b'connection reset by peer',
            b'network is unreachable',
            b'no route to host',
            b'operation timed out',
        )
    )


def _recs_files(
    run: Callable[..., subprocess.CompletedProcess[bytes]], host: str, root: Path
) -> list[RemoteFile]:
    result = _ssh(
        run,
        host,
        f'cd "$HOME" && cd {shlex.quote(root.as_posix())} || exit\n' + _LIST_RECS_FILES,
    )
    if result.returncode != 0:
        raise OSError(result.stderr.decode(errors='replace').strip())
    values = result.stdout.split(b'\0')
    if values.pop() != b'':
        raise OSError('remote recs file list is incomplete')
    files: list[RemoteFile] = []
    if len(values) % 3:
        raise OSError('remote recs file list is incomplete')
    for path, mtime, size in zip(values[::3], values[1::3], values[2::3], strict=True):
        relative_path = Path(path.decode(errors='surrogateescape'))
        if relative_path.is_absolute() or '..' in relative_path.parts:
            raise OSError(f'invalid remote path: {relative_path}')
        files.append(
            RemoteFile(
                relative_path=relative_path,
                mtime_ns=int(mtime) * 1_000_000_000,
                size=int(size),
                root=root,
            )
        )
    return files


def _backup_remote_file(
    source: NetworkRecsSource,
    file: RemoteFile,
    backup_root: Path,
    catalog: Catalog,
    dry_run: bool,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> FileResult:
    project = file.relative_path.parts[0]
    candidate = _candidate(source, file, project)
    destination = backup_root / 'audio' / file.relative_path
    if _matches_catalog(source, file, destination, catalog):
        return _result(candidate, 'unchanged')
    if dry_run:
        return _result(candidate, 'would_copy')
    previous = destination_state(destination)
    ensure_destination_parent(backup_root, backup_root)
    descriptor, name = tempfile.mkstemp(
        prefix='.baccy-', suffix='.tmp', dir=backup_root
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as output, catalog.without_archive_lock():
            result = _ssh(
                run,
                source.host,
                _read_command(file.root / file.relative_path),
                stdout=output,
            )
            if result.returncode != 0:
                raise OSError(result.stderr.decode(errors='replace').strip())
            output.flush()
            if temporary.stat().st_size != file.size or _remote_metadata(
                run, source.host, file.root / file.relative_path
            ) != (file.mtime_ns, file.size):
                return _result(
                    candidate, 'deferred', 'remote source changed while copying'
                )
            os.utime(temporary, ns=(file.mtime_ns, file.mtime_ns))
            digest = sha256(temporary)
        return commit_snapshot(
            candidate,
            temporary.stat(),
            temporary,
            digest,
            destination,
            previous,
            backup_root,
            catalog,
        )
    finally:
        if temporary.exists():
            temporary.unlink()


def _candidate(
    source: NetworkRecsSource, file: RemoteFile, project: str | None
) -> Candidate:
    network_source = NetworkSource(
        kind='network', name=source.name, mac=source.mac, host=source.host
    )
    return Candidate(
        source=ResolvedSource(source=network_source, root=Path('/network')),
        path=Path('/network') / file.relative_path,
        relative_path=file.relative_path,
        priority=0,
        project=project,
    )


def _matches_catalog(
    source: NetworkRecsSource,
    file: RemoteFile,
    destination: Path,
    catalog: Catalog,
) -> bool:
    record = catalog.latest(source.name, file.relative_path)
    return (
        record is not None
        and record.get('size') == file.size
        and record.get('mtime_ns') == file.mtime_ns
        and matches_destination(destination, record)
    )


def _read_command(relative_path: Path) -> str:
    value = base64.b64encode(relative_path.as_posix().encode()).decode()
    return (
        f'path=$(printf %s {value} | (base64 -D 2>/dev/null || base64 -d)); '
        'cd "$HOME" || exit; exec cat "$path"'
    )


def _remote_metadata(
    run: Callable[..., subprocess.CompletedProcess[bytes]], host: str, path: Path
) -> tuple[int, int]:
    value = base64.b64encode(path.as_posix().encode()).decode()
    result = _ssh(
        run,
        host,
        f'path=$(printf %s {value} | (base64 -D 2>/dev/null || base64 -d)); '
        'cd "$HOME" || exit; file="$path"; '
        'mtime=$(stat -c %Y "$file" 2>/dev/null || stat -f %m "$file") || exit; '
        'size=$(wc -c < "$file") || exit; '
        'printf "%s %s" "$mtime" "$size"',
    )
    if result.returncode != 0:
        raise OSError(result.stderr.decode(errors='replace').strip())
    try:
        mtime, size = map(int, result.stdout.split())
    except ValueError as error:
        raise OSError('invalid remote file metadata') from error
    return mtime * 1_000_000_000, size


def _ssh(
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    host: str,
    command: str,
    **kwargs: object,
) -> subprocess.CompletedProcess[bytes]:
    if 'stdout' not in kwargs:
        kwargs['capture_output'] = True
    else:
        kwargs['stderr'] = subprocess.PIPE
    try:
        return run(
            ['ssh', *_SSH_OPTIONS, host, command],
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
            **kwargs,
        )
    except subprocess.TimeoutExpired as error:
        raise OSError(f'SSH command timed out: {host}') from error


def _result(candidate: Candidate, status: str, detail: str | None = None) -> FileResult:
    return FileResult(
        source=candidate.source.source.name,
        relative_path=candidate.relative_path,
        status=status,
        detail=detail,
    )
