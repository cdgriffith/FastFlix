#!/usr/bin/env python
# -*- coding: utf-8 -*-
import datetime
import logging
import secrets
import shlex
import time
from pathlib import Path
from queue import Full
from subprocess import PIPE
from threading import Thread, current_thread
from typing import Literal
import sys

from psutil import Popen

from fastflix.resources import clean_env

try:
    from psutil import (
        HIGH_PRIORITY_CLASS,
        REALTIME_PRIORITY_CLASS,
        IDLE_PRIORITY_CLASS,
        NORMAL_PRIORITY_CLASS,
        ABOVE_NORMAL_PRIORITY_CLASS,
        BELOW_NORMAL_PRIORITY_CLASS,
    )
except ImportError:
    priority_levels = {
        "Realtime": -20,
        "High": -10,
        "Above Normal": -5,
        "Normal": 0,
        "Below Normal": 10,
        "Idle": 19 if sys.platform == "linux" else 20,
    }
else:
    priority_levels = {
        "Realtime": REALTIME_PRIORITY_CLASS,
        "High": HIGH_PRIORITY_CLASS,
        "Above Normal": ABOVE_NORMAL_PRIORITY_CLASS,
        "Normal": NORMAL_PRIORITY_CLASS,
        "Below Normal": BELOW_NORMAL_PRIORITY_CLASS,
        "Idle": IDLE_PRIORITY_CLASS,
    }

logger = logging.getLogger("fastflix-core")

__all__ = ["BackgroundRunner"]


