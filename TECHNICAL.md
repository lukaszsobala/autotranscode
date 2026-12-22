# How autotranscode works, and why

The [README](README.md) covers installing and using autotranscode. This file
explains the design — why the pipeline has this shape, and how its settings were
arrived at — and the details the README leaves out. Read it before you change
anything.

The measurements name four public-domain excerpts (Night of the Living Dead,
Charade, John F. Kennedy at Rice, Apollo 11; see
[docs/grain-examples.md](docs/grain-examples.md)) and otherwise films kept
anonymous as Film A to Film S. Speeds come from an RK3588 (four Cortex-A76 and
four A55 cores) or a Core Ultra 7 258V (four P-cores, four E-cores, no
hyper-threading).

## Pipeline

```
source.mkv
   │
   ├── ffprobe ......................... resolution, depth, HDR, streams
   │
   ├── mux rehearsal ................... the real mux on the first 5 s
   │
   ├── av1an -e svt-av1
   │      └── scene-split, parallel, resumable → video-only AV1
   │
   ├── SvtFgEssential --strength -1 .... the grain of every frame, parts of whole
   │      │                              scenes, several at once
   │      └── retime ................... timed by the encode's own packets
   │
   ├── grav1synth apply -g grain.tbl ... write grain into the bitstream
   │      └── calibrate ................ measure every scene against the source;
   │                                     lag-1 texture and seeds; rescale each
   │                                     scene, luma also at each brightness;
   │                                     rewrite
   │
   └── ffmpeg mux ...................... + audio, subtitles, chapters, metadata
          ├── mkvpropedit .............. scene cuts and notes, kept in the file
          └── output.av1.mkv
```

