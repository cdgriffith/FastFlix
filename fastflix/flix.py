# -*- coding: utf-8 -*-
import json
import logging
import os
import re
from pathlib import Path
from subprocess import PIPE, CompletedProcess, Popen, TimeoutExpired, run, check_output
from typing import List, Optional, Tuple, Union
from packaging import version
import shlex

import reusables
from box import Box, BoxError

from fastflix.exceptions import FlixError
from fastflix.language import t
from fastflix.models.config import Config
from fastflix.models.fastflix_app import FastFlixApp
from fastflix.shared import clean_env

here = os.path.abspath(os.path.dirname(__file__))
re_tff = re.compile(r"TFF:\s+(\d+)")
re_bff = re.compile(r"BFF:\s+(\d+)")
re_progressive = re.compile(r"Progressive:\s+(\d+)")

logger = logging.getLogger("fastflix")

HDR10_parser_version = None

ffmpeg_valid_color_primaries = [
    "bt709",
    "bt470m",
    "bt470bg",
    "smpte170m",
    "smpte240m",
    "film",
    "bt2020",
    "smpte428",
    "smpte428_1",
    "smpte431",
    "smpte432",
    "jedec-p22",
]

ffmpeg_valid_color_transfers = [
    "bt709",
    "gamma22",
    "gamma28",
    "smpte170m",
    "smpte240m",
    "linear",
    "log",
    "log100",
    "log_sqrt",
    "log316",
    "iec61966_2_4",
    "iec61966-2-4",
    "bt1361",
    "bt1361e",
    "iec61966_2_1",
    "iec61966-2-1",
    "bt2020_10",
    "bt2020_10bit",
    "bt2020_12",
    "bt2020_12bit",
    "bt2020-10",
    "bt2020-10bit",
    "bt2020-12",
    "bt2020-12bit",
    "smpte2084",
    "smpte428",
    "smpte428_1",
    "smpte428-1",
    "arib-std-b67",
]

ffmpeg_valid_color_space = [
    "rgb",
    "bt709",
    "fcc",
    "bt470bg",
    "smpte170m",
    "smpte240m",
    "ycocg",
    "bt2020nc",
    "bt2020_ncl",
    "bt2020c",
    "bt2020_cl",
    "smpte2085",
    "chroma-derived-nc",
    "chroma-derived-c",
    "ictcp",
]


def clean_file_string(source):
    return str(source).strip()


# Bits per component in FFmpeg pixel format names, e.g. yuv420p10le, gbrap12be, gray16le, p010le, p210le, y210le
_PIX_FMT_DEPTH = re.compile(r"^(?:yuva?4[0-4][0-4]p|gbra?p|gray|x2rgb|x2bgr|p[0-4]|y2)(\d{1,2})(?:le|be)$")
# High bit depth formats whose names do not end in their bits per component
_PIX_FMT_DEPTH_EXTRA = {
    "nv20le": 10,
    "nv20be": 10,
    "rgb48le": 16,
    "rgb48be": 16,
    "bgr48le": 16,
    "bgr48be": 16,
    "rgba64le": 16,
    "rgba64be": 16,
    "bgra64le": 16,
    "bgra64be": 16,
}


def guess_bit_depth(pix_fmt: str, color_primaries: str = None) -> int:
    eight = (
        "bgr0",
        "bgra",
        "gbrp",
        "gray",
        "monob",
        "monow",
        "nv12",
        "nv12m",
        "nv16",
        "nv21",
        "pal8",
        "rgb24",
        "rgba",
        "ya8",
        "yuv410p",
        "yuv411p",
        "yuv420p",
        "yuv422p",
        "yuv440p",
        "yuv444p",
        "yuva420p",
        "yuva422p",
        "yuva444p",
    )

    if pix_fmt in eight:
        return 8
    if pix_fmt in _PIX_FMT_DEPTH_EXTRA:
        return _PIX_FMT_DEPTH_EXTRA[pix_fmt]
    match = _PIX_FMT_DEPTH.match(pix_fmt or "")
    if match:
        return int(match.group(1))

    if color_primaries and color_primaries.startswith("bt2020"):
        return 10
    return 8


def execute(command: List, work_dir: Union[Path, str] = None, timeout: int = None) -> CompletedProcess:
    logger.info(f"{t('Running command')}: {' '.join(command)}")
    return run(
        command,
        stdout=PIPE,
        stderr=PIPE,
        stdin=PIPE,
        cwd=work_dir,
        timeout=timeout,
        encoding="utf-8",
        env=clean_env(),
    )


