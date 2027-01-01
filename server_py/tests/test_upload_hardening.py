import io
import os
import uuid
import zipfile

import boto3
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, storage
from app.main import app
from app.verification import service as verification_service

client = TestClient(app)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def token():
    res = client.post(
        "/api/auth/signup",
        json={
            "name": "Upload Hardening",
            "email": f"upload_hardening_{uuid.uuid4().hex[:8]}@test.dev",
            "password": "secret123",
            "username": f"up{uuid.uuid4().hex[:8]}",
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["token"]


def _png_bytes(size=(32, 24), color=(200, 40, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_with_exif():
    exif = Image.Exif()
    exif[271] = "SecretCameraBrand"
    exif[272] = "SecretCameraModel"
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 120, 60)).save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _stored_local_path(file_body):
    url = file_body["url"]
    assert url.startswith("/uploads/")
    return os.path.join(config.UPLOADS_DIR, url[len("/uploads/"):]), url


def test_image_exif_stripped_and_reencoded(token):
    raw = _jpeg_with_exif()
    assert b"Exif" in raw
    res = client.post(
        "/api/upload/single",
        files={"image": ("photo.jpg", raw, "image/jpeg")},
        headers=_auth(token),
    )
    assert res.status_code == 200, res.text
    body = res.json()["file"]
    path, url = _stored_local_path(body)
    try:
        assert url.endswith(".jpg")
        with open(path, "rb") as fh:
            stored = fh.read()
        assert stored[:3] == b"\xff\xd8\xff"
        assert b"SecretCameraBrand" not in stored
        with Image.open(io.BytesIO(stored)) as img:
            assert len(img.getexif()) == 0
            assert img.size == (64, 48)
    finally:
        if os.path.exists(path):
            os.remove(path)


@pytest.mark.parametrize(
    "payload,name,mime",
    [
        (b"<script>alert(1)</script>" + b"A" * 200, "evil.png", "image/png"),
        (b"MZ\x90\x00" + b"\x00" * 128, "evil.jpg", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n" + b"truncated", "broken.png", "image/png"),
        (None, "mismatch.png", "image/png"),
    ],
)
def test_rejects_non_images_and_spoofed_image_extensions(token, payload, name, mime):
    data = _jpeg_with_exif() if payload is None else payload
    before = set(os.listdir(config.UPLOADS_DIR))
    res = client.post(
        "/api/upload",
        files={"images": (name, data, mime)},
        headers=_auth(token),
    )
    after = set(os.listdir(config.UPLOADS_DIR))
    assert res.status_code == 400
    assert after == before


def test_image_quota_enforced_per_kind(token, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_IMAGE_MAX_MB", 0.0002)
    res = client.post(
        "/api/upload/single",
        files={"image": ("big.png", _png_bytes((200, 200)), "image/png")},
        headers=_auth(token),
    )
    assert res.status_code == 400
    assert "Image too large" in res.json()["error"]


def test_attachment_magic_bytes_and_mime_verification(token):
    pdf = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    ok = client.post(
        "/api/upload/attachment",
        files={"file": ("notes.pdf", pdf, "application/pdf")},
        headers=_auth(token),
    )
    assert ok.status_code == 200, ok.text
    info = ok.json()["file"]
    assert info["kind"] == "document"
    assert info["mime"] == "application/pdf"
    assert info["size"] == len(pdf)
    path, _ = _stored_local_path(info)
    try:
        with open(path, "rb") as fh:
            assert fh.read() == pdf
    finally:
        if os.path.exists(path):
            os.remove(path)

    spoof = client.post(
        "/api/upload/attachment",
        files={"file": ("evil.pdf", _jpeg_with_exif(), "application/pdf")},
        headers=_auth(token),
    )
    assert spoof.status_code == 400
    assert "does not match" in spoof.json()["error"]


def test_attachment_zip_safety_and_audio_kind(token, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("hello.txt", b"hello world")
    ok = client.post(
        "/api/upload/attachment",
        files={"file": ("bundle.zip", buf.getvalue(), "application/zip")},
        headers=_auth(token),
    )
    assert ok.status_code == 200, ok.text
    info = ok.json()["file"]
    assert info["kind"] == "archive"
    p, _ = _stored_local_path(info)
    if os.path.exists(p):
        os.remove(p)

    from app.routers import upload as upload_module

    monkeypatch.setattr(upload_module, "ZIP_MAX_UNCOMPRESSED_BYTES", 4)
    bomb = client.post(
        "/api/upload/attachment",
        files={"file": ("bomb.zip", buf.getvalue(), "application/zip")},
        headers=_auth(token),
    )
    assert bomb.status_code == 400
    assert "uncompressed size" in bomb.json()["error"]

    mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + os.urandom(256)
    audio = client.post(
        "/api/upload/attachment",
        files={"file": ("track.mp3", mp3, "audio/mpeg")},
        headers=_auth(token),
    )
    assert audio.status_code == 200, audio.text
    ainfo = audio.json()["file"]
    assert ainfo["kind"] == "audio" and ainfo["mime"] == "audio/mpeg"
    ap, _ = _stored_local_path(ainfo)
    if os.path.exists(ap):
        os.remove(ap)


def test_encrypted_attachment_accepts_opaque_ciphertext(token):
    cipher = os.urandom(4096)
    res = client.post(
        "/api/upload/attachment?encrypted=true",
        files={"file": ("blob.bin", cipher, "application/octet-stream")},
        headers=_auth(token),
    )
    assert res.status_code == 200, res.text
    info = res.json()["file"]
    assert info["encrypted"] is True
    assert info["mime"] == "application/octet-stream"
    assert info["url"].endswith(".enc")
    path, url = _stored_local_path(info)
    try:
        with open(path, "rb") as fh:
            assert fh.read() == cipher
        head = client.head(url)
        assert head.status_code == 200
        assert head.headers.get("content-disposition") == "attachment"
        assert head.headers.get("x-content-type-options") == "nosniff"
    finally:
        if os.path.exists(path):
            os.remove(path)


def test_harden_uploads_disposition_rules():
    r_pdf = client.get("/uploads/does-not-exist.pdf")
    assert r_pdf.headers.get("content-disposition") == "attachment"
    assert r_pdf.headers.get("x-content-type-options") == "nosniff"
    r_png = client.get("/uploads/does-not-exist.png")
    assert "content-disposition" not in r_png.headers
    assert r_png.headers.get("x-content-type-options") == "nosniff"


def test_local_storage_key_safety(tmp_path):
    store = storage.LocalStorage(str(tmp_path))
    key = store.save(b"abc", "safe.png", "image/png")
    assert key == "safe.png"
    assert store.public_url(key) == "/uploads/safe.png"
    assert store.read_bytes(key) == b"abc"
    assert store.is_owned_url("/uploads/safe.png") is True
    assert store.is_owned_url("/uploads/../secrets.db") is False
    assert store.is_owned_url("https://evil.example/uploads/safe.png") is False
    with pytest.raises(ValueError):
        store.save(b"x", "../escape.png")


class _FakeS3Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class _FakeS3Client:
    def __init__(self):
        self.objects = {}
        self.puts = []

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl=None):
        self.puts.append({"Bucket": Bucket, "Key": Key, "ContentType": ContentType, "CacheControl": CacheControl})
        self.objects[(Bucket, Key)] = bytes(Body)

    def get_object(self, Bucket, Key):
        return {"Body": _FakeS3Body(self.objects[(Bucket, Key)])}

    def delete_object(self, Bucket, Key):
        self.objects.pop((Bucket, Key), None)


def test_s3_storage_end_to_end_and_url_acceptance(token, monkeypatch):
    fake = _FakeS3Client()
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: fake)
    monkeypatch.setattr(config, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(config, "S3_BUCKET", "tradehub-test-bucket")
    monkeypatch.setattr(config, "S3_REGION", "us-east-1")
    monkeypatch.setattr(config, "S3_ENDPOINT_URL", "")
    monkeypatch.setattr(config, "S3_PUBLIC_URL", "https://cdn.example.com")
    monkeypatch.setattr(config, "S3_PREFIX", "uploads")
    monkeypatch.setattr(config, "S3_ACCESS_KEY_ID", "ak")
    monkeypatch.setattr(config, "S3_SECRET_ACCESS_KEY", "sk")

    res = client.post(
        "/api/upload/single",
        files={"image": ("id.png", _png_bytes(), "image/png")},
        headers=_auth(token),
    )
    assert res.status_code == 200, res.text
    url = res.json()["file"]["url"]
    assert url.startswith("https://cdn.example.com/uploads/")
    assert fake.puts[-1]["Bucket"] == "tradehub-test-bucket"
    assert fake.puts[-1]["ContentType"] == "image/png"
    assert storage.is_owned_url(url) is True
    assert verification_service._read_bytes(url)[:8] == b"\x89PNG\r\n\x1a\n"

    verify = client.post(
        "/api/verification",
        json={"idType": "national_id", "idNumber": "123456789", "idImageUrl": url},
        headers=_auth(token),
    )
    assert verify.status_code != 400 or "upload" not in str(verify.json()).lower(), verify.text

    design = client.post(
        "/api/payments/gift-cards/designs",
        json={"imageUrl": url, "note": "S3 design"},
        headers=_auth(token),
    )
    assert design.status_code == 201, design.text

    external = client.post(
        "/api/payments/gift-cards/designs",
        json={"imageUrl": "https://attacker.example/uploads/x.png"},
        headers=_auth(token),
    )
    assert external.status_code == 400
