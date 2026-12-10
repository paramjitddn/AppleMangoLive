"""Capture a complete run log independently of the bounded GUI preview."""

import logging
import sys
import tempfile
import threading

from myQuant.utils.logger import MarketTimeFormatter


class _CaptureHandler(logging.StreamHandler):
    def __init__(self, stream):
        super().__init__(stream)
        self.write_error = None

    def handleError(self, record):
        self.write_error = sys.exc_info()[1]
        super().handleError(record)


class SessionLogCapture:
    """Spool INFO records to a temporary file for repeatable workbook snapshots."""

    def __init__(self):
        self._stream = tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="")
        self._handler = _CaptureHandler(self._stream)
        self._handler.setLevel(logging.INFO)
        self._handler.setFormatter(MarketTimeFormatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        ))
        self._logger = logging.getLogger()
        self._logger.addHandler(self._handler)
        self._attached = True
        self.entry_diagnostics_complete = None
        self._diagnostics_lock = threading.Lock()
        self._diagnostics = None

    def append_entry_diagnostic(self, line: str) -> None:
        # This destination shares no handler or write lock with trading logs.
        with self._diagnostics_lock:
            if self._diagnostics is None:
                self._diagnostics = tempfile.TemporaryFile(
                    mode="w+", encoding="utf-8", newline="",
                )
            self._diagnostics.write(line + "\n")

    def read_text(self):
        # Logging handlers serialize emit() with this same lock.  Manual
        # exports can therefore take a consistent snapshot during a run.
        self._handler.acquire()
        try:
            if self._handler.write_error is not None:
                raise OSError("Session log capture was incomplete") from self._handler.write_error
            self._stream.flush()
            self._stream.seek(0)
            text = self._stream.read()
            self._stream.seek(0, 2)
        finally:
            self._handler.release()

        if not self._diagnostics_lock.acquire(blocking=False):
            self.entry_diagnostics_complete = False
            return text + "[ENTRY_DIAGNOSTICS_SNAPSHOT_INCOMPLETE] writer is still active\n"
        try:
            if self._diagnostics is None:
                return text
            self._diagnostics.seek(0)
            diagnostic_text = self._diagnostics.read()
            self._diagnostics.seek(0, 2)
            return text + diagnostic_text
        except OSError:
            self.entry_diagnostics_complete = False
            return text + "[ENTRY_DIAGNOSTICS_SNAPSHOT_INCOMPLETE] could not read diagnostic spool\n"
        finally:
            self._diagnostics_lock.release()

    def detach(self):
        if self._attached:
            self._logger.removeHandler(self._handler)
            self._attached = False
        # Keep the temporary file alive with the exporter, so a later manual
        # export can still snapshot this run. It closes when no longer needed.

    def close(self):
        self.detach()
        self._handler.acquire()
        try:
            self._handler.close()
            self._stream.close()
        finally:
            self._handler.release()
        if self._diagnostics_lock.acquire(blocking=False):
            try:
                if self._diagnostics is not None:
                    self._diagnostics.close()
                    self._diagnostics = None
            finally:
                self._diagnostics_lock.release()