def ffmpeg_configuration(app, config: Config, **_):
    """Extract the version and libraries available from the specified version of FFmpeg"""
    res = execute([f"{config.ffmpeg}", "-version"])
    if res.returncode != 0:
        if not res.stdout or "ffmpeg version" not in res.stdout:
            logger.error(f"{config.ffmpeg} command stdout: {res.stdout}")
            logger.error(f"{config.ffmpeg} command stderr: {res.stderr}")
            raise FlixError(
                f'"{config.ffmpeg}" file not found or errored while executing. Return code {res.returncode}'
            )
        logger.warning(
            f"{config.ffmpeg} returned non-zero exit code {res.returncode} but produced valid output, continuing"
        )
    config = []
    try:
        version = res.stdout.split(" ", 4)[2]
    except (ValueError, IndexError):
        raise FlixError(f'Cannot parse version of ffmpeg from "{res.stdout}"')
    line_denote = "configuration: "
    for line in res.stdout.split("\n"):
        if line.startswith(line_denote):
            config = [x[9:].strip() for x in line[len(line_denote) :].split(" ") if x.startswith("--enable")]
    app.fastflix.ffmpeg_version = version
    app.fastflix.ffmpeg_config = config

    # Parse libavcodec major version (e.g. 62 for FFmpeg 8.x)
    for line in res.stdout.split("\n"):
        if line.strip().startswith("libavcodec"):
            try:
                app.fastflix.libavcodec_version = int(line.split()[1].rstrip("."))
            except (ValueError, IndexError):
                logger.warning(f"Could not parse libavcodec version from: {line.strip()}")
            break


def ffprobe_configuration(app, config: Config, **_):
    """Extract the version of ffprobe"""
    res = execute([f"{config.ffprobe}", "-version"])
    if res.returncode != 0:
        if not res.stdout or "ffprobe version" not in res.stdout:
            raise FlixError(f'"{config.ffprobe}" file not found')
        logger.warning(
            f"{config.ffprobe} returned non-zero exit code {res.returncode} but produced valid output, continuing"
        )
    try:
        version = res.stdout.split(" ", 4)[2]
    except (ValueError, IndexError):
        raise FlixError(f'Cannot parse version of ffprobe from "{res.stdout}"')
    app.fastflix.ffprobe_version = version


def probe(app: FastFlixApp, file: Path) -> Box:
    """
    Run FFprobe on a file
    ffprobe -v quiet -loglevel panic -print_format json -show_format -show_streams
    """
    command = [
        f"{app.fastflix.config.ffprobe}",
        "-v",
        "quiet",
        "-loglevel",
        "panic",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        clean_file_string(file),
    ]
    result = execute(command)
    if result.returncode != 0:
        if not result.stdout or not result.stdout.strip().startswith("{"):
            raise FlixError(f"Error code returned running FFprobe: {result.stdout} - {result.stderr}")
        logger.warning(f"FFprobe returned non-zero exit code {result.returncode} but produced output, continuing")

    if result.stdout.strip() == "{}":
        raise FlixError(f"No output from FFprobe, not a known video type. stderr: {result.stderr}")

    try:
        return Box.from_json(result.stdout)
    except BoxError:
        logger.error(f"Could not read output: {result.stdout} - {result.stderr}")
        raise FlixError(result.stderr)


