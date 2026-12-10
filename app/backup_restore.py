"""
backup_restore.py — Selective backup and restore for LinkedIn EasyApply AI.

Strictly excludes API keys, secrets, and sensitive user PII from all
backup archives.  Restores are validated and sanitized before writing.
"""

import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone

import yaml

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BACKUP_VERSION = 1

MAX_RESTORE_ZIP_BYTES = 50 * 1024 * 1024  # 50 MB

SENSITIVE_KEY_FRAGMENTS = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "token",
    "auth",
    "credential",
)

BACKUP_CATEGORIES = {
    "job_config": {
        "label": "Job Search & Bot Settings",
        "files": ["config/config.yaml"],
    },
    "ai_settings": {
        "label": "AI & Local LLM Settings (API Key Excluded)",
        "files": ["config/gemini_config.yaml"],
    },
    "bio_config": {
        "label": "Bio / Cover Context",
        "files": ["config/bio_config.yaml"],
    },
    "job_history": {
        "label": "Applied & Scouted Job History",
        "files": ["work/job_history.db"],
    },
    "ai_cache": {
        "label": "Learned Q&A Seeds & Answer Cache",
        "files": ["work/ml_seeds.json", "work/qa_cache.json"],
    },
}

# Files that must *never* appear in a backup or restore archive.
_ALWAYS_EXCLUDED = frozenset({
    "config/secrets.yaml",
    "work/resume.pdf",
    "work/bot.log",
})

# ---------------------------------------------------------------------------
# Sanitization helpers
# ---------------------------------------------------------------------------


def _sanitize_mapping(data):
    """Recursively strip keys whose names contain sensitive fragments.

    Returns a new structure with the same shape as *data* but with all
    sensitive key/value pairs removed.
    """
    if isinstance(data, dict):
        return {
            k: _sanitize_mapping(v)
            for k, v in data.items()
            if not any(frag in str(k).lower() for frag in SENSITIVE_KEY_FRAGMENTS)
        }
    if isinstance(data, list):
        return [_sanitize_mapping(item) for item in data]
    return data


def _sanitize_job_config(data):
    """Sanitize *data* and additionally blank out local resume paths.

    After generic sanitization, if the result contains an ``uploads.resume``
    key the value is replaced with an empty string so that local filesystem
    paths / usernames are not leaked.
    """
    result = _sanitize_mapping(data)
    if (
        isinstance(result, dict)
        and isinstance(result.get("uploads"), dict)
        and "resume" in result["uploads"]
    ):
        result["uploads"]["resume"] = ""
    return result


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


def _snapshot_sqlite_bytes(db_path):
    """Create a consistent snapshot of *db_path* and return its raw bytes.

    Uses the SQLite online-backup API so the snapshot is safe even while
    the database is in use.
    """
    src_conn = sqlite3.connect(db_path)
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(tmp_fd)
    try:
        dst_conn = sqlite3.connect(tmp_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
        with open(tmp_path, "rb") as fh:
            return fh.read()
    finally:
        src_conn.close()
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _validate_sqlite_bytes(raw_bytes):
    """Validate that *raw_bytes* is a well-formed, intact SQLite database.

    Raises :class:`ValueError` if the bytes are not a valid SQLite file or
    if the integrity check fails.
    """
    if not raw_bytes.startswith(b"SQLite format 3\x00"):
        raise ValueError("Invalid SQLite database: bad magic header.")

    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(tmp_fd)
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw_bytes)
        conn = sqlite3.connect(tmp_path)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                raise ValueError(
                    "SQLite integrity check failed: "
                    f"{result[0] if result else 'no result'}"
                )
        finally:
            conn.close()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Atomic file writer
# ---------------------------------------------------------------------------


