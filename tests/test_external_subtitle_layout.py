from pathlib import Path
from types import SimpleNamespace

from PySide6 import QtWidgets

from fastflix.ui_scale import ScaleFactors, scaler
from fastflix.ui_styles import get_scaled_stylesheet, get_video_options_stylesheet
from fastflix.widgets.panels.subtitle_panel import SubtitleList


def test_long_external_subtitle_name_keeps_language_readable(tmp_path, monkeypatch):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    host = QtWidgets.QWidget()
    theme = Path(__file__).resolve().parents[1] / "fastflix/data/styles/breeze_styles/onyx"
    original_stylesheet = app.styleSheet()
    app.setStyleSheet((theme / "stylesheet.qss").read_text(encoding="utf-8").replace("url(onyx:", f"url({theme}/"))
    host.main = SimpleNamespace(
        page_update=lambda **kwargs: None,
        video_options=SimpleNamespace(get_settings=lambda: None),
    )
    video = SimpleNamespace(source="movie.mkv", subtitle_tracks=[], audio_tracks=[], video_settings=SimpleNamespace())
    model = SimpleNamespace(fastflix=SimpleNamespace(config=SimpleNamespace(theme="onyx"), current_video=video))
    monkeypatch.setattr(scaler, "factors", ScaleFactors())
    host.setStyleSheet(get_scaled_stylesheet("onyx"))
    panel = SubtitleList(host, model)
    panel.setStyleSheet(get_video_options_stylesheet("onyx"))
    layout = QtWidgets.QVBoxLayout(host)
    layout.addWidget(panel)
    panel._new_source([])
    host.resize(1200, 225)
    host.show()
    app.processEvents()

    path = tmp_path / ("Very.Long.Subtitle.Name." + "W" * 137 + ".srt")
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileNames", lambda *a, **kw: ([str(path)], ""))
    try:
        panel.add_external_subtitle()
        app.processEvents()
        row = panel.tracks[0]
        combo = row.widgets.language
        option = QtWidgets.QStyleOptionComboBox()
        combo.initStyleOption(option)
        edit_rect = combo.style().subControlRect(
            QtWidgets.QStyle.CC_ComboBox, option, QtWidgets.QStyle.SC_ComboBoxEditField, combo
        )
        assert edit_rect.width() >= combo.fontMetrics().horizontalAdvance(combo.currentText())
        assert row.widgets.title.text().endswith("…")
        assert Path(row.widgets.title.toolTip()) == path
    finally:
        host.close()
        app.setStyleSheet(original_stylesheet)
