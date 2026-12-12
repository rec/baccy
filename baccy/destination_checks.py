import subprocess

from botocore.exceptions import BotoCoreError, ClientError

from . import models
from .s3 import s3_client
from .ssh import SSH_OPTIONS


def test_destinations(settings: models.Settings) -> list[str]:
    failures: list[str] = []
    destinations = {rule.destination for rule in settings.uploads}
    destinations.update(page.destination for page in settings.landing_pages)
    for value in destinations:
        try:
            _test_destination(models.parse_destination(value))
        except (
            BotoCoreError,
            ClientError,
            OSError,
            subprocess.TimeoutExpired,
        ) as error:
            failures.append(f'{value}: {error}')
    return failures


def _test_destination(destination: models.Destination) -> None:
    if isinstance(destination, models.SshDestination):
        host = destination.host
        result = subprocess.run(
            ['ssh', *SSH_OPTIONS, host, 'true'],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if result.returncode:
            raise OSError(result.stderr.decode(errors='replace').strip())
        return
    _test_s3(destination)


def _test_s3(destination: models.S3Destination) -> None:
    s3_client(destination).list_objects_v2(Bucket=destination.bucket, MaxKeys=1)
