import os
import uuid
from pathlib import Path

from . import config

_SAFE_SEGMENT = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _safe_name(filename):
    raw = str(filename or "")
    if "/" in raw or "\\" in raw:
        raise ValueError("Unsafe storage key")
    if not raw or raw in (".", "..") or not set(raw).issubset(_SAFE_SEGMENT) or ".." in raw:
        raise ValueError("Unsafe storage key")
    return raw


def _clean_key(key):
    key = str(key or "").strip().lstrip("/")
    if not key or "\\" in key:
        return None
    parts = key.split("/")
    if any(not p or p in (".", "..") or not set(p).issubset(_SAFE_SEGMENT) for p in parts):
        return None
    return key


class LocalStorage:
    def __init__(self, root=None):
        self._root_override = root

    @property
    def root(self):
        return self._root_override or config.UPLOADS_DIR

    def save(self, data, filename, content_type=None):
        name = _safe_name(filename)
        directory = Path(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        tmp = directory / f".{name}.{uuid.uuid4().hex}.part"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return name

    def public_url(self, key):
        return f"/uploads/{_safe_name(key)}"

    def is_owned_url(self, url):
        if not isinstance(url, str) or not url.startswith("/uploads/"):
            return False
        return _clean_key(url[len("/uploads/"):]) is not None and "/" not in url[len("/uploads/"):]

    def _local_path(self, key):
        name = _safe_name(key)
        candidates = [Path(self.root) / name]
        legacy = Path(self.root).parent / "server" / "uploads" / name
        if legacy not in candidates:
            candidates.append(legacy)
        for path in candidates:
            if path.is_file():
                return path
        return None

    def read_bytes(self, key):
        path = self._local_path(key)
        if path is None:
            raise FileNotFoundError(f"No local file found for {key}")
        return path.read_bytes()

    def read_url_bytes(self, url):
        if not self.is_owned_url(url):
            raise FileNotFoundError(f"No local file found for {url}")
        return self.read_bytes(url[len("/uploads/"):])

    def delete(self, key):
        path = self._local_path(key)
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass


class S3Storage:
    def __init__(self):
        if not config.S3_BUCKET:
            raise RuntimeError("STORAGE_BACKEND=s3 requires S3_BUCKET to be set")
        self._client_instance = None

    def _client(self):
        if self._client_instance is None:
            import boto3

            self._client_instance = boto3.client(
                "s3",
                region_name=config.S3_REGION,
                endpoint_url=config.S3_ENDPOINT_URL or None,
                aws_access_key_id=config.S3_ACCESS_KEY_ID or None,
                aws_secret_access_key=config.S3_SECRET_ACCESS_KEY or None,
            )
        return self._client_instance

    def _key(self, filename):
        name = _safe_name(filename)
        return f"{config.S3_PREFIX}/{name}" if config.S3_PREFIX else name

    def _public_base(self):
        if config.S3_PUBLIC_URL:
            return config.S3_PUBLIC_URL.rstrip("/")
        if config.S3_ENDPOINT_URL:
            return f"{config.S3_ENDPOINT_URL.rstrip('/')}/{config.S3_BUCKET}"
        return f"https://{config.S3_BUCKET}.s3.{config.S3_REGION}.amazonaws.com"

    def save(self, data, filename, content_type=None):
        key = self._key(filename)
        self._client().put_object(
            Bucket=config.S3_BUCKET,
            Key=key,
            Body=data,
            ContentType=content_type or "application/octet-stream",
            CacheControl="public, max-age=31536000, immutable",
        )
        return key

    def public_url(self, key):
        clean = _clean_key(key)
        if clean is None:
            raise ValueError("Unsafe storage key")
        return f"{self._public_base()}/{clean}"

    def is_owned_url(self, url):
        if not isinstance(url, str) or not url:
            return False
        if url.startswith("/uploads/"):
            tail = url[len("/uploads/"):]
            return _clean_key(tail) is not None and "/" not in tail
        base = self._public_base() + "/"
        if url.startswith(base):
            return _clean_key(url[len(base):]) is not None
        return False

    def _key_from_url(self, url):
        if url.startswith("/uploads/"):
            return _clean_key(url[len("/uploads/"):])
        base = self._public_base() + "/"
        if url.startswith(base):
            return _clean_key(url[len(base):])
        return None

    def read_url_bytes(self, url):
        if url.startswith("/uploads/"):
            local = LocalStorage()._local_path(url[len("/uploads/"):])
            if local is not None:
                return local.read_bytes()
        key = self._key_from_url(url)
        if not key:
            raise FileNotFoundError(f"No S3 object found for {url}")
        try:
            resp = self._client().get_object(Bucket=config.S3_BUCKET, Key=key)
            return resp["Body"].read()
        except Exception as exc:
            raise FileNotFoundError(f"No S3 object found for {url}") from exc

    def delete(self, key):
        clean = _clean_key(key)
        if not clean:
            return
        try:
            self._client().delete_object(Bucket=config.S3_BUCKET, Key=clean)
        except Exception:
            pass


_backends = {}


def get_storage():
    if config.STORAGE_BACKEND == "s3":
        cache_key = (
            "s3",
            config.S3_BUCKET,
            config.S3_REGION,
            config.S3_ENDPOINT_URL,
            config.S3_PUBLIC_URL,
            config.S3_PREFIX,
            config.S3_ACCESS_KEY_ID,
            config.S3_SECRET_ACCESS_KEY,
        )
        if cache_key not in _backends:
            _backends[cache_key] = S3Storage()
        return _backends[cache_key]
    cache_key = ("local", config.UPLOADS_DIR)
    if cache_key not in _backends:
        _backends[cache_key] = LocalStorage()
    return _backends[cache_key]


def is_owned_url(url):
    return get_storage().is_owned_url(url)


def read_url_bytes(url):
    return get_storage().read_url_bytes(url)
