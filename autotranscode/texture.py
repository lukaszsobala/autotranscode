"""Grain texture: AV1's lag-1 grain shaped after the source's, and its strength
measured in flat areas.

SvtFgEssential fits AR coefficients of lag 3 that match the grain's correlation
over three pixels. Film grain on a scan is often fine enough that its correlation
is ~0.5 to the next pixel and ~0 two away; an AR filter gets there only with large
coefficients of alternating sign, which ring (Charade: a resonance at 5.8 px, seen
as a woven swirl), and AV1 cuts every block of a frame's grain from one small
template, so whatever shape the filter draws repeats across the frame. Lag 1 with
small coefficients draws no such shapes (TECHNICAL.md, "Grain texture").

So the texture is lag 1, in a shape whose two diagonals are equally correlated
(left and up alike, the upper-left neighbour negative to cancel the lean a causal
filter has), softened to the source's measured correlation up to SOFTEST: above
that the filter's tails grow long enough for the template to show again.

Strength is then matched on total grain in flat areas, not on what a 3x3 median
removes: the median sees 38% of a film's grain but 63% of lag-1 grain, which is
finer, so matching it would leave lag-1 grain about a third too weak.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from functools import cache
from importlib import resources

import numpy as np

from . import grain

# The softest grain drawn: neighbour correlation of the lag-1 filter. Above ~0.45
# its tails repeat visibly with the template (measured on NOTLD and Charade).
SOFTEST = 0.45
# Seed pools are scored for these neighbour correlations; a scene takes the
# nearest at or below its own.
LEVELS = (0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45)
AR_SHIFT = 7            # coefficients in 1/128ths: lag 1 never needs more than +-1
_GRID = 64              # frequency grid for the AR model's autocorrelation


# The autocorrelation lags (row, column) that `correlations` reports.
_LAGS = {"gain": (0, 0), "right": (0, 1), "down": (1, 0), "down_right": (1, 1),
         "down_left": (1, -1)}


@cache
def _phases(lag: int) -> tuple[np.ndarray, np.ndarray]:
    """cos and sin of each AR neighbour's phase over the frequency grid, as
    (neighbours, grid, grid)."""
    from .av1grain import offsets
    w = np.fft.fftfreq(_GRID) * 2 * np.pi
    phase = np.stack([w[:, None] * dr + w[None, :] * dc for dr, dc in offsets(lag)])
    return np.cos(phase), np.sin(phase)


@cache
def _lag_waves() -> np.ndarray:
    """cos(wy m + wx n) / grid^2 for each of _LAGS, flattened: the inverse DFT at
    those lags alone, as rows to multiply the power spectrum by."""
    w = np.fft.fftfreq(_GRID) * 2 * np.pi
    return np.stack([np.cos(w[:, None] * m + w[None, :] * n).ravel()
                     for m, n in _LAGS.values()]) / _GRID ** 2


def correlations(coeffs: tuple[float, ...], lag: int = 1) -> dict[str, float]:
    """Normalised autocorrelation of the field an AR filter draws from white noise:
    right, down, down-right, down-left neighbours, and the filter's gain.

    Its power spectrum is 1 / |1 - sum c e^(i w.offset)|^2. The spectrum is real and
    even, so the autocorrelation at a lag is its mean times a cosine: five sums,
    not a whole inverse FFT, which made `balanced` take over a minute a film."""
    cos, sin = _phases(lag)
    c = np.asarray(coeffs, dtype=np.float64)
    real = 1 - np.tensordot(c, cos, 1)
    imag = np.tensordot(c, sin, 1)
    acf = _lag_waves() @ (1 / (real * real + imag * imag)).ravel()
    gain = float(acf[0])
    out = {name: float(value / gain) for name, value in zip(_LAGS, acf, strict=True)}
    out["gain"] = gain
    return out


def _shape(a: float, upper_left: float) -> tuple[float, float, float, float]:
    # lag-1 order: (-1,-1) upper-left, (-1,0) up, (-1,1) upper-right, (0,-1) left
    return (upper_left, a, 0.0, a)


@cache
def _balance(a: float) -> float:
    """The upper-left coefficient that makes both diagonals alike for left = up = a.
    Cached: every scene's search in `balanced` starts through the same values of a."""
    lo, hi = -a, 0.0
    for _ in range(25):
        mid = (lo + hi) / 2
        c = correlations(_shape(a, mid))
        if c["down_right"] > c["down_left"]:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