The encode settings are explained in
[Quality scales with resolution](#quality-scales-with-resolution), the grain in
[Why film grain gets special treatment](#why-film-grain-gets-special-treatment),
the decoders in
[Hardware](#hardware-the-encode-in-software-decoding-where-it-is-exact). Only
short analysis excerpts touch the disk as lossless files, unless the
"grav1synth" estimator is set to analyse the whole video (`grain.analysis =
"full"`).

**The mux rehearsal.** The mux comes last, so a track it cannot take — MP4's
mov_text, or 5.1(side) audio on a mainline ffmpeg — used to fail the file after
the whole encode. So before anything else the mux command runs on the first 5 s
of the source, with a small black FFV1 clip in place of the encode: what is
tested is the source's audio, subtitles, fonts and chapters. A test MP4 failed
it in 0.14 s with ffmpeg's own message; all 397 files of a test library passed
(median 0.65 s, slowest 6.1 s). ffmpeg's `-t` cannot bound it: it ends a stream
only once that stream passes the mark, so a PGS track with nothing early sent
the demuxer through a whole 42 GB remux (197 s). `mux_until` stops ffmpeg itself
once 5 s is muxed or, since the output time can stay N/A while sparse tracks
are interleaved, 5 s after writing begins.

**Timing and tags.** The encode starts at 0 and ffmpeg shifts every mux input to
0, so a source whose video starts after its audio would lose the gap; the mux
puts it back with `-itsoffset` (30 of those 397 files have one, the longest
120 ms). mkvmerge's statistics tags (`BPS`, `NUMBER_OF_BYTES`,
`NUMBER_OF_FRAMES`, `DURATION`) are deleted from every re-encoded track: on an
Opus track they described the DTS-HD MA track it replaced, and Jellyfin showed
its 3.9 Mb/s. Copied tracks keep theirs.

**The sound in step with the picture.** The mux opens the source twice: once
for the audio, chapters and tags, and again for the subtitles and attachments.
ffmpeg 8 reads ahead only the input a track of the output still waits on. With
the subtitles read beside the audio, a quiet stretch in the subtitles had it read
the source alone, the audio piling up while the encode's video stood still, and
after 10 s (`max_interleave_delta`) the muxer wrote the audio without it, ahead
of its picture by as long as the subtitles stayed quiet, minutes at a time in a
video with sparse subtitles; an attachment, which never sends a packet, waits all
video long, and `regrain`'s remux, with the scene list among the attachments, put
the whole video's sound before its picture. Every packet was there, but a player
that seeks lands on a picture whose sound it has already passed, and plays it
silent until it catches up. Read from an input of their own, the sparse tracks
are the ones ffmpeg reads ahead for, and the audio and video keep step (at most
0.0 s apart). `regrain` does the same.

**Checking a finished file.** `autotranscode check` reads each file's packets
through once. It measures how far the sound runs ahead of the picture, and with
`--fix` writes a file over 2 s ahead again from three openings of itself,
checking that every track's packets are the same before it replaces it. The
same pass finds holes, a second of sound or two of picture with no packets, a
track with no packets at all, and a sound track or the picture that ends well
before the rest: damage no remux puts right. A source can have it too, a gap in
its sound or a track that ends early, so the source is read through as well
when something turns up, and only what the source has not got counts: in the
same track (sound tracks counted in order, as the mux carries them), and no
smaller there. `run` checks each new encode before it is
kept, and leaves the source in place, though `output.replace_source` is on, when
the encode has damage of its own. `check --fix` and `regrain` hold the video with
a lock on the file itself (`flock`) from their first look until the new file is
in its place, so neither writes over the other's.

### Interlaced sources

Combing encoded into AV1 stays: players deinterlace MPEG-2 and H.264 flagged
interlaced, but this pipeline's AV1 is progressive. So `encode.deinterlace`
puts bwdif first in the filter chain, ahead of tonemap and denoise, which need
the fields as shot. It runs `mode=send_frame`, one frame per frame, because
chunks, keyframe lists, grain windows and `verify` all count frames; field
doubling would break each of them.

Every frame is deinterlaced (`deint=all`), and the field order is set rather
than read from frame flags, which lie and may not survive Av1an's VapourSynth
pipe. capture.avi is flagged progressive, and idet counted 39,019 of its frames
bottom field first, 25,128 top field first and 33,600 progressive; told nothing,
bwdif assumes top field first. So `auto` takes ffprobe's `field_order` (`tt` and
`bt` top first, `bb` and `tb` bottom), and `tff` / `bff` force it. On 3,000
frames of capture.avi idet found 2,229 combed before bwdif and fewer than 60
after, with either order — only motion seen by eye tells which is right — and
bwdif ran at 110 fps at 720x480, far above the encoder.

Everything that compares the encode with its source deinterlaces the source the
same way: the size estimate, the grain probe and excerpts, calibration (combing
would be asked of the grain), `verify` and `sample`. The setting stays out of
the settings digest while it is off, so its arrival kept every estimate. Of 523
videos in a test library, the 86 flagged interlaced were all DVD `.VOB`s, which
`library.extensions` leaves out.

### Dolby Vision

A Dolby Vision title is an ordinary HEVC (or AV1) video plus an RPU of per-shot
metadata. The RPU cannot be kept: Av1an's chunks do not carry it, and it would
not survive the re-encode anyway. For every profile but 5 the base layer is a
complete picture on its own, and that is what is encoded — the trade Jellyfin
makes when it transcodes these files. The classification follows Jellyfin's
(`MediaStream.GetVideoColorRange`), including its sanity check: a file claiming
HDR10 compatibility while tagged otherwise is out of spec, so the colour tags
are believed.

Profile 5 has no such base layer (it is IPT-PQ-C2) and decodes to skewed colour
without the RPU. `tonemapx` reads the RPU but writes only BT.709, so profile 5
is converted to SDR.

## Quality scales with resolution

CRF is a quality target per *coded pixel*, and at 576p each pixel is magnified
several times more than at 2160p. One CRF across a mixed library leaves the
small files looking worst — the usual reason people conclude AV1 is weak at low
resolution.

So `encode.crf` is the value for a 4K source and the most any source gets;
smaller sources get less, along a curve over width:

```
crf = clamp(24 + 3.5 * log2(width / 720), 23, 30)     at crf 30, in 0.25 steps
```

Its points were found by eye. 4K blocked in fog above 30. 1080p was blocky in a
dark scene at 32 and held at 30; 29 is margin. 720p at 27 and SD at 24 looked
like their sources, though nothing higher was tried there. Those three lie on a
log line, 3.4 to 3.6 CRF per doubling of width; 4K sits below it, which is what
the cap is for. The curve reaches 30 at about 2360 wide, so 1440p gets 30 too.
`crf_per_doubling`, `crf_drop_at_720` and `crf_max_drop` are relative to
`encode.crf`, so `--crf` still moves everything; set the first two to 0 for one
CRF everywhere.

The curve and the bands below go by **width**: a scope film is cropped to its
picture, so a 4K print can be 3840x1600, which by height would count as 1080p
and be under-encoded. A picture narrower than 16:9 goes by its height (1440x1080
counts as 1920 wide, 960x720 as 1280). Non-square pixels count at their shown
width: HDV's 1440x1080 is 1920, a DVD 1024 (576 lines) or 853 (480).

Other settings change by band, because what fixed blocking at one resolution
lost at another:

| source | CRF | variance boost | dark bias | ac-bias | temporal filter |
|---|---|---|---|---|---|
| 4K | 30 | 2 | off | 1 | 1 (weak) |
| 1080p | 29 | off | 50 | 1 | 1 (weak) |
| 720p | 27 | off | off | off | default |
| 576p and below | 23-25.75 | off | off | off | default |

Each takes one number for every source, or a table keyed by the lowest width of
each band: 3000 for 4K, 1700 for 1080p, 1100 for 720p, 0 below.

- **Variance boost** spends more bits on flat areas. When SVT-AV1 discards grain
  (see [Why film grain gets special treatment](#why-film-grain-gets-special-treatment)),
  smooth gradients — fog, skies, dark walls — collapse into flat blocks one
  10-bit code value apart. No CRF fixed that in a grainy 4K HDR film, and
  synthesised grain is too faint to hide steps that size. Variance boost at
  strength 2, with its PQ curve for HDR10, did: at CRF 30, 1.4x the bits of
  plain CRF 22, still an 85% saving. Below 4K it lost at every resolution
  tested: the same size bought a worse picture.
- **Dark bias** (`encode.luminance_qp_bias`, SVT-AV1's `--luminance-qp-bias`)
  lowers the QP of dark frames. A grainy 1080p film smeared its shadows into
  blocks in a dark scene at CRF 32, and neither more bits nor variance boost
  fixed it; bias 100 at CRF 37 did, for 1.32x the size. The bias works on whole
  frames, so a dim video pays for it on most of them. With synthesised grain
  drawn over the encode at CRF 29, the two darkest 30-second stretches of eleven
  1080p films (x264 encodes and Blu-ray remuxes, 1963 black and white to 2021
  digital) settled it at 50:

  | bias | size vs 100, median (range) | blocking |
  |---|---|---|
  | 100 | 100% | none |
  | 50 | 85% (76-93%) | none |
  | 35 | 73-89% (three scenes) | one of the three |
  | 0 | 56% (36-78%) | three films |

  The three at 0: the original red wall, a blue-black shadow (visible brightened
  3x), and a fast dark scene with a faint 64-pixel grid even unbrightened. 50
  looked like 100 in all three. The saving is largest on grainy and dim films,
  where the bias cost most.
- **ac-bias and a weak temporal filter** (`encode.ac_bias`, `encode.tf_strength`)
  finished what variance boost started on the 4K film's fog, which it had left
  blotched: SVT-AV1's temporal filter averages neighbouring frames' grain into
  patches tens of pixels across, and ac-bias keeps the encoder from flattening
  what remains. Strength 1 with ac-bias 1 cleared it where CRF 26 and stronger
  variance boost did not; turning the filter off scored higher but looked worse
  in motion. The film came out 1.17x the size (82.5% saving instead of 85%),
  better in 148 of 159 three-second windows and never worse by more than
  0.2 dB. At 1080p the default filter wiped rain out of a second film; strength
  1 and ac-bias 1 brought it back. `tf_strength = -1` leaves the encoder's
  default.

Each row was tuned on one film, so it is only as good as that film was typical;
`autotranscode sample` exists to check it against the rest of a library.

## Why PSNR is not trusted

A 4K HDR encode at CRF 32 scored 50.8 dB luma PSNR — "visually lossless" by the
usual reading — and was visibly blocky in flat areas, with its grain gone. Two
things fooled PSNR:

- **Grain swamps the error.** An encoder that strips grain leaves an error the
  size of the grain at every pixel. The block steps and banding left behind are
  one or two 10-bit code values tall: invisible in that sum, obvious across a
  flat sky. XPSNR, which weights flat regions up, fares no better: it reads the
  source's grain as texture and forgives errors there.
- **ffmpeg pairs frames by timestamp**, and Matroska rounds timestamps to the
  millisecond. Two muxers can round the same frame to 41 and 42 ms, and a frame
  one millisecond late is compared with its predecessor: frames scored at 10 dB
  that match at 43.7 once paired by index.

So `verify` pairs frames by index, and measures:

- **Low-pass PSNR**, the structural measure: both files blurred (Gaussian,
  σ 2), which removes 1-2 pixel grain and keeps anything 8 px and up, then PSNR
  at 10-bit. What remains is blocking, banding and lost detail. CRF 32 → 27 → 22
  moved its 5th percentile 51.2 → 52.4 → 53.6 dB, in step with what the eye saw.
- **Grain retained**: what a 3x3 median removes from the encode, as a fraction
  of what it removes from the source, with synthesised grain on. A median keeps
  step edges, so block edges do not count as grain. It has a floor: the median
  also removes fine edges and text, so an encode with no grain left reads well
  above zero (38% on the test film, at every CRF from 32 to 22).
- **XPSNR**, for reference only. It is 8-bit because ffmpeg's `xpsnr` is broken
  at high bit depth (a 10-bit file against itself scores 9.98 dB, in ffmpeg 7.1
  and jellyfin-ffmpeg 8.1 alike).

Both PSNRs decode with synthesised grain off, so they score the encode
underneath: random grain never matches the source pixel for pixel, and would
penalise the very fix for lost grain.

### Checking quality

```bash
autotranscode verify SOURCE ENCODED --snapshots ./snaps
autotranscode sample /media/videos -n 3 --minutes 4 --out ./samples
```

`verify` reports low-pass PSNR (watch its 5th percentile), grain retained (read
it as "floor, around 40% = none; ~100% = like the source") and snapshots of the
worst frames. `sample` draws `n` files per resolution band, skips openings and
end credits, encodes a few minutes of each with the live config, and writes a
`report.md` with bitrates, savings, scores and snapshots. Run again with the same
`--out`, it finishes the same draw; without it, every run draws anew.
`estimate`'s ranking is good for ordering a library, its numbers rough; files it
predicts will miss the minimum saving are skipped without encoding.

**Why `verify` decodes each file three times.** Its four passes (XPSNR,
low-pass PSNR, grain in the source, grain in the encode) each decode what they
measure. One graph splitting the source three ways and the encode two, with the
encode's grain in a second pass, gave the same scores on every frame of three
pairs, but saved little, since the filters, not decoding, set the pace:

| pair | four passes | two passes | peak memory |
|---|---|---|---|
| 1080p H.264 on `h264_rkmpp`, 1,645 frames | 297 s | 281 s | 216 → 294 MiB |
| 1080p HEVC HDR, 533 frames | 133 s | 114 s | 320 → 412 MiB |
| 4K HEVC HDR, 409 frames | 281 s | 251 s | 802 → 1,115 MiB |

Folding in the fourth pass too hung on jellyfin-ffmpeg 8.1.3-2 with the source
on `h264_rkmpp` (every measurement stopped near frame 200; two hours on 77 s of
CPU). A 5-14% saving was not worth an unexplained hang and up to two-fifths more
memory, so the passes stay separate.

On the RK3588 the kernel kept the blur and PSNR threads on the A55s; pinned to
the A76s with a thread each, 3,000 SD frames took 52 s instead of 144 s, of which
hardware decoding contributed about 8%. Only cores with less than half the
fastest one's capacity are left out: an A55 has about 0.4 of an A76, but the
258V's E-cores two-thirds of its P-cores, so there `verify` runs on all eight.

## Why film grain gets special treatment

Grain is close to random, so close to incompressible. At any bitrate worth
having SVT-AV1 discards it: on a grainy 4K film, CRF 32, 27 and 22 all left none
of the source's grain, at 1x, 1.4x and 1.9x the bits. What it was dithering is
fixed by variance boost (see
[Quality scales with resolution](#quality-scales-with-resolution)); the grain
itself can be put back. AV1 can carry a compact description of grain in the
frame headers and re-synthesise it at playback, so it costs almost nothing
(under 1% of the test film's size). The work is in describing grain that looks
like the source's, which took four attempts:

1. **`grav1synth diff`** against a denoised copy. Its AR filters had a DC gain
   of 0.9 to 1.95, whatever the denoiser, so the grain template filled with
   blobs that recurred block after block: a quilted texture. Still available as
   `grain.estimator = "grav1synth"`.
2. **SVT-AV1's estimator in the encode** (`--film-grain`). It looked right but
   doubled the encode time.
3. **SVT-AV1's estimator on a few seconds of samples**, applied afterwards: the
   samples' per-frame parameters read back by ffmpeg, the most typical frame's
   (the medoid) made the table, written into the finished stream by grav1synth.
   Minutes per video, but the wrong texture. Still available as
   `grain.estimator = "svt"`, and the fallback when the source's frames cannot
   be matched to the encode's.
4. **SvtFgEssential over the whole video** (1.1.0, from
   [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential)
   v4.3.1-fgs_hotfix), an entry per frame, calibrated scene by scene and drawn
   with a texture of autotranscode's own. The default: see
   [The whole-video estimate](#the-whole-video-estimate) and
   [Grain texture](#grain-texture).

Two constraints shaped the implementation:

1. **Av1an chunks the video, and each chunk restarts at timestamp zero**, so a
   table with real timestamps handed to the encoder would land on the wrong
   frames. Grain is applied *after* encoding, to the finished stream, with
   `grav1synth apply`.
2. **`--fgs-table` is reachable only through SvtAv1EncApp**, not through
   `ffmpeg -svtav1-params`, so nothing built on `ffmpeg -c:v libsvtav1` can load
   a grain table at all.

**Denoising before the encode.** When the grain probe
([the old grain detector](#the-old-grain-detector)) scores a video below
`grain.threshold_db` (44 dB), it is denoised before encoding, at a strength
picked from that score. That saves the bits the encoder would spend on grain,
and costs detail it would have kept. Excerpts, each encoded both ways with the
production settings (video stream sizes; low-pass PSNR as `verify` measures it):

| excerpt | denoiser (hqdn3d) | denoised size, % of plain | low-pass PSNR, plain → denoised |
|---|---|---|---|
| Night of the Living Dead, 1080p Blu-ray | 0.9:0.7:4:4 | 76% | 52.7 → 50.9 dB |
| Charade, 4K disc | 1.4:1.0:6:6 | 75% | 49.6 → 47.0 dB |
| John F. Kennedy at Rice, 720p ProRes | 0.9:0.7:4:4 | 87% | 49.7 → 49.2 dB |
| a 4096x3072 film scan | 0.9:0.7:4:4 | 92% | |
| a 2048x1536 film scan | 1.4:1.0:6:6 | 95% | |
| Apollo 11, 720p MPEG-2 | 0.9:0.7:4:4 | 97% | 45.7 → 45.9 dB |
| a 4K HDR film (the first test) | | 101% | −1.3 dB |

The excerpts that shrank most lost the most. On the 4K HDR film the encoder had
already discarded the grain, and denoising saved nothing. But a source a plain
encode cannot shrink enough may pass the size checks only this way: Charade's
excerpt is 5% smaller encoded plainly, 29% denoised.

What settled the threshold was the darkest two 30-second stretches of eleven
1080p films at dark bias 50, with and without the denoise (sizes as a percentage
of bias 100's, probe score over the whole film):

| film | probe | plain | denoised | seen |
|---|---|---|---|---|
| Film J | 40.2 dB | 85% | 81% | nothing |
| Film K | 40.5 dB | 76% | 60% | nothing |
| Film B | 41.2 dB | 85% | 72% | nothing |
| Film L, remux | 41.5 dB | 80% | 71% | nothing |
| Film A | 41.5 dB | 85% | 80% | nothing |
| Film M | 43.2 dB | 80% | 61% | nothing |
| Film N | 43.3 dB | 89% | 89% | nothing |
| Film O, remux | 43.4 dB | 85% | 80% | nothing |
| Film P | 44.3 dB | 87% | 76% | nothing |
| Film Q, remux | 44.7 dB | 92% | 92% | blocks |
| Film R (digital), remux | 46.3 dB | 93% | 91% | detail lost |

Compared frame by frame where denoised and plain differed most, the eight below
44 dB lost nothing to the eye: shadows a little smoother, near-black a quarter
of a code value off. Above it the denoise did harm: a fast dark scene in Film Q
came out in a grid of blocks the grain had hidden, and the digital film lost
fine detail (low-pass 57.1 → 55.3 dB) for almost no saving. The threshold, a
guess from synthetic patterns, falls in the right place, but the scale is
narrow: Film P, just above it, would have come out an eighth smaller.

**Reading the grain figures.** Below, grain is measured per plane: luma (Y,
brightness) and the two chroma planes (Cb and Cr, the blue and red colour
differences). Strength is a standard deviation (σ, or rms) in 10-bit code
values. The yardstick is the grain the encode *lost*: the source minus the
encode with its grain off, in flat areas, where grain is not mixed up with
picture. The aim is to put back exactly that in every plane, so the targets are:

- **Grain added against grain lost** (104%, x1.02): 100%, or x1.00. For luma
  that holds at every brightness, since the curve is corrected band by band. For
  chroma it holds per scene and plane, with no correction by brightness, and a
  chroma plane that lost less than 0.5 gets no grain at all.
- **Error and spread** (0.071, 0.128): 0. Each is the rms of the natural log of
  added over lost: the error over scenes and brightness bands, the spread over
  scenes or frames. 0.1 means about 10% too much or too little, typically.
- **A calibration factor** (x0.74, x1.23): what the estimate's strength had to be
  multiplied by to reach 100%. Calibration applies it whatever it is, so the
  factor does not show an error in the result. It shows how far off the estimate
  was: x1 would mean the estimate needed no calibration.
- **Lag-1 correlation** (+0.33): how alike neighbouring grain pixels are, which
  is what makes grain look fine or coarse. 0 is pixel noise; film grain measured
  here runs from about 0.3 to 0.6. The target is the source's own value.
- **σ by brightness, dark to bright**: the source's own shape. Film grain is
  strongest in the midtones and weaker in shadows and highlights.

### How the grain is made

In brief, before the detail below:

![How the grain is made: split the video into scenes; for each scene encode, estimate, measure, draw and correct; then write the grain, for the player to draw](docs/grain-pipeline.svg)

| Step | Why it is there |
|---|---|
| **1. Split** | Grain changes from shot to shot: another light, another camera. Each scene gets grain of its own, and a cut never mixes two. It also lets scenes be encoded and estimated in parallel. |
| **2. Encode** | Grain is random, so it hardly compresses: keeping it would take most of the file. Grainy videos are also smoothed a little first, which saves more. |
| **3. Estimate** | Film grain is stronger at some brightnesses than at others, so it is estimated all the way through each scene, not once from a sample. The scene's frames then share one curve of strength by brightness: the estimate can swing from moment to moment where the source is starved of bits, and the grain would flicker. |
| **4. Measure** | The estimate sees only the source. Comparing the source with the encode, in flat areas where grain is not mistaken for detail, shows how much is really missing and how soft it was. An encode that lost no grain gets none. |
| **5. Draw** | Players build a frame's grain from one small pattern, and a poor pattern shows as swirls or a grid. autotranscode uses the kind of AV1 grain that repeats least, and gives every frame a new pattern from the best 256 of the 65,536 that AV1 has. |
| **6. Correct** | Even a good estimate is off, and differently in every scene. The drawn grain is measured the same way as the lost grain, and its strength is corrected: at each brightness for the picture's light and dark, and as a whole for its colour. |
| **7. Write** | The grain is a few numbers in each frame's header, so it adds very little to the file. The picture is not touched, so `regrain` can give a finished video better grain later, in a fraction of the encode's time. |

### The whole-video estimate

With the default `grain.estimator = "svtfg"`, grain is made after the encode, on
the finished AV1 stream (`pipeline.film_grain`). Nothing is ever re-encoded: AV1
grain is parameters in the frame headers.

1. **Scene starts**, from Av1an's scene list. SvtFgEssential starts its analysis
   afresh at each, and calibration goes scene by scene. (`regrain` reads the
   list kept in the encode, or finds it again; see [Regrain](#regrain).)
2. **Estimate** (`essential.frames_table`). The video is cut at scene starts
   into parts of whole scenes. For each part, ffmpeg decodes the source from a
   seek 3 s before its first frame, keeps the timestamps (`-copyts`), selects
   from that frame's time on, and pipes Y4M (8-bit 4:2:0 as it is, anything else
   as 10-bit 4:2:0) into
   `SvtFgEssential --strength -1 --seed -1 --keyint 0 --keyframes @cuts`, which
   writes a table entry for every frame. Several parts run at once, on a
   hardware decoder where that gives software's frames exactly.
3. **First write** (`grain.retime`, `grain.apply_table`). The table is retimed
   by the encoded stream's packets and written in by `grav1synth apply`.
4. **Calibrate** (`scenegrain.measure`, `scenegrain.calibrate`). Windows of up
   to 4 frames just after keyframes of the encode, one in every scene before any
   scene gets a second, up to `grain.calibration_frames`. Each window is decoded
   three ways: the source (found by timestamp), the encode with grain off (the
   decoder hands the grain parameters over as side data instead) and the encode
   with grain. Per plane, the factor makes the grain added (with − without)
   match the grain the encode lost (source − without), measured in flat areas
   for lag-1 texture (see "Strength" under [Grain texture](#grain-texture)), or
   with `grain.texture = "estimate"` as what a 3x3 median removes, the factor
   then √((source − without) / (with − without)) (`grain.strength_factor`). Each
   scene's factors are its own, pulled towards the video's the fewer frames they
   rest on. There is no ceiling: a cap at x2 once shipped grain weaker than
   measured without a word. Instead a video factor outside x0.5-x2 is logged as
   a warning, since the estimate was then off by more than strength, and so are
   frames whose scaling would pass 255, the most AV1 can store.
5. **Final write.** Every frame's entry is scaled by its scene's factors,
   retimed and written into the encode again: the stream that is muxed. The
   scene list, the grain method and the factors go into the file as an
   attachment.

If the source's frames cannot be matched to the encode's one for one, the video
falls back to the `"svt"` estimate from samples, calibrated as one.

**Why SvtFgEssential.** On Film B (35 mm, 1080p), ten 3-second windows were
encoded with the production settings and both tables applied to the same
encode, measured on the flattest 40% of 16-pixel blocks against what the encode
lost there (10-bit units). The better table needs factors closer to x1, and has
correlations and a brightness profile closer to the source's row:

| | factor calibration wanted, Y / Cb / Cr | luma lag-1 correlation, horizontal / vertical | luma σ by brightness, dark to bright (calibrated) |
|---|---|---|---|
| the source's grain | | +0.33 / +0.33 | 7.3, 9.9, 12.5, 12.3, 4.3 |
| SVT-AV1 on samples | 2.26 / 1.17 / 0.88 | -0.08 / -0.04 | 6.2, 6.6, 6.6, 6.6, 6.6 |
| SvtFgEssential | 0.74 / 1.01 / 1.04 | +0.36 / +0.38 | 5.7, 8.9, 13.8, 13.3, 5.3 |

SVT's AR filter had negative coefficients next to each pixel, so its grain was
finer than film's, and calibration scales strength, not texture. Its strength
was flat across brightness, where film grain peaks in the midtones, and 2.3
times too weak. By eye it was an even digital speckle; SvtFgEssential's had the
source's coarser clumps.

SvtFgEssential (`--strength -1`) estimates grain from each frame's difference to
a motion-compensated neighbour on flat blocks, fits it per brightness band, and
shrinks the quantised AR filter until it shows no resonance or repeating
pattern. It re-estimates every 11 frames, blending with what came before, and
starts afresh at every keyframe it is given. Only this tool is taken from
Essential: as an encoder it changes many defaults the settings here were judged
with.

**What calibration adds.** The estimator gets right what no rescaling could, the
brightness profile; its strength came out differently on every film and from
scene to scene. Factors calibration applied to SvtFgEssential 1.0.0's tables,
the films encoded as a run encodes them. Each is how far the estimate was from
the grain lost in that plane (x1 = spot on), not an error left in the result:

| film | source | luma | Cb | Cr | luma, 10th–90th percentile of scenes |
|---|---|---|---|---|---|
| Film B (10 windows) | 1080p | x0.74 | x1.01 | x1.04 | x0.59–x1.5 (range of windows) |
| Film C | 1080p Blu-ray remux | x0.87 | x0.63 | x1.23 | x0.80–x1.08 |
| Film D | 1080p HDR10 | x1.06 | x1.03 | x0.96 | x0.98–x1.14 |
| Film A | 1080p | x1.19 | | | x1.06–x1.24 |
| Film E (archive footage) | 1080p | x1.19 | x1.28 | x1.37 | x1.10–x1.78 |
| Film F | 720p | x1.23 | x1.52 | x1.53 | x1.14–x1.40 |

The encode keeps some fine texture of its own, which calibration subtracts, but
that can only lower what the table needs, and four of the six wanted more luma.
So the estimator says what the grain looks like, and the source, measured
against the result, says how much of it to put back.

**On a whole film.** On Film A (1080p, 157,013 frames, 341 scenes), measured
the same way in 20 windows, SvtFgEssential 1.0.0 calibrated per scene matched the
source's grain in strength (luma σ 6.25 against 6.26), texture (lag-1 +0.41 /
+0.49 against +0.41 / +0.48) and brightness profile, and each window came within
x0.84 to x1.28 of the source's; the `"svt"` estimate's one table had lag-1 of
+0.04 and ranged from x0.79 to x3.43. The one window outside that range was the
end credits, almost without texture (σ 1.6): x0.29, where the old grain was
x2.53.

**Parts.** SvtFgEssential keeps nothing across a keyframe it is given, so parts
of whole scenes join into what one pass gives: against one pass over 720 frames
with the same cuts, scaling differed by 0.2% on average (luma 0.01%), in the few
frames after each cut where one pass still carries the scene before. Whatever
frame a seek lands on, selecting by timestamp makes the part's frames exactly
the encode's. Each part takes half of what is left divided by the processes,
down to 600 frames, longest first, so no process idles at the end and a long
take that cannot be split starts early. Finished parts are kept, so a stop loses
only those in flight.

**Timing the table.** grav1synth gives each frame the first segment with
start <= t <= end, t being the packet's timestamp in milliseconds times 10,000.
SvtFgEssential times entry n at n x 417083 at 23.976 fps, but Matroska rounds to
the millisecond: frame 3 at 125.125 ms is stored as 125, before 1,251,250, so it
took frame 2's entry, as did about half the frames. So the table is retimed by
the packets of the stream it goes into, which also covers variable frame rates
and video that starts after the audio. The `"estimate"` texture merges each run
of equal frames into one segment (Film A: 63 MB per frame, 6 MB retimed); lag-1
texture chooses every frame's seed, so it keeps a segment per frame
(`retime(..., exact_seeds=True)`), which the patched grav1synth reads without
searching from the start each time (see
[Why grav1synth is patched](#why-grav1synth-is-patched)).

**Calibration's windows.** One factor per video left scenes far apart (Film B's
windows wanted x0.59 to x1.5), hence one per scene. Measuring every frame would
cost more than the estimate, so calibration reads windows just after keyframes,
which Av1an puts at every chunk start, so a seek into the encode decodes nothing
extra; the keyframe itself is left out, since an intra frame keeps more texture.
`grain.calibration_frames` is 4,000 at 1080p, fewer in proportion above. A
scene's factor is pulled towards the video's, in the log domain, by two windows'
worth of frames; a scene without a window takes the video's.

A short excerpt can have too few keyframes: Apollo 11's 87 seconds had 9, so it
was calibrated on 36 frames, and its grain came out 38% strong (JFK's, on 28
frames, 17% weak). So when keyframes cannot fill the budget, each window runs to
the next keyframe, measuring every k-th frame with k set to fill it. That is
most of Av1an's 1080p encodes (filling takes about a thousand keyframes), and
takes about three times as long, decoding most of the video. Longer windows just
after each keyframe (up to 16 frames) were tried instead: on Film A they cut
calibration from 14 minutes to 5.6, but on 699 held-out windows each scene's
grain spread twice as far from the source's (0.247 against 0.128, rms of the
log). Frames just after a scene cut do not stand for the rest of the scene.

### Grain texture

With `grain.texture = "lag1"`, the default, SvtFgEssential's scaling curves —
how strong the grain is at each brightness — are kept as a start, and
everything else is chosen afresh: texture, seeds and strength, which also
corrects luma's curve (`scenegrain.apply_lag1`, `texture.py`).
`grain.texture = "estimate"` keeps SvtFgEssential's coefficients and seeds, and
calibration on the 3x3 median.

**What was wrong.** SvtFgEssential fits AR coefficients of lag 3: each grain
pixel a weighted sum of 24 neighbours above and to its left, plus noise. On fine
grain they come out large and of alternating sign. On a minute of Charade a
typical frame's luma coefficients summed to 5.5 in absolute value (left 1.02,
above 0.83, upper-left -0.80), and the filter amplified a horizontal wavelength
of 5.8 pixels about sixty-fold: a woven swirl. Night of the Living Dead's summed
to 2.6, milder but alike. The grain it was fitted to is simpler: in flat areas
the source's grain correlates about 0.5 with the next pixel and hardly at all
beyond:

| | next pixel | two pixels | three |
|---|---|---|---|
| Charade, the source's grain | 0.57 | 0.03 | -0.06 |
| Charade, SvtFgEssential's grain | 0.59 | 0.04 | -0.15 |
| NOTLD Blu-ray, the source's grain | 0.48 | 0.04 | -0.12 |

That is noise softened by about a 2x2 blur, which an AR filter can match only by
matching the near correlations and ringing beyond them.

**Why ringing shows.** AV1 fills one 82x73 template per frame from the seed and
the AR filter, and cuts every 32x32 block of the picture from it, at offsets of
0 to 30 pixels in steps of two. Every block is a window on the same 64x64 patch,
so whatever shape the filter draws there repeats across the frame. As the
strongest autocorrelation more than 6 pixels away, the source's grain scored
0.024; SvtFgEssential's 0.055 to 0.126, by seed. Its `--seed -1` picks seeds
against repeating patterns, but they never reach the picture: grav1synth adds
10956 to a segment's seed for every frame it writes it to.

**What was tried**, drawn by dav1d on flat grey and by the generator in
`av1grain.py` (dav1d's output at correlation 0.999):

- lag 3 fitted over 8 pixels, kept from resonance: no swirl, but small arcs
  where strong template values spread through the filter's one-sided tails;
- the same with the tails penalised, and lag 2: fewer arcs, still visible;
- lag 1: the most random-looking, a little crisper than the source's grain;
- no correlation: pixel noise, far too fine.

A causal AR filter spreads each value down and to the right, and the longer
those tails, the more a strong value draws a shape the template repeats. Lag 1
has the shortest. Its shape is `texture.balanced`: left and up weighted alike,
upper-left negative so that both diagonals correlate alike (plain left-and-up
leans along one, 0.20 against 0.11). Its strength follows the source's measured
neighbour correlation, up to `texture.SOFTEST`, 0.45: softer, the template shows
again (at 0.59 blotches repeat plainly), so grain of 0.5 is drawn a little
crisper than it is. Chroma gets lag 1 from its own correlation, drawn
independently of luma.

**Seeds.** Even lag-1 grain repeats with a bad seed: one strong clump becomes a
grid of arrowheads. For each of ten softness levels `scripts/grain_seeds.py`
scores all 65,536 seeds, first by the template's strongest band-pass response at
about 2, 4 and 8 pixels (z-scores, the worst size counting), then the best 2,048
by the far-off autocorrelation of a 512x512 frame of their noise. The best 256
of each level, the top 0.4%, are `grain_seeds.json`. A pixel-level score let
rings through, and keeping 256 of 3,000 let rows of dashes through. A seed's
score barely moves with softness (rank correlation 0.99 half a step apart), so
ten levels are plenty. Chroma's seeds follow from luma's, unscored.

Each scene draws its level's pool in its own shuffled order, reshuffled every
pass, so consecutive scenes do not replay one sequence and a shot longer than
256 frames does not loop. A pool of 1,024 showed its bottom (rank 1,001 drew rows
of diagonal strokes). The order is keyed by the scene's first frame, so a resumed
run or `regrain` draws the same, and no frame repeats the seed before it. The
pool still draws chance shapes — in Charade, a rank-32 seed shows faint diagonal
lines yet scores average or better on every measure tried since — but a new seed
every frame keeps any shape to a single frame.

**One curve per scene.** SvtFgEssential estimates anew every 11 frames, and
where a source is starved of bits that can swing within a shot: in a dark shot
of Film B, where the source's encode drops to a fifth of its bits per frame, its
luma scaling went from 130 to 12, then 25, with no change of light, and the
grain drawn went from 1.3 (10-bit rms) to 2.5-3 against a steady 3.3 lost. So
each scene's frames share one set of curves, the median of its frames' curves at
every brightness (`texture.steady`); the curve still follows brightness, so a
lamp lit in the frame gets its own grain. A running median over a second either
way kept short dips and moved real steps early. On 108 seconds of Film B (2,593
frames, six scenes) the grain drawn now differs from what was lost by 0.096 on
average (log ratio, frame by frame) instead of 0.127, and by more than x1.5 in 23
frames instead of 89; no scene came out worse. Where Av1an misses a cut, two
shots share a curve.

Frames the estimate gives no grain keep none when they run for 48 frames or more
(two seconds at 24 frames/s: titles on black, say); a shorter run inside a scene
gets the scene's. A first version gave a scene no grain when most of its frames
had none, which took it from 35 seconds of an opening that began on titles.

**Strength.** A 3x3 median removes 38% of NOTLD's own grain, 28% of
SvtFgEssential's and 63% of lag 1's, so lag 1 is matched on total grain, in flat
areas: in each window the flattest quarter of 32x32 blocks (by the spread of the
encode without grain), away from near black and white where grain clips. What
the encode lost there (source minus encode without grain) is matched by what the
synthetic grain adds (with minus without), each block's mean and gradient taken
out. Against that ground truth, the factor each whole-frame filter asked for. A
filter that could stand in for the flat areas would ask for the same factor as
the first column:

| | flat areas | 3x3 median | minus a Gaussian blur, σ 1 | σ 2 | σ 3 |
|---|---|---|---|---|---|
| NOTLD, SvtFgEssential's grain | 0.96 | 0.96 | 0.90 | 0.82 | 0.78 |
| NOTLD, lag 1 | 0.94 | 0.63 | 0.68 | 0.74 | 0.74 |
| Charade, SvtFgEssential's grain | 1.10 | 0.96 | 0.96 | 0.98 | 1.01 |
| Charade, lag 1 | 1.15 | 0.65 | 0.76 | 0.93 | 0.99 |

No whole-frame filter gets lag 1 right, so calibration reads pixels: each window
is decoded as two pictures side by side into numpy. The first pass (source,
encode without grain) gives the texture and the strength wanted; the table is
made lag 1 and written; the second pass (without and with grain) gives the
strength added. A factor beyond AV1's 8-bit scaling points lowers
`scaling_shift` instead. The measured and drawn correlations go into the file's
notes with the factors.

**Strength by brightness.** The same flat blocks are also summed by their mean
in the encode, in 64 bins over the 10-bit range (`texture.Sums.shape`,
`texture.bent`). With the scene's factor taken out, lost over added in each bin
bends luma's curve there, first for the whole video, then for each scene around
the video's shape. A bin shares its neighbours' blocks (a Gaussian of 16 levels)
and carries 64 blocks' worth of "leave it as it is", and no bin moves more than
three times up or down. The bent curve is scaled to add what was lost over all,
and thinned to AV1's 14 points. Chroma keeps one factor per scene and plane:
bending it helped some excerpts and hurt others.

Before this (0.4.6), the totals were right but not the strength at each
brightness: JFK's flat areas just above black had twice the grain they lost.
Over the four public-domain excerpts, every 48th frame of the finished files,
luma grain put back against luma grain lost (target 100%):

| excerpt, luma band | share of flat blocks | 0.4.6: a factor per scene | 0.4.7: curve corrected | 0.4.8: one curve per scene |
|---|---|---|---|---|
| JFK, 64-95 | 44% | 206% | 104% | 109% |
| JFK, 96-127 | 52% | 88% | 95% | 96% |
| JFK, 128-159 | 4% | 80% | 95% | 96% |
| Charade, 64-127 | 79% | 103% | 106% | 106% |
| Charade, 128-191 | 18% | 107% | 105% | 106% |
| Charade, 192-255 | 2% | 119% | 113% | 110% |
| Night of the Living Dead, 64-127 | 31% | 110% | 98% | 98% |

The error below is the rms, over scenes and bands of 64 luma levels weighted by
their flat blocks, of the log of grain added over grain lost, measured on frames
calibration did not read (target 0). Ten excerpts of 449 to 1,200 frames from
ten videos, nine 1080p and one 4K HDR10:

| | mean error | the 4K HDR10 excerpt |
|---|---|---|
| SvtFgEssential 1.0.0, a factor per scene | 0.114 | 0.419 |
| SvtFgEssential 1.1.0, a factor per scene | 0.105 | 0.339 |
| SvtFgEssential 1.1.0, and the curve corrected | 0.071 | 0.106 |
| the same, with one curve per scene (0.4.8) | 0.067 | 0.118 |

And two whole films, 87 and 109 minutes in 1080p, regrained and measured on 699
windows. The spread is the rms over scenes of the log of a scene's luma grain
added over lost, taken as a whole. The targets are 0 for the error and the
spread, and x1.00 for added against lost:

| film | version | mean error | added against lost, luma 64-127 | added against lost, luma 192-255 | spread across scenes |
|---|---|---|---|---|---|
| black and white | 0.4.6: a factor per scene | 0.557 | x1.61 | x0.83 | 0.187 |
| black and white | 0.4.7: curve corrected | 0.237 | x1.07 | x0.98 | 0.085 |
| black and white | 0.4.8: one curve per scene | 0.256 | x1.12 | x0.96 | 0.086 |
| colour | 0.4.6: a factor per scene | 0.175 | x1.04 | x0.94 | 0.266 |
| colour | 0.4.7: curve corrected | 0.085 | x1.02 | x1.01 | 0.131 |
| colour | 0.4.8: one curve per scene | 0.097 | x1.02 | x0.99 | 0.128 |

One curve per scene costs a little at each brightness, since a frame no longer
gets a curve of its own: the price of grain that does not flicker within a shot.
Wider bins (32, a Gaussian of 32 levels) without the final scaling did better on
the 1080p excerpts (0.059) but much worse on the 4K one (0.246), and worse on
both films; at JFK's steep rise just above black the many near-black blocks
pulled the grainy levels down. The black-and-white film's error is larger
because over half its flat blocks are near black and lost little grain, where a
small difference is a large ratio. What is left is mostly in brightnesses few
flat blocks have, and less than one 10-bit level.

**What it guards against.**

- *Grain or none.* In `"auto"`, a video gets no grain only when its encode lost
  none in flat areas. A chroma plane gets none when it lost less than 0.5 (rms,
  10-bit), as a black-and-white film's does: AV1 cannot draw grain that weak to
  measure. Otherwise lost grain is put back however weak. An earlier cutoff at
  1.5 of lost luma grain was never measured, and grain jumped across it from
  none to full: a 4K web release at 1.48 got none, Film O at 1.77 all of it.
- *Strength before calibration.* The estimate's scaling was set for its own
  filter, which amplifies noise more than lag 1 (Charade's about twice), so each
  scene's scaling is first multiplied by the ratio of the two filters' gains.
  The uncalibrated table is then about as strong as the estimate's (and stays so
  with `grain.calibrate` off), and a factor far from 1 still means the estimate
  was off.
- *Picture taken for grain.* A block counts as flat when the grain-free encode's
  spread in it, plane taken out, is in the frame's flattest quarter and at most
  24 (10-bit rms; the median block is about 16), so foliage measures nothing. A
  scene with fewer than 16 flat blocks takes the video's measure; a video with
  none, the estimate's own texture (`apply_estimate`).
- *Offsets taken for grain.* An encode shifts a flat block's brightness a little
  or bends a gradient across it. Counted as lost grain, that was 1-5% of luma's
  but 10-20% of chroma's on seven grainy 1080p films, and made the grain
  coarser. So each block's mean and gradient are taken out first
  (`texture.detrended`); the lost grain then agrees with the source's texture
  energy less the encode's within 3% in luma and 5% in chroma.
- *Frames out of step.* If the source's frames are one off the encode's (a
  stream-copied excerpt starting with frames ffmpeg drops), the difference is
  motion: on Charade, 9.9 of grain read as 16.7. Each window's source frames,
  as 4x4 means, must match the encode's at their own place at least as well as
  one before or after, or the window is left out. In a still shot every offset
  matches alike, and does no harm.
- *Odd sizes.* Both pictures are cropped to even width and height, so the 4:2:0
  planes split cleanly.

### Regrain

`autotranscode regrain` gives a finished encode the current grain without
encoding it again: the video track is taken out, the table estimated and
calibrated as above, written in with grav1synth, and the file remuxed with every
other track in place and the timestamps as they were. A table applied over an
earlier one gives, frame for frame, what it gives on the encode without grain.
The new file must have the same tracks, video packets and length before it
replaces the old one.

**Staging.** Unstaged, a regrain reads the source three times and seeks into it
for calibration, reads the encode twice, writes the new file and reads both for
the check: tens of gigabytes for a 1080p film, much of it seeking. With
`[staging]` on, it copies the source (reusing `run`'s copy), takes the encode
apart in one read (the video track, and everything else with chapters and tags),
puts the new file together from the parts, and writes it back beside the old one
before renaming it over. The source's copy goes once the final grain is written;
the track taken out stays to the end, for the video track's tags and the packet
count. The peak is the source, both video tracks and the rest: 26 GB for Film A.

**Putting the file back together.** Every track's dispositions are set by hand:
written on their own, ffmpeg marks the first of several subtitle tracks default
when none is. The check compares dispositions, each audio and video track's
start time and the chapters too. Five files taken apart and put together again
(among them 42 tracks and 38 chapters, fonts, PGS subtitles, audio starting
54 ms before the video) kept every packet, attachment, tag and disposition.

**Scene cuts.** Every encode keeps its cuts inside it, as a Matroska attachment
of a few kilobytes (`autotranscode-scenes.json`, written by mkvpropedit after the
mux), which `regrain` reads if it fits the video's frame count. Without it,
regrain finds the cuts itself (`cuts.py`) and attaches them, with the crate
behind Av1an's detector, av-scenechange (0.24.1 in Av1an 0.6.0's lock file).
Its command-line tool, given Av1an's options (`--min-scenecut 24 --speed 0`),
reads Y4M, so it can be fed by a hardware decoder, five minutes of video a part,
a part per core; its cuts were Av1an's frame for frame in six parts of Film A
(120 cuts). At 4K, Av1an detects on frames shrunk to
`encode.sc_downscale_height` (1080) by VapourSynth's Bicubic (b = c = 1/3), for
which ffmpeg's `scale` with `flags=bicubic:param0=1/3:param1=1/3` stands in: on
Film G (2160p HEVC) the same 83 cuts as Av1an, where unshrunk it missed two.
Without av-scenechange, regrain falls back to Av1an.

**What made the grain.** The attachment also names the method — `svtfg`, the
Essential commit, `lag1` with lag-1 texture, and a revision, as in
`svtfg 2a341eb3ac21 lag1 r2` (`pipeline.grain_method`). `regrain` leaves an
encode whose grain the current method made, read from the attachment at the
head of the file, so a library-wide regrain of several days, stopped, picks up
where it was, and files `run` encoded since are left alone. A new Essential pin
makes every encode due again, and so does a new `pipeline.GRAIN_REVISION`,
raised by hand for a change to calibration, texture or seeds worth a library's
regrain. The method is kept in the file rather than in the ledger, whose older
versions dropped entries with fields they did not know.

**How the encode was made.** The same attachment keeps notes that decide nothing
(`pipeline.film_notes`): the autotranscode version and date, SVT-AV1's version
and full parameters, pixel format and filters; the source's name, size, codec,
frame size and rate, bitrate and transfer; and calibration's factors as measured
and as applied, scene by scene, with the frames that hit 255. Without them
nothing would tell which encodes a setting touched or how often a limit bit.
`regrain` keeps the encode and source notes, replaces the calibration and adds
the day it ran. Read them with `mkvextract video.av1.mkv attachments
1:notes.json`, after `mkvmerge -i video.av1.mkv` gives the attachment's ID.

A stopped regrain keeps what it has done: the cuts once found
(`regrain-scenes.json` in the work directory), the track taken out with a note of
its file, the estimate's finished parts, and the staged source.

### Speed on the RK3588

**The estimate.** SvtFgEssential's analysis is single-threaded. These speeds are
1.0.0's: 20 frames/s for 1080p on one A76, 25 for 8-bit input, decoding
included, so one process runs per big core. 1.1.0 takes about half the CPU time
on x86 (see [Why SvtFgEssential is pinned](#why-svtfgessential-is-pinned)), but
here the gain depends on the video (four processes, decoding included):

| excerpt | 1.0.0, frames/s | 1.1.0 |
|---|---|---|
| Night of the Living Dead, 1080p H.264 | 84 | 130 |
| Charade, 4K HEVC 10-bit | 14 | 20 |
| JFK at Rice, 720p FFV1 4:2:2 10-bit | 40 | 48 |
| Apollo 11, 720p MPEG-2 4:2:2 | 43 | 37 |

Equal parts left cores idle: Film A in 14 parts for 4 processes spent the last
8 of its 31 minutes with half of them waiting. With shrinking parts a simulation
of that film took 26.4 minutes against an ideal 26.2. The little cores do not
pay: they carry the decoders at about 40% each, and four more processes there
made 104 frames/s in all against 100.

On x86 without hyper-threading the slower cores do pay: on the 258V, a process
on each of the eight cores gave 323 frames/s at 1080p and 54 at 4K on QSV; the
four P-cores alone were 20% and 19% slower (9% with software decoding). Ten or
twelve processes gained 4% at most. CPUs with hyper-threading are untested.

**Scene cuts.** Av1an decodes in software, and its detector barely uses a second
thread: on Film A (1080p H.264) one five-minute part ran at 120 frames/s, four at
once at 139. av-scenechange on `h264_rkmpp` frames ran at 56 left to the
scheduler, which kept it on the A55s, 94 pinned to one A76, and 250 as four parts,
one per A76. On Film G (2160p 10-bit HEVC): Av1an 8.4 frames/s, av-scenechange
on `hevc_rkmpp` 58 (38 unshrunk). Detecting at 540 lines was four times slower in
Av1an, its downscaler costing more than the detection.

**A whole film.** Film A was first regrained in 1h19m: 22 minutes of Av1an's
scene detection, 31 for the estimate, 20 for calibration, the rest taking the
track out and remuxing. With av-scenechange and the other changes here, 1h01m:
12 minutes for the cuts (the same 341 scenes), 26 for the estimate, 16 for
calibration, three to remux and check, with the same factors. An encode that
carries its cuts skips the detection: about 49 minutes.

**Calibration's threads.** Each window is one ffmpeg of about a second: the
source decoded on the video engine, the encode twice with dav1d, and the graph
measuring all three. At ffmpeg's defaults dav1d and the graph each start a
thread per core, so four windows at a time kept about 24 threads waiting for 8
cores. On 200 of Film A's 856 windows:

| windows at a time × dav1d / graph threads | s a window | threads waiting | CPU busy |
|---|---|---|---|
| 4 × default (before; 4 runs) | 1.08–1.11 | 24 | 98% |
| 4 × 2 / 2 | 0.92 | 10.5 | 92% |
| 4 × 1 / 1 | 1.00 | 6.7 | 67% |
| **8 × 1 / 1 (3 runs)** | **0.89–0.91** | 11.5 | 99% |
| 8 × 1 / 2 | 0.90 | 16.9 | 99% |
| 12 × 1 / 1 | 0.90 | 16.0 | 99% |

Once the cores are full the split no longer matters, so calibration runs a
window per core, single-threaded: 18% faster, with the same results (to the last
digits, which vary anyway with the order windows finish in).

### The old grain detector

`measure` scores each file by the mean PSNR between it and a denoised copy;
lower means more grain. Only `grain.estimator = "grav1synth"` and
`grain.denoise_before_encode`, on by default, still use it. It moves little with
grain, since hqdn3d leaves structure that survives any encode: a visibly grainy
4K HDR title scored 46.0 dB, clean by the 44 dB threshold. On eleven 1080p films
it still ranked them usefully, from 40.2 dB for heavy 35 mm grain to 46.3 for a
digital film (see the denoise table above).

## Hardware: the encode in software, decoding where it is exact

**The encoder is SVT-AV1, on the CPU.** The RK3588 has no AV1 encoder, and GPUs
that have one are not used either: every quality setting here was judged on
SVT-AV1 options (variance boost, `--ac-bias`, `--tf-strength`, the luminance
bias) that hardware encoders lack.

**Av1an decodes in software**, and loses nothing: at preset 4 the encoder spends
about 151 ms on a 1080p frame against 8.7 ms for a single-threaded decode, and
av1an-core 0.6.0 cannot ask for hardware decoding anyway.

**The passes autotranscode runs itself decode on hardware where it is exact**:
scene cuts, the grain estimate and calibration, and `verify`, which between them
decode the source several times. Each compares the source with its encode pixel
by pixel, or finds a stretch by timestamp, so a decoder merely close to
software would be wrong where it matters. `machine.hardware_decode = "auto"`
tries, in order, Rockchip's (`h264_rkmpp`, `hevc_rkmpp`), NVIDIA's
(`-hwaccel cuda`), Vulkan video (Intel only, where the driver offers it), Intel's
Quick Sync (`h264_qsv` and the rest), VA-API (AMD, and Intel after QSV) and
VideoToolbox (macOS), each only if the build has it and its device opens. Only
H.264, HEVC and AV1 are tried: their standards define the decoded picture
exactly, where MPEG-2 and VC-1 let decoders differ. AV1 with film grain is
always decoded by dav1d (see [AV1 on the video engine](#av1-on-the-video-engine));
only AV1 with the grain left off may go to hardware.

**The check.** 48 frames from the start of the video and from seeks at 30% and
70% are decoded by the decoder and by software and compared frame by frame
(framemd5, in the source's pixel format, with the file's own timestamps). The
start is decoded without a seek, as the `verify` passes decode it, so a decoder
giving one frame too many or too few there fails. The first decoder that matches
is used for that video; one that differs or fails is logged and the next tried,
and with none left the video decodes in software. Every hardware decode that
seeks keeps the file's timestamps (`-copyts`), as the check does: counted from
the seek, `hevc_qsv` and `h264_qsv` gave one frame too many at the start. Where
`-hwaccel` cannot take a file (10-bit H.264 on Intel VA-API) ffmpeg's H.264
decoder falls back to software by itself, so the file passes and the log names a
decoder it is not using; the frames are software's. Vulkan has to show first
that a frame of the video comes out on its device (`verify._decode_on_vulkan`).

**A decode that fails later runs again in software.** A decoder can still fail
past the check: a seek it cannot take, a frame it cannot decode, memory, a lost
device. Left alone, ffmpeg drops a frame that fails, goes on and exits 0, and a
part that takes a set number of frames takes a later one in its place. So
hardware decodes run with `-xerror`, which fails the command on any error the
decoder reports (Rockchip's mostly do not when they run out of addresses; see
[AV1 on the video engine](#av1-on-the-video-engine)). A pass, part or
calibration window that fails on hardware runs again in software, still with
`-xerror`:

- The retry succeeds: the decoder was to blame. The retry's result is used, and
  the file moves to the next decoder that passes the check, or to software.
  Where a command decodes several files on hardware, all their decoders are
  passed over.
- ffmpeg fails again: the files have errors of their own (a broken recording),
  or something else is wrong, such as a full disk. The files are decoded in
  software for the rest of the run without `-xerror`, which goes past such
  errors as a run without hardware does, and the work is done a third time.
- A frame count comes out wrong again: the source's timestamps, not the
  decoder. The failure stands and the decoders are kept.

Parts failing alike are logged once. A stop during the retry blames nothing. A
decode that hangs is caught only in calibration, where each window has a time
limit.

**Times in the parts' Y4M.** ffmpeg rounds Y4M output times to whole frames. One
film's video starts at 21 ms, half a frame at 23.976 fps, so every frame fell on
an edge, millisecond rounding tipped 43,367 of 148,688 onto the frame before,
and `-xerror` failed each part with "Non-monotonic DTS", in software too. Each
part's times now count from its first frame (`setpts=PTS-STARTPTS` after the
selection), a fortieth of a frame off at most. Numbering frames (`setpts=N`)
would hide frames out of order, which `-xerror` is there to catch.

**Open GOPs on QSV.** `h264_qsv` cannot seek into an open GOP: on iHD 26.3.5 it
fails with "video_get_buffer: image parameters invalid" when decoding starts at
a non-IDR keyframe with no IDR frame since the start, which Blu-ray H.264 often
has. A video of open GOPs fails the check and goes to VA-API, or Vulkan before
QSV where it is on: from 21 starting points in such a clip, Vulkan and VA-API
were exact at every one and QSV failed at 19. One whose IDR frames happen to fall
where the check seeks moves to VA-API at the first part that fails. HEVC open
GOPs decoded exactly on all three.

**Rockchip.** Before the check existed, `h264_rkmpp` matched software on every
frame of two films and `hevc_rkmpp` on 1,920 frames of four (8- and 10-bit,
1080p and 4K, HDR10 and Dolby Vision, every one from a seek). Feeding Y4M they
run at about 240 frames/s at 1080p and 65-78 at 4K, against 115 for one software
thread at 1080p. NVDEC, VideoToolbox and VA-API on AMD go through the same check
and have not been measured here.

**Rockchip's H.264 output order.** MPP's H.264 decoder (jellyfin-ffmpeg 8.1.3,
MPP `jellyfin-mpp-next` 848b885) hands a frame out as soon as its picture order
count is at most the last one's plus `poc_interval`, which starts at 2 and drops
to 1 only after an odd step (`output_dpb_normal` in
`mpp/codec/dec/h264/h264d_dpb.c`). A stream counting in steps of 1 that opens
I 0, P 2, B 1 — as some Blu-ray H.264 does — gets frames 0, 2, 1, then the right
order. Under `-xerror` that fails with "Non-monotonic DTS; previous: 2, current:
1"; without, ffmpeg exits 0 with two frames swapped. In 30 seeks into such a
video none came out of order, and regrain's passes start 3 s early, dropping
what a swap would touch. The check starts at the beginning of the file
(`CHECK_AT` starts at 0), so these videos fail it and decode in software. HEVC is
not affected: MPP's H.265 decoder bumps by `num_reorder_pics`.

**On Intel, hardware decoding is not necessarily faster.** On the 258V (Lunar
Lake, `xe` driver, jellyfin-ffmpeg 8.1.3) the video engine decodes 4K 10-bit
HEVC or AV1 at about 420 frames/s while frames stay on the GPU, but the passes
need them in system memory. QSV comes before VA-API because it copies frames
back faster; an earlier comparison found it slightly ahead of VA-API in every
pass, and both a fifth to a third faster than software at scene detection and
calibration. Vulkan comes before QSV where the driver offers it (see
[Turning on Vulkan on Intel](#turning-on-vulkan-on-intel)), since it copies back
faster still. Its device opens without video decoding too, and ffmpeg then
decodes H.264 and HEVC in software without failing, which would pass the check
and keep QSV from being tried. So the codecs are read from the device extensions
ffmpeg turns on (`tools._vulkan_video`), and a frame of each video is asked for
on the device, which fails where ffmpeg would fall back. `auto` uses Vulkan on
Intel GPUs only, the only ones it was run on.

With Mesa 26.0.8 and 26.2.4 (Linux 7.4.0-rc5) every frame of four 3-minute
samples — 1080p H.264, 4K 10-bit HEVC, and an AV1 encode of each without grain
— matched software's on Vulkan, as did 40 decodes of each run eight at once,
and interlaced H.264. Frames/s copied to system memory, eight decodes at once
(one alone in brackets):

| | software | VA-API | QSV | Vulkan |
|---|---|---|---|---|
| 1080p H.264 | 528 (578) | 829 (382) | 790 (442) | 946-976 (967-977) |
| 4K 10-bit HEVC | 126 (105) | 145 (44) | 173 (99) | 235-247 (186-205) |
| 1080p 10-bit AV1 | 474 (186) | 513 (96) | 675 (181) | 944-983 (206-215) |
| 4K 10-bit AV1 | 234 (208) | 151 (31) | 177 (67) | 269-278 (89-110) |

The passes, on those samples cut so that every core is busy, scaled to two hours
of video, in minutes:

| pass | software | QSV | Vulkan |
|---|---|---|---|
| scene detection, 1080p H.264 | 5.5 | 3.5 | 3.4 |
| grain estimate, 1080p H.264 | 10.2 | 8.3 | 7.5 |
| calibration, 1080p H.264 | 6.6 | 4.8 | 4.2 |
| calibration, 1080p H.264, windows up to the next keyframe | 25.2 | 16.9 | 14.5 |
| scene detection, 4K HEVC | 26.0 | 16.1 | 11.5 |
| grain estimate, 4K HEVC | 53.2 | 44.7 | 40.9 |
| calibration, 4K HEVC | 5.1 | 4.0 | 2.8 |

Every decoder gave the same results. For `run`, which does the estimate and
calibration, that is 16.8, 13.1 and 11.6 minutes at 1080p, and 58.4, 48.7 and
43.7 at 4K. QSV's frames also fed SvtFgEssential and av-scenechange byte for byte
what software's did, interlaced clips through bwdif included. QSV does not
decode 10-bit H.264, which goes on to VA-API and so to software.

XPSNR and grain retention gain nothing, and XPSNR is slower with both files on
hardware: at 1080p 178 frames/s in software, 115 with QSV, 103 with Vulkan.
Copying is not the limit (Vulkan decodes and copies both at 294 frames/s): the
filter is one thread, and with decoding gone from the CPU it ran at a lower
clock, the 258V idling in power profile "balanced". Other machines may differ.

**dav1d's frames in flight.** Where AV1 decodes in software, dav1d gets
`-max_frame_delay 8`: at ffmpeg's 0 a 1080p 10-bit encode decoded at 43 frames/s
on the RK3588's eight cores, at 8 at 200, the same frames bit for bit.

On Intel's VA-API (iHD 26.3.5), AV1 matched dav1d with grain on and off, on a
4K 10-bit encode and eight grainy clips from 626x352 to 3838x1600, among them
widths `av1_rkmpp` breaks.

### Turning on Vulkan on Intel

Mesa's Intel driver (ANV) offers Vulkan video decoding only with
`ANV_DEBUG=video-decode` in the environment, and autotranscode does not set it
for you. To set it:

- **For one run:** `ANV_DEBUG=video-decode autotranscode run /media/videos`
- **For your shell:** add `export ANV_DEBUG=video-decode` to `~/.profile`
  (or `~/.bashrc`, `~/.zshrc`).
- **For a desktop session started by systemd:** put the line
  `ANV_DEBUG=video-decode` in `~/.config/environment.d/anv-video-decode.conf`,
  then log out and in. Programs started from the desktop get it, video players
  and browsers too. SSH logins do not: set it for your shell, as above.
- **For a systemd service:** `Environment=ANV_DEBUG=video-decode` under
  `[Service]`. A cron job needs the line `ANV_DEBUG=video-decode` in the crontab.
- **In Docker:** set `ANV_DEBUG=video-decode` in `.env`, and the `COMPOSE_FILE`
  line for Intel there.

If `ANV_DEBUG` is set to something already, add to it with a comma:
`ANV_DEBUG=no-sparse,video-decode`.

Check with `autotranscode doctor`: `vulkan` should list `av1, h264, hevc`, or
those your GPU decodes, and `hw decode` should start with `vulkan`. If `vulkan`
says `none`, the variable did not reach autotranscode, or the driver cannot
decode video. To turn it off again, unset the variable.

On other GPUs Vulkan is untested, and used only with
`machine.hardware_decode = "vulkan"`.

### AV1 on the video engine

No hardware decoder draws AV1 film grain for autotranscode: wherever grain is
applied, dav1d decodes. A hardware decoder may decode AV1 with the grain left
off (Vulkan, QSV, VA-API), after the same check. `av1_rkmpp` cannot leave the
grain off, and is not used at all.

Decoding one stream at a time, its frames and grain matched dav1d's exactly over
whole films (below). But calibration decodes a window per core, and on a 4K
10-bit encode measured eight times that way, three runs got less grain in one
or two windows than the other five, and than dav1d every time; the source and
the grainless encode, decoded alongside, did not vary. Missing grain reads to
calibration as grain too weak: one run calibrated at x2 or more and shipped
grain at 167% of the source's, where reruns gave x0.70. The per-file check
decodes one stream at a time and cannot see this, so the grain is drawn by
dav1d, which at `-max_frame_delay 8` keeps up.

What went missing was whole pictures. The video engine's AV1 decoder has 4 GiB
of addresses shared by every stream it decodes, and the kernel starts each buffer
at a multiple of its size rounded up to a power of two. A 3840x2160 10-bit stream
holds 20 frame buffers of 16.4 or 20 MiB, each taking 32 MiB, so 6.4 streams fit.
When a buffer does not, the kernel logs `dma_buf_map_attachment fd N failed(-12)`
and drops the job, but tells MPP all went well, and MPP hands out whatever the
buffer held, unmarked; later frames are predicted from it. A 192-frame clip,
every stream compared with dav1d:

| streams at once | frames wrong in each | jobs dropped |
|---|---|---|
| 3840x2160, 1 and 6 | 0 | 0 |
| 3840x2160, 7 | 136-156 | 114 |
| 3840x2160, 8 | 162-170 | 246 |
| 3840x1600 (96 frames), 10 | 0 | 0 |

ffmpeg exited 0 and printed nothing, `-xerror` or not. The last row uses more
memory than the seven that failed, but its buffers fit in 16 MiB: it is the
addresses that run out. `hevc_rkmpp` has the same limit in an address space of
its own: a 4K 10-bit stream takes about 330 MiB, so 12 fit; of 13 at once, nine
lost 82 to 179 frames of 192, which MPP marks and ffmpeg silently leaves out.
autotranscode decodes at most eight at once on the RK3588, unless
`grain.svtfg_jobs` is set higher, which leaves room for about four 4K streams of
another program, such as Jellyfin.

**Wrong pictures at some 10-bit widths.** Compared with dav1d frame by frame
over whole films, grain on, on jellyfin-ffmpeg 8.1.3-2:

| encode | frames | differing |
|---|---|---|
| 1920x1080 | 42,509 | 0 |
| 1918x802 | 138,448 | 0 |
| 954x720 | 105,668 | 0 |
| 1202x720 | 152,518 | 151,522 |

On the 1202-wide one keyframes match; from the next frame the chroma is wrong,
and on most inter frames the luma too (median luma PSNR 16.9 dB against dav1d):
green bands, blocky smears, a title card in solid green, until the next
keyframe. The cause is in MPP's `hal_av1d_vdpu.c`: reference frames are stored
as rows of 4x4 tiles over the width padded to a multiple of 8, but
`vdpu_av1d_setup_tile_bufs` sizes the planes from the unpadded width, rounded up
to 128 bits. At 1202 wide and 10 bits a tile row needs 6,040 bytes and gets
6,016, so luma runs into chroma and chroma into the motion vectors. The frame on
screen comes out right, since the post-processor writes it as it is decoded;
only the copy later frames predict from is damaged. With ALIGN(x, n) rounding x
up to a multiple of n, it breaks whenever ALIGN(w, 8) x 5 > ALIGN(10w, 128) / 2:
for even widths, w mod 64 in {10, 12, 34, 36, 38, 50}, about one in five. 8-bit
video and widths that are multiples of 8 are never affected. The formula picked
out the broken widths exactly (9 of 26 test clips; of 31 film encodes, only the
1202-wide one), and padding the width before sizing the planes, a one-line
change, made MPP's `mpi_dec_test` match dav1d on all of them, grain included.
autotranscode skipped those widths (`rkmpp_breaks_av1`) until it stopped using
`av1_rkmpp`; the bug still matters to anyone playing such an encode on the
board's video engine.

### Film grain on the RK3588's AV1 decoder

The RK3588's AV1 decoder can apply film grain itself, but Rockchip's MPP library
did not tell it to: in `hal_av1d_vdpu.c` the line setting `sw_apply_grain` was
commented out, so every frame came out without grain
([rockchip-linux/mpp#974](https://github.com/rockchip-linux/mpp/issues/974)).
Rockchip merged the fix on 2026-11-03 (`9b56348` on `develop`), and
jellyfin-ffmpeg, which links nyanmisaka's `jellyfin-mpp-next` statically, shipped
it in 8.1.3-2 (MPP `3bcf8c98`); with it, `av1_rkmpp`'s grain matched dav1d's bit
for bit on three whole films (the table above). A player on the system's MPP
needs a release after 1.1.0, or `develop`; an older MPP shows none of the
synthesised grain, bringing back the flat look it was added to hide. The fix
does not cure the wrong pictures at some 10-bit widths: judge these encodes in a
player that decodes AV1 in software (dav1d: mpv, VLC, most desktop browsers), or
check that the width is a multiple of 8.

## Toolchain choices

### The tools

autotranscode decides what to encode and how, and drives these:

| Tool | What it does here |
|---|---|
| [SVT-AV1](https://github.com/AOMediaCodec/SVT-AV1) | Encodes |
| [Av1an](https://github.com/rust-av/Av1an) | Finds the scenes and encodes them in parallel |
| [SvtFgEssential](https://github.com/nekotrix/SVT-AV1-Essential) | Estimates the source's grain, frame by frame |
| [grav1synth](https://github.com/rust-av/grav1synth) | Writes the grain into the finished AV1 stream |
| [av-scenechange](https://github.com/rust-av/av-scenechange) | Finds the scenes for `regrain` |
| [jellyfin-ffmpeg](https://github.com/jellyfin/jellyfin-ffmpeg) | Reads, decodes and muxes |

### Installing the tools

`scripts/bootstrap.sh` installs everything, or only the stages named
(`./scripts/bootstrap.sh ffmpeg svtav1`), at the versions in
[autotranscode/toolchain.toml](autotranscode/toolchain.toml) (see
[One version, one toolchain](#one-version-one-toolchain)). Run again, it skips
whatever is already installed at those versions; `--force` installs it anyway.

| | Debian / Ubuntu | macOS |
|---|---|---|
| jellyfin-ffmpeg 8 | Jellyfin's apt repository, or its portable build | its portable build |
| SVT-AV1, VapourSynth, L-SMASH-Works | built from source into `~/.local` | SVT-AV1 and L-SMASH-Works built; VapourSynth from Homebrew |
| Av1an, grav1synth (patched), av-scenechange | `cargo install` | Av1an from Homebrew; the others `cargo install` |
| SvtFgEssential | built from SVT-AV1-Essential's source | the same |
| mkvtoolnix, Python 3.11+ | apt | Homebrew |
| numpy | `pip install -e .`, or a run installs it into the venv | the same |

On macOS, L-SMASH-Works and grav1synth build against Homebrew's `ffmpeg@8`:
neither builds against FFmpeg 9, which Homebrew's `ffmpeg` now is. That FFmpeg
puts its own SVT-AV1 on `PATH`; autotranscode takes the pinned build in
`~/.local/bin` before it.
Tools not on `PATH` go in `[paths]`.

On another Linux distribution, use [Docker](README.md#docker). The script can be
tried there, but may need work by hand: install what `./scripts/bootstrap.sh
deps` lists, then run the other stages, which use no package manager. On Fedora
44 that gave everything but two tools: Av1an could not load VapourSynth
("VSScript API not available"), and grav1synth did not compile against Fedora's
ffmpeg 8.1, which the patch has since fixed (untried there).

`python3 -m autotranscode` works from the repository root without installing.
Its one Python dependency is numpy (1.24 or newer), for the default grain
texture; a run in a virtual environment installs it, and elsewhere the run warns
and draws grain with the estimate's texture.

### One version, one toolchain

[autotranscode/toolchain.toml](autotranscode/toolchain.toml) names the version of
every tool this release was tested with. `bootstrap.sh` installs from it,
`doctor` compares against it, and `autotranscode update` moves both forward
together, so the installer and the app cannot drift apart. Changing a pin calls
for a release.

Passing on capability is not enough: an SVT-AV1 with every option the settings
use can still be a release whose CRF lands elsewhere, and an Av1an that runs can
read its flags differently. So each pin says what else passes for it:

| Tool | Accepts | Enforced |
|---|---|---|
| SVT-AV1, Av1an | that version only | yes |
| grav1synth | that version, built with the patch | yes |
| jellyfin-ffmpeg | its major, at that release or newer (Jellyfin's repository keeps only the newest) | yes |
| VapourSynth | that release or newer (macOS takes Homebrew's) | no |
| L-SMASH-Works | that commit | no |
| mkvmerge, zimg | anything | no |

Enforced means `run` and `sample` refuse to start; `doctor` reports all of them,
with the `bootstrap.sh` stages that would put them right. `[tools] versions =
"warn"` runs anyway, for trying a newer build on purpose.

Two of them cannot say what they are. Stock grav1synth has no `--version`, so
the patch adds one that names it (`0.2.0+autotranscode.N`), which also tells a
patched build from a stock one. The L-SMASH-Works plugin carries no version;
bootstrap writes the commit into `LSMASHSource.commit` beside it, and `doctor`
finds it through the path VapourSynth loaded the plugin from.

### Releases

A release is an annotated tag `vX.Y.Z` on `main`, on the commit whose
`__version__` is X.Y.Z. `update` reads only those: it takes the highest tag,
reads its `toolchain.toml` to say which tools it rebuilds, and fast-forwards the
checkout's branch to it. Commits on `main` after the last release reach no
machine until the next one, so `main` can carry unfinished work.

A release reaches `main` by pull request. On its branch, clean and not behind
`origin/main`, `scripts/release.sh X.Y.Z` checks that X.Y.Z is above the last
release, sets `__version__`, runs the tests and commits. Once merged,
`scripts/release.sh X.Y.Z --publish NOTES.md` on an up-to-date `main` runs the
tests again, tags with the tools that changed since the last release in the
tag's message, pushes the tag and makes the GitHub release page from NOTES.md
and that list. The tag is what counts; the page is for people. If a step fails
after tagging, the same command again keeps the tag and does the rest.

### How a queued update is installed

`autotranscode update` queues a newer release, or installs it at once when
nothing is running; `--check` only says whether there is one (exit code 1 when
there is). A checkout with changes of its own is left alone. jellyfin-ffmpeg and
mkvmerge come from the system's package manager, not from `update`. Docker
images are updated with Compose instead (see [Docker](README.md#docker)).

`update` writes `update.queued` into the work directory and nothing else. `run`
notes the videos already under way when it began, which go first; before any
other video, finding the file, it installs the update instead. So a video is only
ever encoded by one toolchain.

To install, the run removes the file (a failed build is not retried before every
video), fast-forwards the checkout, runs the bootstrap stages that the new
`toolchain.toml` and the installed tools disagree on, apt's left out, logging to
`update.log`, and execs its own command line again (`sys.orig_argv`). It holds
`run.lock` throughout; Python opens files close-on-exec, so the lock goes with
the old image and the new one takes it.

### Why SVT-AV1 is pinned

Distributions lag far behind: Debian 13 ships 2.3.0, which lacks the dark bias
1080p depends on. The per-resolution settings were judged by eye on 4.0.0. On
the same 1080p excerpts, 4.2.0 came out 2% smaller and 0.2 dB lower (within a
CRF step) and 5-10% faster on the RK3588, where 4.1 and 4.2 added NEON kernels.
4.3.0 and 4.3.1 changed none of the options passed here nor their defaults;
4.3.1, the pin, writes the same bitstream as 4.3.0 byte for byte at these
settings, 2-6% faster.

### Why SvtFgEssential is pinned

Its analysis decides how strong the grain is at each brightness, and a release
can change that. 1.1.0, the pin, reworked it around scene cuts, fast motion,
flashes and black bars, so it was compared with 1.0.0 on 16 excerpts of 600 to
1,200 frames from ten videos (nine 1080p, one 4K HDR10), through 0.4.6's
estimate and calibration, both on the same encode:

| | 1.0.0 | 1.1.0 |
|---|---|---|
| CPU time a frame, 1080p | 13-19 ms | 5-11 ms |
| CPU time a frame, 4K | 68 ms | 37 ms |
| strength against the source's across brightness, mean error | 0.086 | 0.071 |
| strength against the source's from frame to frame, spread | 0.191 | 0.192 |

CPU times are the estimator's alone, on the 258V while it also encoded. The
error is the rms, over five luma bands weighted by flat pixels, of the log of
grain added over grain lost; the spread its standard deviation over frames. The
error fell in ten excerpts, rose in four and stayed in two; most of the gain is
one black-and-white film's shadows (32% and 48% too much grain, now 4% and
23%), and without it there is no real difference. The worst step back, darkest
flat areas from 4% too much grain to 26%, could not be seen at normal
brightness. Parts still join: over 752 frames with seven scenes, parts differed
from one pass in 13 frames, by 0.03% of luma's strength on average.

### Grain benchmark

Three forks of SVT-AV1 have grain options of their own. They were compared with
autotranscode's grain on the four public-domain excerpts in December 2026:
[Tritium](https://github.com/Uranite/svt-av1-tritium) v4.3.1-169-g49f93493f,
[HDR](https://github.com/juliobbv-p/svt-av1-hdr) v4.3.1-5-g8aa8109cb and
[Psy](https://github.com/psy-ex/svt-av1-psy) v3.0.2-5-g8dcb7f8d, with SVT-AV1
4.3.1. None brings a new estimator: Tritium's `--film-grain -1` is SvtFgEssential's
analysis, and HDR's and Psy's tables were byte-identical to SVT-AV1's. Beyond
those, HDR's `--noise` and Tritium's `--photon-noise` (with
`--photon-noise-chroma`) are fixed tables with a single strength.

Each excerpt was encoded once with autotranscode 1.0.0's defaults, and every
candidate's table was written into that encode, so only the grain differs. Grain
added (as played minus the encode without grain) was compared with grain lost
(the source minus the encode without grain) in flat 32x32 blocks, on five
aspects, each as a factor where 1 is the source's grain. A ratio below 1 counts
as its inverse, so half as strong and twice as strong both score 2:

- **strength**: luma grain added over lost;
- **curve**: how far that ratio strays across brightness (e to the rms of its
  log over 64-level bands, around the overall ratio);
- **colour**: Cb and Cr added over lost on Apollo 11 and Charade; on NOTLD,
  black and white, one plus the colour added over the luma lost. JFK is left out:
  the colour it loses is the transfer's compression blocks, not grain;
- **texture**: how much finer or coarser, as (1 - correlation with the next
  pixel) added over lost;
- **repeats**: the strongest autocorrelation 7 to 100 pixels away within a
  256x256 window (`far_peak` in `scripts/grain_seeds.py`, which averages it over
  four such windows of a 512x512 frame), averaged over the flattest window of 8
  frames spread through each excerpt, over the lost grain's; less counts as 1.

The score is the geometric mean over the five aspects and four excerpts.
**How to read it:** lower is better, 1.00 would be grain like the source's,
methods are ranked by Score, and the other columns show where each falls short.

| Method | Score | Strength | Curve | Colour | Texture | Repeats |
|---|---|---|---|---|---|---|
| autotranscode (SvtFgEssential's curves) | **1.20** | 1.06 | **1.04** | **1.03** | 1.32 | 1.60 |
| autotranscode with SVT-AV1's curves | 1.21 | **1.04** | **1.04** | 1.08 | 1.32 | 1.60 |
| SvtFgEssential's own grain, calibrated | 1.32 | 1.29 | 1.11 | 1.14 | **1.21** | 1.96 |
| SvtFgEssential's own grain (Tritium `--film-grain -1`) | 1.34 | 1.45 | 1.10 | 1.10 | **1.21** | 1.96 |
| SVT-AV1's own grain, calibrated | 1.51 | 1.69 | 1.19 | 1.21 | 1.78 | 1.71 |
| SVT-AV1's own grain (HDR, Psy) | 1.78 | 3.09 | 1.19 | 1.53 | 1.80 | 1.70 |
| HDR `--noise 50` | 1.84 | 2.29 | 1.57 | 2.22 | 1.74 | 1.59 |
| Tritium `--photon-noise 25600 --photon-noise-chroma 1` | 1.91 | 2.36 | 1.13 | 3.63 | 2.06 | **1.51** |

"Own grain" is the table as the encoder wrote it, with its texture and seeds;
"calibrated" keeps those and corrects the strength scene by scene. SVT-AV1's
curves score the same with adaptive grain off (1.21). The fixed tables were set
to suit grainy film (`--noise 20` and ISO 1600 drew almost nothing).

- **What decides the result is calibration and texture, not the estimator.**
  Through calibration and the lag-1 texture, SVT-AV1's curves do as well as
  SvtFgEssential's. SVT-AV1 can only estimate while it encodes, though: 14 to 25
  minutes for NOTLD's two minutes at preset 10 on the RK3588, against 22 seconds.
- **SVT-AV1's own grain is a quarter to two fifths as strong as the grain lost**
  on every excerpt, and its texture is close to pixel noise.
- **SvtFgEssential's own texture** is the only one as coarse as the source's on
  NOTLD and Charade, but it repeats most: the swirl described in
  [Grain texture](#grain-texture).
- **A fixed table fits one video at a time**: each strength suits one excerpt and
  misses the others by up to 4.5 times. Photon noise's colour follows luma, so it
  adds colour noise even to black and white.
- **No method has the source's texture.** The others draw finer grain than
  three of the four excerpts have, and all repeat more than the film grain of
  Apollo 11, NOTLD and Charade: AV1 cuts a frame's grain from one small template.

The same crops as [docs/grain-examples.md](docs/grain-examples.md), brightness
only, the picture taken out and the difference amplified 8x: the grain the
encode lost, then what each method adds.

![NOTLD: the grain the encode lost next to the grain each method adds, amplified](docs/grain-forks-notld.png)

![Apollo 11: the grain the encode lost next to the grain each method adds, amplified](docs/grain-forks-apollo11.png)

![JFK: the grain the encode lost next to the grain each method adds, amplified](docs/grain-forks-jfk.png)

![Charade: the grain the encode lost next to the grain each method adds, amplified](docs/grain-forks-charade.png)

JFK's colour, Cb on a flat dark area: what the encode lost comes in squares.

![JFK, Cb only: the colour the encode lost, in compression blocks, next to what each method adds](docs/grain-forks-jfk-cb.png)

### Why grav1synth is patched

0.2.0, the latest release, does not compile against FFmpeg 8.1, which Homebrew's
`ffmpeg@8` now is: its ffmpeg-the-third 4.x, made for 8.0, does not know the
values 8.1 added. The patch moves it to ffmpeg-the-third 5.0, which supports
FFmpeg 5.1 to 8.1, and av-decoders 0.11, which uses it, and follows 5.0's API in
four places. It also has four faults the patch fixes:

- **A broken sequence header** whenever its last field ends a byte: with the
  usual flags, any width from 513 to 1024 at a height from 257 to 512 —
  640x480, NTSC DVD, 854x480 — failed at the grain step with "Error when
  reformatting data of a packet".
- **Every frame marked `clip_to_restricted_range`**, which clamps the picture to
  16-235 wherever grain is added: on a full-range phone clip it crushed shadows
  and clipped highlights. The patch clips only limited-range streams.
- **Each frame's segment found by searching from the first**, so a table with a
  segment per frame, as lag-1 texture writes, cost time with the square of the
  video's length: 230 s for 160,000 frames, every time it is applied. For a table
  in time order without overlaps the patch searches on from the last segment
  found: 1.5 s, the packets byte for byte the same.
- **Every frame in a packet given the grain of the packet's timestamp.** An AV1
  packet carries the frame it shows and, before it, frames decoded early and
  shown later (SVT-AV1's alternate references, up to 16 frames ahead), whose
  grain is the one written when they are decoded. So frames shown after a change
  in the table kept the grain from before it: in a dark shot of Film B single
  frames got ten times their neighbours' grain, and in 108 seconds 1,934 of
  2,593 frames carried a seed other than the one chosen. The patch looks a hidden
  frame's grain up where it will be shown: as many frames after the last one
  shown as its order hint is ahead, half a frame in (aiming at the frame's start
  fell into the one before about half the time, from millisecond rounding), at
  the measured frame interval. Every frame then carries its own seed and
  scaling.

Upstream has merged the range fix (rust-av/grav1synth#47); the header fix (#44)
is still open, neither is released, and the other two are autotranscode's own.
A grav1synth from plain `cargo install` still works for limited-range sources at
other sizes, but `run` refuses it, since without the patch's `--version` it
cannot be told from the broken build; `tools.versions = "warn"` lets it through.

### Why jellyfin-ffmpeg

Any ffmpeg 7.1 or newer can do the encodes. jellyfin-ffmpeg adds Rockchip's
hardware decoders and `tonemapx`, which is not upstream and is what makes Dolby
Vision profile 5 transcodable here. libplacebo could reach HDR10 from profile 5,
but needs a Vulkan device the RK3588's Mali GPU does not provide.

### Why chunks come from L-SMASH-Works

Av1an needs frame-exact access to cut a video into chunks. With `hybrid`, the
only method that needs nothing but FFmpeg, it first lists every keyframe with
`ffprobe -show_frames`, which decodes the whole video on one core: 21 minutes
for a 5-minute 4K excerpt, about ten hours for a 4K feature, before the first
chunk starts. L-SMASH-Works indexes the same excerpt in 1.4 seconds and seeks to
exact frames, matching ffmpeg's own decode wherever checked. The index goes into
the work directory (Av1an's `--cache-mode temp`), never next to the source.

### Why Av1an's `ffmpeg` is a wrapper script

With `hybrid`, Av1an cuts each chunk with
`ffmpeg -vf select=between(n,a,b) -f yuv4mpegpipe -` and no `-fps_mode`, so
ffmpeg pads the selection to constant frame rate. On a 23.976 fps Matroska
source that duplicates a frame, and Av1an rejects the chunk with
`FRAME MISMATCH: chunk 1: 238/237` — three times, then the file fails. So
`<work_dir>/bin/ffmpeg` comes first on Av1an's PATH: a few lines of shell that
add `-fps_mode passthrough` to y4m pipes and pass everything else on unchanged.
The `Failed to read y4m frame delimeter` line alongside is not an error: SVT-AV1
reaching the end of its input while still encoding frames it read ahead.

### Why Av1an's progress bar is redrawn

Av1an's bar line takes about 120 columns before the bar gets any, and on a
narrower terminal it wraps, Av1an's redraws stop clearing what they drew, and
the bar disappears. Its layout cannot be changed, so on a terminal Av1an runs on
a 300-column pseudo-terminal, and autotranscode reads the bar back and draws its
own to the real width: one line when everything fits, else the bar and time left
on one and what else fits on a second, with Av1an's other output and
autotranscode's log above it. Text after a bare carriage return replaces the
line it returned over, as on a terminal (L-SMASH's "Creating lwi index file N%"
otherwise wrapped over 30 rows). While scene detection runs in parts, the bar's
title names the part, and Av1an's `INFO` lines, its "Scene detection" heading
and the index's progress are dropped, leaving errors and anything else.

When the output is not a terminal, Av1an draws no bar (nor does 0.6.0 when
`TERM` is `dumb`; `screen`, tmux and terminal emulators set a real type). Under
Docker or systemd the log would then say nothing between "encoding" and "done",
days for a 4K film, so a line goes to the log once an hour: frames done, speed,
time left, and the projected size once the early saving check has one. It reads
Av1an's `done.json`, so it moves a chunk at a time, and its speed counts only
this run's chunks.

### Locales

A C++ tool, usually mkvmerge, aborts with `_S_create_c_locale name not valid`
when given a locale the machine never generated — usually one an SSH client sent.
Every child process autotranscode starts gets a locale verified to exist, and
`doctor` lists the missing ones.

## Resuming, in detail

| | |
|---|---|
| `Ctrl-C`, `kill <pid>`, a closed SSH session | Stop and checkpoint (exit code 130). Run the same command again to resume. Started with `nohup`, a run carries on after the session closes. |
| `Ctrl-C` twice | Give up on a tool that is slow to stop. Finished chunks are still kept. |
| `kill -STOP` / `-CONT` on Av1an's process group | Pause in place without losing anything (`ps -o pgid= -C av1an`). |
| Power cut | As Ctrl-C, less the chunk in flight. |

What a stop keeps:

- **Chunks.** Av1an keeps completed chunks under `work_dir`, so an encode
  restarts from the chunk it was on.
- **The finished encode.** Av1an joins the chunks into `encoded.mkv` and deletes
  them, with the grain and the mux still to come. Its size is noted in
  `encode.json`, and a rerun that finds it whole goes straight to the grain.
- **The scene list**, kept beside the chunks and passed to Av1an as `--scenes`.
  Av1an resumes only from its chunk list, written after scene detection (and,
  with `hybrid`, after its keyframe scan and split), so stopped before that it
  used to detect the scenes again — hours for a 4K film. The file is named by a
  digest of the source's size and duration and the scene settings (chunk method,
  `sc_method`, `min_scene_len`, `extra_split_sec`, `sc_downscale_height`), so
  changing one of those detects afresh; CRF and other encoder flags do not.
- **Scene detection in parts.** Av1an's detection keeps nothing until the whole
  video is decoded, more than a day for 4K on an RK3588. With a VapourSynth chunk
  method (`lsmash`, `ffms2`, `bestsource`) autotranscode runs it in five-minute
  parts: Av1an's own detector (`--sc-only`) with the encode's settings, on a
  script serving one part from the encode's index. Each part is kept as it
  finishes and the parts merged once all are done; every part starts a new scene,
  one keyframe per five minutes. A video under ten minutes, an ffmpeg-based chunk
  method, or a failing part leaves detection to Av1an in one go. Only the first
  part is planned on the probe's frame count; the rest on the frames the decoder
  finds, so a container that overstates its length cannot plan parts past the
  end. Progress is drawn and logged over the whole video.
- **The keyframe scan** of `hybrid`, saved by an `ffprobe` wrapper on Av1an's
  PATH once it completes and replayed on a rerun.
- **The grain probe and table**, kept with a digest of the grain settings, the
  encoder flags SVT's estimate uses, and the source's size and duration.
- **The staged copy**, reused if its size still matches.
- **The ledger.** A JSON ledger records every finished file; a source that
  changed size is new. Each entry is written under a lock (`state.json.lock`)
  against the file as it is on disk then, so an `estimate` beside a long `run`
  loses nothing of either's, and a run counts files settled earlier before it
  starts, so a restart does not begin at `[1/397]`. A skip for what the file is
  (codec, length, bits per pixel, Dolby Vision) is recorded with a digest of the
  settings that decided it and stands while they do; an unreadable pixel format
  is not kept, since a newer ffprobe may read it. An output already at the path
  this run would write counts without opening the source (encoded by another
  machine, or in Docker), and outputs the ledger records are left out of the
  queue. A `state.json` that cannot be read is moved to `state.json.unreadable`
  before the next save, not overwritten. A finished file stays finished when its
  encode is moved or deleted, so that a moved one is not made again.
- **Forgetting.** `forget` drops a record so that `run` encodes the source again,
  once its encode is gone. While the encode is in place its record stays: it is
  what keeps `run` from taking the encode for a new film (with AV1 sources and
  `replace_source` on, encoding it again and deleting it). Each record dropped,
  with its estimate, is first appended to `state.json.forgotten`, one JSON object
  a line; a line that is not JSON is a write cut short. Like `state.json`, the
  file is readable by its owner only, and a `forget` that cannot make it so
  forgets nothing. To put a record back:
  1. Stop everything that writes the ledger: `run`, `estimate`, `regrain`,
     `check --fix` and `forget`. An edit by hand takes no lock, and theirs would
     undo it.
  2. Take the last line with the record's `"key"`. An earlier one holds an older
     record, or is from a `forget` that stopped before dropping it.
  3. Copy its `"record"` into `state.json`'s `"records"`, and its `"estimate"`,
     if any, into `"estimates"`, each under that key and only if nothing is
     there now. What is there is the same record, from a `forget` that stopped
     early, or a newer one, which the copy would undo.
- **One `run` per work directory.** A second `run` would start on the video the
  first is encoding, share its chunks, staged copy and output, and delete the
  staged source under it. So `run` holds an `flock` on `run.lock` and stops at
  once if another holds it, naming that run's pid. The kernel drops the lock
  however the process ends, where a pid file outlives `kill -9`. `--dry-run`
  takes no lock.

**Changed settings.** The work directory is named by the source path, and Av1an
resumes whatever chunk list it finds there without checking it: each chunk keeps
the encoder flags it was listed with, while filters and pixel format come from
the new command line. So `encode.json` also records the file Av1an reads and its
`-v`, `--pix-format`, `-m` and `-f`. On a rerun, before anything else:

- a source with another size or duration discards the chunks and the index;
- a file Av1an was reading that is gone — a staged copy deleted while staging
  is off — discards them too, since its script names that file;
- changed flags discard them silently if no chunk had finished, and otherwise
  follow `library.on_changed_settings`: `ask` on the terminal (without one,
  leave the file for now, chunks and staged copy kept), `restart` keeping the
  index, `continue` with the stored flags put back (remembered, so a rerun does
  not ask again), or `skip`. After `continue`, the grain step and the notes go by
  the stored flags too: the source is compared through the same deinterlacing
  and tonemapping, and a denoised encode gets its grain back even if
  `grain.mode` is `never` by then.

A finished encode follows the same rules, except that the file Av1an read may be
gone. It keeps the scene list it was cut by, whatever the scene settings are
now, since its grain is drawn scene by scene. One cut short is made again (its
size is in `encode.json`), every run compares its length with the source's
(`encode.keep_source_timing`), and one whose frames are not the source's, or
that ffprobe cannot read, is not kept. While the source's frame times are put
into it, both sizes are noted, so a stop between the two keeps it. Damage inside
the file is not looked for.

Staging does not change the work directory, the output path or the ledger entry,
so switching it on or off keeps half-finished work while the file it was reading
is still there.

**The output** is muxed under a `.part` name and renamed into place only once
complete, so a half-written file is never taken for "already transcoded". With
staging on, moving it from the staging directory is usually a copy, which also
goes to `.part` beside the destination first. A stop removes the `.part`; a
power cut leaves it for `clean`. It is flushed to disk before the rename, since
the encode is deleted next, and the source too with `output.replace_source` —
then only if the output reads back within a second, or a thousandth, of its
length.

`clean` removes work directories, staged copies and half-written outputs no run
will use again. It keeps work that can be resumed, a stopped `regrain`'s included
(`--all` removes it too), never touches the video a run is working on, and leaves
work whose source's folder is missing or empty: the disk may not be mounted.

The one weak spot is a power cut. Av1an rewrites `done.json` in place after each
chunk (`File::create`, then `write_all`, no rename), so losing power inside that
write leaves a file it refuses to parse, and the video restarts from zero. The
window is a fraction of a millisecond per chunk and the cost one video, so this
is worth knowing rather than engineering around. A UPS closes it.

### Moving a library

autotranscode does not move files, and nothing in it follows a move: the ledger
knows each source by its full path (and size), and each encode by where it was
written. What a move by hand, a new mount point or a new folder name does:

- **`run` does not encode a moved film again** if its encode moved with it: an
  output already where this run would write one counts as finished. With
  `output.directory`, encodes that stayed where they were still count, as long as
  the library is named by its new root, since the output folder mirrors the
  folders below it.
- **`regrain` no longer finds moved encodes.** It finds a film's source through
  the ledger's record of where its encode was written, so a moved one reads as
  not autotranscode's.
- **`check` cannot compare a moved encode with its source**, which it finds the
  same way: damage is reported without saying whether the source has it too.
  Name the folders the encodes are in now; `check` with no folders lists only
  those still where they were written.
- **Work under way starts again.** A film's work directory is named after its
  source's full path, so a half-encoded film starts afresh, and `clean` takes its
  old work directory for that of a source gone (or, with the old folder missing
  or empty, of a disk not mounted, and keeps it: `clean --all` removes it).
- **Encodes moved in beside their sources are found with them** on the next run,
  probed, and recorded as skipped for being AV1 already. Harmless, if untidy.

So finish or stop what is under way before a move, and keep the encodes beside
their sources (or in the same place under `output.directory`). Moving the
encodes, not the sources, costs only `regrain` and `check`'s comparison for them.

## Docker

Containers need a Linux kernel, so on a Mac every Docker runtime runs a Linux VM,
arm64 on Apple silicon. The encoder runs the same NEON code there, at close to
native speed. The VM hides macOS's performance and efficiency cores, so
`verify`'s big-core pinning does not happen and need not, and it cannot use
VideoToolbox or the GPU, which nothing here needs. On Linux a container is an
ordinary process, not a VM, and encodes at native speed.

On an RK3588, `compose.rk3588.yaml` passes the video engine through and mounts
the device tree, which Docker otherwise hides, so that
`machine.profile = "auto"` finds `rk3588`.

### Building the image yourself

Remove the `#` from the `COMPOSE_FILE` line in `.env` that ends in
`compose.build.yaml` for your machine, and run `docker compose build` in place of
`docker compose pull`, again after each `git pull`. It can take tens of minutes.
The image is then `autotranscode:local`, which Compose never replaces with Docker
Hub's.

An `.env` copied before 0.4.7 has no such line, and `git pull` does not change it:
copy the line from `.env.example` into your `.env` and leave the rest as it is.
Without it, `docker compose build` builds nothing.

### The images on Docker Hub

`urostor/autotranscode` has a tag for each release, `X.Y.Z`, and `latest` for the
newest. `edge`, when there is one, is a trial build from before a release. Each
is one name for two images, `X.Y.Z-amd64` and `X.Y.Z-arm64`, and Docker takes
the one for the machine.

`scripts/docker-publish.sh` makes them once the release is tagged, each
architecture on a machine of its own, as emulating one takes hours:

```bash
git fetch --tags && git switch --detach vX.Y.Z
scripts/docker-publish.sh build X.Y.Z     # on each of the two: build, run doctor
scripts/docker-publish.sh push X.Y.Z      # on each of the two: upload (docker login first)
scripts/docker-publish.sh join X.Y.Z      # once: make X.Y.Z, and move latest to it
```

Distributing the image means distributing the tools in it. Their licences,
where their source is, and the script and patch they were built with are in
`/usr/share/doc/autotranscode`, which `scripts/image-licenses.sh` fills during
the build.
