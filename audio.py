"""Non-blocking Windows radio audio cues using winsound."""

from __future__ import annotations

import queue
import threading

try:
    import winsound
except ImportError:  # Non-Windows fallback
    winsound = None  # type: ignore[assignment]


class AudioCues:
    """Plays short, non-blocking radio beeps on a background worker thread."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._queue: queue.Queue[list[tuple[int, int]] | None] = queue.Queue()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def _worker(self) -> None:
        while True:
            tones = self._queue.get()
            if tones is None:
                return
            if not self.enabled or winsound is None:
                continue
            for freq, duration_ms in tones:
                try:
                    winsound.Beep(freq, duration_ms)
                except RuntimeError:
                    pass

    def _enqueue(self, tones: list[tuple[int, int]]) -> None:
        if not self.enabled:
            return
        # Drop backlog if tones are queued up so cues stay snappy.
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(tones)

    def switch_ok(self) -> None:
        """Crisp single chirp when switching channels permanently."""
        self._enqueue([(880, 65)])

    def hold_in(self) -> None:
        """Upward radio chirp when connected to the hold/whisper channel."""
        self._enqueue([(920, 45), (1240, 55)])

    def hold_out(self) -> None:
        """Downward radio chirp when returned to the home channel."""
        self._enqueue([(920, 45), (660, 55)])

    def error(self) -> None:
        """Low double-buzz when a move fails (e.g., not in a voice channel)."""
        self._enqueue([(300, 80), (240, 90)])

    def close(self) -> None:
        self._queue.put(None)