@cache
def balanced(correlation: float) -> tuple[int, int, int, int]:
    """Lag-1 luma or chroma coefficients (1/128ths) whose neighbour correlation is
    `correlation`, capped at SOFTEST, with equal diagonals."""
    target = min(max(correlation, 0.0), SOFTEST)
    if target <= 0.005:
        return (0, 0, 0, 0)
    lo, hi = 0.0, 0.6
    for _ in range(25):
        a = (lo + hi) / 2
        c = correlations(_shape(a, _balance(a)))
        if (c["right"] + c["down"]) / 2 < target:
            lo = a
        else:
            hi = a
    a = (lo + hi) / 2
    return tuple(round(v * 2 ** AR_SHIFT) for v in _shape(a, _balance(a)))  # type: ignore[return-value]


def level(correlation: float) -> float:
    """The seed pool level for a measured correlation: the nearest LEVELS entry."""
    target = min(max(correlation, 0.0), SOFTEST)
    return min(LEVELS, key=lambda v: abs(v - target))


@cache
def seed_pools() -> dict[float, tuple[int, ...]]:
    """Seeds scored for each level (scripts/grain_seeds.py), as decoders see them."""
    data = json.loads(resources.files("autotranscode").joinpath("grain_seeds.json")
                      .read_text(encoding="utf-8"))
    return {float(k): tuple(int(s) for s in v) for k, v in data["levels"].items()}


def scene_seeds(pool: tuple[int, ...], first_frame: int, count: int,
                previous: int | None = None) -> list[int]:
    """Seeds for a scene's `count` frames: the pool in an order shuffled for this
    scene, reshuffled at every pass through it, so neither consecutive scenes nor a
    shot longer than the pool replay the same sequence. Keyed by the scene's first
    frame, so a resumed run or regrain draws the same. A seed never follows itself
    (`previous` is the frame before the scene's)."""
    out: list[int] = []
    rounds = 0
    while len(out) < count:
        order = list(pool)
        random.Random(f"{first_frame}:{rounds}").shuffle(order)
        last = out[-1] if out else previous
        if len(order) > 1 and order[0] == last:
            order.append(order.pop(0))
        out += order
        rounds += 1
    return out[:count]


def table_seed(stream_seed: int) -> int:
    """The seed to write in a one-frame table segment so the stream gets `stream_seed`."""
    return (stream_seed - grain.GRAV1SYNTH_SEED_STEP) % 65536


# --- table entries --------------------------------------------------------------
#
# An entry's "p" line: ar_coeff_lag ar_coeff_shift grain_scale_shift scaling_shift
# chroma_scaling_from_luma overlap_flag, then the chroma multipliers.
SCALING_SHIFTS = (8, 11)


def entry_coeffs(entry: grain.Entry, name: str) -> tuple[tuple[float, ...], int]:
    """An entry's AR coefficients for "cY", "cCb" or "cCr" in real units (the
    chroma planes' luma term left out), and their lag."""
    fields = {line.split()[0]: line.split()[1:] for line in entry.body}
    lag, shift = int(fields["p"][0]), int(fields["p"][1])
    values = [int(v) / 2 ** shift for v in fields[name]]
    return tuple(values[:2 * lag * (lag + 1)]), lag


def gain_ratio(entry: grain.Entry, name: str, correlation: float) -> float:
    """How much stronger the entry's own AR filter draws grain than the lag-1 one
    for `correlation`: amplitude, from each filter's gain on white noise. The
    estimate's scaling was set for its own filter, so multiplying by this keeps
    its strength. Near-resonant filters clip in AV1's template, so this runs a
    little high for them; calibration measures the rest."""
    coeffs, lag = entry_coeffs(entry, name)
    old = correlations(coeffs, lag)["gain"] if any(coeffs) else 1.0
    new = correlations(tuple(v / 2 ** AR_SHIFT for v in balanced(correlation)))["gain"]
    return math.sqrt(max(old, 1e-6) / new)


