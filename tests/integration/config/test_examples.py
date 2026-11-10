"""The shipped example configuration files are valid and usable end to end."""

from pathlib import Path

from syncope.config import (
    ConfigStore,
    config_files,
    domain_devices,
    load_config,
    load_directory_pairs,
    load_playlist_pairs,
    runtime_paths,
    validate_playlist_pairs,
)

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "config"


def test_all_examples_load() -> None:
    config = load_config(CONFIG_DIR / "config.example.yaml")
    directory_pairs = load_directory_pairs(CONFIG_DIR / "directory_pairs.example.yaml")
    playlist_pairs = load_playlist_pairs(CONFIG_DIR / "playlist_pairs.example.yaml")

    assert [device.id for device in config.devices.items] == ["pc", "phone", "tablet"]
    assert len(directory_pairs.pairs) == 2
    assert len(playlist_pairs.pairs) == 1
    assert playlist_pairs.pairs[0].master is None
    validate_playlist_pairs(config, playlist_pairs)


def test_examples_produce_two_devices_and_absolute_paths() -> None:
    config = load_config(CONFIG_DIR / "config.example.yaml")
    directory_pairs = load_directory_pairs(CONFIG_DIR / "directory_pairs.example.yaml")

    devices = domain_devices(config, directory_pairs)
    assert [device.device_id.value for device in devices] == ["pc", "phone"]

    paths = runtime_paths(config, ROOT)
    assert paths.data.is_absolute()
    assert paths.reports.is_absolute()

    files = config_files(config, ROOT)
    assert files.directory_pairs == (ROOT / "config" / "directory_pairs.yaml").resolve(strict=False)
    assert files.playlist_pairs == (ROOT / "config" / "playlist_pairs.yaml").resolve(strict=False)


async def test_example_round_trip_preserves_comments_outside_the_branch(tmp_path: Path) -> None:
    source = (CONFIG_DIR / "config.example.yaml").read_text(encoding="utf-8")
    path = tmp_path / "config" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")

    store = ConfigStore(path, base_dir=tmp_path)
    await store.load()
    await store.update_section(("logging",), {"level": "DEBUG"})

    text = path.read_text(encoding="utf-8")
    assert "# Syncope config.yaml - schema version 1." in text
    assert "level: DEBUG" in text
    assert store.current.logging.level == "DEBUG"
