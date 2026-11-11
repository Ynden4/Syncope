"""Conversion of `logging.*` configuration into runtime options."""

import logging
from pathlib import Path

import pytest

from syncope.config import defaults
from syncope.config.converters import LoggingOptions, logging_options
from syncope.config.errors import ConfigValidationError
from syncope.config.models import AppConfig
from unit.config.helpers import config_data


def config_with_logging(**logging_values: object) -> AppConfig:
    data = config_data()
    data["logging"] = logging_values
    return AppConfig.model_validate(data)


def test_defaults_are_converted_without_changing_them(tmp_path: Path) -> None:
    options = logging_options(AppConfig.model_validate(config_data()), tmp_path)

    assert isinstance(options, LoggingOptions)
    assert options.level == logging.INFO
    assert options.file == (tmp_path / defaults.DEFAULT_LOG_FILE).resolve(strict=False)
    assert options.max_bytes == defaults.DEFAULT_LOG_MAX_BYTES
    assert options.backup_count == defaults.DEFAULT_LOG_BACKUP_COUNT
    assert options.console is True
    assert defaults.DEFAULT_LOG_FILE == "data/logs/syncope.log"
    assert defaults.DEFAULT_LOG_MAX_BYTES == 10 * 1024 * 1024
    assert defaults.DEFAULT_LOG_BACKUP_COUNT == 5


def test_relative_file_is_resolved_against_base_dir(tmp_path: Path) -> None:
    options = logging_options(config_with_logging(file="custom/app.log"), tmp_path)
    assert options.file == (tmp_path / "custom" / "app.log").resolve(strict=False)


def test_absolute_file_is_preserved(tmp_path: Path) -> None:
    absolute = tmp_path / "absolute" / "app.log"
    options = logging_options(config_with_logging(file=str(absolute)), tmp_path / "elsewhere")
    assert options.file == absolute.resolve(strict=False)


def test_home_directory_is_expanded(tmp_path: Path) -> None:
    options = logging_options(config_with_logging(file="~/syncope-test.log"), tmp_path)
    assert options.file == (Path.home() / "syncope-test.log").resolve(strict=False)


def test_relative_base_dir_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigValidationError):
        logging_options(AppConfig.model_validate(config_data()), Path("relative"))


def test_paths_logs_is_not_used_for_logging_file(tmp_path: Path) -> None:
    data = config_data()
    data["paths"] = {"logs": "somewhere/else"}
    data["logging"] = {"file": "app.log"}
    options = logging_options(AppConfig.model_validate(data), tmp_path)
    assert options.file == (tmp_path / "app.log").resolve(strict=False)
    assert options.file != (tmp_path / "somewhere" / "else" / "app.log").resolve(strict=False)


def test_null_file_disables_file_output(tmp_path: Path) -> None:
    options = logging_options(config_with_logging(file=None), tmp_path)
    assert options.file is None


def test_converter_performs_no_file_system_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "not-created"
    monkeypatch.setattr(Path, "mkdir", lambda *args, **kwargs: pytest.fail("mkdir must not be called"))
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: pytest.fail("open must not be called"))

    options = logging_options(config_with_logging(file="data/logs/app.log"), base)

    assert options.file == (base / "data" / "logs" / "app.log").resolve(strict=False)
    assert not base.exists()
