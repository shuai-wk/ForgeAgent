"""Contract smoke test for the isolated, loopback S3 emulator."""

import os
import time
from uuid import uuid4

from forgeagent.api.common import Problem
from forgeagent.tasks import objects, storage


def main():
    assert os.environ["FORGEAGENT_S3_ENDPOINT"] == "http://127.0.0.1:15800"
    bucket = os.environ["FORGEAGENT_S3_BUCKET"]
    assert bucket.startswith("forgeagent-p0-")
    s3 = objects.client()
    s3.create_bucket(Bucket=bucket)
    pid = uuid4()
    key = storage.put(pid, b"fixture")
    storage.verify(pid, key, b"fixture")
    assert objects.collect_remote(pid, {key}, time.time() + 60) == 0
    s3.put_object(Bucket=bucket, Key=f"forgeagent/{pid.hex}/{key[3:]}", Body=b"corrupt")
    try:
        storage.verify(pid, key, b"fixture")
    except Problem as exc:
        assert exc.status == 409
    else:
        raise AssertionError("accepted corruption")
    assert objects.collect_remote(pid, set(), time.time() + 60) == 1
    assert objects.collect_remote(pid, set(), time.time() + 60) == 0
    print("S3 write, read, corruption and collection passed", flush=True)


if __name__ == "__main__":
    main()