def textured(entry: grain.Entry, luma: float, cb: float, cr: float, stream_seed: int,
             strength: tuple[float, float, float] = (1.0, 1.0, 1.0),
             chroma: tuple[bool, bool] = (True, True)) -> grain.Entry:
    """The entry with lag-1 coefficients for these neighbour correlations and the
    seed its frame should get; scaling curves (the brightness profile) kept and
    multiplied by `strength` per plane (gain_ratio). A chroma plane that is False
    in `chroma` gets no grain: its scaling points are set to zero.

    Chroma grain is drawn independently of luma's (the luma term 0): the estimate's
    coupling was fitted to its own lag-3 luma grain. The table format always takes
    the luma term; grav1synth leaves it out of the stream when luma has no grain."""
    if not entry.apply:
        return entry
    body = []
    for line in entry.body:
        fields = line.split()
        if fields[0] == "p":
            fields[1], fields[2] = "1", str(AR_SHIFT)
            line = " ".join(fields)
        elif fields[0] == "cY":
            line = "cY " + " ".join(map(str, balanced(luma)))
        elif fields[0] in ("cCb", "cCr"):
            coeffs = balanced(cb if fields[0] == "cCb" else cr)
            line = f"{fields[0]} " + " ".join(map(str, (*coeffs, 0)))
        elif (fields[0] in ("sCb", "sCr") and not chroma[0 if fields[0] == "sCb" else 1]
              and fields[1:2] != ["0"]):
            # Points at zero, not no points: in 4:2:0 AV1 wants both chroma planes to
            # have points or neither, and dav1d refuses a frame with only one. A plane
            # without points keeps none, or a scene whose curve has no chroma points
            # would get them in one plane only.
            line = f"{fields[0]} 2 0 0 255 0"
        body.append(line)
    shaped = grain.Entry(True, table_seed(stream_seed), tuple(body))
    if strength != (1.0, 1.0, 1.0):
        shaped, _ = scaled(shaped, *strength)
    return shaped


def bent(points: list[float], shape: np.ndarray) -> list[float]:
    """Luma scaling points (x, y, x, y, ...; x in 8 bits) multiplied by `shape`, a
    factor per LUMA_BINS bin. The curve is straight between its points, so it gets
    one at every bin centre to bend at; then those it misses least are dropped until
    none is idle and at most AV1's 14 are left."""
    if not points:
        return points
    old_x, old_y = np.array(points[0::2]), np.array(points[1::2])
    centres = np.round(BIN_CENTRES / 4)
    x = np.unique(np.concatenate((old_x, centres)))
    y = np.interp(x, old_x, old_y) * np.interp(x, BIN_CENTRES / 4, shape)
    return fewest(x, y, MOST_LUMA_POINTS)


def fewest(x: np.ndarray, y: np.ndarray, most: int, idle: float | None = None) -> list[float]:
    """A curve's points (x, y, x, y, ...) less those it misses least when drawn
    straight past them, until none would be missed by less than `idle` and at
    most `most` are left (IDLE_POINT by default)."""
    idle = IDLE_POINT if idle is None else idle
    while len(x) > 2:
        # what the curve would miss each inner point by, drawn straight past it
        along = (x[1:-1] - x[:-2]) / (x[2:] - x[:-2])
        missed = np.abs(y[:-2] + along * (y[2:] - y[:-2]) - y[1:-1])
        if len(x) <= most and missed.min() >= idle:
            break
        drop = 1 + int(np.argmin(missed))
        x, y = np.delete(x, drop), np.delete(y, drop)
    return [float(v) for pair in zip(x, y, strict=True) for v in pair]


# AV1's most scaling points for a chroma plane.
MOST_CHROMA_POINTS = 10
# Frames without grain in a scene that has some keep none from this many in a row
# (texture.steady): two seconds at 24 frames/s. Counted in frames, not seconds:
# the short runs it fills come from the estimate, which works every 11 frames.
SHORTEST_GAP = 48
_LEVELS_8BIT = np.arange(256, dtype=np.float64)


