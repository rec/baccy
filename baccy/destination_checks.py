import subprocess

from botocore.exceptions import BotoCoreError, ClientError
from reccy.checks import Outcome, Report, Result

from . import models
from .s3 import s3_client
from .ssh import SSH_OPTIONS


def test_destinations(settings: models.Settings) -> list[str]:
    report = destination_report(settings)
    return [r.detail for r in report.failures] if report else []


def destination_report(settings: models.Settings) -> Report | None:
    """Check configured endpoints once each. No uploads means no probes."""
    results: list[Result] = []
    destinations = {rule.destination for rule in settings.uploads}
    destinations.update(page.destination for page in settings.landing_pages)
    if not destinations:
        return None
    required = sorted(destinations)
    for value in required:
        try:
            _test_destination(models.parse_destination(value))
        except (
            BotoCoreError,
            ClientError,
            OSError,
            subprocess.TimeoutExpired,
        ) as error:
            outcome = (
                Outcome.unknown
                if isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
                else Outcome.failed
            )
            results.append(
                Result(key=value, outcome=outcome, detail=f'{value}: {error}')
            )
        else:
            results.append(
                Result(
                    key=value,
                    outcome=Outcome.passed,
                    detail='Destination probe succeeded',
                )
            )
    return Report(results=results, required=required)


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
