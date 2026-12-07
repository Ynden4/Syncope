"""Infra-owned export of stored playlist backups to a local directory."""

from __future__ import annotations

from pathlib import Path

from syncope.application.playlists.sync.errors import PlaylistPlanInvalidError


class LocalPlaylistBackupExporter:
    """Validate a backup directory and write plan backups exclusively."""

    def validate(self, backup_dir: Path, managed_roots: tuple[Path, ...]) -> None:
        if not backup_dir.is_absolute() or not backup_dir.is_dir() or backup_dir.is_symlink():
            raise PlaylistPlanInvalidError("backup directory must be an existing absolute directory")
        resolved = backup_dir.resolve()
        for root in managed_roots:
            try:
                root_path = root.resolve()
            except OSError:
                continue
            if resolved == root_path or root_path in resolved.parents:
                raise PlaylistPlanInvalidError("backup directory must be outside every managed Windows root")

    def export(
        self,
        backup_dir: Path,
        managed_roots: tuple[Path, ...],
        plan_id: str,
        index: int,
        payload: bytes,
    ) -> str:
        self.validate(backup_dir, managed_roots)
        target = backup_dir / f"{plan_id}-{index}.m3u8"
        try:
            with target.open("xb") as stream:
                stream.write(payload)
                stream.flush()
        except FileExistsError as exc:
            raise PlaylistPlanInvalidError(f"backup export already exists: {target.name}") from exc
        except OSError as exc:
            raise PlaylistPlanInvalidError(f"backup export failed: {exc}") from exc
        return str(target)


__all__ = ["LocalPlaylistBackupExporter"]
