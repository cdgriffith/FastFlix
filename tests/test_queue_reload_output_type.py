# -*- coding: utf-8 -*-
"""
#781: editing a queued encode after a restart reset the output container to the default (MKV).

Reloading a queued video selects its encoder; when that differs from the encoder currently shown, change_encoder()
repopulates the output type combo from the saved default, overwriting the queued video's extension.
"""

from unittest import mock

import pytest
from PySide6 import QtWidgets

from fastflix.widgets.main_video_load import VideoLoadMixin


@pytest.fixture
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_reload_from_queue_keeps_output_extension_when_encoder_changes(qapp, tmp_path):
    combo = QtWidgets.QComboBox()
    combo.addItems(["Source", ".mkv", ".mp4"])
    combo.setCurrentText(".mkv")

    main = mock.MagicMock()
    main.widgets.output_type_combo = combo
    main.app.fastflix.encoders = {"AVC (x264)": object()}

    def encoder_switch_resets_output_type():
        # What change_encoder() -> update_output_type() does when the queued encoder differs from the shown one
        combo.setCurrentText(".mkv")

    main.video_options.reload.side_effect = encoder_switch_resets_output_type

    video = mock.MagicMock()
    video.video_settings.video_encoder_settings.name = "AVC (x264)"
    video.video_settings.output_path = str(tmp_path / "queued.mp4")
    video.video_settings.crop = None
    video.video_settings.rotate = 0
    video.streams.video = []
    video.hdr10_streams = []
    video.work_path = tmp_path / "work"

    VideoLoadMixin.reload_video_from_queue(main, video)

    main.video_options.reload.assert_called_once()
    assert combo.currentText() == ".mp4"
