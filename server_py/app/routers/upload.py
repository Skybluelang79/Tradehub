import io
import os
import uuid
import zipfile

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError

from .. import config, storage
from ..deps import require_user

router = APIRouter()

UPLOADS_DIR = config.UPLOADS_DIR

IMAGE_EXTS = {".jpeg", ".jpg", ".png", ".gif", ".webp"}
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}

IMAGE_TYPES = ["jpeg", "jpg", "png", "gif", "webp", "bmp"]
DOC_TYPES = ["pdf", "doc", "docx", "xls", "xlsx", "csv", "txt", "rtf", "ppt", "pptx", "odt"]
ARCHIVE_TYPES = ["zip", "rar", "7z", "tar", "gz"]
AUDIO_TYPES = ["mp3", "m4a", "wav", "ogg", "aac", "opus", "webm"]
VIDEO_TYPES = ["mp4", "mov", "avi", "mkv", "webm"]

IMAGE_MAX = int(config.UPLOAD_IMAGE_MAX_MB * 1024 * 1024)
ATTACHMENT_MAX = int(config.UPLOAD_DOC_MAX_MB * 1024 * 1024)

MAX_IMAGE_PIXELS = 40_000_000
ZIP_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
ZIP_MAX_ENTRIES = 5000

_EXT_SIGNATURES = {
    "jpg": {"jpeg"},
    "jpeg": {"jpeg"},
    "png": {"png"},
    "gif": {"gif"},
    "webp": {"webp"},
    "bmp": {"bmp"},
    "pdf": {"pdf"},
    "doc": {"ole2"},
    "xls": {"ole2"},
    "ppt": {"ole2"},
    "docx": {"zip"},
    "xlsx": {"zip"},
    "pptx": {"zip"},
    "odt": {"zip"},
    "zip": {"zip"},
    "rtf": {"rtf"},
    "rar": {"rar"},
    "7z": {"7z"},
    "tar": {"tar"},
    "gz": {"gz"},
    "csv": {"text"},
    "txt": {"text"},
    "mp3": {"mp3"},
    "aac": {"mp3", "ftyp"},
    "m4a": {"ftyp"},
    "wav": {"wav"},
    "ogg": {"ogg"},
    "opus": {"ogg"},
    "mp4": {"ftyp"},
    "mov": {"ftyp"},
    "avi": {"avi"},
    "mkv": {"webm"},
    "webm": {"webm"},
}

_SAFE_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "pdf": "application/pdf",
    "doc": "application/msword",
    "xls": "application/vnd.ms-excel",
    "ppt": "application/vnd.ms-powerpoint",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text",
    "zip": "application/zip",
    "rar": "application/vnd.rar",
    "7z": "application/x-7z-compressed",
    "tar": "application/x-tar",
    "gz": "application/gzip",
    "csv": "text/csv",
    "txt": "text/plain",
    "rtf": "application/rtf",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "avi": "video/x-msvideo",
    "mkv": "video/x-matroska",
    "webm": "video/webm",
}

REENCODE_FORMAT = {
    "jpg": ("JPEG", ".jpg", "image/jpeg"),
    "jpeg": ("JPEG", ".jpg", "image/jpeg"),
    "png": ("PNG", ".png", "image/png"),
    "gif": ("GIF", ".gif", "image/gif"),
    "webp": ("WEBP", ".webp", "image/webp"),
    "bmp": ("PNG", ".png", "image/png"),
}


def _ext(original_name):
    return os.path.splitext(original_name or "")[1]


def _ext_no_dot(original_name):
    return _ext(original_name).lower().replace(".", "")


def _mime(file):
    return str(file.content_type or "")


def _limit_bytes(kind):
    mapping = {
        "image": config.UPLOAD_IMAGE_MAX_MB,
        "video": config.UPLOAD_VIDEO_MAX_MB,
        "audio": config.UPLOAD_AUDIO_MAX_MB,
        "archive": config.UPLOAD_ARCHIVE_MAX_MB,
        "document": config.UPLOAD_DOC_MAX_MB,
    }
    mb = mapping.get(kind, config.UPLOAD_DOC_MAX_MB)
    return max(1, int(mb * 1024 * 1024))


