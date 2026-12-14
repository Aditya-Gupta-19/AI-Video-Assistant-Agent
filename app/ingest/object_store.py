"""Private, optional S3 storage. The browser may PUT signed parts only."""

from functools import lru_cache
from pathlib import Path

from app.config import settings

PART_BYTES = 8 * 1024 * 1024
SIGN_SECONDS = 300


class StoreError(RuntimeError):
    """Storage requests can be retried without exposing provider response details."""


class S3Store:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    def _call(self, action: str, *, missing_ok: bool = False, **kwargs):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return getattr(self.client, action)(Bucket=self.bucket, **kwargs)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if missing_ok and code in ("404", "NoSuchKey", "NotFound", "NoSuchUpload"):
                return None
            raise StoreError("Object storage request failed.") from None
        except BotoCoreError:
            raise StoreError("Object storage request failed.") from None

    def begin(self, key: str) -> str:
        return self._call("create_multipart_upload", Key=key, ChecksumAlgorithm="SHA256",
                          ContentType="application/octet-stream")["UploadId"]

    def part_url(self, key: str, upload: str, number: int, size: int, checksum: str) -> str:
        from botocore.exceptions import BotoCoreError

        try:
            return self.client.generate_presigned_url(
                "upload_part",
                Params={"Bucket": self.bucket, "Key": key, "UploadId": upload, "PartNumber": number,
                        "ContentLength": size, "ChecksumSHA256": checksum},
                ExpiresIn=SIGN_SECONDS,
            )
        except BotoCoreError:
            raise StoreError("Could not sign the upload part.") from None

    def parts(self, key: str, upload: str) -> list[dict]:
        parts, marker = [], None
        while True:
            extra = {} if marker is None else {"PartNumberMarker": marker}
            response = self._call("list_parts", missing_ok=True, Key=key, UploadId=upload, **extra)
            if response is None:
                return []
            parts.extend(response.get("Parts", []))
            if not response.get("IsTruncated"):
                return parts
            marker = response["NextPartNumberMarker"]

    def head_size(self, key: str) -> int | None:
        response = self._call("head_object", missing_ok=True, Key=key)
        return response["ContentLength"] if response is not None else None

    def complete(self, key: str, upload: str, parts: list[dict]) -> None:
        self._call("complete_multipart_upload", Key=key, UploadId=upload, MultipartUpload={"Parts": [
            {field: part[field] for field in ("PartNumber", "ETag", "ChecksumSHA256")} for part in parts
        ]})

    def put(self, key: str, path: Path) -> None:
        with path.open("rb") as file:
            self._call("put_object", Key=key, Body=file, ContentLength=path.stat().st_size)

    def download(self, key: str, path: Path, limit: int, expected: int) -> None:
        response = self._call("get_object", Key=key)
        body = response["Body"]
        part = path.with_suffix(".part")
        try:
            if response["ContentLength"] != expected or not 0 < expected <= limit:
                raise StoreError("Stored object no longer matches the admitted upload.")
            size = 0
            with part.open("wb") as file:
                for chunk in body.iter_chunks(1024 * 1024):
                    size += len(chunk)
                    if size > expected:
                        raise StoreError("Stored object exceeds the admitted upload size.")
                    file.write(chunk)
            if size != expected:
                raise StoreError("Stored object is incomplete.")
            part.replace(path)
        finally:
            try:
                body.close()
            finally:
                part.unlink(missing_ok=True)

    def abort(self, key: str, upload: str) -> None:
        self._call("abort_multipart_upload", Key=key, UploadId=upload, missing_ok=True)

    def delete(self, key: str) -> None:
        self._call("delete_object", Key=key, missing_ok=True)


@lru_cache(maxsize=4)
def _store(bucket: str, endpoint: str, region: str, path_style: bool) -> S3Store:
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3", endpoint_url=endpoint or None, region_name=region,
        config=Config(
            signature_version="s3v4", connect_timeout=4, read_timeout=15,
            retries={"total_max_attempts": 2, "mode": "standard"},
            s3={"addressing_style": "path" if path_style else "auto"},
        ),
    )
    return S3Store(client, bucket)


def store() -> S3Store:
    if not settings.workspace_s3_bucket:
        raise StoreError("Object storage is not configured.")
    return _store(settings.workspace_s3_bucket, settings.workspace_s3_endpoint,
                  settings.workspace_s3_region, settings.workspace_s3_path_style)
