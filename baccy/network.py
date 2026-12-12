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
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import chain
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, Field

from .catalog import Catalog
from .copy import (
    commit_snapshot,
    destination_state,
    ensure_destination_parent,
    matches_destination,
    sha256,
    source_owner,
)
from .models import Candidate, FileResult, NetworkSource, ResolvedSource
from .recs import files_being_written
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
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.run = run
        self.verbose = verbose
        self.sleep = sleep
        self.stopping = threading.Event()
        self.rejected: set[str] = set()
        self.retry_after: dict[str, float] = {}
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
        try:
            nodes = _network_nodes(self.run)
        except (OSError, subprocess.TimeoutExpired) as error:
            _LOGGER.warning('ARP discovery failed: %s', error)
            self.unavailable_sources = []
            return []
        present = {mac for mac, _ in nodes}
        self.unavailable_sources = [
            source for mac, source in self.sources.items() if mac not in present
        ]
        for cache in (self.sources, self.machines, self.retry_after):
            for key in cache.keys() - present:
                del cache[key]
        self.rejected.intersection_update(present)
        for mac, host in nodes:
            if mac in self.rejected or time.monotonic() < self.retry_after.get(mac, 0):
                continue
            if (source := self.sources.get(mac)) is not None:
                active.append(source.model_copy(update={'host': host}))
                self.sources[mac] = active[-1]
                self.machines[mac] = NetworkMachine(mac=mac, host=host)
                continue
            if mac in self.machines:
                self.machines[mac] = NetworkMachine(mac=mac, host=host)
                pending.append((mac, host))
                continue
            self._log('network host %s (%s) discovered', host, mac)
            pending.append((mac, host))
        if pending:
            with ThreadPoolExecutor(max_workers=min(len(pending), 8)) as executor:
                probes = [
                    (mac, host, executor.submit(self._probe_recs, host, mac))
                    for mac, host in pending
                ]
                for mac, host, probe in probes:
                    try:
                        result = probe.result()
                    except OSError as error:
                        self.retry_after[mac] = time.monotonic() + 30
                        self.probe_failures.append(
                            (NetworkMachine(mac=mac, host=host), str(error))
                        )
                        continue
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
                        self.rejected.add(mac)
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
                        self.retry_after[mac] = time.monotonic() + 30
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
        result = _ssh(self.run, host, 'test -d "$HOME/recs"', probe=True)
        for delay in (2.0, 4.0):
            if not _is_connection_failure(result):
                break
            self._log(
                'network SSH unavailable for %s (%s); retrying in %s seconds',
                host,
                mac,
                int(delay),
            )
            if self.sleep is None:
                if self.stopping.wait(delay):
                    break
            else:
                self.sleep(delay)
            result = _ssh(self.run, host, 'test -d "$HOME/recs"', probe=True)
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
        with (
            RecsMonitor(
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
            ) as monitor,
            ExitStack() as stack,
        ):
            return _backup_network_source(
                source, backup_root, catalog, dry_run, monitor.run, stack
            )
    except (BackupPaused, OSError) as error:
        return [FileResult(source=source.name, status='deferred', detail=str(error))]