async def _read_limited(file, limit, kind="File"):
    chunks = []
    total = 0
    max_mb = max(1, int(limit / (1024 * 1024)))
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=400,
                detail={"error": f"{kind} too large. Maximum size is {max_mb}MB."},
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _sniff_family(data):
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "avi"
    if data[:2] == b"BM":
        return "bmp"
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if data[:7] == b"Rar!\x1a\x07\x00" or data[:7] == b"Rar!\x1a\x07\x01":
        return "rar"
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if data[:2] == b"\x1f\x8b":
        return "gz"
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "tar"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "ole2"
    if data[:5] == b"{\\rtf":
        return "rtf"
    if data[:3] == b"ID3" or (
        len(data) >= 4 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0 and (data[1] & 0x18) != 0x08
    ):
        return "mp3"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "ftyp"
    if data[:4] == b"OggS":
        return "ogg"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    probe = data[:8192]
    if b"\x00" not in probe:
        try:
            probe.decode("utf-8-sig")
            data.decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            return None
    return None


def _reencode_image(data, ext_no_dot):
    fmt_info = REENCODE_FORMAT.get(ext_no_dot)
    if not fmt_info:
        raise HTTPException(status_code=400, detail={"error": "Only image files are allowed"})
    fmt, out_ext, out_mime = fmt_info
    try:
        with Image.open(io.BytesIO(data)) as opened:
            opened.load()
            if opened.width * opened.height > MAX_IMAGE_PIXELS:
                raise HTTPException(status_code=400, detail={"error": "Image dimensions too large"})
            oriented = ImageOps.exif_transpose(opened)
            has_alpha = oriented.mode in ("RGBA", "LA") or (
                oriented.mode == "P" and "transparency" in oriented.info
            )
            if fmt == "JPEG":
                clean = Image.frombytes("RGB", oriented.size, oriented.convert("RGB").tobytes())
                save_kwargs = {"quality": 88, "optimize": True}
            elif fmt == "WEBP":
                mode = "RGBA" if has_alpha else "RGB"
                clean = Image.frombytes(mode, oriented.size, oriented.convert(mode).tobytes())
                save_kwargs = {"quality": 85, "method": 4}
            elif fmt == "GIF":
                clean = oriented.convert("P", palette=Image.Palette.ADAPTIVE)
                save_kwargs = {}
            else:
                mode = "RGBA" if has_alpha else ("L" if oriented.mode == "L" else "RGB")
                clean = Image.frombytes(mode, oriented.size, oriented.convert(mode).tobytes())
                save_kwargs = {"optimize": True}
            out = io.BytesIO()
            clean.save(out, format=fmt, **save_kwargs)
            clean.close()
            return out.getvalue(), out_ext, out_mime
    except HTTPException:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        raise HTTPException(status_code=400, detail={"error": "Invalid or corrupted image file"}) from exc


def _sniff_and_reencode_image(data, ext_no_dot):
    sniffed = _sniff_family(data)
    if sniffed not in _EXT_SIGNATURES.get(ext_no_dot, set()):
        raise HTTPException(status_code=400, detail={"error": "Invalid or corrupted image file"})
    return _reencode_image(data, ext_no_dot)


def _check_zip_safety(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > ZIP_MAX_ENTRIES:
                raise HTTPException(status_code=400, detail={"error": "Archive has too many entries"})
            if sum(i.file_size for i in infos) > ZIP_MAX_UNCOMPRESSED_BYTES:
                raise HTTPException(status_code=400, detail={"error": "Archive uncompressed size exceeds limit"})
    except HTTPException:
        raise
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail={"error": "Invalid archive file"}) from exc


def _attachment_kind_for_ext(ext_no_dot, mime):
    if ext_no_dot in IMAGE_TYPES:
        return "image"
    if ext_no_dot == "webm":
        return "audio" if mime.lower().startswith("audio/") else "video"
    if ext_no_dot in VIDEO_TYPES:
        return "video"
    if ext_no_dot in AUDIO_TYPES:
        return "audio"
    if ext_no_dot in ARCHIVE_TYPES:
        return "archive"
    return "document"


def _attachment_kind(file):
    return _attachment_kind_for_ext(_ext_no_dot(file.filename), _mime(file))


def _validate_image(file):
    ext_ok = _ext(file.filename).lower() in IMAGE_EXTS
    mime_ok = _mime(file).lower() in IMAGE_MIMES
    if not (ext_ok and mime_ok):
        raise HTTPException(status_code=400, detail={"error": "Only image files are allowed"})


