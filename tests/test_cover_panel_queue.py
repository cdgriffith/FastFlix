from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from box import Box
from PySide6 import QtGui, QtWidgets

from fastflix.models.encode import AttachmentTrack
from fastflix.widgets.panels.cover_panel import CoverPanel


@pytest.fixture
def cover_panel(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    parent = QtWidgets.QWidget()
    parent.main = Mock()
    video = SimpleNamespace(work_path=tmp_path, audio_tracks=[], subtitle_tracks=[], data_tracks=[])
    panel = CoverPanel(
        parent, SimpleNamespace(fastflix=SimpleNamespace(config=SimpleNamespace(theme="onyx"), current_video=video))
    )
    streams = Box(
        attachment=[
            {"index": i, "tags": {"filename": f"{name}.png"}}
            for i, name in enumerate(("cover", "cover_land", "small_cover", "small_cover_land"), start=1)
        ]
    )
    # The extraction callback runs after the queue settings have been restored.
    yield panel, video, streams
    parent.close()
    app.processEvents()


def write_image(path):
    img = QtGui.QImage(16, 16, QtGui.QImage.Format.Format_RGB32)
    img.fill(QtGui.QColor("red"))
    assert img.save(str(path))


def complete_extraction(panel, video, streams):
    for track in streams.attachment:
        write_image(video.work_path / track.tags.filename)
    panel.covers_extracted()
    panel.update_cover_settings()


def test_extraction_does_not_restore_unchecked_queued_covers(cover_panel):
    panel, video, streams = cover_panel
    panel.reload_from_queue(streams, [])
    complete_extraction(panel, video, streams)
    assert video.attachment_tracks == []


def test_extraction_preserves_selected_queued_landscape_cover(cover_panel):
    panel, video, streams = cover_panel
    path = video.work_path / "cover_land.png"
    panel.reload_from_queue(
        streams,
        [AttachmentTrack(index=2, outdex=1, attachment_type="cover", filename="cover_land", file_path=str(path))],
    )
    complete_extraction(panel, video, streams)
    assert [(track.filename, track.index) for track in video.attachment_tracks] == [("cover_land", 2)]
    assert not panel.landscape.pixmap().isNull()


def test_extraction_preserves_queued_external_cover(cover_panel):
    panel, video, streams = cover_panel
    external = video.work_path / "external.png"
    write_image(external)
    panel.reload_from_queue(
        streams,
        [AttachmentTrack(index=None, outdex=1, attachment_type="cover", filename="cover", file_path=str(external))],
    )
    complete_extraction(panel, video, streams)
    assert len(video.attachment_tracks) == 1
    assert video.attachment_tracks[0].index is None
    assert video.attachment_tracks[0].file_path == str(external)
    assert panel.cover_path.text() == str(external)


def test_fresh_load_still_selects_extracted_covers_after_queue_reload(cover_panel):
    panel, video, streams = cover_panel
    panel.reload_from_queue(streams, [])
    panel.new_source(streams.attachment)
    complete_extraction(panel, video, streams)
    assert [track.index for track in video.attachment_tracks] == [1, 2, 3, 4]
