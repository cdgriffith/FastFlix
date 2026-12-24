#!/usr/bin/env python
# -*- coding: utf-8 -*-
import copy
import logging
import os
import shutil
import tempfile
import time
from packaging import version
from pathlib import Path
from typing import Literal
import json

from platformdirs import user_data_dir
from box import Box
from pydantic import BaseModel, Field, TypeAdapter
from reusables import win_based

from fastflix.exceptions import ConfigError, MissingFF
from fastflix.models.encode import (
    x264Settings,
    x265Settings,
    setting_types,
)
from fastflix.models.profiles import Profile, AudioMatch, MatchItem, MatchType
from fastflix.component_folders import component_search_folders, get_portable_components_dir, set_components_dir
from fastflix.version import __version__
from fastflix.rigaya_helpers import get_all_encoder_formats_and_devices

logger = logging.getLogger("fastflix")
NO_OPT = object()


outdated_settings = ("copy",)


def get_config(portable_mode=False):
    config = os.getenv("FF_CONFIG")
    if config:
        return Path(config)
    if Path("fastflix.yaml").exists() or portable_mode:
        return Path("fastflix.yaml")
    return Path(user_data_dir("FastFlix", appauthor=False, roaming=True)) / "fastflix.yaml"


def get_preset_defaults():
    return {
        "Standard Profile": Profile(x265=x265Settings()),
        "UHD HDR10 Film": Profile(
            auto_crop=True, x265=x265Settings(crf=18, hdr10=True, hdr10_opt=True, repeat_headers=True, preset="slow")
        ),
        "1080p Film": Profile(auto_crop=True, encoder="AVC (x264)", x264=x264Settings(crf=22, preset="slow")),
    }


def find_ffmpeg_file(name, raise_on_missing=False):
    if ff_location := os.getenv(f"FF_{name.upper()}"):
        return Path(ff_location).absolute()

    if not win_based and Path(name).exists() and Path(name).is_file():
        return Path(name).absolute()
    elif win_based and Path(f"{name}.exe").exists() and Path(f"{name}.exe").is_file():
        return Path(f"{name}.exe").absolute()

    if (ff_location := shutil.which(name)) is not None:
        return Path(ff_location).absolute()

    for ffmpeg_folder in component_search_folders("FFmpeg"):
        if not ffmpeg_folder.exists():
            continue
        for sub_folder in (ffmpeg_folder, ffmpeg_folder / "bin"):
            if not sub_folder.is_dir():
                continue
            for file in sub_folder.iterdir():
                if file.is_file() and file.name.lower() in (name, f"{name}.exe"):
                    return file
    if raise_on_missing:
        raise MissingFF(name)
    return None


def find_hdr10plus_tool():
    if location := os.getenv("FF_HDR10PLUS"):
        return Path(location)
    if location := shutil.which("hdr10plus_tool"):
        return Path(location)
    if location := shutil.which("hdr10plus_parser"):
        return Path(location)
    # Check the FFmpeg download folder (where auto-download places it)
    for ffmpeg_folder in component_search_folders("FFmpeg"):
        hdr10plus_in_ffmpeg = ffmpeg_folder / "hdr10plus_tool.exe"
        if hdr10plus_in_ffmpeg.exists():
            return hdr10plus_in_ffmpeg
    return None


def resolve_tool_file(path: Path | None, name: str) -> Path | None:
    """Return path as a file; if it is a folder, the named binary inside it (or its bin folder), else None."""
    if not path:
        return None
    path = Path(path)
    if not path.is_dir():
        return path
    for folder in (path, path / "bin"):
        for candidate in (f"{name}.exe", name):
            if (folder / candidate).is_file():
                return folder / candidate
    return None


def find_component_file(folder_name: str, *names: str) -> Path | None:
    """Look for a downloaded tool in the components folder, then the default folders."""
    wanted = {f"{n.lower()}{ext}" for n in names for ext in ("", ".exe")}
    for folder in component_search_folders(folder_name):
        if folder.is_dir():
            for file in folder.iterdir():
                if file.is_file() and file.name.lower() in wanted:
                    return file
    return None


