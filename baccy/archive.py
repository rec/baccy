"""Write, inspect and restore local performance directories."""

import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

import tyro
from pydantic import BaseModel, Field, ValidationError
from reccy.runtime.files import write_record
from ufor.assets import RelativeFileLocation
from ufor.base import unique
from ufor.contribution import Contribution

from .copy import write_stream
from .performance import Measurement, Performance, Report
from .recs import open_session_file


class Inventory(BaseModel, frozen=True, extra='forbid'):
    version: Literal[1]
    hosts: list[Report] = Field(min_length=1)

    @property
    def incomplete(self) -> bool:
        return any(h.missing or h.external or h.partial for h in self.hosts)


class Create(BaseModel, frozen=True):
    """Assemble local host contributions into a new directory."""

    destination: Annotated[Path, tyro.conf.Positional]
    contributions: Annotated[list[Path], tyro.conf.Positional]


class Inspect(BaseModel, frozen=True):
    """Read the inventory without checking payload bytes."""

    directory: Annotated[Path, tyro.conf.Positional]


class Verify(Inspect):
    """Check all bytes and resolve references offline."""


class Restore(Inspect):
    """Restore a verified archive to a new directory."""

    destination: Annotated[Path, tyro.conf.Positional]


def archive_command(arguments: list[str]) -> int:
    command = tyro.cli(
        Create | Inspect | Verify | Restore, args=arguments, prog='baccy archive'
    )
    try:
        if isinstance(command, Create):
            result = create(command.destination, command.contributions)
        elif isinstance(command, Restore):
            result = restore(command.directory, command.destination)
        elif isinstance(command, Verify):
            result = verify(command.directory)
        else:
            result = inspect(command.directory)
    except ValidationError as error:
        raise ValueError(
            error.errors(include_input=False, include_url=False)
        ) from error
    summary = result.model_dump(mode='json', exclude_none=True)
    for index, host in enumerate(result.hosts, 1):
        summary['hosts'][index - 1].update(directory=str(index), material=host.material)
    print(json.dumps(summary, indent=2))
    return 3 if result.incomplete else 0


def create(destination: Path, contributions: list[Path]) -> Inventory:
    reports = []
    with _staging(destination) as stage:
        for index, path in enumerate(contributions, 1):
            root = path.parent.resolve(strict=True)
            description = Measurement.read(root, Path(path.name))
            _copy(root, path.name, stage / f'{index}.json', description)
            with (stage / f'{index}.json').open('rb') as stream:
                contribution = Contribution.model_validate_json(stream.read())
            for entry in contribution.files:
                if entry.role == 'session' and destination.resolve().is_relative_to(
                    root / entry.path
                ):
                    raise ValueError('archive outside the session')
            performance = Performance(root, contribution, description)
            report = performance.resolve()
            reports.append(report)
            output = stage / str(index)
            output.mkdir()
            for name, expected in report.files.items():
                target = output / name
                if name in performance.generated:
                    with target.open('xb') as file:
                        file.write(performance.generated[name])
                else:
                    _copy(root, name, target, expected)
        for path, report in zip(contributions, reports, strict=True):
            root = path.parent.resolve(strict=True)
            if Measurement.read(root, Path(path.name)) != report.description:
                raise ValueError(f'contribution changed: {path.name}')
            for name, expected in report.files.items():
                if (
                    name not in report.relocated
                    and Measurement.read(root, Path(name)) != expected
                ):
                    raise ValueError(f'source changed during archive: {name}')
        inventory = Inventory(version=1, hosts=reports)
        write_record(stage / 'inventory.json', inventory)
        verify(stage)
    return inventory


def inspect(directory: Path) -> Inventory:
    with open_session_file(directory, directory / 'inventory.json') as stream:
        result = Inventory.model_validate_json(stream.read())
    unique(
        ((h.contribution.host, h.contribution.run) for h in result.hosts), 'host run'
    )
    for host in result.hosts:
        for name in host.files:
            RelativeFileLocation(path=name)
    return result


def verify(directory: Path) -> Inventory:
    inventory = inspect(directory)
    expected = {'inventory.json'}
    for index, host in enumerate(inventory.hosts, 1):
        root = directory / str(index)
        manifest = Path(f'{index}.json')
        expected.add(manifest.name)
        if Measurement.read(directory, manifest) != host.description:
            raise ValueError(f'content mismatch: {manifest}')
        with open_session_file(directory, directory / manifest) as stream:
            contribution = Contribution.model_validate_json(stream.read())
        for name, measurement in host.files.items():
            expected.add(f'{index}/{name}')
            try:
                current = Measurement.read(root, Path(name))
            except FileNotFoundError as error:
                raise ValueError(f'missing payload: {index}/{name}') from error
            if current != measurement:
                raise ValueError(f'content mismatch: {index}/{name}')
        actual = Performance(root, contribution, host.description, host).resolve()
        if actual != host:
            raise ValueError(
                f'inventory does not match contribution {index}: {actual.missing}'
            )
    _check_tree(directory, expected)
    return inventory


def restore(directory: Path, destination: Path) -> Inventory:
    if destination.resolve().is_relative_to(directory.resolve()):
        raise ValueError('restore outside the archive')
    inventory = verify(directory)
    with _staging(destination) as stage:
        for index, host in enumerate(inventory.hosts, 1):
            _copy(directory, f'{index}.json', stage / f'{index}.json', host.description)
            output = stage / str(index)
            output.mkdir()
            for name, expected in host.files.items():
                _copy(directory / str(index), name, output / name, expected)
        write_record(stage / 'inventory.json', inventory)
        verify(stage)
    return inventory


def _check_tree(directory: Path, expected: set[str]) -> None:
    pending = [directory]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise ValueError(f'unexpected link: {entry.path}')
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif path.relative_to(directory).as_posix() not in expected:
                    raise ValueError(f'unlisted file: {entry.path}')


def _copy(root: Path, name: str, target: Path, expected: Measurement) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open_session_file(root, root / name) as source, target.open('xb') as output:
        digest, _ = write_stream(source, output, expected.byte_length)
        if source.read(1) or digest != expected.sha256:
            raise ValueError(f'source changed while copying: {name}')
        output.flush()
        os.fsync(output.fileno())


@contextmanager
def _staging(destination: Path) -> Generator[Path]:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f'destination exists: {destination}')
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / 'performance'
        stage.mkdir()
        yield stage
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f'destination exists: {destination}')
        stage.rename(destination)