def _atomic_write_bytes(target_path, data_bytes):
    """Write *data_bytes* to *target_path* atomically.

    The data is first written to a temporary file in the same directory and
    then moved into place so that readers never see a partially-written file.
    """
    target_dir = os.path.dirname(target_path) or "."
    os.makedirs(target_dir, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=target_dir)
    try:
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(data_bytes)
        shutil.move(tmp_path, target_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------


def create_backup_zip(project_root, selected_categories):
    """Create an in-memory ZIP archive containing selected backup categories.

    Parameters
    ----------
    project_root : str
        Absolute or relative path to the project root directory.
    selected_categories : list[str]
        Category keys (must be valid keys of :data:`BACKUP_CATEGORIES`).

    Returns
    -------
    tuple[io.BytesIO, list[str]]
        A seeked-to-zero ``BytesIO`` buffer containing the ZIP data and the
        list of archive member paths that were actually included.

    Raises
    ------
    ValueError
        If no valid categories are selected.
    """
    valid_categories = [
        c for c in selected_categories if c in BACKUP_CATEGORIES
    ]
    if not valid_categories:
        raise ValueError("No valid backup categories selected.")

    buf = io.BytesIO()
    included_files = []

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:

        # ---- job_config -------------------------------------------------------
        if "job_config" in valid_categories:
            src = os.path.join(project_root, "config", "config.yaml")
            if os.path.isfile(src):
                with open(src, "r", encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                sanitized = _sanitize_job_config(data)
                yaml_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                zf.writestr("config/config.yaml", yaml_bytes)
                included_files.append("config/config.yaml")

        # ---- ai_settings ------------------------------------------------------
        if "ai_settings" in valid_categories:
            src = os.path.join(project_root, "config", "gemini_config.yaml")
            if os.path.isfile(src):
                with open(src, "r", encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                sanitized = _sanitize_mapping(data)
                yaml_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                zf.writestr("config/gemini_config.yaml", yaml_bytes)
                included_files.append("config/gemini_config.yaml")

        # ---- bio_config -------------------------------------------------------
        if "bio_config" in valid_categories:
            src = os.path.join(project_root, "config", "bio_config.yaml")
            if os.path.isfile(src):
                with open(src, "r", encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                sanitized = _sanitize_mapping(data)
                yaml_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                zf.writestr("config/bio_config.yaml", yaml_bytes)
                included_files.append("config/bio_config.yaml")

        # ---- job_history ------------------------------------------------------
        if "job_history" in valid_categories:
            src = os.path.join(project_root, "work", "job_history.db")
            if os.path.isfile(src):
                db_bytes = _snapshot_sqlite_bytes(src)
                zf.writestr("work/job_history.db", db_bytes)
                included_files.append("work/job_history.db")

        # ---- ai_cache ---------------------------------------------------------
        if "ai_cache" in valid_categories:
            for cache_file in ("work/ml_seeds.json", "work/qa_cache.json"):
                src = os.path.join(project_root, *cache_file.split("/"))
                if os.path.isfile(src):
                    with open(src, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    json_bytes = json.dumps(
                        data, indent=2, ensure_ascii=False
                    ).encode("utf-8")
                    zf.writestr(cache_file, json_bytes)
                    included_files.append(cache_file)

        # ---- manifest ---------------------------------------------------------
        manifest = {
            "version": BACKUP_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "categories": valid_categories,
            "included_files": included_files,
            "excluded": [
                "config/secrets.yaml",
                "gemini_api_key",
                "work/resume.pdf",
                "work/bot.log",
            ],
        }
        zf.writestr(
            "manifest.json",
            json.dumps(manifest, indent=2, ensure_ascii=False),
        )

    buf.seek(0)
    return buf, included_files


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def restore_backup_zip(project_root, zip_bytes, selected_categories):
    """Restore selected categories from a backup ZIP archive.

    Parameters
    ----------
    project_root : str
        Absolute or relative path to the project root directory.
    zip_bytes : bytes
        Raw bytes of the ZIP archive.
    selected_categories : list[str]
        Category keys to restore (must be valid keys of
        :data:`BACKUP_CATEGORIES`).

    Returns
    -------
    dict
        ``{"restored": [...], "skipped": [...]}`` listing the archive
        members that were written and those that were expected but absent.

    Raises
    ------
    ValueError
        On invalid input, oversized archive, or corrupt data.
    """
    # --- size guard -----------------------------------------------------------
    if len(zip_bytes) > MAX_RESTORE_ZIP_BYTES:
        raise ValueError(
            f"Backup archive exceeds maximum allowed size "
            f"({MAX_RESTORE_ZIP_BYTES} bytes)."
        )

    # --- category validation --------------------------------------------------
    valid_categories = [
        c for c in selected_categories if c in BACKUP_CATEGORIES
    ]
    if not valid_categories:
        raise ValueError("No valid backup categories selected.")

    # --- open archive ---------------------------------------------------------
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile:
        raise ValueError("Invalid ZIP archive.")

    restored_files = []
    skipped_files = []

    # Build the set of archive member paths we are allowed to read.
    allowed_members = set()
    for cat in valid_categories:
        for f in BACKUP_CATEGORIES[cat]["files"]:
            if f not in _ALWAYS_EXCLUDED:
                allowed_members.add(f)

    # Ensure target directories exist.
    os.makedirs(os.path.join(project_root, "config"), exist_ok=True)
    os.makedirs(os.path.join(project_root, "work"), exist_ok=True)

    member_set = set(zf.namelist())

    try:
        # ---- config/config.yaml ----------------------------------------------
        if "job_config" in valid_categories:
            member = "config/config.yaml"
            if member in allowed_members and member in member_set:
                raw = zf.read(member)
                data = yaml.safe_load(raw)
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected dict in {member}, got {type(data).__name__}."
                    )
                sanitized = _sanitize_job_config(data)
                out_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                target = os.path.join(project_root, *member.split("/"))
                _atomic_write_bytes(target, out_bytes)
                restored_files.append(member)
            else:
                skipped_files.append(member)

        # ---- config/gemini_config.yaml ---------------------------------------
        if "ai_settings" in valid_categories:
            member = "config/gemini_config.yaml"
            if member in allowed_members and member in member_set:
                raw = zf.read(member)
                data = yaml.safe_load(raw)
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected dict in {member}, got {type(data).__name__}."
                    )
                sanitized = _sanitize_mapping(data)

                # Preserve the user's existing API key so it is never lost.
                existing_path = os.path.join(
                    project_root, "config", "gemini_config.yaml"
                )
                if os.path.isfile(existing_path):
                    with open(existing_path, "r", encoding="utf-8") as fh:
                        existing_data = yaml.safe_load(fh)
                    if isinstance(existing_data, dict):
                        existing_key = existing_data.get("gemini_api_key")
                        if existing_key:
                            sanitized["gemini_api_key"] = existing_key

                out_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                target = os.path.join(project_root, *member.split("/"))
                _atomic_write_bytes(target, out_bytes)
                restored_files.append(member)
            else:
                skipped_files.append(member)

        # ---- config/bio_config.yaml ------------------------------------------
        if "bio_config" in valid_categories:
            member = "config/bio_config.yaml"
            if member in allowed_members and member in member_set:
                raw = zf.read(member)
                data = yaml.safe_load(raw)
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected dict in {member}, got {type(data).__name__}."
                    )
                sanitized = _sanitize_mapping(data)
                out_bytes = yaml.safe_dump(
                    sanitized, sort_keys=False
                ).encode("utf-8")
                target = os.path.join(project_root, *member.split("/"))
                _atomic_write_bytes(target, out_bytes)
                restored_files.append(member)
            else:
                skipped_files.append(member)

        # ---- work/job_history.db ---------------------------------------------
        if "job_history" in valid_categories:
            member = "work/job_history.db"
            if member in allowed_members and member in member_set:
                raw = zf.read(member)
                _validate_sqlite_bytes(raw)
                target = os.path.join(project_root, *member.split("/"))
                _atomic_write_bytes(target, raw)
                restored_files.append(member)
            else:
                skipped_files.append(member)

        # ---- work/ml_seeds.json & work/qa_cache.json -------------------------
        if "ai_cache" in valid_categories:
            for member in ("work/ml_seeds.json", "work/qa_cache.json"):
                if member in allowed_members and member in member_set:
                    raw = zf.read(member)
                    data = json.loads(raw)
                    if not isinstance(data, (dict, list)):
                        raise ValueError(
                            f"Expected dict or list in {member}, "
                            f"got {type(data).__name__}."
                        )
                    out_bytes = json.dumps(
                        data, indent=2, ensure_ascii=False
                    ).encode("utf-8")
                    target = os.path.join(project_root, *member.split("/"))
                    _atomic_write_bytes(target, out_bytes)
                    restored_files.append(member)
                else:
                    skipped_files.append(member)
    finally:
        zf.close()

    return {"restored": restored_files, "skipped": skipped_files}