def _unquote_concat_value(value: str) -> str:
    """Parse a concat demuxer filename using ffmpeg's quoting rules (single quotes, backslash escapes)."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    out = []
    quoted = False
    chars = iter(value)
    for char in chars:
        if quoted:
            if char == "'":
                quoted = False
            else:
                out.append(char)
        elif char == "'":
            quoted = True
        elif char == "\\":
            out.append(next(chars, ""))
        else:
            out.append(char)
    return "".join(out)


def get_all_concat_items(file):
    items = []
    list_dir = Path(file).parent
    with open(file, encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith("#"):
                continue
            elif re.match(r"^\s*file\s", line):
                filename = Path(_unquote_concat_value(line.strip()[4:]))
                if not filename.is_absolute():
                    filename = list_dir / filename
                if not filename.exists():
                    raise FlixError(f'No file "{filename}" exists')
                items.append(filename)
    return items


def get_concat_item(file, location=0):
    all_items = get_all_concat_items(file)
    if not all_items:
        raise FlixError("concat file must start with `file` on each line.")
    if location == 0:
        return all_items[0]
    section = len(all_items) // 10
    item_num = int((location * section)) - 1
    if item_num >= len(all_items):
        return all_items[-1]
    return all_items[item_num]


def parse(app: FastFlixApp, **_):
    source = app.fastflix.current_video.source
    if source.name.lower().endswith("txt"):
        source = get_concat_item(source)
        app.fastflix.current_video.concat = True
    data = probe(app, source)
    if "streams" not in data:
        raise FlixError(f"Not a video file, FFprobe output: {data}")
    streams = Box({"video": [], "audio": [], "subtitle": [], "attachment": [], "data": []})
    for track in data.streams:
        if track.codec_type == "video" and (
            track.get("disposition", {}).get("attached_pic")
            or track.get("tags", {}).get("MIMETYPE", "").startswith("image")
        ):
            streams.attachment.append(track)
        elif track.codec_type in streams:
            streams[track.codec_type].append(track)
        else:
            logger.error(f"Unknown codec: {track.codec_type}")

    if not streams.video:
        raise FlixError(f"There were no video streams detected: {data}")

    for stream in streams.video:
        if "bits_per_raw_sample" in stream:
            stream.bit_depth = int(stream.bits_per_raw_sample)
        else:
            stream.bit_depth = guess_bit_depth(stream.pix_fmt, stream.get("color_primaries"))

    app.fastflix.current_video.streams = streams
    app.fastflix.current_video.video_settings.selected_track = streams.video[0].index
    app.fastflix.current_video.format = data.format
    app.fastflix.current_video.duration = float(data.format.get("duration", 0))


def extract_attachments(app: FastFlixApp, **_):
    if app.fastflix.config.disable_cover_extraction:
        return
    for track in app.fastflix.current_video.streams.attachment:
        filename = Path(track.get("tags", {}).get("filename", "")).name
        if filename.rsplit(".", 1)[0] in ("cover", "small_cover", "cover_land", "small_cover_land"):
            extract_attachment(
                app.fastflix.config.ffmpeg,
                app.fastflix.current_video.source,
                track.index,
                app.fastflix.current_video.work_path,
                filename,
            )


def extract_attachment(ffmpeg: Path, source: Path, stream: int, work_dir: Path, file_name: str):
    output_path = work_dir / file_name
    try:
        # First try -dump_attachment which works for true container attachments (fonts, etc.)
        execute(
            [
                f"{ffmpeg}",
                "-y",
                f"-dump_attachment:{stream}",
                clean_file_string(file_name),
                "-i",
                clean_file_string(source),
            ],
            work_dir=work_dir,
            timeout=10,
        )
        if output_path.exists() and output_path.stat().st_size > 0:
            return
    except TimeoutExpired:
        pass
    except Exception:
        pass

    # For attached_pic streams (cover art stored as video streams), pipe the image data out.
    # Using Popen + communicate(timeout) avoids FFmpeg reading the entire file before exiting.
    try:
        proc = Popen(
            [
                f"{ffmpeg}",
                "-y",
                "-i",
                clean_file_string(source),
                "-map",
                f"0:{stream}",
                "-c",
                "copy",
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
            cwd=work_dir,
            env=clean_env(),
        )
        try:
            stdout, _ = proc.communicate(timeout=3)
        except TimeoutExpired:
            proc.kill()
            stdout, _ = proc.communicate()

        if stdout:
            output_path.write_bytes(stdout)
        else:
            logger.warning(f"No image data received when extracting cover file {file_name}")
    except Exception:
        logger.warning(f"Failed to extract cover file {file_name}", exc_info=True)


def generate_thumbnail_command(
    config: Config,
    source: Path,
    output: Path,
    filters: list[str] | str,
    start_time: float = 0,
    input_track: int = 0,
) -> list[str]:
    command = [str(config.ffmpeg)]

    # Trim from start this many seconds
    if start_time:
        command += ["-ss", str(start_time)]

    # Less logging
    # Video file input
    command += ["-loglevel", "warning", "-i", clean_file_string(source)]

    if isinstance(filters, list):
        command += filters
    else:
        command += shlex.split(filters)

    # Apply video track selection
    if "-map" not in (filters if isinstance(filters, list) else shlex.split(filters)):
        command += ["-map", f"0:{input_track}"]

    command += [
        "-an",
        "-y",
        "-map_metadata",
        "-1",
        "-strict",
        "unofficial",
        "-frames:v",
        "1",
        "-update",
        "1",
        clean_file_string(output),
    ]

    return command


def parse_cropdetect_output(stderr: str, video_width: int, video_height: int) -> Optional[List[int]]:
    """Parse FFmpeg cropdetect output and return crop margins [right, bottom, left, top].

    Collects all detected crop rectangles as (w, h, x, y) tuples, discards invalid ones (cropdetect reports
    negative sizes on fully black frames), and returns the union of the remaining content rectangles. Each edge is
    therefore tracked independently, so mixed letterbox/pillarbox samples never over-crop.
    Returns None if no valid detections found.
    """
    detections = []
    for line in stderr.splitlines():
        if line.startswith("[Parsed_cropdetect"):
            try:
                w, h, x, y = [int(v) for v in line.rsplit("=")[1].split(":")]
            except (ValueError, IndexError):
                continue
            if w <= 0 or h <= 0 or x < 0 or y < 0:
                continue
            detections.append((w, h, x, y))

    if not detections:
        return None

    left = min(x for _, _, x, _ in detections)
    top = min(y for _, _, _, y in detections)
    content_right = max(x + w for w, _, x, _ in detections)
    content_bottom = max(y + h for _, h, _, y in detections)

    x, y = left, top
    right = video_width - content_right
    bottom = video_height - content_bottom

    if right < 0 or bottom < 0:
        return None

    return [right, bottom, x, y]


def get_auto_crop(
    config: Config,
    source: Path,
    video_width: int,
    video_height: int,
    input_track: int,
    start_time: float,
    result_list: List,
    **_,
):
    output = execute(
        [
            f"{config.ffmpeg}",
            "-y",
            "-hide_banner",
            "-ss",
            f"{start_time}",
            "-i",
            clean_file_string(source),
            "-map",
            f"0:{input_track}",
            "-vf",
            "cropdetect=round=2",
            "-frames:v",
            "10",
            "-f",
            "null",
            "-",
        ]
    )

    if not output.stderr:
        return

    crop_margins = parse_cropdetect_output(output.stderr, video_width, video_height)
    if crop_margins is not None:
        result_list.append(crop_margins)


def detect_interlaced(app: FastFlixApp, config: Config, source: Path, **_):
    """http://www.aktau.be/2013/09/22/detecting-interlaced-video-with-ffmpeg/"""
    # Interlaced
    # [Parsed_idet_0 @ 00000] Repeated Fields: Neither:   815 Top:    88 Bottom:    98
    # [Parsed_idet_0 @ 00000] Single frame detection: TFF:   693 BFF:     0 Progressive:    39 Undetermined:   269
    # [Parsed_idet_0 @ 00000] Multi frame detection: TFF:   911 BFF:     0 Progressive:    41 Undetermined:    49

    # Progressive
    # [Parsed_idet_0 @ 00000] Repeated Fields: Neither:  1000 Top:     0 Bottom:     0
    # [Parsed_idet_0 @ 00000] Single frame detection: TFF:     0 BFF:     0 Progressive:   641 Undetermined:   359
    # [Parsed_idet_0 @ 00000] Multi frame detection: TFF:     0 BFF:     0 Progressive:   953 Undetermined:    47

    try:
        output = execute(
            [
                f"{config.ffmpeg}",
                "-hide_banner",
                "-i",
                clean_file_string(source),
                "-vf",
                "idet",
                "-frames:v",
                "100",
                "-an",
                "-sn",
                "-dn",
                "-f",
                "rawvideo",
                f"{'NUL' if reusables.win_based else '/dev/null'}",
                "-y",
            ]
        )
    except Exception:
        logger.exception("Error while running the interlace detection command")
        return

    if not output.stderr:
        logger.warning("Could not extract interlaced information")
        return

    for line in output.stderr.splitlines():
        if "Single frame detection" in line:
            try:
                tffs = re_tff.findall(line)[0]
                bffs = re_bff.findall(line)[0]
                progressive = re_progressive.findall(line)[0]
            except IndexError:
                logger.error(f"Could not extract interlaced information via regex: {line}")
            else:
                if int(tffs) + int(bffs) > int(progressive):
                    app.fastflix.current_video.video_settings.deinterlace = True
                    app.fastflix.current_video.interlaced = "tff" if int(tffs) > int(bffs) else "bff"
                    return
    app.fastflix.current_video.video_settings.deinterlace = False
    app.fastflix.current_video.interlaced = False


