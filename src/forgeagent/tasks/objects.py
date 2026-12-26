"""Opt-in S3 compatible storage. No ambient credentials or metadata lookups."""

import os
import re
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from forgeagent.api.common import Problem


def client() -> Any:
    endpoint = os.environ.get("FORGEAGENT_S3_ENDPOINT", "")
    url = urlsplit(endpoint)
    if (
        not url.hostname
        or url.username
        or url.password
        or (
            url.scheme != "https"
            and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1"))
        )
    ):
        raise OSError("invalid object endpoint")
    if not os.environ.get("FORGEAGENT_S3_KEY") or not os.environ.get("FORGEAGENT_S3_SECRET"):
        raise OSError("missing object credentials")
    return boto3.session.Session().client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["FORGEAGENT_S3_KEY"],
        aws_secret_access_key=os.environ["FORGEAGENT_S3_SECRET"],
        region_name=os.getenv("FORGEAGENT_S3_REGION", "us-east-1"),
        config=Config(
            connect_timeout=2,
            read_timeout=4,
            retries={"total_max_attempts": 2},
            s3={"addressing_style": "path"},
        ),
    )


def transfer(project: UUID, data: bytes, key: str | None = None) -> str:
    try:
        s3 = client()
        name = uuid4().hex if key is None else UUID(key).hex
        args = dict(
            Bucket=os.environ["FORGEAGENT_S3_BUCKET"], Key=f"forgeagent/{project.hex}/{name}"
        )
        if key is None:
            s3.put_object(**args, Body=data, IfNoneMatch="*")
        response = s3.get_object(**args)
        with response["Body"] as body:
            if body.read(len(data) + 1) != data:
                if key is None:
                    raise OSError("short write")
                raise Problem(409, "DIGEST_MISMATCH", "产物校验失败")
        return "s3:" + name
    except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
        raise OSError("object unavailable") from exc


def collect_remote(project: UUID, keep: set[str], before: float) -> int:
    try:
        s3 = client()
        prefix = f"forgeagent/{project.hex}/"
        bucket = os.environ["FORGEAGENT_S3_BUCKET"]
        removed = 0
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                name = key.removeprefix(prefix)
                if (
                    re.fullmatch("[a-f0-9]{32}", name)
                    and "s3:" + name not in keep
                    and obj["LastModified"].timestamp() < before
                ):
                    s3.delete_object(Bucket=bucket, Key=key, IfMatch=obj["ETag"])
                    removed += 1
        return removed
    except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
        raise OSError("object cleanup failed") from exc
