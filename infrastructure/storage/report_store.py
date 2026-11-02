"""Create scoped UTF-8 reports with verified contents and atomic, non-overwriting publication."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
import unicodedata

from infrastructure.settings import PROJECT_ROOT

logger = logging.getLogger(__name__)


class ReportInputError(ValueError):
    pass


class ReportStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class SavedReport:
    report_id: str
    filename: str
    path: str
    format: str
    size_bytes: int
    sha256: str
    created_at: str
    status: str = "saved"


class ReportStore:
    EXTENSIONS = {"markdown": ".md", "txt": ".txt", "json": ".json"}

    def __init__(self, *, user_id: str, session_id: str, output_dir=None, max_file_bytes=1024 * 1024):
        for value in (user_id, session_id):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Report user and session must be non-empty strings.")
        if type(max_file_bytes) is not int or max_file_bytes < 1:
            raise ValueError("max_file_bytes must be a positive integer.")
        directory = PROJECT_ROOT / "data" / "reports" if output_dir is None else Path(output_dir).expanduser()
        if not directory.is_absolute():
            directory = PROJECT_ROOT / directory
        self.output_dir = directory.resolve()
        identity = json.dumps([user_id.strip(), session_id.strip()], ensure_ascii=False).encode("utf-8")
        self.directory = self.output_dir / hashlib.sha256(identity).hexdigest()
        self.max_file_bytes = max_file_bytes

    def _filename(self, filename, format):
        if not isinstance(format, str) or format not in self.EXTENSIONS:
            raise ReportInputError("format must be markdown, txt or json")
        if (not isinstance(filename, str) or not filename or len(filename) > 100
                or filename != filename.strip() or filename.endswith(".") or filename.startswith(".")
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', filename)):
            raise ReportInputError("filename must be a plain file name of 1 to 100 characters, without a path")
        device_name = unicodedata.normalize("NFKC", filename.split(".")[0]).rstrip(" .")
        if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", device_name, re.IGNORECASE):
            raise ReportInputError("filename is reserved by the operating system")
        extension = Path(filename).suffix.lower()
        expected = self.EXTENSIONS[format]
        if extension and extension != expected:
            raise ReportInputError("filename extension must match format")
        stem = filename[:-len(extension)] if extension else filename
        if stem.endswith((" ", ".")):
            raise ReportInputError("filename stem must not end with a space or dot")
        try:
            filename.encode("utf-8")
        except UnicodeError:
            raise ReportInputError("filename must be valid UTF-8 text") from None
        return stem

    def _payload(self, content, format):
        if not isinstance(content, str) or not content.strip():
            raise ReportInputError("content must be non-empty UTF-8 text")
        try:
            payload = content.encode("utf-8")
            if len(payload) > self.max_file_bytes:
                raise ReportInputError("report exceeds max_file_bytes")
            if format == "json":
                def reject_constant(value):
                    raise ValueError("Non-finite number")

                def unique_object(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("Duplicate JSON key")
                        result[key] = value
                    return result

                value = json.loads(content, parse_constant=reject_constant, object_pairs_hook=unique_object)
                payload = (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
        except (ValueError, TypeError, RecursionError) as exc:
            if isinstance(exc, ReportInputError):
                raise
            raise ReportInputError("content must be valid UTF-8 text; JSON must have unique keys and finite values") from None
        if len(payload) > self.max_file_bytes:
            raise ReportInputError("formatted report exceeds max_file_bytes")
        return payload

    def read_verified(self, receipt: dict) -> bytes:
        """只重读当前作用域的真实交付物，大小及摘要必须匹配保存收据。"""
        try:
            name, identity, format = receipt["filename"], receipt["report_id"], receipt["format"]
            if (not isinstance(name, str) or format not in self.EXTENSIONS
                    or not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{32}", identity)
                    or not name.endswith("-" + identity + self.EXTENSIONS[format])):
                raise ReportInputError("Invalid report identity")
            stem = name[:-(33 + len(self.EXTENSIONS[format]))]
            original = stem + self.EXTENSIONS[format]
            self._filename(original if len(original) <= 100 else stem, format)
            target = self.directory / name
            if (self.output_dir.resolve() != self.output_dir or self.directory.resolve() != self.directory
                    or target.resolve() != target or target.is_symlink()
                    or Path(receipt["path"]) != target):
                raise ReportStorageError("Report path is outside the original scope")
            with target.open("rb") as stream:
                payload = stream.read(self.max_file_bytes + 1)
            if (len(payload) > self.max_file_bytes or len(payload) != receipt["size_bytes"]
                    or hashlib.sha256(payload).hexdigest() != receipt["sha256"]):
                raise ReportStorageError("Report contents changed")
            return payload
        except (OSError, KeyError, TypeError) as exc:
            raise ReportStorageError("Report could not be verified") from exc

    def save(self, *, filename: str, format: str, content: str) -> SavedReport:
        stem = self._filename(filename, format)
        payload = self._payload(content, format)
        report_id = uuid4().hex
        target = self.directory / f"{stem}-{report_id}{self.EXTENSIONS[format]}"
        digest = hashlib.sha256(payload).hexdigest()
        saved = SavedReport(report_id, target.name, target.as_posix(), format, len(payload), digest,
                            datetime.now(timezone.utc).isoformat())
        temporary = None
        try:
            # User/session values never become path components. Reject redirected scope directories.
            if self.output_dir.resolve() != self.output_dir:
                raise ReportStorageError("Report output directory changed.")
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if self.directory.resolve() != self.directory:
                raise ReportStorageError("Report scope directory was redirected.")
            self.directory.mkdir(exist_ok=True)
            if self.directory.resolve() != self.directory:
                raise ReportStorageError("Report scope directory was redirected.")
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.directory, prefix=".report-", suffix=".tmp",
                                             delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            actual = temporary.read_bytes()
            if len(actual) != saved.size_bytes or hashlib.sha256(actual).hexdigest() != saved.sha256:
                raise ReportStorageError("Report verification failed.")
            # A hard link publishes the complete verified file atomically, and never replaces a target.
            os.link(temporary, target)
            return saved
        except OSError as exc:
            raise ReportStorageError("Report could not be saved.") from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary report file.")