def ffmpeg_audio_encoders(app, config: Config) -> List:
    cmd = execute([f"{config.ffmpeg}", "-hide_banner", "-encoders"])
    encoders = []
    start_line = " ------"
    started = False
    for line in cmd.stdout.splitlines():
        if started:
            if line.strip().startswith("A"):
                encoders.append(line.strip().split(" ")[1])
        elif line.startswith(start_line):
            started = True
    app.fastflix.audio_encoders = encoders
    return encoders


def ffmpeg_video_encoders(app, config: Config) -> List:
    cmd = execute([f"{config.ffmpeg}", "-hide_banner", "-encoders"])
    encoders = []
    start_line = " ------"
    started = False
    for line in cmd.stdout.splitlines():
        if started:
            if line.strip().startswith("V"):
                encoders.append(line.strip().split(" ")[1])
        elif line.startswith(start_line):
            started = True
    app.fastflix.video_encoders = encoders
    return encoders


def ffmpeg_opencl_support(app, config: Config) -> bool:
    if app.fastflix.config.opencl_support is not None:
        app.fastflix.opencl_support = app.fastflix.config.opencl_support
        return app.fastflix.opencl_support
    cmd = execute([f"{config.ffmpeg}", "-hide_banner", "-loglevel", "error", "-init_hw_device", "opencl:0.0", "-h"])
    app.fastflix.opencl_support = cmd.returncode == 0
    app.fastflix.config.opencl_support = app.fastflix.opencl_support
    return app.fastflix.opencl_support


