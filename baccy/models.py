from __future__ import annotations

from collections import Counter
from ipaddress import IPv6Address
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .match import validate_match


class PathSource(BaseModel, frozen=True):
    kind: Literal['path']
    name: str
    path: Path
    include: list[str] = Field(default_factory=lambda: ['**'])
    exclude: list[str] = Field(default_factory=list)

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or '/' in value or value in {'.', '..'}:
            raise ValueError('source name must be a non-empty path component')
        return value


def _relative_root(value: Path) -> Path:
    if value.is_absolute() or '..' in value.parts:
        raise ValueError('source selection root must be relative')
    return value


class VolumeSource(BaseModel, frozen=True):
    kind: Literal['volume']
    name: str
    uuid: str
    relative_path: Path = Path('.')
    expected_name: str | None = None
    include: list[str] = Field(default_factory=lambda: ['**'])
    exclude: list[str] = Field(default_factory=list)

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or '/' in value or value in {'.', '..'}:
            raise ValueError('source name must be a non-empty path component')
        return value

    @field_validator('relative_path')
    @classmethod
    def validate_path(cls, value: Path) -> Path:
        return _relative_root(value)

    @field_validator('uuid')
    @classmethod
    def validate_uuid(cls, value: str) -> str:
        if not value:
            raise ValueError('volume UUID must not be empty')
        return value


class NetworkSource(BaseModel, frozen=True):
    kind: Literal['network']
    name: str
    mac: str
    host: str
    include: list[str] = Field(default_factory=lambda: ['**'])
    exclude: list[str] = Field(default_factory=list)


Source = PathSource | VolumeSource | NetworkSource


class SshDestination(BaseModel, frozen=True):
    kind: Literal['ssh']
    address: str

    @property
    def host(self) -> str:
        if '[' in self.address:
            prefix, _, value = self.address.partition('[')
            return prefix + value.partition(']')[0]
        return self.address.partition(':')[0]

    @property
    def scp_host(self) -> str:
        if '[' in self.address:
            return self.address.partition(']:')[0] + ']'
        return self.host

    @property
    def root(self) -> str:
        return (
            self.address.partition(']:')[2]
            if '[' in self.address
            else self.address.partition(':')[2]
        )

    @field_validator('address')
    @classmethod
    def validate_address(cls, value: str) -> str:
        if '[' in value:
            prefix, opening, rest = value.partition('[')
            host, separator, path = rest.partition(']:')
            if (
                not opening
                or not separator
                or (prefix and (not prefix[:-1] or prefix.count('@') != 1))
            ):
                raise ValueError('SSH address must be HOST:PATH or USER@[IPv6]:PATH')
            try:
                IPv6Address(host)
            except ValueError as error:
                raise ValueError('invalid bracketed SSH IPv6 host') from error
        else:
            host, separator, path = value.partition(':')
            if not host or not separator or ']' in host:
                raise ValueError('SSH address must be HOST:PATH or USER@[IPv6]:PATH')
        if not path or ' ' in value or not PurePosixPath(path).is_absolute():
            raise ValueError('SSH address path must be absolute and contain no spaces')
        return value

    model_config = {'extra': 'forbid'}


class S3Destination(BaseModel, frozen=True):
    kind: Literal['s3']
    bucket: str
    endpoint_url: str | None = None
    prefix: str = ''
    max_bandwidth: int = Field(default=1_000_000, gt=0)

    @field_validator('bucket')
    @classmethod
    def validate_bucket(cls, value: str) -> str:
        if not value or '/' in value:
            raise ValueError('S3 bucket must be a non-empty bucket name')
        return value

    @field_validator('prefix')
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('S3 prefix must be a relative path')
        return value.strip('/')

    model_config = {'extra': 'forbid'}


Destination = Annotated[SshDestination | S3Destination, Field(discriminator='kind')]


def parse_destination(value: str, max_bandwidth: int = 1_000_000) -> Destination:
    kind, separator, address = value.partition(':')
    if kind == 's3' and separator:
        bucket, _, prefix = address.partition('/')
        return S3Destination(
            kind='s3', bucket=bucket, prefix=prefix, max_bandwidth=max_bandwidth
        )
    if kind == 'ssh' and separator:
        return SshDestination(kind='ssh', address=address)
    raise ValueError('destination must be s3:BUCKET[/PREFIX] or ssh:HOST:PATH')


class Encoding(BaseModel, frozen=True):
    format: Literal['source', 'flac', 'mp3']
    bitrate_kbps: int | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def validate_bitrate(self) -> Encoding:
        if self.format == 'mp3' and self.bitrate_kbps is None:
            raise ValueError('MP3 encoding requires bitrate_kbps')
        if self.format != 'mp3' and self.bitrate_kbps is not None:
            raise ValueError('only MP3 encoding accepts bitrate_kbps')
        return self

    model_config = {'extra': 'forbid'}


