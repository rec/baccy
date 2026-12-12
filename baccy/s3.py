import hashlib
import time
from configparser import ConfigParser
from pathlib import Path, PurePath

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.client import BaseClient
from botocore.exceptions import ClientError

from .models import S3Destination


def s3_client(destination: S3Destination) -> BaseClient:
    return boto3.client('s3', endpoint_url=s3_endpoint_url(destination))


def s3_transfer_config(destination: S3Destination) -> TransferConfig:
    return TransferConfig(max_bandwidth=destination.max_bandwidth)


def s3_endpoint_url(destination: S3Destination) -> str | None:
    if destination.endpoint_url is not None:
        return destination.endpoint_url
    config = ConfigParser()
    config.read(Path.home() / '.aws' / 'config')
    return config.get('default', 'endpoint_url', fallback=None)


def object_key(destination: S3Destination, target: PurePath) -> str:
    return '/'.join(p for p in (destination.prefix, target.as_posix()) if p)


def missing_object(error: ClientError) -> bool:
    return error.response['Error'].get('Code') in {'404', 'NoSuchKey', 'NotFound'}


def head_object(client: BaseClient, bucket: str, key: str) -> dict[str, object] | None:
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if missing_object(error):
            return None
        raise


def object_hash(client: BaseClient, destination: S3Destination, key: str) -> str | None:
    try:
        response = client.get_object(Bucket=destination.bucket, Key=key)
    except ClientError as error:
        if missing_object(error):
            return None
        raise
    digest = hashlib.sha256()
    body = response['Body']
    started = time.monotonic()
    transferred = 0
    try:
        for chunk in body.iter_chunks(chunk_size=1_048_576):
            digest.update(chunk)
            transferred += len(chunk)
            if (
                delay := transferred / destination.max_bandwidth
                - (time.monotonic() - started)
            ) > 0:
                time.sleep(delay)
    finally:
        body.close()
    return digest.hexdigest()
