#!/usr/bin/env python
# -*- coding: utf-8 -*-
import logging
import time
from datetime import timedelta
from typing import Optional

from queue import Empty

from PySide6 import QtCore, QtWidgets

from fastflix.exceptions import FlixError
from fastflix.language import t
from fastflix.models.fastflix_app import FastFlixApp
from fastflix.models.encode import GifskiSettings
from fastflix.models.video import Video
from fastflix.shared import time_to_number, timedelta_to_str
from fastflix.widgets.toggle_switch import ToggleSwitch
from fastflix.windows_tools import windows_awake_time

logger = logging.getLogger("fastflix")


class StatusPanel(QtWidgets.QWidget):
    speed = QtCore.Signal(str)
    bitrate = QtCore.Signal(str)
    nvencc_signal = QtCore.Signal(str)
    tick_signal = QtCore.Signal()
    progress_percent = QtCore.Signal(int)

    def __init__(self, parent, app: FastFlixApp):
        super().__init__(parent)
        self.app = app
        self.main = parent.main
        self.current_video: Optional[Video] = None
        self.started_at = None
        self.started_awake = None
        self.sleep_seconds = 0.0
        self.paused_at = None
        self.paused_seconds = 0.0
        self.final_elapsed = 0.0

        self.ticker_thread = ElapsedTimeTicker(self, self.tick_signal)
        self.ticker_thread.start()

        layout = QtWidgets.QGridLayout()

        self.hide_nal = ToggleSwitch(t("Hide NAL unit messages"))
        self.hide_nal.setChecked(True)

        self.eta_label = QtWidgets.QLabel(f"{t('Time Left')}: N/A")
        self.eta_label.setToolTip(t("Estimated time left for current command"))
        self.eta_label.setStyleSheet("QLabel{margin-right:50px}")
        self.time_elapsed_label = QtWidgets.QLabel(f"{t('Time Elapsed')}: N/A")
        self.time_elapsed_label.setStyleSheet("QLabel{margin-right:50px}")
        self.size_label = QtWidgets.QLabel(f"{t('Size Estimate')}: N/A")
        self.size_label.setToolTip(t("Estimated file size based on bitrate"))

        h_box = QtWidgets.QHBoxLayout()
        h_box.addWidget(QtWidgets.QLabel(t("Encoder Output")), alignment=QtCore.Qt.AlignLeft)
        h_box.addStretch(1)
        h_box.addWidget(self.eta_label)
        h_box.addWidget(self.time_elapsed_label)
        h_box.addWidget(self.size_label)
        h_box.addStretch(1)
        h_box.addWidget(self.hide_nal, alignment=QtCore.Qt.AlignRight)

        layout.addLayout(h_box, 0, 0)

        self.inner_widget = Logs(self, self.app, self.main, self.app.fastflix.log_queue)
        layout.addWidget(self.inner_widget, 1, 0)
        self.setLayout(layout)

        self.speed.connect(self.update_speed)
        self.bitrate.connect(self.update_bitrate)
        self.nvencc_signal.connect(self.update_nvencc)
        self.tick_signal.connect(self.update_time_elapsed)

    def cleanup(self):
        self.inner_widget.log_updater.request_shutdown()
        self.inner_widget.log_updater.wait(1000)  # Wait up to 1 second for graceful shutdown
        if self.inner_widget.log_updater.isRunning():
            self.inner_widget.log_updater.terminate()
        self.ticker_thread.stop_signal.emit()
        self.ticker_thread.terminate()

    def get_movie_length(self):
        if not self.current_video:
            return 0
        return (
            self.current_video.video_settings.end_time or self.current_video.duration
        ) - self.current_video.video_settings.start_time

    def update_speed(self, combined):
        if not combined:
            self.eta_label.setText(f"{t('Time Left')}: N/A")
            return
        try:
            time_passed, speed = combined.split("|")
            if speed == "N/A":
                self.eta_label.setText(f"{t('Time Left')}: N/A")
                return
            time_passed = time_to_number(time_passed)
            speed = float(speed)
            # FFmpeg's average speed includes time suspended and can even round to zero.
            active = self.elapsed_seconds()
            if self.paused_seconds or self.paused_at is not None or self.sleep_seconds:
                if active > 0 and time_passed > 0:
                    speed = time_passed / active
            if not speed:
                return
            assert speed > 0.0001, speed
            length = self.get_movie_length()
            if not length:
                return
            data = timedelta(seconds=(length - time_passed) // speed)
        except Exception:
            logger.exception("can't update size ETA")
            self.eta_label.setText(f"{t('Time Left')}: N/A")
        else:
            if not speed:
                self.eta_label.setText(f"{t('Time Left')}: N/A")
            self.eta_label.setText(f"{t('Time Left')}: {timedelta_to_str(data)}")
            if length:
                self.progress_percent.emit(min(100, int(time_passed / length * 100)))

    def update_bitrate(self, bitrate):
        if not bitrate or bitrate.strip() == "N/A":
            self.size_label.setText(f"{t('Size Estimate')}: N/A")
            return
        try:
            bitrate, _ = bitrate.split("k", 1)
            bitrate = float(bitrate)
            size_eta = (self.get_movie_length() * bitrate) / 8000
        except AttributeError:
            self.size_label.setText(f"{t('Size Estimate')}: N/A")
        except Exception:
            logger.exception(f"can't update bitrate: {bitrate} - length {self.get_movie_length()}")
            self.size_label.setText(f"{t('Size Estimate')}: N/A")
        else:
            if not size_eta:
                self.size_label.setText(f"{t('Size Estimate')}: N/A")

            self.size_label.setText(f"{t('Size Estimate')}: {size_eta:.2f}MB")

    def update_nvencc(self, raw_line):
        """
        Example line:
        [53.1%] 19/35 frames: 150.57 fps, 5010 kb/s, remain 0:01:55, GPU 10%, VE 96%, VD 42%, est out size 920.6MB
        """
        # Parse percentage from start of line like [53.1%]
        if raw_line.startswith("[") and "%" in raw_line:
            try:
                pct_str = raw_line.split("]")[0].lstrip("[").rstrip("%")
                self.progress_percent.emit(min(100, int(float(pct_str))))
            except (ValueError, IndexError):
                pass

        for section in raw_line.split(","):
            section = section.strip()
            if section.startswith("remain"):
                self.eta_label.setText(f"{t('Time Left')}: {section.rsplit(maxsplit=1)[1]}")
            elif section.startswith("est out size"):
                self.size_label.setText(f"{t('Size Estimate')}: {section.rsplit(maxsplit=1)[1]}")

    def _timer_now(self):
        now = time.monotonic()
        # On Windows the monotonic clock includes sleep. Use the same corrected
        # clock for both ends of a manual pause so overlapping time is only removed once.
        if self.started_awake is not None:
            awake = windows_awake_time()
            if awake is not None:
                gap = (now - self.started_at) - (awake - self.started_awake)
                # The two clock samples have different resolutions and are not atomic.
                if gap - self.sleep_seconds >= 1:
                    self.sleep_seconds = gap
        return now - self.sleep_seconds

    def elapsed_seconds(self):
        if self.started_at is None:
            return self.final_elapsed
        end = self.paused_at if self.paused_at is not None else self._timer_now()
        return end - self.started_at - self.paused_seconds

    def update_time_elapsed(self):
        elapsed = timedelta(seconds=self.elapsed_seconds())
        self.time_elapsed_label.setText(f"{t('Time Elapsed')}: {timedelta_to_str(elapsed)}")

    def timer_update(self, cmd):
        if cmd == "START":
            self.started_at = time.monotonic()
            self.started_awake = windows_awake_time()
            self.sleep_seconds = 0.0
            self.paused_at = None
            self.paused_seconds = 0.0
            self.eta_label.setText(f"{t('Time Left')}: N/A")
        elif self.started_at is None:
            return
        elif cmd == "PAUSE" and self.paused_at is None:
            self.paused_at = self._timer_now()
        elif cmd == "RESUME" and self.paused_at is not None:
            self.paused_seconds += self._timer_now() - self.paused_at
            self.paused_at = None

        if cmd == "STOP":
            # The log reader can still deliver the final progress line after STOP_TIMER.
            self.final_elapsed = self.elapsed_seconds()
            self.started_at = None
        self.update_time_elapsed()
        self.ticker_thread.state_signal.emit(self.started_at is not None and self.paused_at is None)

    def close(self):
        self.ticker_thread.terminate()
        super().close()


class Logs(QtWidgets.QTextBrowser):
    log_signal = QtCore.Signal(str)
    clear_window = QtCore.Signal(str)
    timer_signal = QtCore.Signal(str)

    def __init__(self, parent, app: FastFlixApp, main, log_queue):
        super(Logs, self).__init__(parent)
        self.parent = parent
        self.app = app
        self.main = main
        self.status_panel = parent
        self.current_video = None
        self.log_signal.connect(self.update_text)
        self.clear_window.connect(self.blank)
        self.timer_signal.connect(self.parent.timer_update)

        self.log_updater = LogUpdater(self, log_queue)
        self.log_updater.start()

    def update_text(self, msg):
        if self.status_panel.hide_nal.isChecked() and msg.endswith(("NAL unit 62", "NAL unit 63")):
            return
        if self.status_panel.hide_nal.isChecked() and msg.lstrip().startswith("Last message repeated"):
            return
        if msg.startswith("frame="):
            try:
                frame = {}
                output = [i for i in (x.strip().split() for x in msg.split("="))]
                output[-1].append([])  # no final value
                for i in range(0, len(output) - 1):
                    frame[output[i][-1]] = output[i + 1][:-1]
                for k in frame:
                    if len(frame[k]) == 1:
                        frame[k] = frame[k][0]
                self.status_panel.speed.emit(f"{frame.get('time', '')}|{frame.get('speed', '').rstrip('x')}")
                self.status_panel.bitrate.emit(frame.get("bitrate", ""))
            except Exception:
                pass
        elif "remain" in msg:
            self.status_panel.nvencc_signal.emit(msg)
        self.append(msg)

    def blank(self, data):
        _, video_uuid, command_uuid = data.split(":")
        try:
            self.parent.current_video = self.main.find_video(video_uuid)
            self.current_command = self.main.find_command(self.parent.current_video, command_uuid)
        except FlixError:
            logger.error(f"Couldn't find video or command for UUID {video_uuid}:{command_uuid}")
            self.parent.current_video = None
            self.current_command = None
        if self.parent.current_video and isinstance(
            self.parent.current_video.video_settings.video_encoder_settings, GifskiSettings
        ):
            self.parent.size_label.setVisible(False)
        else:
            self.parent.size_label.setVisible(True)
        self.setText("")

    def closeEvent(self, event):
        self.hide()
        event.ignore()


class ElapsedTimeTicker(QtCore.QThread):
    state_signal = QtCore.Signal(bool)
    stop_signal = QtCore.Signal()  # Clean exit of program

    def __init__(self, parent, tick_signal):
        super().__init__(parent)
        self.parent = parent
        self.tick_signal = tick_signal

        self.send_tick_signal = False
        self.stop_received = False

        self.state_signal.connect(self.set_state)
        self.stop_signal.connect(self.on_stop)

    def run(self):
        while not self.stop_received:
            time.sleep(0.5)

            if not self.send_tick_signal:
                continue

            self.tick_signal.emit()

        logger.debug("Ticker thread stopped")

    def set_state(self, state):
        self.send_tick_signal = state

    def on_stop(self):
        self.stop_received = True


class LogUpdater(QtCore.QThread):
    def __init__(self, parent, log_queue):
        super().__init__(parent)
        self.parent = parent
        self.log_queue = log_queue
        self._shutdown = False

    def request_shutdown(self):
        """Request graceful shutdown of the thread."""
        self._shutdown = True

    def run(self):
        while not self._shutdown:
            try:
                msg = self.log_queue.get(timeout=0.5)
            except Empty:
                continue
            if msg.startswith("CLEAR_WINDOW"):
                self.parent.clear_window.emit(msg)
                self.parent.timer_signal.emit("START")
            elif msg in ("STOP_TIMER", "PAUSE_TIMER", "RESUME_TIMER"):
                self.parent.timer_signal.emit(msg.removesuffix("_TIMER"))
            elif msg == "UPDATE_QUEUE":
                self.parent.status_panel.main.video_options.update_queue(currently_encoding=self.parent.converting)
            else:
                self.parent.log_signal.emit(msg)
