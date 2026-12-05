# -*- coding: utf-8 -*-
from pathlib import Path
from typing import List

from fastflix.models.encode import AttachmentTrack


def image_type(file: Path | str) -> tuple[str | None, str | None]:
    if not file:
        return None, None
    mime_type = "image/jpeg"
    ext_type = "jpg"
    if Path(file).suffix.lower() == ".png":
        mime_type = "image/png"
        ext_type = "png"
    return mime_type, ext_type


def build_attachments(attachments: list[AttachmentTrack], mapped_attachment_count: int = 0) -> List[str]:
    """
    FFmpeg creates -attach streams after all mapped streams, so address them by attachment-type index
    (after any attachment streams mapped from the source) rather than a stored absolute stream index.
    """
    commands = []
    attachment_index = mapped_attachment_count
    for attachment in attachments:
        if attachment.attachment_type == "cover":
            mime_type, ext_type = image_type(attachment.file_path)
            commands.extend(
                [
                    "-attach",
                    str(attachment.file_path),
                    f"-metadata:s:t:{attachment_index}",
                    f"mimetype={mime_type}",
                    f"-metadata:s:t:{attachment_index}",
                    f"filename={attachment.filename}.{ext_type}",
                ]
            )
            attachment_index += 1
    return commands


def build_mp4_cover_inputs(
    attachments: list[AttachmentTrack], start_time: float | int | None = None
) -> tuple[List[str], List[Path | str]]:
    """
    Extra FFmpeg inputs for cover images going into an MP4 (#789).

    The MP4 muxer cannot hold the attachment streams that -attach creates ("Could not find tag for codec none"),
    so each cover is read as its own image input and written as an attached picture instead.
    When the output is trimmed with an output-side -ss, offset the image so its single packet is not cut away.
    """
    inputs: List[str] = []
    files: List[Path | str] = []
    for attachment in attachments:
        if attachment.attachment_type != "cover" or not attachment.file_path:
            continue
        if start_time:
            inputs.extend(["-itsoffset", str(start_time)])
        inputs.extend(["-i", str(attachment.file_path)])
        files.append(attachment.file_path)
    return inputs, files


def build_mp4_cover_maps(cover_count: int, first_input_index: int) -> List[str]:
    """
    Map the cover image inputs from build_mp4_cover_inputs as attached pictures after the main video stream.

    Stream copy the image, and reset the codec tag: an encoder wide -tag:v (such as hvc1 for HEVC in MP4) would
    otherwise apply to the image streams too and the muxer would refuse them.
    """
    commands: List[str] = []
    for i in range(cover_count):
        out_index = i + 1  # v:0 is the encoded video
        commands.extend(
            [
                "-map",
                f"{first_input_index + i}:0",
                f"-c:v:{out_index}",
                "copy",
                f"-tag:v:{out_index}",
                "0",
                f"-disposition:v:{out_index}",
                "attached_pic",
            ]
        )
    return commands