def _backup_network_source(
    source: NetworkRecsSource,
    backup_root: Path,
    catalog: Catalog,
    dry_run: bool,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    stack: ExitStack,
) -> list[FileResult]:
    listings: dict[Path, BinaryIO] = {}
    counts: Counter[Path] = Counter()
    journals: list[RemoteFile] = []
    results: list[FileResult] = []
    for root in dict.fromkeys([*source.extra_roots, Path('recs')]):
        try:
            with catalog.without_archive_lock():
                listing = stack.enter_context(tempfile.TemporaryFile())
                result = _ssh(
                    run,
                    source.host,
                    f'cd "$HOME" && cd {shlex.quote(root.as_posix())} || exit\n'
                    + _LIST_RECS_FILES,
                    stdout=listing,
                )
                if result.returncode:
                    raise OSError(result.stderr.decode(errors='replace').strip())
                root_counts: Counter[Path] = Counter()
                root_journals: list[RemoteFile] = []
                for file in _recs_files(listing, root):
                    root_counts[file.relative_path] += 1
                    if file.relative_path.name == 'session-record.jsonl':
                        root_journals.append(file)
                counts.update(root_counts)
                root_counts.clear()
                journals.extend(root_journals)
                listings[root] = listing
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
    sessions = {f.relative_path.parent for f in journals}
    payloads = (
        f
        for r, s in listings.items()
        for f in _recs_files(s, r)
        if f.relative_path.name != 'session-record.jsonl'
    )
    active: set[Path] = set()
    uncertain: set[Path] = set()
    for file in chain(journals, payloads):
        is_journal = file.relative_path.name == 'session-record.jsonl'
        if is_journal:
            uncertain.add(file.relative_path.parent)
        elif file.relative_path.suffix.casefold() in {'.wav', '.flac'} and (
            file.relative_path in active
            or any(p in uncertain for p in file.relative_path.parents)
        ):
            results.append(
                FileResult(
                    source=source.name,
                    relative_path=file.relative_path,
                    status='deferred',
                    detail='remote recording active or journal unavailable',
                )
            )
            continue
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
        del counts[file.relative_path]
        try:
            result = _backup_remote_file(
                source,
                file,
                backup_root,
                catalog,
                dry_run,
                run,
                next((p for p in file.relative_path.parents if p in sessions), None),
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
        if is_journal and result.status in {'copied', 'unchanged'}:
            archive = (backup_root / 'audio').resolve()
            try:
                pending = files_being_written(archive / file.relative_path.parent)
            except (OSError, ValueError):
                continue
            active.update(p.relative_to(archive) for p in pending)
            uncertain.discard(file.relative_path.parent)
    return results


def _network_nodes(
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> list[tuple[str, str]]:
    result = run(['arp', '-an'], capture_output=True, check=False, timeout=5)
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


def _recs_files(listing: BinaryIO, root: Path) -> Iterator[RemoteFile]:
    listing.seek(0)
    fields = _listing_fields(listing)
    for path in fields:
        relative_path = Path(path.decode(errors='surrogateescape'))
        if (
            not relative_path.parts
            or relative_path.is_absolute()
            or '..' in relative_path.parts
        ):
            raise OSError(f'invalid remote path: {relative_path}')
        try:
            mtime = int(next(fields))
            size = int(next(fields))
        except (StopIteration, ValueError) as error:
            raise OSError('invalid remote file metadata') from error
        if size < 0:
            raise OSError('negative remote file size')
        yield RemoteFile(
            relative_path=relative_path,
            mtime_ns=mtime * 1_000_000_000,
            size=size,
            root=root,
        )


def _listing_fields(listing: BinaryIO) -> Iterator[bytes]:
    tail = b''
    while chunk := listing.read(65536):
        fields = (tail + chunk).split(b'\0')
        tail = fields.pop()
        if len(tail) > 65536:
            raise OSError('oversized remote file field')
        yield from fields
    if tail:
        raise OSError('remote recs file list is incomplete')


def _backup_remote_file(
    source: NetworkRecsSource,
    file: RemoteFile,
    backup_root: Path,
    catalog: Catalog,
    dry_run: bool,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    session: Path | None,
) -> FileResult:
    candidate = _candidate(source, file, session)
    destination = backup_root / 'audio' / file.relative_path
    if _matches_catalog(candidate, file, destination, catalog):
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
    source: NetworkRecsSource, file: RemoteFile, session: Path | None
) -> Candidate:
    network_source = NetworkSource(
        kind='network', name=source.name, mac=source.mac, host=source.host
    )
    return Candidate(
        source=ResolvedSource(source=network_source, root=file.root),
        path=Path('/network') / file.relative_path,
        relative_path=file.relative_path,
        priority=0,
        session=session,
    )


def _matches_catalog(
    candidate: Candidate,
    file: RemoteFile,
    destination: Path,
    catalog: Catalog,
) -> bool:
    record = catalog.latest(candidate.source.source.name, file.relative_path)
    return (
        record is not None
        and record.get('owner') == source_owner(candidate)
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
    *,
    stdout: BinaryIO | None = None,
    probe: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    try:
        args = ['ssh', *_SSH_OPTIONS, host, command]
        if probe:
            return run(args, capture_output=True, check=False, timeout=4)
        return run(args, timeout=_COMMAND_TIMEOUT_SECONDS, stdout=stdout)
    except subprocess.TimeoutExpired as error:
        raise OSError(f'SSH command timed out: {host}') from error


def _result(candidate: Candidate, status: str, detail: str | None = None) -> FileResult:
    return FileResult(
        source=candidate.source.source.name,
        relative_path=candidate.relative_path,
        status=status,
        detail=detail,
    )
