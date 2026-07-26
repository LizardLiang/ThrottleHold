"""Frame-to-frame motion sensing over the visible game window.

Touching the CR challenge's obstacle is a *physical* event, and the
open-loop timing that used to stand in for it -- settle for N seconds,
then full throttle for M seconds -- cannot see it. The event drops the car
in at a slightly different attitude every attempt, so one fixed roll
duration either stops short of the block or drives up over it, and neither
outcome is detectable after the fact. This samples the rendered frame
instead, which is the only feedback channel the app has.

Two channels are derived from one grab of the lower part of the client
rectangle:

``ground``
    Mean absolute difference, against the previous sample, of the road
    either side of the car. The car body itself is excluded because it is
    static in the chase camera and would only dilute the signal; what is
    left is dominated by the car's own translation, so the channel is
    large while rolling and collapses to the sensor noise floor the
    instant the car is blocked. This is the contact signal.

``plume``
    Mean brightness of the band directly behind the car, where tyre smoke
    appears. A burnout brightens it hugely (measured 65 -> 120 on the
    reference run); a car merely parked against the block does not. This
    is the "still scoring" signal, used to notice a hold that has died
    without waiting for the OCR score to fail to move.

Both are deliberately cheap -- one downscaled greyscale grab of a partial
rectangle, no OCR -- so the control loop can run at the engine tick rate
rather than at RapidOCR's ~2Hz. Absolute thresholds are deliberately *not*
baked in here: they depend on resolution, weather and time of day in the
event, so the caller calibrates a per-attempt noise floor while the car is
known to be stationary and scales from that.
"""

from __future__ import annotations

from dataclasses import dataclass

from throttlehold.config import Config


@dataclass(frozen=True)
class MotionSample:
    """One observation of the two channels described in the module docstring."""

    ground: float
    plume: float