def convert_mastering_display(data: Box) -> Tuple[Box, str]:
    master_display = None
    cll = None

    def s(a, v, base=50_000):
        try:
            upper, lower = [int(x) for x in a.get(v, "0/0").split("/")]
        except ValueError:
            raise FlixError(f"Could not parse HDR value {a} from {v}")
        if lower <= 0:  # avoid division by zero
            raise FlixError(f"HDR value outside expected range, {v} was {a}")
        if lower != base:
            upper *= base / lower
        value = int(upper)
        if value < 0 or value > 4_294_967_295:  # 32-bit unsigned int max size
            raise FlixError("HDR value outside expected range")
        return value

    for item in data["side_data_list"]:
        if item.side_data_type == "Mastering display metadata":
            # TODO make into dataclass
            master_display = Box(
                red=f"({s(item, 'red_x')},{s(item, 'red_y')})",
                green=f"({s(item, 'green_x')},{s(item, 'green_y')})",
                blue=f"({s(item, 'blue_x')},{s(item, 'blue_y')})",
                white=f"({s(item, 'white_point_x')},{s(item, 'white_point_y')})",
                luminance=f"({s(item, 'max_luminance', base=10_000)},{s(item, 'min_luminance', base=10_000)})",
            )
        if item.side_data_type == "Content light level metadata":
            cll = f"{item.max_content},{item.max_average}"
    return master_display, cll


def parse_hdr_details(app: FastFlixApp, **_):
    streams = app.fastflix.current_video.streams
    video_track = app.fastflix.current_video.video_settings.selected_track
    if streams and streams.video:
        for video_stream in streams.video:
            if video_stream["index"] == video_track and video_stream.get("side_data_list"):
                try:
                    master_display, cll = convert_mastering_display(video_stream)
                except FlixError as err:
                    logger.error(str(err))
                except Exception:
                    logger.exception(f"Unexpected error while processing master-display from {video_stream}")
                else:
                    if master_display:
                        app.fastflix.current_video.hdr10_streams.append(
                            Box(index=video_stream.index, master_display=master_display, cll=cll)
                        )
                        continue

            result = execute(
                [
                    f"{app.fastflix.config.ffprobe}",
                    "-loglevel",
                    "panic",
                    "-select_streams",
                    f"{video_stream.index}",
                    "-print_format",
                    "json",
                    "-show_frames",
                    "-read_intervals",
                    "%+#1",
                    "-show_entries",
                    "frame=color_space,color_primaries,color_transfer,side_data_list,pix_fmt",
                    clean_file_string(app.fastflix.current_video.source),
                ]
            )

            try:
                data = Box.from_json(result.stdout, default_box=True, default_box_attr="")
            except BoxError:
                # Could not parse details
                logger.error(
                    "COULD NOT PARSE FFPROBE HDR METADATA, PLEASE OPEN ISSUE WITH THESE DETAILS:"
                    f"\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
                )
                continue
            if "frames" not in data or not len(data.frames):
                continue
            data = data.frames[0]
            if not data.get("side_data_list"):
                continue

            try:
                master_display, cll = convert_mastering_display(data)
            except FlixError as err:
                logger.error(str(err))
            except Exception:
                logger.exception(f"Unexpected error while processing master-display from {streams.video[0]}")
            else:
                if master_display:
                    app.fastflix.current_video.hdr10_streams.append(
                        Box(index=video_stream.index, master_display=master_display, cll=cll)
                    )


