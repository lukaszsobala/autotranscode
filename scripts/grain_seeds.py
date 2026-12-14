#!/usr/bin/env python3
"""Score AV1 grain seeds for each lag-1 texture level; writes autotranscode/grain_seeds.json.

AV1 cuts every 32x32 block of a frame's grain from one template that the seed
draws, so a template with a salient shape -- a ring, an arrowhead, a dark clump --
shows that shape all over the frame. For each texture level (texture.LEVELS, the
balanced lag-1 coefficients texture.balanced gives it), this scores all 65,536
seeds in two steps and keeps the best KEEP:

1. Structure: the template's strongest band-pass response at three sizes (DoG
   at sigma 0.7/1.4, 1.4/2.8, 2.8/5.6 px), each as a z-score against all the
   candidates', worst size counting. Catches rings and clumps a pixel-level
   measure misses.
2. Repetition: of the best SHORTLIST by structure, the mean far-off peak of the
   autocorrelation (lags 7-100 px) of the noise a 512x512 frame gets.

Run with numpy:  python3 scripts/grain_seeds.py [--jobs N]
Deterministic: every seed is scored.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autotranscode import av1grain, texture  # noqa: E402

SHORTLIST = 2048
KEEP = 256
BANDS = ((0.7, 1.4), (1.4, 2.8), (2.8, 5.6))


def _gauss(sigma: float, n: int = 64) -> np.ndarray:
    f2 = np.fft.fftfreq(n)[:, None] ** 2 + np.fft.fftfreq(n)[None, :] ** 2
    return np.exp(-2 * np.pi ** 2 * sigma ** 2 * f2)


FILTERS = [_gauss(a) - _gauss(b) for a, b in BANDS]


def structure(seed: int, coeffs: tuple[int, ...]) -> list[float]:
    grain = av1grain.template(seed, list(coeffs), 1, texture.AR_SHIFT)[9:73, 9:73]
    grain = grain.astype(float) - grain.mean()
    spread = grain.std() or 1.0
    spectrum = np.fft.fft2(grain)
    return [float(np.abs(np.real(np.fft.ifft2(spectrum * f))).max() / spread) for f in FILTERS]


def far_peak(block: np.ndarray, near: int = 6, far: int = 100) -> float:
    block = block - block.mean()
    spectrum = np.fft.fft2(block)
    acf = np.fft.fftshift(np.real(np.fft.ifft2(spectrum * np.conj(spectrum))))
    acf /= acf.max()
    cy, cx = np.array(acf.shape) // 2
    yy, xx = np.mgrid[:acf.shape[0], :acf.shape[1]]
    d = np.hypot(yy - cy, xx - cx)
    return float(acf[(d > near) & (d < far)].max())


def repetition(seed: int, coeffs: tuple[int, ...]) -> float:
    grain = av1grain.template(seed, list(coeffs), 1, texture.AR_SHIFT)
    frame = av1grain.noise(seed, grain, 512, 512).astype(float)
    return float(np.mean([far_peak(frame[y:y + 256, x:x + 256])
                          for y in (0, 256) for x in (0, 256)]))


def _structure_job(args: tuple[int, tuple[int, ...]]) -> list[float]:
    return structure(*args)


def _repetition_job(args: tuple[int, tuple[int, ...]]) -> float:
    return repetition(*args)


def score_level(correlation: float, pool: concurrent.futures.Executor) -> list[int]:
    coeffs = texture.balanced(correlation)
    # Every seed AV1 has. Seed 0 leaves the spec's random generator at zero, so its
    # template is one constant: no structure at all, but the worst repetition, and
    # step 2 always rejects it.
    seeds = list(range(65536))
    raw = np.array(list(pool.map(_structure_job, [(s, coeffs) for s in seeds], chunksize=32)))
    z = ((raw - raw.mean(axis=0)) / raw.std(axis=0)).max(axis=1)
    shortlist = [seeds[i] for i in np.argsort(z)[:SHORTLIST]]
    rep = list(pool.map(_repetition_job, [(s, coeffs) for s in shortlist], chunksize=8))
    order = np.argsort(rep)
    kept = [shortlist[i] for i in order[:KEEP]]
    print(f"level {correlation:.2f} coeffs {coeffs}: structure z best {z.min():.2f}, "
          f"repetition kept {rep[order[0]]:.3f}-{rep[order[KEEP - 1]]:.3f} "
          f"(shortlist worst {rep[order[-1]]:.3f})", flush=True)
    return kept


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, default=ROOT / "autotranscode" / "grain_seeds.json")
    args = parser.parse_args()
    levels: dict[str, list[int]] = {}
    with concurrent.futures.ProcessPoolExecutor(args.jobs) as pool:
        for correlation in texture.LEVELS:
            levels[f"{correlation:.2f}"] = score_level(correlation, pool)
    args.out.write_text(json.dumps({
        "about": "AV1 grain seeds as decoders see them, best first, per lag-1 texture "
                 "level (neighbour correlation); made by scripts/grain_seeds.py",
        "levels": levels}, indent=0) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