def where(filename: str, portable_mode=False) -> Path | None:
    if location := shutil.which(filename):
        return Path(location)
    if portable_mode:
        if (location := Path(filename)).exists():
            return location
    return None


def find_ocr_tool(name):
    """Find OCR tools (tesseract, mkvmerge, pgsrip) similar to how we find FFmpeg"""
    # Check environment variable
    if ocr_location := os.getenv(f"FF_{name.upper()}"):
        return Path(ocr_location).absolute()

    # Check system PATH
    if (ocr_location := shutil.which(name)) is not None:
        return Path(ocr_location).absolute()

    # Special handling for tesseract on Windows (not in PATH by default)
    if name == "tesseract" and win_based:
        # Check common install locations using environment variables
        localappdata = os.getenv("LOCALAPPDATA")
        appdata = os.getenv("APPDATA")
        program_files = os.getenv("PROGRAMFILES")
        program_files_x86 = os.getenv("PROGRAMFILES(X86)")

        # Check for Subtitle Edit's Tesseract installations and find the newest version
        subtitle_edit_versions = []
        if appdata:
            subtitle_edit_dir = Path(appdata) / "Subtitle Edit"
            if subtitle_edit_dir.exists():
                # Find all Tesseract* directories
                for tesseract_dir in subtitle_edit_dir.glob("Tesseract*"):
                    tesseract_exe = tesseract_dir / "tesseract.exe"
                    if tesseract_exe.exists():
                        # Extract version number from directory name (e.g., Tesseract550 -> 550)
                        version_str = tesseract_dir.name.replace("Tesseract", "")
                        try:
                            version = int(version_str)
                            subtitle_edit_versions.append((version, tesseract_exe))
                        except ValueError:
                            # If we can't parse version, still add it with version 0
                            subtitle_edit_versions.append((0, tesseract_exe))

        # If we found Subtitle Edit versions, return the newest one
        if subtitle_edit_versions:
            subtitle_edit_versions.sort(reverse=True)  # Sort by version descending
            return subtitle_edit_versions[0][1]

        common_paths = []
        # Check user-local installation first
        if localappdata:
            common_paths.append(Path(localappdata) / "Programs" / "Tesseract-OCR" / "tesseract.exe")
        # Check system-wide installations
        if program_files:
            common_paths.append(Path(program_files) / "Tesseract-OCR" / "tesseract.exe")
        if program_files_x86:
            common_paths.append(Path(program_files_x86) / "Tesseract-OCR" / "tesseract.exe")

        for path in common_paths:
            if path.exists():
                return path

        # Check Windows registry for Tesseract install location
        try:
            import winreg

            # Try HKEY_LOCAL_MACHINE first (system-wide install)
            for root_key in [winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER]:
                try:
                    key = winreg.OpenKey(root_key, r"SOFTWARE\Tesseract-OCR")
                    install_path = winreg.QueryValueEx(key, "InstallDir")[0]
                    winreg.CloseKey(key)
                    tesseract_exe = Path(install_path) / "tesseract.exe"
                    if tesseract_exe.exists():
                        return tesseract_exe
                except (FileNotFoundError, OSError):
                    pass
        except ImportError:
            pass

    # Special handling for mkvmerge on Windows
    if name == "mkvmerge" and win_based:
        # Check common install locations using environment variables
        localappdata = os.getenv("LOCALAPPDATA")
        program_files = os.getenv("PROGRAMFILES")
        program_files_x86 = os.getenv("PROGRAMFILES(X86)")

        common_paths = []
        # Check user-local installation first
        if localappdata:
            common_paths.append(Path(localappdata) / "Programs" / "MKVToolNix" / "mkvmerge.exe")
        # Check system-wide installations
        if program_files:
            common_paths.append(Path(program_files) / "MKVToolNix" / "mkvmerge.exe")
        if program_files_x86:
            common_paths.append(Path(program_files_x86) / "MKVToolNix" / "mkvmerge.exe")

        for path in common_paths:
            if path.exists():
                return path

    # Check in FastFlix OCR tools folder
    ocr_folder = Path(user_data_dir("FastFlix_OCR", appauthor=False, roaming=True))
    if ocr_folder.exists():
        for file in ocr_folder.iterdir():
            if file.is_file() and file.name.lower() in (name, f"{name}.exe"):
                return file
        # Check bin subfolder
        if (ocr_folder / "bin").exists():
            for file in (ocr_folder / "bin").iterdir():
                if file.is_file() and file.name.lower() in (name, f"{name}.exe"):
                    return file