def get_hdr10_parser_version(config: Config) -> version:
    global HDR10_parser_version
    if HDR10_parser_version:
        return HDR10_parser_version
    HDR10_parser_version_output = check_output(
        [str(config.hdr10plus_parser), "--version"], encoding="utf-8", env=clean_env()
    )

    _, version_string = HDR10_parser_version_output.rsplit(sep=" ", maxsplit=1)
    HDR10_parser_version = version.parse(version_string)
    logger.debug(f"Using HDR10 parser version {str(HDR10_parser_version).strip()}")
    return HDR10_parser_version


def _detect_hdr10_plus_ffprobe(app: FastFlixApp, config: Config, stream) -> bool:
    """Detect HDR10+ in a stream using ffprobe frame side data. Works with any codec."""
    logger.debug(f"Checking for hdr10+ via ffprobe in stream {stream.index}")
    try:
        result = execute(
            [
                str(config.ffprobe),
                "-show_frames",
                "-read_intervals",
                "%+#1",
                "-select_streams",
                f"{stream.index}",
                "-show_entries",
                "frame=side_data_list",
                "-of",
                "json",
                clean_file_string(app.fastflix.current_video.source),
            ],
            timeout=30,
        )
        if result.returncode != 0:
            return False
        data = json.loads(result.stdout)
        for frame in data.get("frames", []):
            for side_data in frame.get("side_data_list", []):
                if "HDR10+" in side_data.get("side_data_type", ""):
                    return True
    except Exception:
        logger.exception(f"Unexpected error during ffprobe HDR10+ detection for stream {stream.index}")
    return False


def _detect_hdr10_plus_tool(app: FastFlixApp, config: Config, stream) -> bool:
    """Detect HDR10+ in an HEVC stream using hdr10plus_tool."""
    logger.debug(f"Checking for hdr10+ via hdr10plus_tool in stream {stream.index}")
    process = Popen(
        [
            str(config.ffmpeg),
            "-y",
            "-i",
            clean_file_string(app.fastflix.current_video.source),
            "-map",
            f"0:{stream.index}",
            "-loglevel",
            "panic",
            "-frames:v",
            "60",
            "-c:v",
            "copy",
            "-bsf:v",
            "hevc_mp4toannexb",
            "-f",
            "hevc",
            "-",
        ],
        stdout=PIPE,
        stderr=PIPE,
        stdin=PIPE,  # FFmpeg can try to read stdin and wrecks havoc
        env=clean_env(),
    )

    try:
        parser_version = get_hdr10_parser_version(config)
        hdr10_parser_command = [str(config.hdr10plus_parser), "--verify", "-"]
        if parser_version >= version.parse("1.0.0"):
            hdr10_parser_command.insert(-1, "extract")

        process_two = Popen(
            hdr10_parser_command,
            stdout=PIPE,
            stderr=PIPE,
            stdin=process.stdout,
            encoding="utf-8",
            env=clean_env(),
        )
        try:
            stdout, stderr = process_two.communicate(timeout=60)
        except Exception:
            process_two.kill()
            process_two.wait()
            raise
    except Exception:
        logger.exception(f"Unexpected error while trying to detect HDR10+ metadata in stream {stream.index}")
        return False
    finally:
        if process.stdout:
            process.stdout.close()
        process.kill()
        process.wait()
        if process.stderr:
            process.stderr.close()
        if process.stdin:
            process.stdin.close()
    return "Dynamic HDR10+ metadata detected." in stdout


def detect_hdr10_plus(app: FastFlixApp, config: Config, **_):
    has_hdr10plus_tool = config.hdr10plus_parser and config.hdr10plus_parser.exists()

    hdr10plus_streams = []

    for stream in app.fastflix.current_video.streams.video:
        codec = stream.get("codec_name", "")
        if has_hdr10plus_tool and codec == "hevc":
            if _detect_hdr10_plus_tool(app, config, stream):
                hdr10plus_streams.append(stream.index)
        else:
            if _detect_hdr10_plus_ffprobe(app, config, stream):
                hdr10plus_streams.append(stream.index)

    if hdr10plus_streams:
        app.fastflix.current_video.hdr10_plus = hdr10plus_streams
