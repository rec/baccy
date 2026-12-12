"""Repeatable local workloads for comparing scan and catalog costs."""

import json
from pathlib import Path
from time import process_time

import pytest

from baccy.catalog import Catalog
from baccy.config import load
from baccy.models import PathSource, ResolvedSource
from baccy.scan import scan
from baccy.sync import sync


def test_large_card_preserves_all_paths(tmp_path: Path) -> None:
    source = ResolvedSource(
        source=PathSource(kind='path', name='card', path=tmp_path), root=tmp_path
    )
    for folder in range(32):
        directory = tmp_path / str(folder)
        directory.mkdir()
        for index in range(512):
            (directory / f'{index}.jpg').touch()
    start = process_time()
    files = scan(source)
    print(f'card CPU {process_time() - start:.3f}s')
    assert len(files) == 16_384
    assert files[0].relative_path == Path('0/0.jpg')
    assert files[-1].relative_path == Path('9/99.jpg')


def test_repeated_publication_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    settings = load(Path(__file__).with_name('axto.toml'))
    session = settings.backup_root / 'audio/project/session'
    session.mkdir(parents=True)
    with (session / 'session-record.jsonl').open('w') as journal:
        for index in range(500):
            path = f'{index}.flac'
            (session / path).touch()
            common = {'stream_id': 'audio:device:main', 'path': path}
            start = dict(
                common,
                type='file_started',
                timestamp='2026-09-04T13:02:06Z',
                source_channels=[1],
            )
            end = dict(
                common, type='file_finished', sample_rate=48000, quantity_count=6000000
            )
            for record in (start, end):
                print(json.dumps(record), file=journal)
    began = process_time()
    for _ in range(3):
        assert sync([], settings, dry_run=True).would_upload == 1001
    print(f'publication CPU {process_time() - began:.3f}s')


def test_catalog_keeps_latest_uploads_after_compaction(tmp_path: Path) -> None:
    with (tmp_path / 'events.jsonl').open('w') as output:
        for index in range(10_000):
            value = dict(
                operation='upload',
                source='project',
                result='uploaded',
                relative_path=f'{index:064x}',
                destination='bucket',
                target=f'{index % 2500}.flac',
                source_hash=f'{index:064x}',
            )
            print(json.dumps(value), file=output)
    began = process_time()
    Catalog(tmp_path).compact_if_needed()
    restored = Catalog(tmp_path)
    size = (tmp_path / 'catalog.json').stat().st_size
    print(f'catalog CPU {process_time() - began:.3f}s, snapshot {size} bytes')
    for index in range(7500, 10000):
        event = restored.latest_target('bucket', f'{index % 2500}.flac')
        assert event and event['relative_path'] == f'{index:064x}'
