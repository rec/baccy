import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated

import tyro
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field

from .application import Application, DaemonApplication
from .backup import run_backup
from .config import load_or_default
from .destination_checks import test_destinations
from .importer import import_recs
from .listing import list_present_uploads
from .models import BackupSummary, FileResult, Settings
from .network import NetworkDiscovery
from .rename import rename_files, renamed_files
from .service_cli import request_daemon_sync, service
from .sync import sync
from .watch import watch


class BackupCommand(BaseModel, frozen=True):
    pass


class WatchCommand(BackupCommand):
    """Run backup passes until interrupted."""


class ImportCommand(BaseModel, frozen=True):
    directories: Annotated[list[Path], tyro.conf.Positional]
    copy_directories: Annotated[bool, tyro.conf.arg(name='copy')] = False
    project: str | None = None


class SyncCommand(BaseModel, frozen=True):
    """Reconcile remote files. --verify hashes remote content and may be slow."""

    directories: Annotated[list[Path], tyro.conf.Positional] = Field(
        default_factory=list
    )
    verify: bool = False


class TestCommand(BaseModel, frozen=True):
    """Test access to configured upload destinations."""


class ListCommand(BaseModel, frozen=True):
    """List present remote files that current upload rules can produce."""


class RenameCommand(BaseModel, frozen=True):
    pattern: Annotated[str, tyro.conf.Positional]
    replacement: Annotated[str, tyro.conf.Positional]
    regular_expression: Annotated[bool, tyro.conf.arg(name='re')] = False
    quiet: bool = False
    yes: bool = False


class SummaryReporter:
    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        self.previous: BackupSummary | None = None

    def print(self, summary: BackupSummary) -> None:
        value = _visible_summary(summary, self.verbose)
        if value != self.previous:
            _print_summary(value, verbose=True)
            self.previous = value


class DaemonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        value: dict[str, object] = {
            'timestamp': datetime.fromtimestamp(record.created, UTC).strftime(
                '%Y-%m-%dT%H:%M:%SZ'
            ),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }
        if exc_info := record.exc_info:
            value['exception'] = self.formatException(exc_info)
        return json.dumps(value, separators=(',', ':'))


def main(argv: list[str] | None = None) -> int:
    try:
        return _dispatch(sys.argv[1:] if argv is None else argv)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1


def _dispatch(arguments: list[str]) -> int:
    if arguments[:1] == ['archive']:
        from .archive import archive_command

        return archive_command(arguments[1:])
    if not arguments or arguments[0] in {'-h', '--help'}:
        print(_usage())
        return 0
    prefix = 0
    while prefix < len(arguments):
        value = arguments[prefix]
        if value == '--config':
            prefix += 2
        elif value.startswith('--config=') or value in {
            '--daemon',
            '--dry-run',
            '-d',
            '--verbose',
            '-v',
        }:
            prefix += 1
        else:
            break
    global_args = arguments[:prefix]
    arguments = arguments[prefix:]
    if arguments and arguments[0] in {'-h', '--help'}:
        print(_usage())
        return 0
    try:
        config, daemon, _ = _config(global_args)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    dry_run, _ = _dry_run(global_args)
    verbose = '--verbose' in global_args or '-v' in global_args
    if not arguments:
        print(_usage())
        return 0
    command, rest = arguments[0], arguments[1:]
    if command == 'backup':
        value = tyro.cli(BackupCommand, args=rest, prog='baccy backup')
        return _backup(value, config, dry_run)
    if command == 'watch':
        value = tyro.cli(WatchCommand, args=rest, prog='baccy watch')
        return _watch(value, config, dry_run)
    if command == 'import':
        value = tyro.cli(ImportCommand, args=rest, prog='baccy import')
        return _import(value, config, dry_run)
    if command == 'sync':
        value = tyro.cli(SyncCommand, args=rest, prog='baccy sync')
        return _sync(value, config, dry_run, daemon)
    if command == 'test':
        value = tyro.cli(TestCommand, args=rest, prog='baccy test')
        return _test(value, config, dry_run)
    if command == 'list':
        value = tyro.cli(ListCommand, args=rest, prog='baccy list')
        return _list(value, config, dry_run)
    if command == 'rename':
        value = tyro.cli(RenameCommand, args=rest, prog='baccy rename')
        return _rename(value, config, dry_run)
    if command == 'service':
        return service(rest, config, dry_run, verbose)
    if command == 'install':
        return service(['install', *rest], config, dry_run, verbose)
    print(f'unknown command: {command}', file=sys.stderr)
    print(_usage(), file=sys.stderr)
    return 2


