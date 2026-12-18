"""Cloud SQLite state persistence via a private Hugging Face Dataset repository.

Free cloud containers (HF Spaces, Render Free, Koyeb Free) have ephemeral disks
that reset on container rebuilds or restarts. When `HF_TOKEN` and `HF_STATE_REPO`
are configured, this module:
  1. Restores `bot_state.db` on startup before SQLite opens it.
  2. Periodically snapshots the live WAL database via `sqlite3.Connection.backup()`
     and uploads it to the private dataset repo without blocking the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

logger = logging.getLogger("KosellBot.StateSync")

try:
    from huggingface_hub import HfApi, hf_hub_download

    _HF_AVAILABLE = True
except ImportError:  # pragma: no cover
    HfApi = None  # type: ignore[assignment]
    hf_hub_download = None  # type: ignore[assignment]
    _HF_AVAILABLE = False


def create_sqlite_snapshot(src_db_path: Path, dst_db_path: Path) -> bool:
    """Create a transactionally consistent single-file snapshot of a WAL SQLite DB."""
    if not src_db_path.exists():
        return False
    dst_db_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_db_path.exists():
        dst_db_path.unlink()

    src_conn = sqlite3.connect(str(src_db_path), timeout=20.0)
    dst_conn = sqlite3.connect(str(dst_db_path), timeout=20.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    return dst_db_path.exists() and dst_db_path.stat().st_size > 0


class CloudStateSync:
    """Restores and backs up `bot_state.db` to a private Hugging Face Dataset repo."""

    REMOTE_FILENAME = "bot_state.db"

    def __init__(
        self,
        db_path: Path,
        *,
        token: str | None = None,
        repo_id: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.token = (
            token if token is not None else os.environ.get("HF_TOKEN", "")
        ).strip()
        self.repo_id = (
            repo_id if repo_id is not None else os.environ.get("HF_STATE_REPO", "")
        ).strip()
        self._last_fingerprint: tuple[int, int, int, int] | None = None
        self._lock = asyncio.Lock()

    @property
    def is_enabled(self) -> bool:
        return bool(_HF_AVAILABLE and self.token and self.repo_id)

    def _db_fingerprint(self) -> tuple[int, int, int, int]:
        db_size = 0
        db_mtime = 0
        wal_size = 0
        wal_mtime = 0
        if self.db_path.exists():
            st = self.db_path.stat()
            db_size = st.st_size
            db_mtime = st.st_mtime_ns
        wal_path = Path(f"{self.db_path}-wal")
        if wal_path.exists():
            wst = wal_path.stat()
            wal_size = wst.st_size
            wal_mtime = wst.st_mtime_ns
        return (db_size, db_mtime, wal_size, wal_mtime)

    def restore_if_needed(self, *, force: bool = False) -> bool:
        """Download `bot_state.db` before `BotStorage` opens if local DB is missing."""
        if not self.is_enabled:
            return False

        env_force = os.environ.get("FORCE_STATE_RESTORE", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if not (force or env_force):
            if self.db_path.exists() and self.db_path.stat().st_size > 4096:
                self._last_fingerprint = self._db_fingerprint()
                return False

        try:
            with tempfile.TemporaryDirectory(prefix="kosell_restore_") as tmp_dir:
                downloaded = Path(
                    hf_hub_download(
                        repo_id=self.repo_id,
                        filename=self.REMOTE_FILENAME,
                        repo_type="dataset",
                        token=self.token,
                        local_dir=tmp_dir,
                        force_download=True,
                    )
                )
                if not downloaded.exists() or downloaded.stat().st_size < 100:
                    return False
                with downloaded.open("rb") as fh:
                    header = fh.read(16)
                if header != b"SQLite format 3\x00":
                    logger.warning("Пропущено восстановление БД: неверный заголовок SQLite.")
                    return False

                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{self.db_path}{suffix}")
                    if sidecar.exists():
                        sidecar.unlink()
                shutil.copy2(downloaded, self.db_path)
                self._last_fingerprint = self._db_fingerprint()
                logger.info(
                    "Облачная база состояния восстановлена из %s (%d байт).",
                    self.repo_id,
                    self.db_path.stat().st_size,
                )
                return True
        except Exception as exc:
            msg = str(exc)
            if "404" in msg or "Entry Not Found" in msg or "Repository Not Found" in msg:
                logger.info("Удалённая база в %s ещё не создана — старт с новой БД.", self.repo_id)
            else:
                logger.warning("Не удалось скачать облачную БД из %s: %s", self.repo_id, exc)
            return False

    def _upload_snapshot_sync(self) -> bool:
        if not self.is_enabled or not self.db_path.exists():
            return False
        api = HfApi(token=self.token)
        api.create_repo(
            repo_id=self.repo_id,
            repo_type="dataset",
            private=True,
            exist_ok=True,
        )
        with tempfile.TemporaryDirectory(prefix="kosell_backup_") as tmp_dir:
            snap_path = Path(tmp_dir) / self.REMOTE_FILENAME
            if not create_sqlite_snapshot(self.db_path, snap_path):
                return False
            api.upload_file(
                path_or_fileobj=str(snap_path),
                path_in_repo=self.REMOTE_FILENAME,
                repo_id=self.repo_id,
                repo_type="dataset",
                commit_message="Auto-sync bot_state.db",
            )
        return True

    async def backup_once(self, *, force: bool = False) -> bool:
        """Snapshot and upload SQLite DB if changed since last upload."""
        if not self.is_enabled or not self.db_path.exists():
            return False
        async with self._lock:
            fp = self._db_fingerprint()
            if not force and self._last_fingerprint == fp:
                return False
            try:
                ok = await asyncio.to_thread(self._upload_snapshot_sync)
                if ok:
                    self._last_fingerprint = self._db_fingerprint()
                    logger.debug("Снимок bot_state.db синхронизирован в %s", self.repo_id)
                return ok
            except Exception as exc:
                logger.warning("Ошибка облачного бэкапа БД (%s): %s", self.repo_id, exc)
                return False
