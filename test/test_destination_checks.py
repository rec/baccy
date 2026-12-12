from unittest.mock import patch

from reccy.checks import Outcome

from baccy import destination_checks, models


def test_destination_timeout_does_not_hide_other_probes() -> None:
    settings = models.Settings(
        uploads=[
            models.UploadRule(
                name=n,
                match='True',
                encoding=models.Encoding(format='source'),
                destination='s3:' + n,
            )
            for n in ['audio', 'video']
        ]
    )
    with patch('baccy.destination_checks.s3_client') as client:
        client.return_value.list_objects_v2.side_effect = [TimeoutError('late'), {}]
        report = destination_checks.destination_report(settings)
    assert report is not None
    assert [r.outcome for r in report.results] == [Outcome.unknown, Outcome.passed]
    assert [r.detail for r in report.failures] == ['s3:audio: late']
    assert destination_checks.test_destinations(models.Settings()) == []