def _backup(command: BackupCommand, config: Path, dry_run: bool) -> int:
    settings = load_or_default(config)
    try:
        summary = run_backup(settings, dry_run=dry_run)
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    _print_summary(summary, settings.verbose)
    return _summary_exit_code(summary)


def _watch(command: WatchCommand, config: Path, dry_run: bool) -> int:
    settings = load_or_default(config)
    network = NetworkDiscovery(verbose=settings.verbose)
    reporter = SummaryReporter(settings.verbose)

    if os.environ.get('BACCY_DAEMON') == '1':
        application = DaemonApplication()
        _configure_daemon_logging()
        pass_kind = 'backup'

        def reconcile(value: Settings) -> BackupSummary:
            nonlocal pass_kind
            pass_kind = 'sync'
            return sync([], value, dry_run, stop=network.stopping)

        def action(value: Settings, network_only: bool = False) -> BackupSummary:
            nonlocal pass_kind
            pass_kind = 'network' if network_only else 'backup'
            return run_backup(
                value,
                dry_run=dry_run,
                network=network,
                network_only=network_only,
                recognize=(
                    partial(
                        application.record_recognized_sources, network_only=network_only
                    )
                    if value.verbose
                    else None
                ),
                recognize_machines=(
                    application.record_recognized_machines if value.verbose else None
                ),
                on_write=_report_write,
            )

        application.start()
        try:
            watch(
                settings,
                stop=network.stopping,
                trigger=application.sync_requested,
                reconcile=reconcile,
                network_action=lambda value: action(value, True),
                action=action,
                report=lambda summary: _report(application, summary, pass_kind),
            )
        finally:
            application.close()
    else:

        def action(value: Settings, network_only: bool = False) -> BackupSummary:
            return run_backup(
                value, dry_run=dry_run, network=network, network_only=network_only
            )

        watch(
            settings,
            stop=network.stopping,
            network_action=lambda value: action(value, True),
            action=action,
            report=reporter.print,
        )
    return 0


def _import(command: ImportCommand, config: Path, dry_run: bool) -> int:
    settings = load_or_default(config)

    def progress(message: str) -> None:
        print(f'import {message}', file=sys.stderr, flush=True)

    try:
        summary = import_recs(
            command.directories,
            settings,
            command.copy_directories,
            command.project,
            dry_run,
            on_progress=progress,
        )
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    _print_summary(summary, verbose=True, show_status=True)
    return _summary_exit_code(summary)