class WindowMotionSensor:
    """Sample :class:`MotionSample` from the Forza client rectangle.

    Like :class:`~throttlehold.screen.WindowOcrRecognizer` the imports are
    lazy and :meth:`probe` never raises: a machine without numpy/PIL/pywin32
    must still be able to run manual throttle hold, and automation degrades
    to the old fixed-duration staging rather than refusing to start.
    """

    def __init__(self, cfg: Config):
        self._title = str(cfg.get("guards", "window_title_substring")).casefold()
        section = cfg.section("motion")
        self._downscale = max(1, int(section["downscale"]))
        self._ground_top = float(section["ground_top"])
        self._ground_bottom = float(section["ground_bottom"])
        self._ground_left = (float(section["ground_left_from"]), float(section["ground_left_to"]))
        self._ground_right = (
            float(section["ground_right_from"]),
            float(section["ground_right_to"]),
        )
        self._plume_top = float(section["plume_top"])
        self._plume_bottom = float(section["plume_bottom"])
        self._plume_span = (float(section["plume_from"]), float(section["plume_to"]))
        # Only the part of the window at or below this line is grabbed. Both
        # channels live in the bottom half, and skipping the sky/HUD above it
        # is most of what makes this cheap enough to run every tick.
        self._band_top = min(self._ground_top, self._plume_top)
        self._previous = None

    def probe(self) -> tuple[bool, str]:
        try:
            import numpy  # noqa: F401
            from PIL import ImageGrab  # noqa: F401
            import win32gui  # noqa: F401
        except Exception as exc:
            return False, f"motion sensing unavailable ({exc})"
        return True, "ready"

    def reset(self) -> None:
        """Forget the previous frame.

        Call this whenever the control loop jumps -- a new attempt, or after
        a recovery release -- so the first ``ground`` reading after the jump
        is not a huge difference against a frame from before it.
        """

        self._previous = None

    def sample(self) -> MotionSample | None:
        """Grab one frame and return both channels.

        Returns ``None`` on the first call after construction or
        :meth:`reset`, because ``ground`` is a difference and there is
        nothing yet to difference against. ``None`` deliberately is not
        conflated with "no motion": a caller waiting for the car to stop
        would otherwise treat the very first sample as contact.
        """

        import numpy as np

        band = self._grab_band()
        height, width = band.shape
        top, bottom = self._band_rows(height)
        ground = np.concatenate(
            [
                band[top : bottom + 1, self._cols(width, self._ground_left)].ravel(),
                band[top : bottom + 1, self._cols(width, self._ground_right)].ravel(),
            ]
        )
        plume_top, plume_bottom = self._plume_rows(height)
        plume = float(
            band[plume_top : plume_bottom + 1, self._cols(width, self._plume_span)].mean()
        )
        previous, self._previous = self._previous, ground
        if previous is None or previous.shape != ground.shape:
            # A shape change means the window was resized between samples;
            # differencing across that is meaningless, so treat it exactly
            # like the first sample rather than reporting a spurious spike.
            return None
        return MotionSample(float(np.abs(ground - previous).mean()), plume)

    def _grab_band(self):
        import numpy as np
        import win32gui
        from PIL import ImageGrab

        from throttlehold.screen import ensure_dpi_awareness

        # Same physical-vs-logical pixel trap as the OCR capture; the band
        # fractions below are meaningless against a silently cropped rect.
        ensure_dpi_awareness()
        hwnd = self._find_window()
        left, top = win32gui.ClientToScreen(hwnd, (0, 0))
        rect = win32gui.GetClientRect(hwnd)
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if width <= 0 or height <= 0:
            raise RuntimeError("Forza client area is minimized or empty")
        band_top = top + int(self._band_top * height)
        image = ImageGrab.grab(
            (left, band_top, left + width, top + height), all_screens=True
        ).convert("L")
        if self._downscale > 1:
            # reduce() is an exact box filter and is markedly faster than a
            # resampling resize; the averaging also suppresses the per-pixel
            # dither that would otherwise sit in the noise floor.
            image = image.reduce(self._downscale)
        return np.asarray(image, dtype=np.float32)

    def _find_window(self) -> int:
        import win32gui

        matches: list[int] = []

        def callback(hwnd: int, _extra) -> bool:
            if win32gui.IsWindowVisible(hwnd):
                if self._title in win32gui.GetWindowText(hwnd).casefold():
                    matches.append(hwnd)
            return True

        win32gui.EnumWindows(callback, None)
        if not matches:
            raise RuntimeError("Forza window not found")
        return matches[0]

    # The grabbed band starts at ``self._band_top`` of the client rectangle,
    # so every normalized coordinate below is re-based onto it before being
    # turned into an array index.
    def _rebase(self, value: float) -> float:
        span = 1.0 - self._band_top
        return 0.0 if span <= 0.0 else (value - self._band_top) / span

    def _band_rows(self, height: int) -> tuple[int, int]:
        return self._rows(height, self._ground_top, self._ground_bottom)

    def _plume_rows(self, height: int) -> tuple[int, int]:
        return self._rows(height, self._plume_top, self._plume_bottom)

    def _rows(self, height: int, top: float, bottom: float) -> tuple[int, int]:
        first = self._clamp(int(self._rebase(top) * height), height)
        last = self._clamp(int(self._rebase(bottom) * height), height)
        return (first, last) if last > first else (first, first)

    def _cols(self, width: int, span: tuple[float, float]) -> slice:
        first = self._clamp(int(span[0] * width), width)
        last = self._clamp(int(span[1] * width), width)
        return slice(first, max(first + 1, last))

    @staticmethod
    def _clamp(value: int, limit: int) -> int:
        return max(0, min(limit - 1, value))


class ScriptedMotionSensor:
    """Deterministic sensor for unit tests.

    Yields the queued samples in order and then repeats the last one, so a
    test only has to script the interesting prefix of an attempt rather
    than every sample the control loop happens to take.
    """

    def __init__(self, samples: list[MotionSample | None] | None = None):
        self.samples = list(samples or [])
        self.resets = 0
        self.last: MotionSample | None = None

    def probe(self) -> tuple[bool, str]:
        return True, "scripted"

    def reset(self) -> None:
        self.resets += 1

    def sample(self) -> MotionSample | None:
        if self.samples:
            self.last = self.samples.pop(0)
        return self.last