def _curve(fields: list[str], header: list[str]) -> np.ndarray:
    """A scaling line's curve at every 8-bit level, in units of scaling_shift 11
    and grain_scale_shift 0, flat beyond its end points as AV1 draws it."""
    count = int(fields[1]) if len(fields) > 1 else 0
    if count == 0:
        return np.zeros(256)
    values = [float(v) for v in fields[2:2 + 2 * count]]
    curve = np.interp(_LEVELS_8BIT, values[0::2], values[1::2])
    return curve * 2.0 ** (11 - int(header[4]) - int(header[3]))


def steady(entries: list[grain.Entry]) -> list[grain.Entry]:
    """One scene's entries given one set of scaling curves, each the median over
    its frames at every brightness; seeds and everything else as they were.

    SvtFgEssential estimates again every 11 frames from what those frames show,
    and on a source that starves a dark scene of bits its estimate jumped tenfold
    within one still shot (a scaling of 130, then 12, then 25). Grain is the
    film's at each brightness and does not change within a shot; the curve still
    follows brightness, so a lamp lighting part of the frame gets its grain.
    Changes within a scene also showed through grav1synth, which gives a frame
    the grain of the packet it is decoded in: a hidden frame of the encode, shown
    8 to 16 frames later, kept the grain of then, and the strength went on and
    off frame by frame. A scene starts with a keyframe, so none crosses its cut.

    Frames the estimate gave no grain keep none when they run for SHORTEST_GAP
    frames or more (titles on black), and get the scene's when the run is
    shorter. Giving a scene none when most of its frames had none took the grain
    from the last 35 seconds of a 100-second opening that began on titles. Within
    a scene, the estimate's runs without grain were 13 frames or longer."""
    applied = [entry for entry in entries if entry.apply]
    if not applied:
        return list(entries)
    template = applied[len(applied) // 2]
    planes: dict[str, list[np.ndarray]] = {}
    for entry in applied:
        lines = [line.split() for line in entry.body]
        header = next(f for f in lines if f[0] == "p")
        for fields in lines:
            if fields[0] in ("sY", "sCb", "sCr"):
                planes.setdefault(fields[0], []).append(_curve(fields, header))
    medians = {name: np.median(np.stack(curves), axis=0) for name, curves in planes.items()}
    peak = max((float(curve.max()) for curve in medians.values()), default=0.0)
    shift = 11
    while peak / 2 ** (11 - shift) > 255.5 and shift > SCALING_SHIFTS[0]:
        shift -= 1
    body = []
    for line in template.body:
        fields = line.split()
        if fields[0] == "p":
            fields[3], fields[4] = "0", str(shift)
        elif fields[0] in medians:
            curve = np.clip(medians[fields[0]] / 2 ** (11 - shift), 0, 255)
            points: list[float] = []
            if curve.max() >= 0.5:
                # Within half a step of the curve: the points are written whole.
                points = fewest(_LEVELS_8BIT, curve,
                                MOST_LUMA_POINTS if fields[0] == "sY" else MOST_CHROMA_POINTS,
                                idle=0.5)
            fields = [fields[0], str(len(points) // 2), *(str(round(v)) for v in points)]
        body.append(" ".join(fields))
    # In 4:2:0 both chroma planes have points or neither (grain.check_entry): one
    # whose median came out zero beside one that did not keeps two zero points.
    lines = [line.split() for line in body]
    counts = {f[0]: int(f[1]) for f in lines if f[0] in ("sCb", "sCr")}
    from_luma = next(f for f in lines if f[0] == "p")[5] != "0"
    if not from_luma and len(counts) == 2 and (counts["sCb"] == 0) != (counts["sCr"] == 0):
        body = [f"{f[0]} 2 0 0 255 0" if counts.get(f[0]) == 0 else " ".join(f)
                for f in lines]
    steady_body = tuple(body)
    out = [grain.Entry(True, entry.seed, steady_body) for entry in entries]
    start = 0
    while start < len(entries):
        end = start
        while end < len(entries) and entries[end].apply == entries[start].apply:
            end += 1
        if not entries[start].apply and end - start >= SHORTEST_GAP:
            out[start:end] = entries[start:end]
        start = end
    return out


def scaled(entry: grain.Entry, luma: float, cb: float, cr: float,
           shape: np.ndarray | None = None) -> tuple[grain.Entry, bool]:
    """The entry's strength multiplied per plane, luma's also by `shape` across
    brightness (Sums.shape), and whether any scaling still passed AV1's 255 after
    lowering scaling_shift to make room (8 is the least): each step down doubles
    what a scaling point means."""
    if not entry.apply:
        return entry, False
    factors = {"sY": luma, "sCb": cb, "sCr": cr}
    lines = [line.split() for line in entry.body]
    header = next(f for f in lines if f[0] == "p")
    shift = int(header[4])
    wanted: dict[int, list[float]] = {}
    peak = 0.0
    for number, fields in enumerate(lines):
        if fields[0] in factors and len(fields) > 1:
            count = int(fields[1])
            values = [float(v) for v in fields[2:2 + 2 * count]]
            if shape is not None and fields[0] == "sY":
                values = bent(values, shape)
            for index in range(1, len(values), 2):
                values[index] *= factors[fields[0]]
                peak = max(peak, values[index])
            wanted[number] = values
    drop = 0
    while peak / 2 ** drop > 255.5 and shift - drop > SCALING_SHIFTS[0]:
        drop += 1
    over = peak / 2 ** drop > 255.5
    header[4] = str(shift - drop)
    for number, values in wanted.items():
        for index in range(1, len(values), 2):
            values[index] = max(0, min(255, round(values[index] / 2 ** drop)))
        lines[number] = [lines[number][0], str(len(values) // 2),
                         *(str(int(v)) for v in values)]
    return grain.replace_body(entry, tuple(" ".join(f) for f in lines)), over


# --- measuring ------------------------------------------------------------------

BLOCK = 32
# Of a frame's blocks, the flattest share is measured: grain there is grain, not
# picture the encode drew differently. Flatness is the grain-free encode's spread
# in the block once a plane (a gentle gradient) is taken out.
FLAT_SHARE = 0.25
# ...and never a block with more structure than this (10-bit rms): the flattest
# quarter cut at 11.5 and 13 on Night of the Living Dead and Charade, the median
# block at about 16, so a frame of foliage or crowd measures nothing.
FLAT_LIMIT = 24.0
# 10-bit luma kept away from black and white, where grain clips.
LUMA_RANGE = (64, 940)
# Fewer pixels than this (16 blocks of luma) is no measure: the film's stands in.
MIN_PIXELS = 16 * BLOCK * BLOCK
# A chroma plane that lost less than this (10-bit rms) lost none: at scaling_shift
# 11 AV1 draws nothing below a scaling of 3 and 0.1-0.3 at 3-4, so grain that weak
# cannot be drawn to measure. Night of the Living Dead, in black and white, lost
# 0.01-0.04 and was given up to 0.4. Measured per block (frame_sums), a colour
# film's offsets no longer reach it: a 4K web release's Cr read 0.64 with them,
# 0.44 without.
LEAST_CHROMA = 0.5
# Luma's grain is also summed by brightness, in bins of 16 (10-bit), to correct the
# estimate's curve and not just its level (Sums.shape). A bin takes in its
# neighbours by a Gaussian of SHAPE_WIDTH, and SHAPE_PRIOR blocks' worth of "as it
# is", so that a few blocks bend nothing much. Grain can rise steeply just above
# black: with bins and a width of 32, near-black blocks that had lost hardly any
# pulled down the grainy ones beside them. A prior of 32 to 128 did about as well.
LUMA_BINS = 64
BIN_CENTRES = (np.arange(LUMA_BINS) + 0.5) * 1024 / LUMA_BINS
SHAPE_WIDTH = 16.0
SHAPE_PRIOR = 64
SHAPE_LIMIT = 3.0       # at most this much up or down from the single factor
MOST_LUMA_POINTS = 14   # AV1's limit
IDLE_POINT = 0.1        # a scaling point the curve would miss by less does nothing
_NEARBY = np.exp(-0.5 * ((BIN_CENTRES[:, None] - BIN_CENTRES[None, :]) / SHAPE_WIDTH) ** 2)


@dataclass(slots=True)
class Sums:
    """Running sums over flat blocks, per plane (Y, U, V)."""

    count: list[int]            # pixels summed
    lost: list[float]           # sum of (source - encode)^2
    added: list[float]          # sum of (with grain - encode)^2
    right: list[float]          # sum of d(x) d(x+1) of the lost grain
    down: list[float]           # sum of d(y) d(y+1)
    lost_mean: list[float]      # sum of d, to remove the mean
    frames: int = 0             # frames measured
    # pixels summed in `added`: the passes are compared per pixel, never by sums
    added_count: list[int] = field(default_factory=lambda: [0, 0, 0])
    # luma's again, by the block's brightness: rows lost, its pixels, added, its pixels
    by_level: np.ndarray = field(default_factory=lambda: np.zeros((4, LUMA_BINS)))

    @classmethod
    def empty(cls) -> Sums:
        return cls([0] * 3, [0.0] * 3, [0.0] * 3, [0.0] * 3, [0.0] * 3, [0.0] * 3)

    def add(self, other: Sums) -> None:
        for name in ("count", "lost", "added", "right", "down", "lost_mean", "added_count"):
            mine, theirs = getattr(self, name), getattr(other, name)
            for p in range(3):
                mine[p] += theirs[p]
        self.by_level = self.by_level + other.by_level
        self.frames += other.frames

    def rms(self, plane: int) -> float | None:
        """The lost grain's amplitude (10-bit rms), None on too few pixels."""
        n = self.count[plane]
        if n < MIN_PIXELS // (1 if plane == 0 else 4):
            return None
        mean = self.lost_mean[plane] / n
        return math.sqrt(max(self.lost[plane] / n - mean * mean, 0.0))

    def correlation(self, plane: int) -> float | None:
        n = self.count[plane]
        if n < MIN_PIXELS // (1 if plane == 0 else 4):
            return None
        mean = self.lost_mean[plane] / n
        variance = self.lost[plane] / n - mean * mean
        if variance <= 0:
            return None
        return ((self.right[plane] + self.down[plane]) / (2 * n) - mean * mean) / variance

    def factor(self, plane: int) -> float | None:
        """How much to scale the synthetic grain so it matches the lost grain,
        per pixel: the two passes need not have measured the same pixels."""
        least = MIN_PIXELS // (1 if plane == 0 else 4)
        if (self.count[plane] < least or self.added_count[plane] < least
                or self.added[plane] <= 0):
            return None
        return math.sqrt((self.lost[plane] / self.count[plane])
                         / (self.added[plane] / self.added_count[plane]))

    def scaled_by(self, luma: float) -> Sums:
        """Only what `shape` reads, as if luma's grain had been `luma` times as strong."""
        out = Sums.empty()
        out.by_level = self.by_level * np.array([1.0, 1.0, luma ** 2, 1.0])[:, None]
        return out

    def shape(self, around: np.ndarray | None = None) -> np.ndarray:
        """How much more to scale luma's synthetic grain at each brightness, a factor
        per bin, so that it matches the lost grain there and, all told, as well:
        smoothing over brightness alone would add less than was lost, or more.
        Bins with little measured stay near `around` (no change, without it)."""
        start = np.ones(LUMA_BINS) if around is None else around
        lost, pixels, added, added_pixels = self.by_level
        seen = (pixels > 0) & (added_pixels > 0) & (added > 0)
        if not seen.any():
            return start.copy()
        blocks = np.where(seen, pixels / BLOCK ** 2, 0.0)
        drawn = np.zeros(LUMA_BINS)         # energy a block, with `around` applied
        drawn[seen] = added[seen] / added_pixels[seen] * start[seen] ** 2
        ratio = np.ones(LUMA_BINS)
        ratio[seen] = lost[seen] / pixels[seen] / drawn[seen]
        ratio = np.clip(ratio, SHAPE_LIMIT ** -2, SHAPE_LIMIT ** 2)
        power = (_NEARBY @ (blocks * ratio) + SHAPE_PRIOR) / (_NEARBY @ blocks + SHAPE_PRIOR)
        # The total again, with the same prior. Against the limited ratios: one bin
        # past the limit must not raise or lower all the others in its stead.
        energy = blocks * drawn
        spare = SHAPE_PRIOR * energy.sum() / blocks.sum()
        power *= ((energy * ratio).sum() + spare) / ((energy * power).sum() + spare)
        return np.clip(start * np.sqrt(power), 1 / SHAPE_LIMIT, SHAPE_LIMIT)


_RAMP = np.arange(BLOCK, dtype=np.float32) - (BLOCK - 1) / 2
_RAMP_NORM = float((_RAMP ** 2).sum() * BLOCK)


def flatness(base_y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per block: the spread left once a plane is fitted (10-bit rms), and the mean."""
    h, w = base_y.shape
    rows, cols = h // BLOCK, w // BLOCK
    tiles = base_y[:rows * BLOCK, :cols * BLOCK].reshape(rows, BLOCK, cols, BLOCK)
    tiles = tiles.astype(np.float32)
    mean = tiles.mean(axis=(1, 3))
    d = tiles - mean[:, None, :, None]
    gx = (d * _RAMP[None, None, None, :]).sum(axis=(1, 3)) / _RAMP_NORM
    gy = (d * _RAMP[None, :, None, None]).sum(axis=(1, 3)) / _RAMP_NORM
    variance = (d * d).mean(axis=(1, 3)) - (gx * gx + gy * gy) * _RAMP_NORM / BLOCK ** 2
    return np.sqrt(np.maximum(variance, 0.0)), mean


FLAT_BANDS = 8


def flat_blocks(base_y: np.ndarray,
                source_y: np.ndarray | None = None) -> list[tuple[int, int]]:
    """Top-left corners of the flattest luma blocks within LUMA_RANGE.

    Selection is stratified across ``FLAT_BANDS`` brightness bands so shadows,
    midtones, and highlights are represented fairly instead of one band
    dominating the global quantile. When ``source_y`` is given, usable blocks
    in a band whose encode spread stays within the source's own grain RMS in
    that band's flattest blocks are kept too: without that, uneven film grain
    biases the pick toward quieter patches and under-measures lost grain.
    """
    if base_y.shape[0] < BLOCK or base_y.shape[1] < BLOCK:
        return []
    spread, mean = flatness(base_y)
    ok = (mean > LUMA_RANGE[0]) & (mean < LUMA_RANGE[1]) & (spread <= FLAT_LIMIT)
    if not ok.any():
        return []

    had: np.ndarray | None = None
    if source_y is not None and source_y.shape == base_y.shape:
        diff_spread, _ = flatness(source_y.astype(np.float32) - base_y.astype(np.float32))
        had = diff_spread * diff_spread

    lo, hi = LUMA_RANGE
    edges = np.linspace(lo, hi, FLAT_BANDS + 1)
    chosen = np.zeros_like(ok)
    for b in range(FLAT_BANDS):
        if b < FLAT_BANDS - 1:
            band = ok & (mean >= edges[b]) & (mean < edges[b + 1])
        else:
            band = ok & (mean >= edges[b]) & (mean <= edges[b + 1])
        if not band.any():
            continue
        cut = float(np.quantile(spread[band], FLAT_SHARE))
        flattest = band & (spread <= cut)
        if had is not None and flattest.any():
            grain_rms = float(np.sqrt(max(0.0, float(had[flattest].mean()))))
            chosen |= band & (spread <= max(cut, grain_rms))
        else:
            chosen |= flattest

    picks = np.argwhere(chosen)
    return [(int(r) * BLOCK, int(c) * BLOCK) for r, c in picks]


def low_pass(y: np.ndarray) -> np.ndarray:
    """4x4 means: what is left of a picture once grain is averaged away."""
    h, w = (y.shape[0] // 4) * 4, (y.shape[1] // 4) * 4
    return y[:h, :w].astype(np.float32).reshape(h // 4, 4, w // 4, 4).mean(axis=(1, 3))


def aligned(source: list[np.ndarray], encode: list[np.ndarray]) -> bool:
    """Whether a window's source frames are the encode's, not one off: compared
    low-passed, each source frame must match the encode's frame at its own place
    at least as well as the one before or after. Too short to tell, or a still
    shot where every offset matches alike, counts as aligned. In a stepped window
    (scenegrain.plan_windows) the neighbours are a step apart, which no longer
    tells a one-frame offset; windows are matched by timestamp, and this is the
    backstop for when timestamps disagree."""
    if len(source) < 3 or len(source) != len(encode):
        return True

    def mismatch(shift: int) -> float:
        pairs = [(source[n], encode[n + shift]) for n in range(1, len(source) - 1)]
        return float(np.mean([np.mean((s - e) ** 2) for s, e in pairs]))

    here = mismatch(0)
    return here <= 1.1 * min(mismatch(-1), mismatch(1)) + 1e-6


def frame_sums(source: list[np.ndarray] | None, base: list[np.ndarray],
               grainy: list[np.ndarray] | None, blocks: list[tuple[int, int]]) -> Sums:
    """Sums over `blocks` (luma coordinates) of one frame's planes (Y, U, V);
    either `source` or `grainy` may be missing, for the pass that lacks it.

    Each block's difference is measured with its own mean and gradient taken out
    (detrended): an encode shifts a flat block's brightness a little, or bends a
    gradient, and that is not grain. Left in, it counted as lost grain: on seven
    grainy 1080p films it was 1-5% of luma's but 10-20% of chroma's (0.5-0.9 rms,
    10-bit), and it made what was lost look coarser than it was. Measured this way
    the lost grain agreed with the source's texture energy less the encode's,
    which no offset reaches, within 3% in luma and 5% in chroma. The added grain
    is detrended alike, so the two are compared like for like."""
    out = Sums.empty()
    if not blocks:
        return out
    bins = np.zeros(0, dtype=int)   # luma's, set by plane 0 before any use
    for plane in range(3):
        step = 1 if plane == 0 else 2
        size = BLOCK // step
        corners = [(y // step, x // step) for y, x in blocks]
        ref = tiles(base[plane], corners, size)
        if plane == 0:
            bins = np.clip(ref.mean(axis=(1, 2)) * LUMA_BINS / 1024, 0, LUMA_BINS - 1).astype(int)
        if source is not None:
            d = detrended(tiles(source[plane], corners, size) - ref)
            out.lost[plane] += float((d * d).sum())
            out.lost_mean[plane] += float(d.sum())
            out.right[plane] += float((d[:, :, 1:] * d[:, :, :-1]).sum()) * size / (size - 1)
            out.down[plane] += float((d[:, 1:, :] * d[:, :-1, :]).sum()) * size / (size - 1)
            out.count[plane] += d.size
            if plane == 0:
                out.by_level[0] += np.bincount(bins, (d * d).sum(axis=(1, 2)), LUMA_BINS)
                out.by_level[1] += np.bincount(bins, minlength=LUMA_BINS) * size * size
        if grainy is not None:
            g = detrended(tiles(grainy[plane], corners, size) - ref)
            out.added[plane] += float((g * g).sum())
            out.added_count[plane] += g.size
            if plane == 0:
                out.by_level[2] += np.bincount(bins, (g * g).sum(axis=(1, 2)), LUMA_BINS)
                out.by_level[3] += np.bincount(bins, minlength=LUMA_BINS) * size * size
    return out


def tiles(picture: np.ndarray, corners: list[tuple[int, int]], size: int) -> np.ndarray:
    """The size x size pieces of `picture` at `corners`, as (blocks, size, size)."""
    return np.stack([picture[y:y + size, x:x + size] for y, x in corners]).astype(np.float32)


def detrended(blocks: np.ndarray) -> np.ndarray:
    """(blocks, n, n) tiles less each one's mean and least-squares gradient."""
    n = blocks.shape[-1]
    ramp = np.arange(n, dtype=np.float32) - (n - 1) / 2
    norm = float((ramp ** 2).sum() * n)
    d = blocks - blocks.mean(axis=(1, 2), keepdims=True)
    gx = (d * ramp[None, None, :]).sum(axis=(1, 2)) / norm
    gy = (d * ramp[None, :, None]).sum(axis=(1, 2)) / norm
    return d - gx[:, None, None] * ramp[None, None, :] - gy[:, None, None] * ramp[None, :, None]
