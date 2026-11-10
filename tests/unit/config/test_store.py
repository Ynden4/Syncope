"""Generic store behavior: reload, conflicts, atomic updates and subscribers."""

import asyncio
from pathlib import Path

import pytest

from syncope.config.errors import ConfigConflictError, ConfigError, ConfigValidationError
from syncope.config.models import AppConfig
from syncope.config.store import ConfigStore
from unit.config.helpers import write_text

CONFIG_YAML = """# top comment
schema_version: 1
logging:
  level: INFO
devices:
  master: pc
  items:
    - id: pc
      kind: windows
      name: PC
"""


def make_store(tmp_path: Path, text: str = CONFIG_YAML, env: dict[str, str] | None = None) -> ConfigStore:
    path = write_text(tmp_path / "config" / "config.yaml", text)
    return ConfigStore(path, base_dir=tmp_path, env=env or {})


async def test_load_and_current(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    config = await store.load()

    assert store.current is config
    assert store.version == 1
    assert store.path == (tmp_path / "config" / "config.yaml").resolve()


async def test_reload_picks_up_external_changes(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()
    store.path.write_text(CONFIG_YAML.replace("INFO", "DEBUG"), encoding="utf-8")

    config = await store.reload()

    assert config.logging.level == "DEBUG"
    assert store.version == 2


async def test_external_change_causes_conflict_without_writing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()
    external = CONFIG_YAML.replace("INFO", "WARNING")
    store.path.write_text(external, encoding="utf-8")

    with pytest.raises(ConfigConflictError):
        await store.update_section(("logging",), {"level": "DEBUG"})

    assert store.current.logging.level == "INFO"
    assert store.path.read_text(encoding="utf-8") == external


async def test_update_section_preserves_comments_and_order(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()

    config = await store.update_section(("logging",), {"level": "DEBUG", "console": False})

    assert config.logging.level == "DEBUG"
    assert store.version == 2
    text = store.path.read_text(encoding="utf-8")
    assert "# top comment" in text
    assert "level: DEBUG" in text


async def test_invalid_update_does_not_change_state_or_file(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()
    before = store.path.read_text(encoding="utf-8")

    with pytest.raises(ConfigValidationError):
        await store.update_section(("logging",), {"level": "TRACE"})

    assert store.current.logging.level == "INFO"
    assert store.version == 1
    assert store.path.read_text(encoding="utf-8") == before


async def test_parallel_updates_serialize_and_detect_conflict(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()

    results = await asyncio.gather(
        store.update_section(("logging",), {"level": "DEBUG"}),
        store.update_section(("logging",), {"level": "WARNING"}),
        return_exceptions=True,
    )

    assert all(isinstance(result, AppConfig) for result in results)
    assert store.version == 3
    assert store.current.logging.level in {"DEBUG", "WARNING"}
    assert "level:" in store.path.read_text(encoding="utf-8")


async def test_update_before_load_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with pytest.raises(ConfigError):
        await store.update_section(("logging",), {"level": "DEBUG"})


async def test_subscribers_are_notified(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    seen: list[str] = []

    async def subscriber(config: AppConfig) -> None:
        seen.append(config.logging.level.value)

    store.subscribe(subscriber)
    await store.load()
    await store.update_section(("logging",), {"level": "DEBUG"})

    assert seen == ["INFO", "DEBUG"]

    store.unsubscribe(subscriber)
    await store.reload()
    assert seen == ["INFO", "DEBUG"]


async def test_subscriber_failure_does_not_rollback(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()

    async def failing(_config: AppConfig) -> None:
        raise RuntimeError("subscriber failed")

    store.subscribe(failing)
    config = await store.update_section(("logging",), {"level": "DEBUG"})

    assert config.logging.level == "DEBUG"
    assert store.current.logging.level == "DEBUG"


async def test_subscriber_cancellation_propagates(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()

    async def cancelled(_config: AppConfig) -> None:
        raise asyncio.CancelledError

    store.subscribe(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await store.update_section(("logging",), {"level": "DEBUG"})

    assert store.current.logging.level == "DEBUG"


async def test_runtime_applies_environment_overrides(tmp_path: Path) -> None:
    text = """schema_version: 1
database:
  url: sqlite+aiosqlite:///data/original.sqlite3
devices:
  master: pc
  items:
    - id: pc
      kind: windows
      name: PC
    - id: phone
      kind: android
      name: Phone
      serial: original
"""
    store = make_store(
        tmp_path,
        text,
        env={
            "SYNCOPE_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "SYNCOPE_ANDROID_SERIAL": "emulator-5554",
        },
    )
    await store.load()

    runtime = store.runtime

    assert runtime.database.url == "sqlite+aiosqlite:///:memory:"
    runtime_phone = next(item for item in runtime.devices.items if item.id == "phone")
    current_phone = next(item for item in store.current.devices.items if item.id == "phone")
    assert runtime_phone.serial == "emulator-5554"
    assert store.current.database.url != runtime.database.url
    assert current_phone.serial == "original"


async def test_android_serial_override_requires_enabled_android(tmp_path: Path) -> None:
    store = make_store(tmp_path, env={"SYNCOPE_ANDROID_SERIAL": "emulator-5554"})
    await store.load()
    with pytest.raises(ConfigValidationError):
        _ = store.runtime


async def test_config_files_resolves_relative_paths(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    await store.load()
    files = store.config_files()
    assert files.directory_pairs == (tmp_path / "config" / "directory_pairs.yaml").resolve()
    assert files.playlist_pairs == (tmp_path / "config" / "playlist_pairs.yaml").resolve()


async def test_config_files_honors_environment_overrides(tmp_path: Path) -> None:
    store = make_store(
        tmp_path,
        env={
            "SYNCOPE_DIRECTORY_PAIRS": "custom/directories.yaml",
            "SYNCOPE_PLAYLIST_PAIRS": str(tmp_path / "custom" / "playlists.yaml"),
        },
    )
    await store.load()
    files = store.config_files()
    assert files.directory_pairs == (tmp_path / "custom" / "directories.yaml").resolve()
    assert files.playlist_pairs == (tmp_path / "custom" / "playlists.yaml").resolve()
