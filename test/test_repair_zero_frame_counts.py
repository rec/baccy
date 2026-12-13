import json
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'scripts' / 'repair_zero_frame_counts.py'
spec = spec_from_file_location('repair_zero_frame_counts', SCRIPT)
assert spec is not None and spec.loader is not None
repair_zero_frame_counts = module_from_spec(spec)
spec.loader.exec_module(repair_zero_frame_counts)


@pytest.mark.parametrize('version', [None, 4, 5])
def test_repair_zero_frame_counts_updates_flac_session_records(
    tmp_path: Path, version: int | None
) -> None:
    session = tmp_path / 'project' / 'session'
    audio = session / 'audio' / 'recording.flac'
    audio.parent.mkdir(parents=True)
    _write_flac(audio, 48_000)
    journal = session / 'session-record.jsonl'
    header: dict[str, object] = {'type': 'header'}
    if version is not None:
        header['version'] = version
    journal.write_text(
        json.dumps(header) + '\n'
        '{"type":"file_finished","media_type":"audio",'
        '"stream_id":"audio:device:track","path":"audio/recording.flac",'
        '"frame_count":0}\n'
        '{"type":"footer"}\n'
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert result.stdout == f'{journal}: repaired 1 frame counts\n'
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    assert records[0] == header
    assert records[1]['frame_count'] == 48_000
    if version is None:
        assert 'quantity_count' not in records[1]
    else:
        assert records[1]['quantity_count'] == 48_000


def _write_flac(path: Path, frames: int) -> None:
    properties = (48_000 << 44) | (1 << 41) | (15 << 36) | frames
    stream_info = b'\0' * 10 + properties.to_bytes(8, 'big') + b'\0' * 16
    path.write_bytes(b'fLaC' + b'\x80\0\0\x22' + stream_info)


def test_repair_keeps_concurrently_appended_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / 'session-record.jsonl'
    journal.write_text(
        '{"type":"file_finished","stream_id":"audio:d:t","path":"a.flac","frame_count":0}\n'
    )
    _write_flac(tmp_path / 'a.flac', 48000)

    def read_audio(path: Path) -> int:
        with journal.open('a') as output:
            output.write('{"type":"footer"}\n')
        return 48000

    monkeypatch.setattr(repair_zero_frame_counts, '_frame_count', read_audio)
    assert repair_zero_frame_counts.main([str(tmp_path)]) == 1
    assert journal.read_text().endswith('{"type":"footer"}\n')