def _sync(command: SyncCommand, config: Path, dry_run: bool, daemon: bool) -> int:
    if daemon and not dry_run and not command.verify:
        if command.directories:
            print('--daemon sync does not accept directories', file=sys.stderr)
            return 2
        if error := request_daemon_sync(Application().control_endpoint):
            print(f'could not request baccy daemon sync: {error}', file=sys.stderr)
            return 1
        return 0
    settings = load_or_default(config)
    try:
        summary = sync(command.directories, settings, dry_run, command.verify)
    except (BotoCoreError, ClientError, OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    _print_summary(summary, settings.verbose)
    return _summary_exit_code(summary)


def _test(command: TestCommand, config: Path, dry_run: bool) -> int:
    if dry_run:
        print('--dry-run is not supported for test', file=sys.stderr)
        return 2
    failures = test_destinations(load_or_default(config))
    if failures:
        print('\n'.join(failures), file=sys.stderr)
        return -1
    print('ok')
    return 0


def _list(command: ListCommand, config: Path, dry_run: bool) -> int:
    if dry_run:
        print('--dry-run is not supported for list', file=sys.stderr)
        return 2
    try:
        rows, failures = list_present_uploads(load_or_default(config))
    except (
        BotoCoreError,
        ClientError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        print(f'could not list uploads: {error}', file=sys.stderr)
        return 1
    print('\n'.join(rows))
    for failure in failures:
        print(f'incomplete inventory: {failure}', file=sys.stderr)
    return int(bool(failures))


def _rename(command: RenameCommand, config: Path, dry_run: bool) -> int:
    try:
        settings = load_or_default(config)
        files = renamed_files(
            settings,
            command.pattern,
            command.replacement,
            command.regular_expression,
        )
    except (OSError, ValueError, re.error) as error:
        print(error, file=sys.stderr)
        return 2
    if not command.quiet:
        for value in files:
            print(f'{value.source} -> {value.replacement.name}')
    if dry_run:
        return 0
    if not command.yes:
        prompt = input(f'Rename these {len(files)} files? (y/N)')
        if not prompt.startswith(('y', 'Y')):
            return 0
    try:
        if not rename_files(
            settings,
            files,
            command.pattern,
            command.replacement,
            command.regular_expression,
        ):
            print(
                f'rename failed; see {settings.backup_root / "events.jsonl"}',
                file=sys.stderr,
            )
            return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print('Done')
    return 0


def _dry_run(arguments: list[str]) -> tuple[bool, list[str]]:
    flags = {'-d', '--dry-run'}
    return any(argument in flags for argument in arguments), [
        argument for argument in arguments if argument not in flags
    ]


def _config(arguments: list[str]) -> tuple[Path, bool, list[str]]:
    config: Path | None = None
    daemon = False
    values: list[str] = []
    iterator = iter(arguments)
    for value in iterator:
        if value == '--config':
            try:
                config = Path(next(iterator))
            except StopIteration as error:
                raise ValueError('--config requires a path') from error
        elif value.startswith('--config='):
            config = Path(value.removeprefix('--config='))
        elif value == '--daemon':
            daemon = True
        else:
            values.append(value)
    if daemon:
        if config is not None:
            raise ValueError('--daemon cannot be used with --config')
        return _daemon_config(), True, values
    if config is not None:
        return config, False, values
    return _daemon_config(), True, values


def _daemon_config() -> Path:
    path = Application().paths.metadata
    try:
        metadata = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise ValueError(f'baccy daemon metadata does not exist: {path}') from error
    except json.JSONDecodeError as error:
        raise ValueError(f'invalid baccy daemon metadata: {path}') from error
    argv = metadata.get('argv')
    if not isinstance(argv, list) or not all(isinstance(value, str) for value in argv):
        raise ValueError(f'invalid baccy daemon metadata: {path}')
    for index, value in enumerate(argv):
        if value == '--config' and index + 1 < len(argv):
            return Path(argv[index + 1])
        if value.startswith('--config='):
            return Path(value.removeprefix('--config='))
    raise ValueError(f'baccy daemon configuration is missing: {path}')


def _print_summary(
    summary: BackupSummary, verbose: bool = False, *, show_status: bool = False
) -> None:
    value = _visible_summary(summary, verbose)
    lines = []
    for result in value.results:
        path = (
            f'{result.destination}/{result.relative_path.as_posix()}'
            if result.destination is not None and result.relative_path is not None
            else result.relative_path.as_posix()
            if result.relative_path is not None
            else result.source
        )
        if show_status or result.status in {
            'failed',
            'deferred',
            'unavailable',
            'diagnostic',
        }:
            detail = f' ({result.detail})' if result.detail else ''
            lines.append(f'{result.status}: {path}{detail}')
        elif result.relative_path is not None:
            lines.append(path)
    print('\n'.join(lines) if lines else '(no files)')


def _summary_exit_code(summary: BackupSummary) -> int:
    if summary.failed or summary.unavailable:
        return 1
    return 3 if summary.deferred else 0


def _report(application: Application, summary: BackupSummary, pass_kind: str) -> None:
    summary = _visible_summary(summary, False)
    for result in summary.results:
        _print_daemon_result(result)
    application.record_summary(summary, pass_kind=pass_kind)


def _report_write(result: FileResult) -> None:
    _print_daemon_result(result)


def _print_daemon_result(result: FileResult) -> None:
    print(
        json.dumps(
            {
                'timestamp': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
                **result.model_dump(mode='json', exclude_none=True),
            },
            separators=(',', ':'),
        )
    )


def _configure_daemon_logging() -> None:
    formatter = DaemonLogFormatter()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)


def _visible_summary(summary: BackupSummary, verbose: bool) -> BackupSummary:
    if verbose:
        return summary
    return summary.model_copy(
        update={
            'results': [
                result for result in summary.results if result.status != 'unchanged'
            ]
        }
    )


def _usage() -> str:
    return (
        'Usage: baccy [--config PATH|--daemon] [--dry-run|-d] [--verbose|-v] '
        '{backup,watch,import,sync,test,list,rename,install,service} ...'
        '\n       baccy archive {create,inspect,verify,restore} ...'
    )
