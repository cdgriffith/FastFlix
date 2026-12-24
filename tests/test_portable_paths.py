# -*- coding: utf-8 -*-
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fastflix import component_folders
from fastflix.models import config as cfg
from fastflix.models.config import Config, MissingFF
from fastflix.models.fastflix import FastFlix, portable_data_path


@pytest.fixture(autouse=True)
def reset_component_folders():
    yield
    component_folders.set_components_dir(None)
    component_folders.set_portable_components_dir(None)


def test_portable_paths_stay_next_to_portable_config(tmp_path, monkeypatch):
    """#764: portable mode must not share queue.yaml / history / logs with an installed FastFlix in AppData."""
    monkeypatch.chdir(tmp_path)
    ff = FastFlix()
    default_queue = ff.queue_path
    ff.use_portable_paths()

    assert ff.data_path == tmp_path / "fastflix_data" == portable_data_path()
    assert ff.queue_path == tmp_path / "fastflix_data" / "queue.yaml"
    assert ff.log_path == tmp_path / "fastflix_data" / "logs"
    assert ff.queue_path != default_queue


def test_non_portable_paths_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ff = FastFlix()
    assert tmp_path not in ff.queue_path.parents
    assert tmp_path not in component_folders.component_folder("FFmpeg").parents


def test_portable_first_launch_keeps_downloaded_ffmpeg_local(tmp_path, monkeypatch):
    """#794: FFmpeg is downloaded after the first config load fails, then the config is loaded again."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(component_folders, "user_data_dir", lambda name, **_: str(tmp_path / "AppData" / name))
    monkeypatch.setattr(cfg.shutil, "which", lambda name: None)
    for name in ("FF_CONFIG", "FF_WORKDIR", "FF_FFMPEG", "FF_FFPROBE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "fastflix.yaml").touch()

    FastFlix().use_portable_paths()
    config = Config()
    with pytest.raises(MissingFF):
        config.load(portable_mode=True)

    bin_folder = component_folders.component_folder("FFmpeg") / "bin"
    assert bin_folder == tmp_path / "fastflix_data" / "components" / "FFmpeg" / "bin"
    bin_folder.mkdir(parents=True)
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        (bin_folder / name).write_bytes(b"x")

    config.load()
    assert config.ffmpeg == bin_folder / "ffmpeg.exe"
    assert config.ffprobe == bin_folder / "ffprobe.exe"
    assert config.components_dir is None
    assert component_folders.component_folder("NVEnc") == tmp_path / "fastflix_data" / "components" / "NVEnc"


@pytest.fixture
def existing_portable_app(tmp_path, monkeypatch):
    """A portable install from before #794: its saved config names components in AppData."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(component_folders, "user_data_dir", lambda name, **_: str(tmp_path / "AppData" / name))
    monkeypatch.setattr(cfg.shutil, "which", lambda name: None)
    for name in ("FF_CONFIG", "FF_WORKDIR", "FF_FFMPEG", "FF_FFPROBE"):
        monkeypatch.delenv(name, raising=False)
    add_files(tmp_path / "AppData" / "FFmpeg" / "bin", "ffmpeg.exe", "ffprobe.exe")
    add_files(tmp_path / "AppData" / "NVEnc", "NVEncC64.exe")
    config = Config()
    config.config_path = tmp_path / "fastflix.yaml"
    config.nvencc = tmp_path / "AppData" / "NVEnc" / "NVEncC64.exe"
    config.save()
    fastflix = FastFlix(config=config)
    fastflix.use_portable_paths()
    config.load(portable_mode=True)
    assert config.ffmpeg == tmp_path / "AppData" / "FFmpeg" / "bin" / "ffmpeg.exe"
    return SimpleNamespace(fastflix=fastflix)


def add_files(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"x")


def config_after_restart():
    config = Config()
    config.load(portable_mode=True)
    return config


def test_version_warning_download_is_used_by_existing_portable_install(tmp_path, monkeypatch, existing_portable_app):
    """#794: the download no longer overwrites the AppData copy the config names, so the config has to follow it."""
    from fastflix import application

    widgets = MagicMock()
    box = widgets.QMessageBox.return_value
    box.clickedButton.return_value = box.addButton.return_value
    widgets.QCheckBox.return_value.isChecked.return_value = False
    monkeypatch.setattr(application, "QtWidgets", widgets)
    refreshed = []
    monkeypatch.setattr(application, "_refresh_ffmpeg_info", lambda app: refreshed.append(app.fastflix.config.ffmpeg))
    bin_folder = tmp_path / "fastflix_data" / "components" / "FFmpeg" / "bin"
    container = MagicMock()
    container.status_bar.run_tasks.side_effect = lambda *_, **__: add_files(bin_folder, "ffmpeg.exe", "ffprobe.exe")

    application._handle_ffmpeg_version_warning_windows(existing_portable_app, container)

    assert refreshed == [bin_folder / "ffmpeg.exe"]
    config = config_after_restart()
    assert (config.ffmpeg, config.ffprobe) == (bin_folder / "ffmpeg.exe", bin_folder / "ffprobe.exe")


def test_updated_components_are_used_after_restart(tmp_path, existing_portable_app):
    components = tmp_path / "fastflix_data" / "components"
    # Only NVEnc was updated so far
    add_files(components / "NVEnc", "NVEncC64.exe")
    (components / "FFmpeg").mkdir()
    config = config_after_restart()
    assert config.nvencc == components / "NVEnc" / "NVEncC64.exe"
    assert config.ffmpeg == tmp_path / "AppData" / "FFmpeg" / "bin" / "ffmpeg.exe"

    add_files(components / "FFmpeg" / "bin", "ffmpeg.exe", "ffprobe.exe")
    assert config_after_restart().ffmpeg == components / "FFmpeg" / "bin" / "ffmpeg.exe"


@pytest.mark.parametrize("portable_mode", (True, False))
def test_saved_paths_are_kept(tmp_path, existing_portable_app, portable_mode):
    """Paths outside the component folders are the user's choice, and non-portable installs never look local."""
    add_files(tmp_path / "fastflix_data" / "components" / "FFmpeg" / "bin", "ffmpeg.exe", "ffprobe.exe")
    config = existing_portable_app.fastflix.config
    if portable_mode:
        add_files(tmp_path / "my tools", "ffmpeg.exe")
        config.ffmpeg = tmp_path / "my tools" / "ffmpeg.exe"
        config.save()
    else:
        component_folders.set_portable_components_dir(None)
    assert config_after_restart().ffmpeg == config.ffmpeg


@pytest.mark.parametrize("portable_mode", (True, False))
def test_app_setup_sets_component_folder_before_config(tmp_path, monkeypatch, portable_mode):
    """Config() searches the component folders while it is created, so portable paths have to be set first."""
    from fastflix import application

    class ConfigCreated(Exception):
        pass

    def fake_config():
        raise ConfigCreated(component_folders.component_folder("FFmpeg"))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(application, "create_app", lambda **_: SimpleNamespace())
    monkeypatch.setattr(application, "Config", fake_config)
    with pytest.raises(ConfigCreated) as err:
        application.app_setup(portable_mode=portable_mode)

    portable_folder = tmp_path / "fastflix_data" / "components" / "FFmpeg"
    expected = portable_folder if portable_mode else component_folders.appdata_component_folder("FFmpeg")
    assert err.value.args == (expected,)
