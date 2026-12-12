"""Resolve one offline host contribution without loading executable providers."""

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Self

from pydantic import BaseModel, Field
from ufor import journal, library
from ufor.assets import Asset, ContentIdentity, RelativeFileLocation
from ufor.broadcast import BroadcastScore
from ufor.codec import parse_score, score_toml
from ufor.contribution import Contribution
from ufor.recording import RecordingScore

from .recs import open_session_file


class Measurement(BaseModel, frozen=True, extra='forbid'):
    byte_length: int = Field(ge=0, strict=True)
    sha256: str = Field(pattern='^[0-9a-f]{64}$')

    @classmethod
    def read(cls, root: Path, path: Path) -> Self:
        with open_session_file(root, root / path) as stream:
            size = os.fstat(stream.fileno()).st_size
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        return cls(byte_length=size, sha256=digest)


class Report(BaseModel, frozen=True, extra='forbid'):
    contribution: Contribution
    description: Measurement
    files: dict[str, Measurement]
    continuations: dict[str, str]
    dependencies: dict[str, dict[str, str]]
    relocated: dict[str, str]
    partial: list[str]
    missing: list[str]
    external: list[str]

    @property
    def material(self) -> dict[str, str]:
        """Conservative assessment of each declared entry point."""
        result: dict[str, str] = {}
        for entry in self.contribution.files:
            path = entry.path
            if entry.role == 'session':
                prefix = path + '/'
                if not any(
                    n in self.files
                    for n in (
                        prefix + 'recording.toml',
                        prefix + 'session-record.jsonl',
                    )
                ):
                    result[path] = 'missing'
                elif any(n.startswith(prefix) for n in self.partial + self.missing):
                    result[path] = 'partial evidence'
                else:
                    result[path] = 'recorded evidence'
            elif path not in self.files:
                result[path] = (
                    'external'
                    if path.lower().endswith('.py') and entry.role == 'score'
                    else 'missing'
                )
            elif entry.role == 'score':
                result[path] = (
                    'incomplete inputs'
                    if self.external or self.missing or self.partial
                    else 'replay inputs'
                )
            elif entry.role == 'asset':
                result[path] = 'input'
            else:
                result[path] = 'recorded evidence'
        return result