class BackgroundRunner:
    def __init__(self, log_queue):
        self.process = None
        self.killed = False
        self.output_file = None
        self.error_output_file = None
        self.log_queue = log_queue
        self.error_detected = False
        self.success_detected = False
        self.error_message = []
        self.success_message = []
        self.started_at = None
        self._reader_thread = None

    def start_exec(self, command, work_dir: str = None, shell: bool = False, errors=(), successes=()):
        self.clean()
        logger.debug(f"Using work dir: {work_dir}")
        work_path = Path(work_dir)
        work_path.mkdir(exist_ok=True, parents=True)
        self.output_file = work_path / f"encoder_output_{secrets.token_hex(6)}.log"
        self.error_output_file = work_path / f"encoder_error_output_{secrets.token_hex(6)}.log"
        logger.debug(f"command output file set to: {self.output_file}")
        logger.debug(f"command error output file set to: {self.error_output_file}")
        self.output_file.touch(exist_ok=True)
        self.error_output_file.touch(exist_ok=True)
        self.error_message = errors
        self.success_message = successes
        logger.info(f"Running command: {command}")
        stdout_handle = None
        stderr_handle = None
        try:
            stdout_handle = open(self.output_file, "w")
            stderr_handle = open(self.error_output_file, "w")
            if isinstance(command, list):
                popen_cmd = command
            elif not shell:
                popen_cmd = shlex.split(command.replace("\\", "\\\\"))
            else:
                popen_cmd = command
            self.process = Popen(
                popen_cmd,
                shell=shell,
                cwd=work_dir,
                stdout=stdout_handle,
                stderr=stderr_handle,
                stdin=PIPE,  # FFmpeg can try to read stdin and wrecks havoc on linux
                encoding="utf-8",
                env=clean_env(),
            )
        except PermissionError:
            logger.error(
                "Could not encode video due to permissions error."
                "Please make sure encoder is executable and you have permissions to run it."
                "Otherwise try running FastFlix as an administrator."
            )
            if stdout_handle:
                stdout_handle.close()
            if stderr_handle:
                stderr_handle.close()
            self.error_detected = True
            return
        except FileNotFoundError:
            program = popen_cmd[0] if isinstance(popen_cmd, list) and popen_cmd else popen_cmd
            if shell:
                logger.error(f"Could not start the command, a file it needs was not found: {program}")
            else:
                logger.error(
                    f"Could not start the encoder, the program does not exist: {program}\n"
                    "Please check its location in Settings, "
                    "or re-download it with Help > Update Rigaya's Encoders"
                )
            if stdout_handle:
                stdout_handle.close()
            if stderr_handle:
                stderr_handle.close()
            self.error_detected = True
            return
        except Exception:
            logger.exception("Could not start worker process")
            if stdout_handle:
                stdout_handle.close()
            if stderr_handle:
                stderr_handle.close()
            self.error_detected = True
            return

        self.started_at = datetime.datetime.now(datetime.timezone.utc)

        self._reader_thread = Thread(target=self.read_output, daemon=True)
        self._reader_thread.start()

    def join_reader(self, timeout: float = 1.0):
        thread = self._reader_thread
        if thread and thread.is_alive() and thread is not current_thread():
            thread.join(timeout=timeout)

    def change_priority(
        self, new_priority: Literal["Realtime", "High", "Above Normal", "Normal", "Below Normal", "Idle"]
    ):
        try:
            if self.process:
                self.process.nice(priority_levels[new_priority])
                logger.info(f"Set command priority to {new_priority}")
        except Exception:
            logger.exception(f"Could not set process priority to {new_priority}")

    def _safe_log_put(self, msg):
        """Put message to log queue with timeout to prevent blocking if GUI is dead."""
        try:
            self.log_queue.put(msg, timeout=0.1)
        except Full:
            pass  # GUI likely dead or log queue full, skip

    def read_output(self):
        process = self.process
        with (
            open(self.output_file, "r", encoding="utf-8", errors="ignore") as out_file,
            open(self.error_output_file, "r", encoding="utf-8", errors="ignore") as err_file,
        ):
            while True:
                time.sleep(0.01)
                if process is None or process.poll() is not None:
                    excess = out_file.read()
                    logger.info(excess)
                    self._safe_log_put(excess)

                    err_excess = err_file.read()
                    logger.info(err_excess)
                    self._safe_log_put(err_excess)
                    if process is not None and process.returncode not in (None, 0) and not self.killed:
                        self.error_detected = True
                    break
                line = out_file.readline().rstrip()
                if line:
                    logger.info(line)
                    self._safe_log_put(line)
                    if not self.success_detected:
                        for success in self.success_message:
                            if success in line:
                                self.success_detected = True

                err_line = err_file.readline().rstrip()
                if err_line:
                    logger.info(err_line)
                    self._safe_log_put(err_line)
                    if (
                        "Conversion failed!" in err_line
                        or "Error during output" in err_line
                        or "Error parsing global options" in err_line
                        or "Device creation failed" in err_line
                    ):
                        self.error_detected = True
                    if not self.error_detected:
                        for error in self.error_message:
                            if error in err_line:
                                self.error_detected = True

        try:
            self.output_file.unlink()
            self.error_output_file.unlink()
        except OSError:
            pass

    def read(self, limit=None):
        if not self.is_alive():
            return
        return self.process.stdout.read(limit)

    def is_alive(self):
        if not self.process:
            return False
        return True if self.process.poll() is None else False

    def clean(self):
        self.kill(log=False)
        self.join_reader(timeout=2.0)
        self.process = None
        self._reader_thread = None
        self.error_detected = False
        self.success_detected = False
        self.killed = False
        self.started_at = None

    def _process_tree(self):
        """The direct child plus every descendant (e.g. both sides of a shell pipe)."""
        if not self.process:
            return []
        try:
            descendants = self.process.children(recursive=True)
        except Exception:
            descendants = []
        return [*descendants, self.process]

    def kill(self, log=True):
        self.killed = True
        if self.process and self.process.poll() is None:
            if log:
                logger.warning(f"Stopping encoder worker process {self.process.pid}")
            for proc in self._process_tree():
                try:
                    proc.kill()
                except Exception as err:
                    if log:
                        logger.warning(f"Couldn't terminate process: {err}")

    def pause(self):
        if not self.process:
            return False
        for proc in self._process_tree():
            try:
                proc.suspend()
            except Exception as err:
                logger.warning(f"Couldn't suspend process: {err}")
            else:
                if proc is self.process:
                    self._safe_log_put("PAUSE_TIMER")

    def resume(self):
        if not self.process:
            return False
        for proc in self._process_tree():
            try:
                proc.resume()
            except Exception as err:
                logger.warning(f"Couldn't resume process: {err}")
            else:
                if proc is self.process:
                    self._safe_log_put("RESUME_TIMER")
