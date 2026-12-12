import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath
from uuid import uuid4

from . import models, s3, upload_plan
from .ssh import SSH_OPTIONS

_COMMAND_TIMEOUT_SECONDS = 4 * 60 * 60


def upload(
    plan: upload_plan.ArtifactPlan | upload_plan.LandingPagePlan, path: Path
) -> bool:
    if isinstance(plan.destination, models.SshDestination):
        _upload_ssh(path, plan.target, plan.destination)
        return True
    else:
        return _upload_s3(path, plan.target, plan.destination, plan.identity)


def _upload_ssh(
    path: Path,
    target: PurePosixPath,
    destination: models.SshDestination,
) -> None:
    host, base = destination.host, destination.root
    remote_path = f'{base.rstrip("/")}/{target.as_posix()}'
    directory = str(PurePosixPath(remote_path).parent)
    _run(['ssh', *SSH_OPTIONS, host, f'mkdir -p {shlex.quote(directory)}'])
    temporary = f'{directory}/.baccy-{uuid4().hex}.part'
    _run(['scp', *SSH_OPTIONS, str(path), f'{destination.scp_host}:{temporary}'])
    _run(
        [
            'ssh',
            *SSH_OPTIONS,
            host,
            f'mv -f -- {shlex.quote(temporary)} {shlex.quote(remote_path)}',
        ]
    )


def _upload_s3(
    path: Path,
    target: PurePosixPath,
    destination: models.S3Destination,
    identity: str,
) -> bool:
    client = s3.s3_client(destination)
    key = s3.object_key(destination, target)
    extra = {'Metadata': {'baccy-identity': identity}}
    arguments = {'ExtraArgs': extra}
    client.upload_file(
        str(path),
        destination.bucket,
        key,
        Config=s3.s3_transfer_config(destination),
        **arguments,
    )
    return True


def remote_s3_identity(
    destination: models.S3Destination, target: PurePosixPath
) -> str | None:
    key = s3.object_key(destination, target)
    value = s3.head_object(s3.s3_client(destination), destination.bucket, key)
    if value is None:
        return None
    metadata = value.get('Metadata')
    identity = metadata.get('baccy-identity') if isinstance(metadata, dict) else None
    return identity if isinstance(identity, str) else None


def remote_hash(destination: models.Destination, target: PurePosixPath) -> str | None:
    if isinstance(destination, models.SshDestination):
        host, base = destination.host, destination.root
        path = shlex.quote(f'{base.rstrip("/")}/{target.as_posix()}')
        result = subprocess.run(
            [
                'ssh',
                *SSH_OPTIONS,
                host,
                f'sha256sum -- {path} 2>/dev/null || shasum -a 256 -- {path}',
            ],
            capture_output=True,
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
        if result.returncode:
            raise OSError(result.stderr.decode(errors='replace').strip())
        fields = result.stdout.decode(errors='replace').split(maxsplit=1)
        digest = fields[0] if fields else ''
        if re.fullmatch(r'[0-9a-fA-F]{64}', digest) is None:
            raise OSError('invalid SSH SHA-256 result')
        return digest.lower()
    key = s3.object_key(destination, target)
    return s3.object_hash(s3.s3_client(destination), destination, key)


def _run(command: list[str]) -> None:
    result = subprocess.run(
        command, capture_output=True, check=False, timeout=_COMMAND_TIMEOUT_SECONDS
    )
    if result.returncode:
        raise OSError(result.stderr.decode(errors='replace').strip())


def remote_targets(destination: models.Destination) -> dict[str, int]:
    if isinstance(destination, models.SshDestination):
        host, base = destination.host, destination.root
        result = subprocess.run(
            [
                'ssh',
                *SSH_OPTIONS,
                host,
                f"find {shlex.quote(base)} -type f -exec sh -c '"
                'for path do '
                'size=$(stat -c %s "$path" 2>/dev/null || stat -f %z "$path") || exit; '
                'printf "%s\\0%s\\0" "$path" "$size"; '
                "done' sh {} +",
            ],
            capture_output=True,
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
        if result.returncode:
            raise OSError(result.stderr.decode(errors='replace').strip())
        prefix = f'{base.rstrip("/")}/'
        fields = result.stdout.split(b'\0')
        if fields.pop() != b'' or len(fields) % 2:
            raise OSError('incomplete SSH remote listing')
        try:
            return {
                path.decode(errors='surrogateescape').removeprefix(prefix): int(size)
                for path, size in zip(fields[::2], fields[1::2], strict=True)
                if path.decode(errors='surrogateescape').startswith(prefix)
            }
        except ValueError as error:
            raise OSError('invalid SSH remote listing') from error
    client = s3.s3_client(destination)
    prefix = destination.prefix.rstrip('/')
    values: dict[str, int] = {}
    paginator = client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=destination.bucket, Prefix=prefix):
        for value in page.get('Contents', []):
            if isinstance(key := value.get('Key'), str) and isinstance(
                size := value.get('Size'), int
            ):
                values[key.removeprefix(f'{prefix}/')] = size
    return values