class Performance:
    """Discover the same dependency graph at capture time and after relocation."""

    def __init__(
        self,
        root: Path,
        contribution: Contribution,
        description: Measurement,
        verified: Report | None = None,
    ) -> None:
        self.root = root
        self.contribution = contribution
        self.description = description
        self.verified = verified
        self.continuations: dict[str, str] = {}
        self.files: dict[str, Measurement] = {}
        self.generated: dict[str, bytes] = {}
        self.partial: set[str] = set()
        self.missing: set[str] = set()
        self.external = set(contribution.external)
        self.sessions: list[Path] = []
        self.linked: set[Path] = set()
        self.scores: list[Path] = []

    def resolve(self) -> Report:
        for entry in self.contribution.files:
            path = Path(entry.path)
            if entry.role == 'session':
                self.sessions.append(path)
            elif entry.role == 'score':
                self.scores.append(path)
                if entry.content and path.suffix.casefold() != '.py':
                    self._measure(path, entry.content)
            else:
                self._measure(path, entry.content)
        seen: set[Path] = set()
        while self.sessions:
            session = self.sessions.pop()
            if session not in seen:
                seen.add(session)
                self._session(session)
        dependencies = self._library()
        for directory in self.linked:
            index = (directory / 'recording.toml').as_posix()
            if index not in self.files:
                self.missing.add(index)
        relocated = {}
        for name, data in self.generated.items():
            if name in self.files:
                raise ValueError(f'generated index collides with input: {name}')
            relocated[name] = Path(name).with_name('recording.toml').as_posix()
            self.files[name] = Measurement(
                byte_length=len(data), sha256=hashlib.sha256(data).hexdigest()
            )
        return Report(
            contribution=self.contribution,
            description=self.description,
            files=self.files,
            continuations=self.continuations,
            dependencies=dependencies,
            relocated=relocated,
            partial=sorted(self.partial),
            missing=sorted(self.missing),
            external=sorted(self.external),
        )

    def _measure(
        self,
        path: Path,
        expected: ContentIdentity | None = None,
        *,
        optional: bool = False,
    ) -> bool:
        name = RelativeFileLocation(path=path.as_posix()).path
        if name not in self.files:
            if self.verified is None:
                try:
                    measured = Measurement.read(self.root, path)
                except FileNotFoundError:
                    measured = None
            else:
                measured = self.verified.files.get(name)
            if measured is None:
                if not optional:
                    self.missing.add(name)
                return False
            self.files[name] = measured
        actual = self.files[name]
        if expected and (
            expected.byte_length not in (None, actual.byte_length)
            or expected.sha256 not in (None, actual.sha256)
        ):
            raise ValueError(f'content mismatch: {name}')
        return True

    def _session(self, directory: Path) -> None:
        index = directory / 'recording.toml'
        log = directory / 'session-record.jsonl'
        indexed = self._measure(index, optional=True)
        if self._measure(log, optional=indexed):
            self._journal(log)
        if not indexed:
            return
        with open_session_file(self.root, self.root / index) as stream:
            score = parse_score(stream.read().decode())
        if not isinstance(score, RecordingScore):
            raise ValueError(f'expected recording: {index}')
        if score.body.state != 'sealed':
            self.partial.add(f'{index}: open recording')
            for item in score.body.unfinished_files:
                name = RelativeFileLocation(path=item.journal_path).path
                self.partial.add(f'{index}: unfinished {name}')
                self._measure(directory / name)
        self._assets(index, score)
        body = score.body
        previous = (
            self._link(directory, body.continued_from) if body.continued_from else None
        )
        following = [p for v in body.continued_at if (p := self._link(directory, v))]
        updated = body.model_copy(
            update={'continued_from': previous, 'continued_at': following}
        )
        portable = score.model_copy(update={'body': updated})
        self.generated[(directory / 'portable.toml').as_posix()] = score_toml(
            portable
        ).encode()

    def _link(self, directory: Path, value: str) -> str | None:
        link = Path(value)
        if link.name not in {'recording.toml', 'session-record.jsonl'}:
            raise ValueError(f'invalid continuation in {directory}')
        if link.is_absolute():
            key = hashlib.sha256(str(link.parent).encode()).hexdigest()
            if self.verified is None:
                normalized = Path(os.path.normpath(link.parent))
                name = (
                    normalized.relative_to(self.root).as_posix()
                    if normalized.is_relative_to(self.root)
                    else None
                )
            else:
                name = self.verified.continuations.get(key)
            if not name:
                self.external.add(f'{directory}: external continuation {key}')
                return None
            self.continuations[key] = name
            target = Path(RelativeFileLocation(path=name).path)
        else:
            target = Path(os.path.normpath(directory / link.parent))
            if '..' in target.parts:
                self.external.add(f'{directory}: continuation outside contribution')
                return None
            RelativeFileLocation(path=target.as_posix())
        if link.name == 'recording.toml':
            self.linked.add(target)
        self.sessions.append(target)
        return Path(os.path.relpath(target / 'portable.toml', directory)).as_posix()

    def _journal(self, path: Path) -> None:
        opened: dict[tuple[str, str], str] = {}
        finished: set[tuple[str, str]] = set()
        footer = False
        version = None
        with open_session_file(self.root, self.root / path) as stream:
            for number, line in enumerate(stream, 1):
                if not line.endswith(b'\n'):
                    self.partial.add(f'{path}: interrupted line {number}')
                    break
                record = json.loads(line)
                if not isinstance(record, dict) or footer:
                    raise ValueError(f'invalid journal: {path}:{number}')
                kind = record.get('type')
                if not isinstance(kind, str) or (
                    number > 1 and kind in {'header', 'import'}
                ):
                    raise ValueError(f'invalid journal event: {path}:{number}')
                if number == 1:
                    if kind not in {'header', 'import'}:
                        raise ValueError(f'missing header: {path}')
                    version = record.get('version')
                    if 'version' in record and type(version) is not int:
                        raise ValueError(f'invalid journal version: {path}')
                    if journal.journal_format(kind, version) == 'unsupported':
                        self.partial.add(
                            f'{path}: unsupported {kind} version {version}'
                        )
                        return
                if kind == 'footer':
                    footer = True
                for field in ('continued_from', 'continued_at'):
                    if (value := record.get(field)) is not None:
                        if not isinstance(value, str):
                            raise ValueError(f'invalid continuation: {path}:{number}')
                        self._link(path.parent, value)
                if kind not in {'file_started', 'file_finished', 'file_discarded'}:
                    continue
                name = RelativeFileLocation(path=record.get('path')).path
                identity = record.get('stream_id')
                if not isinstance(identity, str):
                    raise ValueError(f'missing stream identity: {path}:{number}')
                start = journal.apply_file_event(opened, kind, identity, name, name)
                if kind == 'file_finished':
                    if (identity, name) in finished:
                        raise ValueError(f'duplicate finish: {path}:{number}')
                    finished.add((identity, name))
                    if start is None:
                        self.partial.add(f'{path}: unpaired finish {name}')
                    if journal.requires_quantity(version) or journal.is_audio_record(
                        record
                    ):
                        journal.stored_count(
                            version,
                            record.get('quantity_count'),
                            record.get('frame_count'),
                        )
                    self._measure(path.parent / name)
        if not footer:
            self.partial.add(f'{path}: missing footer')
        for name in opened.values():
            self.partial.add(f'{path}: unfinished {name}')
            self._measure(path.parent / name)

    def _assets(self, path: Path, score: BaseModel) -> None:
        for asset in _score_assets(score):
            location = asset.location
            if isinstance(location, RelativeFileLocation):
                self._measure(path.parent / location.path, asset.content)
            else:
                self.external.add(f'{path}: {asset.name} ({location.kind})')

    def _library(self) -> dict[str, dict[str, str]]:
        entries: dict[Path, library.Entry] = {}
        host = self.contribution.host
        while self.scores:
            path = self.scores.pop()
            if path in entries:
                continue
            if path.suffix.casefold() == '.py':
                self.external.add(f'{path}: Python provider')
                continue
            if not self._measure(path):
                continue
            with open_session_file(self.root, self.root / path) as stream:
                score = parse_score(
                    stream.read().decode(), 'json' if path.suffix == '.json' else 'toml'
                )
            self._assets(path, score)
            if isinstance(score, BroadcastScore):
                for source in score.body.sources:
                    self.external.add(
                        f'{path}: {source.name} ({source.kind} programme source)'
                    )
            if isinstance(score, RecordingScore) and (
                score.body.continued_at
                or score.body.continued_from
                or score.body.state != 'sealed'
            ):
                self.partial.add(
                    f'{path}: supply the session directory for capture evidence'
                )
            entry = library.Entry(
                library=host,
                address='/' + path.as_posix(),
                name=score.name,
                tags=score.tags,
                score=score,
                sha256=self.files[path.as_posix()].sha256,
            )
            entries[path] = entry
            for _, ref in library.references(score):
                if ref.path:
                    key = library.relative_key(host, entry.address, ref.path)
                    self.scores.append(Path(key.split(':/', 1)[1]))
        resolved = library.Library(list(entries.values()))
        for diagnostic in resolved.diagnostics:
            self.missing.add(f'{diagnostic.address}: {diagnostic.message}')
        return {e.key: e.dependencies for e in resolved.entries.values()}


def _score_assets(value: object) -> Iterator[Asset]:
    if isinstance(value, Asset):
        yield value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _score_assets(getattr(value, name))
    elif isinstance(value, list | dict):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _score_assets(item)