def find_rigaya_encoder(base_name: str) -> Path | None:
    """Find Rigaya encoder binaries with case-insensitive search."""
    # Try common binary names in order of preference
    candidates = [
        f"{base_name}64",  # Windows 64-bit
        f"{base_name}",  # Windows/Linux
        f"{base_name.lower()}",  # Linux lowercase
    ]

    for candidate in candidates:
        if location := where(candidate):
            return location


class Config(BaseModel):
    version: str = __version__
    config_path: Path = Field(default_factory=get_config)
    ffmpeg: Path = Field(default_factory=lambda: find_ffmpeg_file("ffmpeg"))
    ffprobe: Path = Field(default_factory=lambda: find_ffmpeg_file("ffprobe"))
    hdr10plus_parser: Path | None = Field(default_factory=find_hdr10plus_tool)
    nvencc: Path | None = Field(default_factory=lambda: find_rigaya_encoder("NVEncC"))
    vceencc: Path | None = Field(default_factory=lambda: find_rigaya_encoder("VCEEncC"))
    qsvencc: Path | None = Field(default_factory=lambda: find_rigaya_encoder("QSVEncC"))
    gifski: Path | None = Field(default_factory=lambda: where("gifski"))
    output_directory: Path | None = None
    source_directory: Path | None = None
    output_name_format: str = "{source}-fastflix-{rand_4}"
    flat_ui: bool = True
    language: str = "eng"
    logging_level: int = 10
    crop_detect_points: int = 10
    continue_on_failure: bool = True
    components_dir: Path | None = None
    work_path: Path = Path(os.getenv("FF_WORKDIR", user_data_dir("FastFlix", appauthor=False, roaming=True)))
    use_sane_audio: bool = True
    selected_profile: str = "Standard Profile"
    theme: str = "onyx"
    disable_version_check: bool = False
    disable_update_check: bool = False  # old name
    disable_automatic_subtitle_burn_in: bool = False
    custom_after_run_scripts: dict = Field(default_factory=dict)
    profiles: dict[str, Profile] = Field(default_factory=get_preset_defaults)
    priority: Literal["Realtime", "High", "Above Normal", "Normal", "Below Normal", "Idle"] = "Normal"
    disable_deinterlace_check: bool = False
    stay_on_top: bool = False
    portable_mode: bool = False
    ui_scale: str = "1"
    clean_old_logs: bool = True
    auto_gpu_check: bool | None = None
    auto_hdr10plus_check: bool | None = None
    gpu_fingerprint: str | None = None
    opencl_support: bool | None = None
    seven_zip: Path | None = None
    sane_audio_selection: list = Field(
        default_factory=lambda: [
            "aac",
            "aac_mf",
            "ac3",
            "alac",
            "dca",
            "dts",
            "eac3",
            "flac",
            "libfdk_aac",
            "libmp3lame",
            "libopus",
            "libvorbis",
            "libwavpack",
            "snoicls",
            "sonic",
            "truehd",
            "tta",
        ]
    )
    vceencc_encoders: list = Field(default_factory=list)
    qsvencc_encoders: list = Field(default_factory=list)
    nvencc_encoders: list = Field(default_factory=list)

    vceencc_devices: dict = Field(default_factory=dict)
    qsvencc_devices: dict = Field(default_factory=dict)
    nvencc_devices: dict = Field(default_factory=dict)

    sticky_tabs: bool = False
    show_complete_message: bool = False
    play_complete_sound: bool = False
    show_error_message: bool = True
    keep_source_after_encode: bool = False

    disable_cover_extraction: bool = False
    suppress_ffmpeg_version_warning: bool = False
    suppress_video_speed_warning: bool = False
    suppress_reverse_video_warning: bool = False

    # PGS to SRT OCR Settings
    enable_pgs_ocr: bool = False
    tesseract_path: Path | None = Field(default_factory=lambda: find_ocr_tool("tesseract"))
    mkvmerge_path: Path | None = Field(default_factory=lambda: find_ocr_tool("mkvmerge"))
    pgs_ocr_language: str = "eng"

    use_keyframes_for_preview: bool = True
    terms_accepted: bool = False
    auto_detect_subtitles: bool = True
    enable_history: bool | None = None
    history_max_items: int = 50

    @property
    def pgs_ocr_available(self) -> bool:
        import importlib.util

        return self.tesseract_path is not None and importlib.util.find_spec("pgsrip") is not None

    def encoder_opt(self, profile_name, profile_option_name):
        encoder_settings = getattr(self.profiles[self.selected_profile], profile_name)
        if encoder_settings:
            return getattr(encoder_settings, profile_option_name)
        else:
            return getattr(setting_types[profile_name](), profile_option_name)

    def opt(self, profile_option_name, default=NO_OPT):
        if default != NO_OPT:
            return getattr(self.profiles[self.selected_profile], profile_option_name, default)
        return getattr(self.profiles[self.selected_profile], profile_option_name)

    def advanced_opt(self, profile_option_name, default=NO_OPT):
        advanced_settings = getattr(self.profiles[self.selected_profile], "advanced_options")
        if default != NO_OPT:
            return getattr(advanced_settings, profile_option_name, default)
        return getattr(advanced_settings, profile_option_name)

    def profile_v1_to_v2(self, name, raw_profile):
        logger.info(f'Upgrading profile "{name}" to version 2')
        try:
            audio_language = raw_profile.pop("audio_language")
        except KeyError:
            audio_language = "en"

        try:
            audio_select = raw_profile.pop("audio_select")
        except KeyError:
            audio_select = False

        try:
            audio_select_preferred_language = raw_profile.pop("audio_select_preferred_language")
        except KeyError:
            audio_select_preferred_language = False

        try:
            audio_select_first_matching = raw_profile.pop("audio_select_first_matching")
        except KeyError:
            audio_select_first_matching = False

        try:
            del raw_profile["profile_version"]
        except KeyError:
            pass

        try:
            del raw_profile["audio_filters"]
        except KeyError:
            pass

        if audio_select:
            new_match = AudioMatch(
                match_type=MatchType.FIRST if audio_select_first_matching else MatchType.ALL,
                match_item=MatchItem.LANGUAGE if audio_select_preferred_language else MatchItem.ALL,
                match_input=audio_language if audio_select_preferred_language else "*",
            )

            return Profile(profile_version=2, audio_filters=[new_match], **raw_profile)
        return Profile(profile_version=2, **raw_profile)

    def pre_load(self, portable_mode=False):
        """Used before application startup to see if there are any QT variables we need to set"""
        self.config_path = get_config(portable_mode=portable_mode)
        try:
            data = Box.from_yaml(filename=self.config_path)
        except FileNotFoundError:
            data = Box()
        except Exception:
            logger.exception(f"Could not read config file {self.config_path} for pre-load settings")
            data = Box()

        output = {"enable_scaling": True}

        if "ui_scale" in data:
            scale = str(data["ui_scale"])
            if scale not in ("0", "1"):
                os.putenv("QT_SCALE_FACTOR", scale)
            if scale == "0":
                output["enable_scaling"] = False
        return output

    def load(self, portable_mode=False):
        self.portable_mode = portable_mode
        self.config_path = get_config(portable_mode=portable_mode)
        if portable_mode:
            self.work_path = Path(os.getenv("FF_WORKDIR", "fastflix_workspace"))
            self.work_path.mkdir(exist_ok=True)

        data = self._read_config_data()
        if data is None:
            logger.debug(f"Creating new config file {self.config_path}")
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.save()
            if not self.ffmpeg:
                raise MissingFF("ffmpeg")
            if not self.ffprobe:
                # Try one last time to find snap packaged versions
                self.ffprobe = find_ffmpeg_file("ffmpeg.ffprobe", raise_on_missing=True)
            return
        logger.debug(f"Using config file {self.config_path}")

        if version.parse(__version__) < version.parse(data.version):
            logger.warning(
                f"This FastFlix version ({__version__}) is older "
                f"than the one that generated the config file ({data.version}), "
                "there may be non-recoverable errors while loading it."
            )

        paths = (
            "work_path",
            "components_dir",
            "ffmpeg",
            "ffprobe",
            "hdr10plus_parser",
            "nvencc",
            "output_directory",
            "source_directory",
            "seven_zip",
            "vceencc",
            "qsvencc",
            "gifski",
        )
        for key, value in data.items():
            if key == "profiles":
                self.profiles = {}
                for k, v in value.items():
                    raw = copy.deepcopy(v)
                    try:
                        if v.get("profile_version", 1) == 1:
                            self.profiles[k] = self.profile_v1_to_v2(k, v)
                        else:
                            self.profiles[k] = Profile(**v)
                    except Exception:
                        logger.exception(f'Skipping profile "{k}" that could not be loaded. Raw data: {raw}')
                continue
            field = Config.model_fields.get(key)
            if field is not None and key not in ("config_path", "version"):
                if key in ("output_directory", "source_directory") and value is False:
                    setattr(self, key, value)
                    continue
                if field.annotation is str and isinstance(value, (int, float)) and not isinstance(value, bool):
                    value = str(value)
                try:
                    TypeAdapter(field.annotation).validate_python(value)
                except Exception:
                    logger.warning(f"Ignoring config value {key}={value!r}, it is not a valid {field.annotation}")
                    continue
                setattr(self, key, Path(value) if key in paths and value else value)

        # Migrate old disable_complete_message (inverted) to show_complete_message and show_error_message
        if "disable_complete_message" in data:
            if "show_complete_message" not in data:
                self.show_complete_message = not data["disable_complete_message"]
            if "show_error_message" not in data:
                self.show_error_message = not data["disable_complete_message"]

        if self.output_directory is False:
            self.output_directory = None

        if self.source_directory is False:
            self.source_directory = None

        set_components_dir(self.components_dir)
        # #250 #252: a folder saved as the ffmpeg/ffprobe path passed .exists() and then failed to run with
        # "PermissionError: [Errno 13]". Use the binary inside the folder, or search for it again.
        self.ffmpeg = resolve_tool_file(self.ffmpeg, "ffmpeg")
        self.ffprobe = resolve_tool_file(self.ffprobe, "ffprobe")
        self.prefer_portable_components()
        if not self.ffmpeg or not self.ffmpeg.exists():
            self.ffmpeg = find_ffmpeg_file("ffmpeg", raise_on_missing=True)
        if not self.ffprobe or not self.ffprobe.exists():
            try:
                self.ffprobe = find_ffmpeg_file("ffprobe", raise_on_missing=True)
            except MissingFF as err:
                try:
                    self.ffprobe = find_ffmpeg_file("ffmpeg.ffprobe", raise_on_missing=True)
                except MissingFF:
                    raise err from None
        # #777: a saved tool path that no longer exists kept the encoder listed, then the encode failed with
        # "FileNotFoundError: [WinError 2]". Forget missing paths so they are searched for again below.
        for key in ("hdr10plus_parser", "nvencc", "vceencc", "qsvencc", "gifski"):
            path = getattr(self, key)
            if path and not Path(path).is_file():
                logger.warning(f"{key} was set to {path}, which is not an existing file, searching for it again")
                setattr(self, key, None)

        if not self.hdr10plus_parser:
            self.hdr10plus_parser = find_hdr10plus_tool()
        if not self.nvencc:
            self.nvencc = (
                where("NVEncC64", portable_mode=portable_mode)
                or where("NVEncC", portable_mode=portable_mode)
                or find_component_file("NVEnc", "NVEncC64", "NVEncC")
            )
        if not self.vceencc:
            self.vceencc = (
                where("VCEEncC64", portable_mode=portable_mode)
                or where("VCEEncC", portable_mode=portable_mode)
                or find_component_file("VCEEnc", "VCEEncC64", "VCEEncC")
            )
        if not self.qsvencc:
            self.qsvencc = (
                where("QSVEncC64", portable_mode=portable_mode)
                or where("QSVEncC", portable_mode=portable_mode)
                or find_component_file("QSVEnc", "QSVEncC64", "QSVEncC")
            )
        if not self.gifski:
            self.gifski = where("gifski", portable_mode=portable_mode)
        if not self.gifski and win_based:
            cargo_bin_path = Path(os.environ.get("USERPROFILE", "")) / ".cargo" / "bin" / "gifski.exe"
            if cargo_bin_path.exists():
                self.gifski = cargo_bin_path
        self.profiles.update(get_preset_defaults())

        if self.selected_profile not in self.profiles:
            self.selected_profile = "Standard Profile"

        # 5.2.0 remove ext
        self.output_name_format = self.output_name_format.replace(".{ext}", "").replace("{ext}", "")
        # if version.parse(__version__) > version.parse(data.version):
        #     logger.info(f"Clearing possible old config values from fastflix {data.version}")
        #     self.vceencc_encoders = []
        #     self.nvencc_encoders = []
        #     self.qsvencc_encoders = []

        # self.check_hw_encoders()

    def prefer_portable_components(self):
        """#794: a portable config can still name components that an older version downloaded to AppData. Updates are
        now saved in the portable folder, so use the copy there once it exists. Other paths are left alone."""
        if get_portable_components_dir() is None:
            return
        for key, folder_name, name in (
            ("ffmpeg", "FFmpeg", "ffmpeg"),
            ("ffprobe", "FFmpeg", "ffprobe"),
            ("nvencc", "NVEnc", "NVEncC64"),
            ("vceencc", "VCEEnc", "VCEEncC64"),
            ("qsvencc", "QSVEnc", "QSVEncC64"),
        ):
            path = getattr(self, key)
            preferred, *others = component_search_folders(folder_name)
            if path and preferred.is_dir() and any(Path(path).is_relative_to(folder) for folder in others):
                setattr(self, key, resolve_tool_file(preferred, name) or path)

    def check_hw_encoders(self):
        if self.nvencc:
            logger.info("Checking for available NVEncC encoders")
            try:
                self.nvencc_devices, self.nvencc_encoders = get_all_encoder_formats_and_devices(
                    self.nvencc, is_nvenc=True
                )
            except Exception:
                logger.exception("Errored while checking for available NVEncC formats")
        else:
            self.nvencc_encoders = []
        if self.vceencc:
            logger.info("Checking for available VCEEncC encoders")
            try:
                self.vceencc_devices, self.vceencc_encoders = get_all_encoder_formats_and_devices(
                    self.vceencc, is_vce=True
                )
            except Exception:
                logger.exception("Errored while checking for available VCEEncC formats")
        else:
            self.vceencc_encoders = []
        if self.qsvencc:
            logger.info("Checking for available QSVEncC encoders")
            try:
                self.qsvencc_devices, self.qsvencc_encoders = get_all_encoder_formats_and_devices(
                    self.qsvencc, is_qsv=True
                )
            except Exception:
                logger.exception("Errored while checking for available QSVEncC formats")
        else:
            self.qsvencc_encoders = []

    def save(self):
        items = self.model_dump()
        del items["config_path"]
        for k, v in items.items():
            if isinstance(v, Path):
                items[k] = str(v.absolute())
        # Need to use pydantics converters, but those only run with `.json` and not `.dict`
        items["profiles"] = {
            k: json.loads(v.json()) for k, v in self.profiles.items() if k not in get_preset_defaults().keys()
        }
        config_path = Path(self.config_path)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(suffix=".tmp", prefix=f"{config_path.name}.", dir=config_path.parent)
        try:
            os.close(fd)
            result = Box(items).to_yaml(filename=temp_path, default_flow_style=False)
            if self._is_valid_config_file(config_path):
                try:
                    shutil.copy2(config_path, self._backup_path(config_path))
                except OSError:
                    logger.exception("Could not back up previous config file")
            os.replace(temp_path, config_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        return result

    @staticmethod
    def _backup_path(path: Path) -> Path:
        return path.with_name(path.name + ".bak")

    @staticmethod
    def _is_valid_config_file(path: Path) -> bool:
        try:
            if not path.exists() or path.stat().st_size < 10:
                return False
            return "version" in Box.from_yaml(filename=path)
        except Exception:
            return False

    def _read_config_data(self):
        """Returns the config data, or None if a new config should be created.
        Falls back to the .bak file, and moves unreadable files aside rather than deleting them."""
        path = Path(self.config_path)
        backup = self._backup_path(path)
        if not path.exists():
            return None
        problem = None
        try:
            if path.stat().st_size >= 10:
                data = Box.from_yaml(filename=path)
                if "version" in data:
                    return data
                problem = "missing version"
            elif path.stat().st_size > 0 or backup.exists():
                problem = "file is truncated"
            else:
                return None
        except Exception as err:
            problem = f"{err.__class__.__name__}: {err}"

        logger.error(f"Config file {path} is unreadable ({problem}), trying backup {backup}")
        corrupt = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d_%H%M%S')}")
        try:
            shutil.move(str(path), str(corrupt))
        except OSError as err:
            raise ConfigError(f"{path}: {problem}. Could not move it aside: {err}") from None
        logger.error(f"Moved unreadable config to {corrupt}")
        if self._is_valid_config_file(backup):
            try:
                data = Box.from_yaml(filename=backup)
                shutil.copy2(backup, path)
                logger.error(f"Restored config from backup {backup}")
                return data
            except Exception:
                logger.exception("Could not restore config from backup")
        logger.error(f"No usable backup, starting with default settings. Old file kept at {corrupt}")
        return None

    @property
    def profile(self):
        return self.profiles[self.selected_profile]

    def __iter__(self):
        return (x for x in dir(self) if not x.startswith("_"))

    def upgrade_check(self):
        old_config_path = self.config_path.parent / "fastflix.json"
        if not self.config_path.exists() and old_config_path.exists():
            data = Box.from_json(filename=old_config_path)
            if data.get("work_dir"):
                self.work_path = Path(data.work_dir)
            if data.get("ffmpeg"):
                self.ffmpeg = Path(data.ffmpeg)
            if data.get("ffprobe"):
                self.ffprobe = Path(data.ffprobe)
            self.disable_automatic_subtitle_burn_in = data.get("disable_automatic_subtitle_burn_in")
            self.disable_update_check = data.get("disable_update_check")
            self.disable_version_check = data.get("disable_update_check", self.disable_update_check)
            self.disable_version_check = data.get("disable_version_check", self.disable_version_check)
            self.use_sane_audio = data.get("use_sane_audio")
            for audio_type in data.get("sane_audio_selection", []):
                if audio_type not in self.sane_audio_selection:
                    self.sane_audio_selection.append(audio_type)
            self.save()
            old_config_path.unlink(missing_ok=True)
            return True
        return False