class UploadRule(BaseModel, frozen=True):
    name: str
    match: str
    encoding: Encoding
    destination: str

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or '/' in value or value in {'.', '..'}:
            raise ValueError('upload rule names must be path components')
        return value

    @field_validator('destination')
    @classmethod
    def validate_destination(cls, value: str) -> str:
        parse_destination(value)
        return value

    @field_validator('match')
    @classmethod
    def validate_match_expression(cls, value: str) -> str:
        return validate_match(value)

    model_config = {'extra': 'forbid'}


class LandingPageUpload(BaseModel, frozen=True):
    upload: str
    destination: str
    template: str | None = None

    @field_validator('upload')
    @classmethod
    def validate_upload(cls, value: str) -> str:
        if not value or '/' in value or value in {'.', '..'}:
            raise ValueError('upload must be a path component')
        return value

    @field_validator('destination')
    @classmethod
    def validate_destination(cls, value: str) -> str:
        parse_destination(value)
        return value

    model_config = {'extra': 'forbid'}


class Settings(BaseModel, frozen=True):
    backup_root: Path = Field(default_factory=lambda: Path.home() / 'baccy')
    sources: list[Source] = Field(default_factory=list)
    network_paths: dict[str, list[Path]] = Field(default_factory=dict)
    discover_removable: bool = True
    recording_tracks_allowed: int = Field(default=4, ge=0)
    poll_seconds: float = Field(default=60.0, gt=0)
    stability_seconds: float = Field(default=60.0, ge=0)
    s3_max_bandwidth: int = Field(default=1_000_000, gt=0)
    verbose: bool = True
    uploads: list[UploadRule] = Field(default_factory=list)
    landing_pages: list[LandingPageUpload] = Field(default_factory=list)

    @field_validator('network_paths')
    @classmethod
    def validate_network_paths(
        cls, value: dict[str, list[Path]]
    ) -> dict[str, list[Path]]:
        if any(
            not p.is_absolute() or '..' in p.parts for v in value.values() for p in v
        ):
            raise ValueError('network paths must be absolute without .. components')
        return value

    @model_validator(mode='after')
    def validate_source_names(self) -> Settings:
        if any(isinstance(source, NetworkSource) for source in self.sources):
            raise ValueError(
                'configured network sources are not supported; '
                'trust SSH hosts in known_hosts for automatic discovery'
            )
        names = [s.name for s in self.sources]
        if len(names) != len(set(names)):
            raise ValueError('source names must be unique')
        upload_names = [r.name for r in self.uploads]
        if len(upload_names) != len(set(upload_names)):
            raise ValueError('upload rule names must be unique')
        for landing_page in self.landing_pages:
            if landing_page.upload not in upload_names:
                raise ValueError(f'unknown landing page upload: {landing_page.upload}')
        return self

    model_config = {'extra': 'forbid'}


class SourceSelection(BaseModel, frozen=True):
    relative_root: Path = Path('.')
    extensions: list[str] | None = None

    @field_validator('relative_root')
    @classmethod
    def validate_relative_root(cls, value: Path) -> Path:
        return _relative_root(value)


class ResolvedSource(BaseModel, frozen=True):
    source: Source
    root: Path
    discovery_errors: list[str] = Field(default_factory=list)
    selections: list[SourceSelection] = Field(
        default_factory=lambda: [SourceSelection()]
    )


class Candidate(BaseModel, frozen=True):
    source: ResolvedSource
    path: Path
    relative_path: Path
    priority: int
    active: bool = False
    session: Path | None = None


class FileResult(BaseModel, frozen=True):
    source: str
    relative_path: Path | None = None
    status: str
    destination: str | None = None
    detail: str | None = None


class RecognizedSource(BaseModel, frozen=True):
    source: str
    label: str
    kind: Literal['disk', 'machine']


class BackupSummary(BaseModel, frozen=True):
    discovered: int = 0
    would_copy: int = 0
    would_upload: int = 0
    copied: int = 0
    uploaded: int = 0
    unchanged: int = 0
    deferred: int = 0
    unavailable: int = 0
    failed: int = 0
    results: list[FileResult] = Field(default_factory=list)

    @classmethod
    def from_results(
        cls, results: list[FileResult], discovered: int = 0
    ) -> BackupSummary:
        counts = Counter(result.status for result in results)
        return cls(
            discovered=discovered,
            would_copy=counts['would_copy'],
            would_upload=counts['would_upload'],
            copied=counts['copied'],
            uploaded=counts['uploaded'],
            unchanged=counts['unchanged'],
            deferred=counts['deferred'],
            unavailable=counts['unavailable'],
            failed=counts['failed'],
            results=results,
        )