def _validate_attachment(file):
    ext = _ext_no_dot(file.filename)
    mime = _mime(file)
    if ext == "svg" or mime.lower() == "image/svg+xml":
        raise HTTPException(status_code=400, detail={"error": "File type not supported for chat attachments"})
    allowed = IMAGE_TYPES + DOC_TYPES + ARCHIVE_TYPES + AUDIO_TYPES + VIDEO_TYPES
    family_matches = (
        (mime.startswith("image/") and ext in IMAGE_TYPES)
        or (mime.startswith("audio/") and ext in AUDIO_TYPES)
        or (mime.startswith("video/") and ext in VIDEO_TYPES)
        or ((mime.startswith("application/") or mime.startswith("text/"))
            and (ext in DOC_TYPES or ext in ARCHIVE_TYPES))
    )
    if ext not in allowed or not family_matches:
        raise HTTPException(status_code=400, detail={"error": "File type not supported for chat attachments"})


@router.post("")
async def upload_images(
    images: list[UploadFile] = File(default=[]),
    user: dict = Depends(require_user),
):
    if len(images) > 6:
        raise HTTPException(status_code=400, detail={"error": "Unexpected field"})
    store = storage.get_storage()
    limit = _limit_bytes("image")
    files = []
    for f in images:
        _validate_image(f)
        ext_no_dot = _ext_no_dot(f.filename)
        if "." + ext_no_dot not in IMAGE_EXTS or ext_no_dot not in _EXT_SIGNATURES:
            raise HTTPException(status_code=400, detail={"error": "Only image files are allowed"})
        data = await _read_limited(f, limit, "Image")
        out_data, out_ext, out_mime = _sniff_and_reencode_image(data, ext_no_dot)
        saved_key = store.save(out_data, f"{uuid.uuid4()}{out_ext}", out_mime)
        files.append({"url": store.public_url(saved_key), "filename": os.path.basename(saved_key)})
    return {"files": files}


@router.post("/single")
async def upload_single(
    image: UploadFile | None = File(default=None),
    user: dict = Depends(require_user),
):
    if image is None or not image.filename:
        raise HTTPException(status_code=400, detail={"error": "No file uploaded"})
    _validate_image(image)
    ext_no_dot = _ext_no_dot(image.filename)
    if "." + ext_no_dot not in IMAGE_EXTS or ext_no_dot not in _EXT_SIGNATURES:
        raise HTTPException(status_code=400, detail={"error": "Only image files are allowed"})
    data = await _read_limited(image, _limit_bytes("image"), "Image")
    out_data, out_ext, out_mime = _sniff_and_reencode_image(data, ext_no_dot)
    store = storage.get_storage()
    saved_key = store.save(out_data, f"{uuid.uuid4()}{out_ext}", out_mime)
    return {"file": {"url": store.public_url(saved_key), "filename": image.filename, "size": len(out_data)}}


@router.post("/attachment")
async def upload_attachment(
    file: UploadFile | None = File(default=None),
    encrypted: bool = False,
    user: dict = Depends(require_user),
):
    if file is None or not file.filename:
        raise HTTPException(status_code=400, detail={"error": "No file uploaded"})
    store = storage.get_storage()

    if encrypted:
        data = await _read_limited(file, int(config.UPLOAD_ARCHIVE_MAX_MB * 1024 * 1024), "File")
        saved_key = store.save(data, f"{uuid.uuid4()}.enc", "application/octet-stream")
        return {
            "file": {
                "url": store.public_url(saved_key),
                "filename": file.filename or "file",
                "kind": "file",
                "mime": "application/octet-stream",
                "size": len(data),
                "encrypted": True,
            }
        }

    _validate_attachment(file)
    ext_no_dot = _ext_no_dot(file.filename)
    if ext_no_dot not in _EXT_SIGNATURES:
        raise HTTPException(status_code=400, detail={"error": "File type not supported for chat attachments"})
    mime = _mime(file)
    kind = _attachment_kind_for_ext(ext_no_dot, mime)
    data = await _read_limited(file, _limit_bytes(kind), "File")

    if kind == "image":
        out_data, out_ext, out_mime = _sniff_and_reencode_image(data, ext_no_dot)
    else:
        family = _sniff_family(data)
        if family not in _EXT_SIGNATURES.get(ext_no_dot, set()):
            raise HTTPException(status_code=400, detail={"error": "File content does not match its file extension"})
        if family == "zip":
            _check_zip_safety(data)
        out_data, out_ext = data, "." + ext_no_dot
        out_mime = _SAFE_MIME.get(ext_no_dot, "application/octet-stream")
        if ext_no_dot == "webm" and kind == "audio":
            out_mime = "audio/webm"

    saved_key = store.save(out_data, f"{uuid.uuid4()}{out_ext}", out_mime)
    return {
        "file": {
            "url": store.public_url(saved_key),
            "filename": file.filename or "file",
            "kind": kind,
            "mime": out_mime,
            "size": len(out_data),
        }
    }
