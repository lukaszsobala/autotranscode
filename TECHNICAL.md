# How autotranscode works, and why

The [README](README.md) covers installing and using autotranscode. This file has the
details it leaves out, and explains the design: why the pipeline has this shape, and
how its settings were arrived at. Read it before you change anything.

## Why film grain gets special treatment

Grain is close to random, so it is close to incompressible. At any bitrate worth
having, SVT-AV1 simply discards it: on a grainy 4K film, CRF 32, 27 and 22 all left
none of the source's grain, at 1x, 1.4x and 1.9x the bits. What goes with
it matters more than the grain itself. Grain was dithering the smooth gradients —
fog, skies, dark walls — and without it they collapse into flat blocks one 10-bit
code value apart. No CRF fixed that, and putting grain back only half did: the
synthesised grain is too faint to hide steps that size. What removed them was
SVT-AV1's variance boost, which spends bits on exactly those flat blocks. On by
default for 4K at strength 2, with its PQ curve for HDR10, at CRF 30: 1.4x the bits
of plain CRF 22, still an 85% saving on the test film. Lower resolutions need
different fixes; see [Quality scales with resolution](#quality-scales-with-resolution).

AV1 can carry a compact description of grain in the bitstream and re-synthesise it
at playback, so it costs almost nothing: grain added to the test film's encode
changed its size by under 1%. The work is in describing grain that looks like the
source's, and that took four attempts to get right:

1. **`grav1synth diff`** against a denoised copy of the source. Its tables drew a
   visibly repeating, quilted texture, whatever denoiser fed it — their AR filters
   had a DC gain of 0.9 to 1.95, so the grain template filled with blobs that recur
   block after block. Still available as `grain.estimator = "grav1synth"`.
2. **SVT-AV1's own estimator, in the encode** (`--film-grain`). It looked right —
   AR gains of 0.60-0.77 across 95 frames — but doubled the encode time.
3. **SVT-AV1's estimator on a few seconds of samples**, applied afterwards. The
   samples are encoded with `--film-grain`, ffmpeg's decoder reads back every
   frame's parameters, the most typical frame's become the table (its medoid:
   one atypical frame drew faint stripes), and grav1synth writes it into the
   finished stream. Minutes per video, whatever its length. Its grain had the
   wrong texture. Still available as `grain.estimator = "svt"`, and the fallback
   when a source's frames cannot be matched to the encode's.
4. **SvtFgEssential over the whole video**, from
   [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential)
   (SvtFgEssential 1.1.0, from v4.3.1-fgs_hotfix), one table entry per frame,
   calibrated scene by scene. The default. See
   [The whole-video estimate](#the-whole-video-estimate).

The table is then **calibrated**: the grain in the result is measured against the
source's, plane by plane, and the table rescaled to match, luma's also at each
brightness — in seconds, since only the stream headers are rewritten. SVT's colour
grain came out twice as strong as the source's and showed as speckle until this
step existed.

The picture is denoised before encoding when the grain probe scores the video below
`grain.threshold_db` (44 dB), at a strength picked from that score. Denoising first
saves the bits the encoder would spend on grain, and costs detail the encoder would
have kept: how much of each depends on the source. Measured on excerpts, each encoded
both ways with the production settings (sizes are the video stream; low-pass PSNR
is verify's, luma blurred at σ 2 against the source; the denoiser is what the grain
probe chose):

| excerpt | denoiser (hqdn3d) | denoised size, % of plain | low-pass PSNR, plain → denoised |
|---|---|---|---|
| Night of the Living Dead, 1080p Blu-ray | 0.9:0.7:4:4 | 76% | 52.7 → 50.9 dB |
| Charade, 4K disc | 1.4:1.0:6:6 | 75% | 49.6 → 47.0 dB |
| John F. Kennedy at Rice, 720p ProRes | 0.9:0.7:4:4 | 87% | 49.7 → 49.2 dB |
| a 4096x3072 film scan | 0.9:0.7:4:4 | 92% | |
| a 2048x1536 film scan | 1.4:1.0:6:6 | 95% | |
| Apollo 11, 720p MPEG-2 | 0.9:0.7:4:4 | 97% | 45.7 → 45.9 dB |
| a 4K HDR film (the first test) | | 101% | −1.3 dB |

So it trades detail for size, and the excerpts that shrank most lost the most: a
quarter smaller for 1.9 and 2.6 dB of low-pass PSNR. On the 4K HDR film SVT-AV1
had already discarded the grain at every CRF from 22 to 32, and denoising saved
nothing. (Charade's 4K excerpt is 5% smaller encoded plainly and 29% denoised: a
source that a plain encode cannot shrink enough may pass the size checks only this
way.)

What settled it was the darkest two 30-second stretches of eleven 1080p films,
encoded at dark bias 50 with and without the denoise, with sizes as a percentage of
bias 100's and the probe's score on the whole film:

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

Nothing was lost to the eye in the eight below 44 dB, compared frame by frame at
the frames where denoised and plain differed most: shadows a little smoother, and
near-black a quarter of a code value off. Above it the denoise did harm: a fast
dark scene in Film Q came out in a grid of blocks that the grain had hidden, and
the digital film lost fine detail (low-pass 57.1 → 55.3 dB) for almost no saving.
So the threshold, a guess from synthetic patterns, happens to fall in the right
place on these films; but the scale is narrow, and Film P, just above it, would
have come out an eighth smaller.

Two constraints shaped the implementation:

1. **Av1an chunks the video, and each chunk restarts at timestamp zero.** A grain
   table with real timestamps would therefore land on the wrong frames if handed to
   the encoder mid-pipeline. So grain is applied *after* encoding, to the finished
   stream, with `grav1synth apply`.
2. **`--fgs-table` is reachable only through the SvtAv1Enc interface**, not through
   `ffmpeg -svtav1-params`. Anything built on `ffmpeg -c:v libsvtav1` cannot load a
   grain table at all.

### The whole-video estimate

With the default estimator, `grain.estimator = "svtfg"`, grain is made after the
encode, on the finished AV1 stream, in five steps (`pipeline.film_grain`). Steps
3 to 5 are as written here with `grain.texture = "estimate"`; the default lag-1
texture redraws the grain and measures its strength differently (see
[Grain texture](#grain-texture)).

1. **Scene starts.** Av1an's scene list from the encode. SvtFgEssential starts
   its analysis afresh at each scene start, and calibration goes scene by
   scene. (`regrain` reads the list kept inside the encode, or finds it again; see
   [Regrain](#regrain).)
2. **Estimate** (`essential.frames_table`). The source's frame times are listed
   (ffprobe, packet times), and the video is cut at scene starts into parts of
   whole scenes. For each part, ffmpeg decodes the source from a seek 3 s before
   the part's first frame, keeps the timestamps (`-copyts`), selects from that
   frame's own time on, and pipes Y4M (8-bit 4:2:0 as it is, anything else as
   10-bit 4:2:0) into
   `SvtFgEssential --strength -1 --seed -1 --keyint 0 --keyframes @cuts`, which
   writes a table entry for every frame. Several parts run at once; their
   entries, in frame order, are the video's table (`grain_frames.tbl`). The
   source is decoded on a hardware decoder where that gives software's frames
   exactly (see [Hardware](#hardware-the-encode-in-software-decoding-where-it-is-exact)).
3. **First write** (`grain.retime`, `grain.apply_table`). The table is retimed by
   the packets of the encoded stream, and `grav1synth apply` writes it into the
   frame headers: the encode with grain, uncalibrated.
4. **Calibrate** (`scenegrain.measure`, `scenegrain.calibrate`). Windows of up to
   4 frames are chosen just after keyframes of the encode, one in every scene
   before any scene gets a second, up to `grain.calibration_frames`. For each
   window one ffmpeg decodes the same frames three times: from the source
   (found by timestamp, as in step 2), from the encode with the grain left off
   (the decoder hands the grain parameters over as side data instead of
   applying them), and from the encode with grain. A plane's grain energy is
   the mean squared difference between the frame and its 3x3 median, at 10
   bits. Per plane, the factor that makes the result match the source is
   √((source − without) / (with − without)) (`grain.strength_factor`): the
   encode keeps some fine texture of its own, and the synthesised grain adds to
   it. The video's factors decide whether to keep grain at all (in `"auto"`, none
   only when luma's is 0: the encode kept all the source's fine texture) and are
   otherwise applied as measured, however small; each
   scene's factors are its own, pulled towards the video's the fewer frames they
   rest on. There is no ceiling: a cap at x2 shipped grain weaker than measured
   without a word (a 4K disc stream denoised before the encode needed more).
   Instead a video factor outside x0.5-x2 is logged as a warning, since it says
   the estimate was off by more than strength, and so are frames whose scaling
   would pass 255, the most AV1 can store.
5. **Final write.** Every frame's entry is scaled by its scene's factors,
   retimed, and written into the encode again (`grain.tbl`): the stream that is
   muxed. The scene list, what made the grain and the factors go into the file
   as an attachment.

Nothing is re-encoded at any step: AV1 grain is parameters in the frame headers.
If the source's frames cannot be matched to the encode's one for one (a
different count), the video falls back to the `"svt"` estimate from samples,
calibrated as one.

**Why SvtFgEssential.** SVT-AV1's estimate on samples gave grain of the wrong
texture. On Film B (35 mm, 1080p), ten 3-second windows were
encoded with the production settings and both tables applied to the same
encode. Measured on the flattest 40% of 16-pixel blocks, against what the encode
lost there (source minus encode, in 10-bit units):

| | factor calibration wanted, Y / Cb / Cr | luma lag-1 correlation, horizontal / vertical | luma σ by brightness, dark to bright (calibrated) |
|---|---|---|---|
| the source's grain | | +0.33 / +0.33 | 7.3, 9.9, 12.5, 12.3, 4.3 |
| SVT-AV1 on samples | 2.26 / 1.17 / 0.88 | -0.08 / -0.04 | 6.2, 6.6, 6.6, 6.6, 6.6 |
| SvtFgEssential | 0.74 / 1.01 / 1.04 | +0.36 / +0.38 | 5.7, 8.9, 13.8, 13.3, 5.3 |

SVT's AR filter had negative coefficients next to each pixel, so its grain was
finer than film's; calibration scales strength and cannot fix texture. Its
strength was the same at every brightness, where film grain peaks in the
midtones; and it came out 2.3 times too weak, past calibration's limit of 2. By
eye, on a white wall and a red sunset sky, it was an even digital speckle, and
SvtFgEssential's the source's coarser clumps.

SvtFgEssential (`--strength -1`) estimates grain from each frame's difference
to a motion-compensated neighbour on flat blocks, fits it per brightness band,
checks the quantised AR filter for resonance and repeating patterns, and
shrinks it until it passes. It re-estimates every 11 frames, blending with what
came before, starts afresh at every keyframe it is given, and writes a table
entry for every frame. Only this tool is taken from Essential: as an encoder it
changes many defaults the CRF and variance-boost settings here were judged with.

**What calibration adds to SvtFgEssential.** The estimator gets right what no
rescaling could: the texture and the brightness profile (the table above). Its
strength, on the other hand, came out differently on every film, and differently
again from scene to scene. These are the factors calibration applied to the
tables of 1.0.0, the release pinned then, with the films encoded as a run encodes
them:

| film | source | luma | Cb | Cr | luma, 10th–90th percentile of scenes |
|---|---|---|---|---|---|
| Film B (10 windows) | 1080p | x0.74 | x1.01 | x1.04 | x0.59–x1.5 (range of windows) |
| Film C | 1080p Blu-ray remux | x0.87 | x0.63 | x1.23 | x0.80–x1.08 |
| Film D | 1080p HDR10 | x1.06 | x1.03 | x0.96 | x0.98–x1.14 |
| Film A | 1080p | x1.19 | | | x1.06–x1.24 |
| Film E (archive footage) | 1080p | x1.19 | x1.28 | x1.37 | x1.10–x1.78 |
| Film F | 720p | x1.23 | x1.52 | x1.53 | x1.14–x1.40 |

Not all of that is the estimator's error. It estimates all the grain in the
source; the encode here keeps some fine texture of its own, and calibration
subtracts that. But that can only lower what the table needs, and four of the
six wanted more luma grain than it gave, and chroma anything from a third less
to half as much again. So the two do different jobs: the estimator says what the
grain looks like, and the source, measured against the result, says how much of
it to put back.

**The result, on a whole film.** Film A (1080p, 157,013 frames, 341
scenes), with SvtFgEssential 1.0.0 and a factor per scene, against its earlier
grain from the `"svt"` estimate's single table, in 20 windows spread over the film,
measured as above:

| | luma σ | luma lag-1, horizontal / vertical | luma σ by brightness, dark to bright | luma σ against the source's, by window |
|---|---|---|---|---|
| the source's grain | 6.26 | +0.41 / +0.48 | 4.9, 9.4, 9.7, 8.0, 8.4 | |
| `"svt"`, one table | 7.10 | +0.04 / +0.06 | 7.1, 7.3, 7.3, 7.4, 7.5 | x0.79 to x3.43 |
| SvtFgEssential, calibrated per scene | 6.25 | +0.41 / +0.49 | 4.7, 9.2, 10.4, 8.4, 9.3 | x0.84 to x1.28 |

The new grain's one window outside that range was the end credits, where the
source has almost no texture (σ 1.6): x0.29, where the old was x2.53.

**Parts.** SvtFgEssential keeps nothing across a keyframe it is given, so parts
of whole scenes, each started at a scene start, join into what one pass over the
film gives. Against one pass over 720 frames with the same cuts, the parts'
scaling functions differed by 0.2% on average (luma 0.01%): a few frames after
each cut, where one pass still carries a little of the scene before. Each part
is decoded from a seek and found by its frames' timestamps (`-copyts`, then
`select` on the first frame's time), so whatever frame the seek lands on, the
part's frames are exactly the encode's. Equal parts would leave processes idle at
the end, so each part takes half of what is left divided by the processes, down
to 600 frames, and the longest go first, which also starts a long take that
cannot be split early. Finished parts are kept, so a stop loses only those in
flight.

**Timing the table.** grav1synth (through av1-grain 0.4.1) gives each frame the
first segment with start <= t <= end, both inclusive, where t is the packet's
timestamp read as milliseconds times 10,000. SvtFgEssential times entry n at
n x 417083 for 23.976 fps, but Matroska rounds timestamps to the millisecond:
frame 3 at 125.125 ms is stored as 125, which is before 3 x 417083 = 1,251,250,
so it took frame 2's entry, and so did about half the frames. The table is
therefore retimed by the packets of the stream it goes into: each run of frames
with the same parameters becomes one segment, from its first frame's timestamp
to one before the next run's. That also covers a variable frame rate and a
video track that starts after its audio. Runs are about ten frames long (the
parameters change every 11 frames), which keeps grav1synth's search, linear
for every frame, from growing with the square of the video's length. A run keeps
its first frame's seed; grav1synth moves the seed on at every frame anyway. On
Film A the per-frame table was 63 MB; retimed, 14,348 segments in 6 MB. Lag-1
texture chooses every frame's seed, so its table keeps a segment per frame
(`retime(..., exact_seeds=True)`), and the patched grav1synth reads it without
searching from the start each time (see [Why grav1synth is patched](#why-grav1synth-is-patched)).

**Calibration's windows.** One factor per video left scenes far apart: in the ten
windows above, SvtFgEssential's luma wanted anything from x0.59 to x1.5, hence a
factor per scene. Measuring every frame would cost more than the estimate
itself (the 3x3 median on 10-bit is about 0.4 core-seconds a 1080p frame, and
the encode would be decoded whole twice), so calibration reads windows. They sit
just after keyframes of the encode, which Av1an puts at every chunk start, so a
seek into the encode decodes nothing extra; the keyframe itself is left out,
since an intra frame keeps more texture than its neighbours.
`grain.calibration_frames` is 4,000 at 1080p, fewer in proportion above. A
scene's factor is pulled towards the video's, in the log domain, by as many
frames' worth as two windows; a scene without a window takes the video's.

A short excerpt can have too few keyframes to fill that: Apollo 11's 87 seconds
had 9, so it was calibrated on 36 frames, and its grain came out 38% strong over
the whole excerpt (JFK's, on 28 frames, 17% weak). When the keyframes cannot fill
the budget, each keyframe's window runs to the next keyframe instead, measuring
every k-th frame with k set to fill it, so each stretch is decoded once. A video
whose keyframes fill the budget, about a thousand of them at 1080p and fewer
above, keeps the short windows. One with fewer, which is most of Av1an's 1080p
encodes, is measured the long way too. That decodes most of the video, and the
encode in both passes, so it takes about three times as long at 1080p.

Longer windows just after each keyframe were tried in place of the long way, since
they decode far less: windows of up to 16 frames, as many as filled the budget. On
Film A (Core Ultra 7 258V, Vulkan decoding) they took calibration from 14 minutes
to 5.6, and its factor for the whole video stayed x1.01. But on 699 held-out
windows, each scene's grain against the source's spread twice as far (0.247
against 0.128, rms of the log), and the error by scene and brightness rose from
0.097 to 0.140. Frames just after a keyframe, which Av1an puts at scene cuts, do
not stand for the rest of the scene.

### Grain texture

With `grain.texture = "lag1"`, the default, SvtFgEssential's table keeps its
scaling curves -- how strong the grain is at each brightness -- as a start, and
everything else about the grain is chosen afresh: its texture, its seeds and its
strength, which also corrects luma's curve
(`scenegrain.apply_lag1`, `texture.py`).

**What was wrong.** SvtFgEssential fits AR coefficients of lag 3: each grain
pixel is a weighted sum of 24 neighbours above and to its left, plus noise. On
fine grain they come out large and of alternating sign. On a minute of Charade
(1963, a 4K disc) a typical frame's luma coefficients summed to 5.5 in absolute
value, the left neighbour weighted 1.02 and the one above 0.83, the one between
them -0.80. The filter's frequency response nearly vanished at a horizontal
wavelength of 5.8 pixels, so it amplified that one frequency about sixty-fold:
the grain was a woven swirl. On the Night of the Living Dead Blu-ray the sum was
2.6, milder but the same kind.

The grain it was fitted to is simpler. In flat areas of both films, the source's
grain (the source minus the encode with its grain off) correlates about 0.5 with
the next pixel and almost not at all with the one after:

| | next pixel | two pixels | three |
|---|---|---|---|
| Charade, the source's grain | 0.57 | 0.03 | -0.06 |
| Charade, SvtFgEssential's grain | 0.59 | 0.04 | -0.15 |
| NOTLD Blu-ray, the source's grain | 0.48 | 0.04 | -0.12 |

That is noise softened by about a 2x2 blur. An AR filter can only match it by
matching the near correlations exactly and ringing beyond them, and the
estimate does exactly that.

**Why ringing shows.** AV1 does not draw grain pixel by pixel. For each frame it
fills one 82x73 template from its seed and the AR filter, and cuts every 32x32
block of the picture from it, at offsets of 0 to 30 pixels in steps of two,
blending two pixels at each seam. Every block is a window on the same 64x64
patch of template, so whatever shape the filter draws there repeats across the
frame. Measured as the strongest autocorrelation more than 6 pixels away, the
source's grain scored 0.024; SvtFgEssential's table drew 0.055 to 0.126,
depending on the seed, on the same flat grey.

The seed decides the template and the offsets, and SvtFgEssential's `--seed -1`
picks seeds "to reduce visible repeating grain patterns". They never reach the
film: grav1synth adds 10956 to a segment's seed for every frame it writes it to.

**What was tried.** Each option was drawn by dav1d on flat grey, and by the
exact generator in `av1grain.py`, which matches dav1d's output at correlation
0.999 (the rest is rounding in the scaling):

- lag 3 fitted over 8 pixels instead of 3, with the filter kept away from
  resonance: no swirl, the right grain size, but small arcs ("v" shapes) where
  strong template values spread through the filter's one-sided tails;
- the same with the tails penalised, and lag 2: fewer arcs, still visible;
- lag 1: the most random-looking, a little crisper than the source's grain;
- no correlation at all: pixel noise, far too fine.

A causal AR filter spreads each value down and to the right only, and the longer
those tails, the more a strong value draws a shape that the template then
repeats. Lag 1 has the shortest. So the texture is lag 1, in the shape
`texture.balanced` gives: left and up weighted alike, the upper-left neighbour
negative so that both diagonals correlate alike (a plain left-and-up filter
leans along one diagonal, 0.20 against 0.11). Its strength follows the source's
measured neighbour correlation, up to `texture.SOFTEST`, 0.45: softer than that,
the tails grow long enough for the template to show again (at 0.59 blotches
repeat plainly). Film grain of 0.5 is drawn a little crisper than it is.

**Seeds.** Even lag-1 grain repeats with a bad seed: one strong clump in the
template becomes a grid of arrowheads, a ring becomes a field of rings. AV1 has
65,536 seeds, and for each of ten softness levels `scripts/grain_seeds.py` scores
them all: first by the template's strongest band-pass response at three sizes
(about 2, 4 and 8 pixels), as z-scores against every seed, the worst size
counting; then the best 2,048 by the far-off autocorrelation of a 512x512 frame
of their noise. The best 256 of each level (the top 0.4%) are
`grain_seeds.json`. A
pixel-level score (the strongest 3x3 clump) let rings through, and keeping 256
of 3,000 let rows of dashes through: the bottom of that pool was merely average.
Ten levels are plenty: a seed's score barely moves with the softness (rank
correlation 0.99 between levels half a step apart, the furthest a scene is from
its own).

Each scene draws its level's pool in its own shuffled order, reshuffled at every
pass, so consecutive scenes do not replay one sequence and a shot longer than the
pool (256 frames, 11 s at 24 fps) does not loop. A pool of 1,024 was tried for
variety, but its bottom showed: on Night of the Living Dead the frame that drew
rank 1,001 had rows of diagonal strokes, rank 148 none. The order is keyed by the scene's
first frame, so a resumed run or `regrain` draws the same, and no frame repeats
the seed before it. The table has a segment per frame, each seed less
grav1synth's 10956, so the stream carries exactly those seeds (with the patched
grav1synth: see [Why grav1synth is patched](#why-grav1synth-is-patched)).

The pool still draws chance shapes. In a 240-pixel crop of Charade, frame 1300's
seed (rank 32) shows faint diagonal lines that the pool's best does not, yet it
scores average or better on every measure tried since: how much the noise leans
one way at 2 to 16 pixels, how much local stroke directions agree, and repetition
in each 240-pixel tile of a whole 4K frame (not just the 512x512 corner the
scoring uses). With nothing that picks such a seed out, the pool cannot avoid
it; a new seed every frame keeps any one shape to a single frame.

Chroma gets lag 1 too, from its own measured correlation, drawn independently of
luma (the estimate's coupling term was fitted to its lag-3 luma). Its seeds
follow from luma's, unscored.

**One curve per scene.** SvtFgEssential estimates again every 11 frames from what
those frames show, and where a source is starved of bits that can swing far within
one shot. In a dark shot of Film B, where the source's own encode drops to about a
fifth of its bits per frame, its luma scaling went from 130 to 12, then to 25,
with no change of light. The grain drawn followed: 1.3 (10-bit rms) for a second,
then 2.5 to 3, against a steady 3.3 that the encode lost. So each scene's frames
now share one set of scaling curves, the median of its frames' curves at every
brightness (`texture.steady`). Grain belongs to the film and the brightness, not
to the moment, and the curve still follows brightness, so a lamp lit in the frame
still gets its own grain. A running median over a second either way was tried:
it kept a short dip and moved a real step early. On a 108-second excerpt of
Film B (2,593 frames, six scenes) the grain drawn now differs from what the encode
lost by 0.096 on average (log ratio, frame by frame), where it differed by 0.127,
and in 23 frames by more than x1.5, where it did in 89; no scene came out worse.
What is left is Av1an's: where it misses a cut, as it did between two dark shots
of Film B, the two shots share a curve.

Frames the estimate gives no grain keep none when they run for 48 frames or
more (two seconds at 24 frames/s): titles on black, say. A shorter run inside a
scene with grain gets the scene's. Within scenes these runs were 13 frames or
longer, the estimate working every 11 frames whatever the frame rate; a first version
gave a scene no grain at all when most of its frames had none, which took the
grain from the last 35 seconds of a 100-second opening that began on titles.

**Strength.** Calibration used to match what a 3x3 median removes, which works
when the synthetic grain has the source's texture. Lag 1 does not: of the same
total grain, the median removes 38% of NOTLD's own, 28% of SvtFgEssential's and
63% of lag 1's. So strength is now matched on total grain, in flat areas: in
each window the flattest quarter of 32x32 blocks (by the spread of the encode
without grain), kept from near black and white where grain clips. What the
encode lost there (source minus encode without grain, each block's mean and
gradient taken out) is matched by what the synthetic grain adds (with minus
without, likewise). Against that ground truth, the factor
each whole-frame filter asked for:

| | flat areas | 3x3 median | minus a Gaussian blur, σ 1 | σ 2 | σ 3 |
|---|---|---|---|---|---|
| NOTLD, SvtFgEssential's grain | 0.96 | 0.96 | 0.90 | 0.82 | 0.78 |
| NOTLD, lag 1 | 0.94 | 0.63 | 0.68 | 0.74 | 0.74 |
| Charade, SvtFgEssential's grain | 1.10 | 0.96 | 0.96 | 0.98 | 1.01 |
| Charade, lag 1 | 1.15 | 0.65 | 0.76 | 0.93 | 0.99 |

No whole-frame filter gets lag 1 right, so calibration reads pixels: each window
is decoded as two pictures side by side, raw, into numpy. The first pass (source
and encode without grain) gives the texture and the strength wanted; the table
is then made lag 1 and written; the second pass (without and with grain) gives
the strength added. A factor above what AV1's 8-bit scaling points can hold
lowers `scaling_shift` instead, each step doubling what a point means. The
measured and drawn correlations go into the file's notes with the factors.

Over the four public-domain excerpts in
[docs/grain-examples.md](docs/grain-examples.md), measured on every 48th frame of
the finished files, the grain put back in flat areas is 101% (Night of the
Living Dead), 94% (Apollo 11), 96% (JFK) and 107% (Charade) of the grain lost. With
0.4.6, which scaled the estimate's brightness curve but never reshaped it, the totals
were much the same (102, 94, 97 and 105%), but not the strength at each brightness:
JFK's flat areas just above black (10-bit luma 64-95, 44% of what was measured) had
twice the grain they lost, 206%, and the grainier ones at 96-127 had 88%.

**Strength by brightness.** So luma's curve is now corrected at each brightness too
(`texture.Sums.shape`, `texture.bent`). The same flat blocks, lost and added grain
alike, are also summed by the block's mean in the encode, in 64 bins over the 10-bit
range. Once the scene's factor is taken out, what is left of lost over added in each
bin bends the curve there: first for the whole video, then for each scene around the
video's shape. A bin shares its neighbours' blocks (a Gaussian of 16 levels) and
carries 64 blocks' worth of "leave it as it is", so a handful of blocks bends nothing
much, and no bin moves more than three times up or down. The bent curve is then
scaled so that, over all, it adds what was lost. It gets a point at every bin centre,
and the points it misses least are dropped until AV1's 14 are left.

The bins' width and the last scaling matter where grain rises steeply, as it does in
JFK just above black. With 32 bins, a Gaussian of 32 levels and no scaling, the many
near-black blocks, which had lost hardly any grain, pulled the grainy levels beside
them down, and the total fell to 86%. Now, by luma band, what was put back:

| | share of flat blocks | 0.4.6 | curve corrected (0.4.7) | one curve per scene (0.4.8) |
|---|---|---|---|---|
| JFK, 64-95 | 44% | 206% | 104% | 109% |
| JFK, 96-127 | 52% | 88% | 95% | 96% |
| JFK, 128-159 | 4% | 80% | 95% | 96% |
| Charade, 64-127 | 79% | 103% | 106% | 106% |
| Charade, 128-191 | 18% | 107% | 105% | 106% |
| Charade, 192-255 | 2% | 119% | 113% | 110% |
| Night of the Living Dead, 64-127 | 31% | 110% | 98% | 98% |

Charade's darkest areas are the one step back from 0.4.6. With one curve per scene
(0.4.8, "One curve per scene" above), JFK's near-black areas, which lose the least
grain, get a little more.

Ten excerpts of 449 to 1,200 frames from ten videos, nine in 1080p and one in 4K
HDR10, were given grain three ways on the same encode. They were measured on every
fourth frame, without the frames calibration reads. The error is the rms, over scenes
and bands of 64 luma levels weighted by their flat blocks, of the log of the grain
added over the grain lost:

| | mean error | the 4K HDR10 excerpt |
|---|---|---|
| SvtFgEssential 1.0.0, a factor per scene | 0.114 | 0.419 |
| SvtFgEssential 1.1.0, a factor per scene | 0.105 | 0.339 |
| SvtFgEssential 1.1.0, and the curve corrected | 0.071 | 0.106 |
| the same, with one curve per scene (0.4.8) | 0.067 | 0.118 |

Eight came out better than with 1.0.0 and a factor per scene, two worse (0.029, then
0.043; 0.072, then 0.091). With the wider bins and no scaling the nine 1080p excerpts
had a smaller error, 0.059 on average against 0.067 now, and the 4K one a much larger,
0.246. An excerpt gives calibration a few dozen frames at most, and a finer correction
follows their chance more closely; whole films, below, came out better with it.

With one curve per scene, five excerpts came out better (the largest step 0.103 to
0.049, in an excerpt of eight scenes), and three worse: the black-and-white film's
0.103 became 0.154, the 4K one's 0.106 became 0.118, and one 0.055 became 0.066.

What is left is mostly in brightnesses few flat blocks have. In the 4K excerpt, areas
at 704-735 got 3.5 times the grain they lost (0.27, rms, 10-bit), in 0.2% of the
scene's flat blocks, of which calibration had seen two. Both are less than one 10-bit
level, so it was left alone.

Two whole films, 87 and 109 minutes in 1080p, were then given new grain with
`regrain` and measured the same way on 699 windows of 4 frames each, none of them
calibration's. Here 0.4.6 is 1.0.0 with a factor per scene, and 0.4.8 adds one
curve per scene:

| | black and white, 0.4.6 | 0.4.7 | 0.4.8 | colour, 0.4.6 | 0.4.7 | 0.4.8 |
|---|---|---|---|---|---|---|
| mean error | 0.557 | 0.237 | 0.256 | 0.175 | 0.085 | 0.097 |
| added against lost, darkest band (luma 64-127) | x1.61 | x1.07 | x1.12 | x1.04 | x1.02 | x1.02 |
| added against lost, luma 192-255 | x0.83 | x0.98 | x0.96 | x0.94 | x1.01 | x0.99 |
| a scene's luma as a whole, spread | 0.187 | 0.085 | 0.086 | 0.266 | 0.131 | 0.128 |

One curve per scene leaves each scene's strength as it was and costs a little at
each brightness: a frame no longer gets a curve of its own. That is the price of
grain that does not flicker within a shot.

With the wider bins and no scaling the mean errors were 0.249 and 0.087.

The spread is the rms over scenes of the log of added over lost. The black-and-white
film's error is the larger because more than half of its flat blocks are near black
and lost little grain (1.4, 10-bit), where a small difference is a large ratio.

Chroma keeps its one factor per scene and plane: correcting it by luma's brightness
helped some excerpts and hurt others.

**What it guards against.**

- *Grain or none.* A video gets no grain, in `"auto"`, only when its encode lost
  none in flat areas. A chroma plane gets none when it lost less than 0.5 (rms,
  10-bit), as a black-and-white film's does (0.01-0.04): at `scaling_shift` 11
  AV1 draws nothing below a scaling of 3 and 0.1-0.3 at 3-4, so grain that weak
  cannot be drawn to measure. Otherwise the
  lost grain is put back at its own strength, however weak, since calibration
  matches it. There used to be a cutoff, at 1.5 (rms, 10-bit) of lost luma
  grain, and before it x0.15 of the estimate. Neither was measured, and grain
  jumped across it from none to full strength: a 4K web release that lost 1.48
  got none, Film O at 1.77 all of it, and Film L's Cb grain (1.49-1.53) went on
  and off with the dark bias. At 1.5 the grain is about a third of an 8-bit
  level.
- *Strength before calibration.* The estimate's scaling was set for its own
  filter, which amplifies noise more than lag 1 does (Charade's about twice
  in amplitude), so each scene's scaling is first multiplied by the ratio of the
  two filters' gains. The uncalibrated table is then about as strong as the
  estimate's (and stays so with `grain.calibrate` off), and a calibration factor
  far from 1 still means the estimate was off, as before.
- *Picture taken for grain.* A block counts as flat when, with a plane taken out,
  the grain-free encode's spread in it is in the frame's flattest quarter and at
  most 24 (10-bit rms; the quarter cut at 11.5 and 13 on the two films, the median
  block about 16), so a frame of foliage measures nothing. A scene with fewer than
  16 flat blocks takes the video's measure; a video with none takes the estimate's
  own texture (`apply_estimate`).
- *Offsets taken for grain.* An encode shifts a flat block's brightness a little,
  or bends a gradient across it, and the difference from the source then holds
  more than grain. With one mean taken out over all blocks, that counted as lost
  grain: on seven grainy 1080p films it was 1-5% of luma's but 10-20% of
  chroma's (0.5-0.9 rms, 10-bit, about the chroma cutoff itself), and it made the
  grain look coarser (neighbour correlation 0.70 where it was 0.59). So each
  block's mean and gradient are taken out first (`texture.detrended`). Measured
  so, the lost grain agrees with the source's texture energy less the
  encode's (which no offset reaches) within 3% in luma and 5% in chroma. Where
  the encode keeps texture of its own the two part: on a 4K web release, 1.27
  against 1.07 in luma, its Cr 0.44 where it read 0.64 before, below the chroma
  cutoff.
- *Frames out of step.* If the source's frames are one off the encode's (a
  stream-copied excerpt that starts with frames ffmpeg drops), the difference is
  motion: on Charade a frame's offset turned 9.9 of grain into 16.7. Each window's
  source frames, low-passed to 4x4 means, must match the encode's frames at their
  own place at least as well as the frames before or after; a window that does not
  is left out of both passes. A still shot matches every offset alike, and there
  an offset does no harm.
- *Odd sizes.* Both pictures are cropped to even width and height before they are
  put side by side, so the 4:2:0 planes split cleanly.

`grain.texture = "estimate"` keeps SvtFgEssential's coefficients and seeds, and
calibration on the 3x3 median, as before.

### Regrain

Grain is parameters in the frame headers, so `autotranscode regrain` gives a
finished encode the current grain without encoding it again: the video track is
taken out, the table estimated and calibrated as above, written in with
grav1synth, and the file remuxed with every other track in its place and the
timestamps as they were. Applying a table over an earlier one gave, frame for
frame, the pictures of applying it to the encode without grain. The new file
must have the same tracks, the same video packets and the same length before it
replaces the old one.

**Staging.** Unstaged, a regrain reads the source in full three times (frame
times, cuts, estimate) and seeks into it for calibration, reads the encode twice
(the track taken out, the remux), writes the new file, and reads both again for
the check: tens of gigabytes for a 1080p film, much of it seeking between
several places at once. With `[staging]` on, it copies the source (`run`'s copy,
reused), takes the encode apart in one read (one ffmpeg, two outputs: the video
track, and every other track with the chapters and tags), puts the new file
together from the parts, and writes the checked file back beside the old one
before renaming it over: one read of each and one write. The source's copy goes
once the final grain is written; the track taken out stays to the end, since the
remux takes the video track's tags from it and the check counts its packets. So
the peak is the source, both video tracks and the rest: 26 GB for Film A.

**Putting the file back together.** Every track's dispositions are set by hand:
writing the other tracks on their own, ffmpeg marks the first of several
subtitle tracks default when none is (setting any one disposition turns that off
for the whole file). The check compares dispositions, each audio and video
track's start time and the chapters too. Five files taken apart and put together
again (Film I's 42 tracks and 38 chapters, fonts, PGS subtitles, audio
starting 54 ms before the video) came out with every track's packets, every
attachment, tag and disposition as they were.

**Scene cuts.** Every encode keeps its cuts inside it, as a Matroska attachment of
a few kilobytes (`autotranscode-scenes.json`, written in place by mkvpropedit
after the mux), which `regrain` reads if it fits the video's frame count. Without
it, Av1an's list has gone with the work directory, so regrain finds the cuts
itself (`cuts.py`) and attaches them. Av1an's detector is the av-scenechange
crate (0.24.1 in Av1an 0.6.0's lock file); the crate's own command-line tool,
given Av1an's options (`--min-scenecut 24 --speed 0`), reads Y4M, so it can be fed
by a hardware decoder, five minutes of video a part, a part per core. Its cuts
were Av1an's frame for frame in all six parts of Film A tried (120
cuts). At 4K Av1an detects on frames shrunk to `encode.sc_downscale_height`
(1080) by VapourSynth's Bicubic, whose defaults are b = c = 1/3; ffmpeg's `scale`
with `flags=bicubic:param0=1/3:param1=1/3` stands in for it. On Film G (2160p
10-bit HEVC) that gave the same 83 cuts as Av1an; unshrunk, it missed two.
Without av-scenechange, regrain falls back to Av1an's detection.

**What made the grain.** The attachment also names the method: `svtfg`, the
Essential commit, `lag1` with lag-1 texture, and a revision of the code around the
estimate, as in `svtfg 2a341eb3ac21 lag1 r2` (`pipeline.grain_method`). `regrain`
leaves an encode whose grain the current method made, read from the attachment alone
at the head of the file, so a library-wide regrain of several days, stopped, starts
again where it was, and files `run` encoded since are left alone. A new Essential
pin makes every encode due again, and so does a new revision
(`pipeline.GRAIN_REVISION`). The revision is raised by hand, for a change to
calibration, texture or seeds that is worth a library's regrain: without it the
correction at each brightness would have left 0.4.6's encodes alone, since
calibration's code was not part of the name. The method is kept in the file rather
than in the ledger, whose older versions dropped an entry with a field they did not
know (and so, saving, lost it); the ledger now leaves such fields out instead.

**How the encode was made.** The same attachment keeps notes that decide nothing
(`pipeline.film_notes`): the autotranscode version and date, SVT-AV1's version,
its full parameters, the pixel format and any filters; the source's name, size,
codec, frame size and rate, bitrate and transfer; and calibration's factors as
measured, as applied, scene by scene, with the frames that hit 255. A few hundred
bytes and some per measured scene. Without them, nothing told later which encodes
a setting touched or how often a limit bit: the grain in the stream is the
estimate times the factor, and the estimate is not kept. `regrain` keeps the
encode and source notes, replaces the calibration and adds the day it ran.
Read them with `mkvextract video.av1.mkv attachments 1:notes.json`, after
`mkvmerge -i video.av1.mkv` gives the attachment's ID.

A stopped regrain keeps what it has done: the cuts as soon as they are found
(`regrain-scenes.json` in the work directory), the track taken out with a note of
the file it came from (size, time, track), the estimate's finished parts, and
the staged source.

### Speed on the RK3588

The estimate's speeds here are SvtFgEssential 1.0.0's. 1.1.0 takes about half the
CPU time on x86 (see [Why SvtFgEssential is pinned](#why-svtfgessential-is-pinned)).
Here the gain depends on the video. On the four public-domain excerpts, one run each,
four processes, decoding included:

| excerpt | 1.0.0, frames/s | 1.1.0 |
|---|---|---|
| Night of the Living Dead, 1080p H.264 | 84 | 130 |
| Charade, 4K HEVC 10-bit | 14 | 20 |
| JFK at Rice, 720p FFV1 4:2:2 10-bit | 40 | 48 |
| Apollo 11, 720p MPEG-2 4:2:2 | 43 | 37 |

**The estimate.** SvtFgEssential's automatic analysis is single-threaded: 20
frames/s for 1080p on one Cortex-A76, 25 for 8-bit input, decoding included, so
one process runs per big core. Equal parts left cores idle at the end: Film A
in 14 parts for 4 processes spent the last 8 of its 31 minutes with half
of them waiting. With the shrinking parts, a simulation of that film's shape (341
scenes, three long takes) took 26.4 minutes against an ideal 26.2, and never
above 26.8. The little cores do not pay: they already carry the decoders at about
40% each, and four more SvtFgEssential processes on them made 5 frames/s each
while slowing the four on the big cores from 25 to 21: 104 frames/s in all
against 100.

On x86 without hyper-threading the slower cores do pay. On a Core Ultra 7 258V (4
P-cores, 4 E-cores), one process per core on all eight gave 323 frames/s at 1080p
and 54 at 4K on QSV; four on the P-cores alone were 20% and 19% slower, and 9%
with software decoding. Ten or twelve processes gained 4% at most. CPUs with
hyper-threading, where this means a process per thread, have not been tested.

**Scene cuts.** Av1an decodes in software, and the detector itself barely uses a
second thread. Film A, 1080p H.264:

| | frames/s |
|---|---|
| Av1an, one five-minute part (all eight cores busy) | 120 |
| Av1an, four parts at once | 139 |
| av-scenechange on h264_rkmpp frames, unpinned (the scheduler keeps it on the A55s) | 56 |
| the same, on one A76 | 94 |
| the same, on all four A76s | 170 |
| four parts at once, one per A76 | 250 |

On Film G (2160p 10-bit HEVC), four parts of 3,600 frames: Av1an 8.4 frames/s,
av-scenechange on hevc_rkmpp 58 (38 unshrunk). Detecting at 540 lines instead of
1080 was four times slower in Av1an, its downscaler costing more than the
detection, for the same cuts.

**A whole film.** Film A was first regrained in 1h19m: 22 minutes of
scene detection (Av1an's, as a run makes it), 31 for the estimate (84 frames/s
over four processes of 37 MB each), 20 for calibration (856 windows, every
scene), and the rest taking the track out and remuxing. With the cuts found by
av-scenechange and the other changes above, 1h01m: 12 minutes to find the cuts
(212 frames/s; the same 341 scenes, every one on a keyframe of the original
encode), 26 for the estimate (99 frames/s), 16 for calibration, and three
minutes to remux, attach the cuts and check. Its factors came out as before (luma
x1.19). An encode that carries its cuts skips the detection: about 49 minutes.

**Calibration's threads.** Each window is one ffmpeg that lives about a second:
the source decoded on the video engine from 3 s before, the encode twice with
dav1d, and the graph measuring all three. At ffmpeg's defaults dav1d and the
graph each start a thread per core, so four windows at a time kept about 24
threads waiting for the 8 cores (a load average above 20). On 200 of Film A's
856 windows, per window:

| windows at a time × dav1d / graph threads | s a window | threads waiting | CPU busy |
|---|---|---|---|
| 4 × default (before; 4 runs) | 1.08–1.11 | 24 | 98% |
| 4 × 2 / 2 | 0.92 | 10.5 | 92% |
| 4 × 1 / 1 | 1.00 | 6.7 | 67% |
| 4 × 2 / 1 | 1.02 | 7.5 | 72% |
| **8 × 1 / 1 (3 runs)** | **0.89–0.91** | 11.5 | 99% |
| 8 × 1 / 2 | 0.90 | 16.9 | 99% |
| 6 × 1 / 2 | 0.89 | 12.6 | 99% |
| 6 × 2 / 2 | 0.92 | 13.7 | 99% |
| 12 × 1 / 1 | 0.90 | 16.0 | 99% |

The graph's threads are what count (the 3x3 median and psnr on 10-bit); dav1d's
hardly do, its frames being few. Once the cores are full the split no longer
matters, so calibration runs a window per core, single-threaded: 18% faster,
about 13 minutes instead of 16 on this film, with half the queue. The results
agreed with the old setting's to 1e-9 (they differ in the last digits from run
to run anyway: windows are summed in the order they finish).

### The old grain detector

`measure` scores each file by the mean PSNR between it and a reference-denoised
copy; lower means more grain. Only `grain.estimator = "grav1synth"` and
`grain.denoise_before_encode`, on by default, still use it. A visibly grainy 4K
HDR title scored 46.0 dB and was called clean against the default 44 threshold:
hqdn3d leaves structure that survives any encode, so the score moves little with
grain. On eleven 1080p films it still ranked them usefully, from 40.2 dB for heavy
35mm grain to 46.3 for a digital film (see the denoise table above).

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
   │      └── retime ................... a segment per run of equal frames, timed
   │                                     by the encode's own packets
   │
   ├── grav1synth apply -g grain.tbl ... write grain into the bitstream
   │      └── calibrate ................ measure windows of every scene against the
   │                                     source; lag-1 texture and seeds; rescale
   │                                     each scene, luma also at each brightness;
   │                                     rewrite
   │
   └── ffmpeg mux ...................... + audio, subtitles, chapters, metadata
          ├── mkvpropedit .............. the scene cuts, kept in the file
          └── output.av1.mkv
```

Only the short analysis excerpts ever touch the disk as lossless files.

The mux comes last, so a track it cannot take -- MP4's mov_text text, or 5.1(side)
audio on a mainline ffmpeg -- used to fail the file after the whole encode. Before
anything else, the mux command runs on the first 5 seconds of the source, with a
small black FFV1 clip in place of the encode: the video is copied whatever it is,
so what is tested is the source's audio, subtitles, fonts and chapters.
With the mov_text conversion switched off, a test MP4 failed it in 0.14 s with
ffmpeg's own message. All 397 files `run` would pick up in a test library passed:
median 0.65 s, slowest 6.1 s.

ffmpeg's own limits did not end it in time. `-t`, on the input or the output,
ends a stream only once that stream passes the mark, so a PGS subtitle track with
nothing early sent the demuxer through the whole file for one: 197 s on a 42 GB
remux with 13 such tracks, `-shortest` or not. So `mux_until` stops ffmpeg
itself, once 5 s of output is muxed or, as the output time can stay N/A while
the muxer waits to interleave sparse tracks, 5 s after writing begins. The
header is only written once every encoder has started and the muxer has taken
every track, which is where these failures happen.

The encode always starts at 0, and ffmpeg shifts each input of the mux to start
at 0 as well. A source whose video starts after its audio would lose the gap, so
the mux puts it back with `-itsoffset`: a test file with video at 0.500 s came out
at 0 without it. 30 of the same 397 files have such a gap, 22 under 50 ms
and the longest 120 ms.

ffmpeg copies each track's tags, mkvmerge's statistics (`BPS`, `NUMBER_OF_BYTES`,
`NUMBER_OF_FRAMES`, `DURATION`, often with a language suffix) among them. On a
track converted to Opus they describe the track it replaced: Film S's
Opus track claimed 3.9 Mb/s and 3.5 GB, the DTS-HD MA figures, and Jellyfin shows
the bitrate. The mux deletes them on every track it re-encodes. Copied tracks keep
theirs, which still hold.

## Quality scales with resolution

CRF is a quality target per *coded pixel*, and a pixel is not a fixed amount of
screen: at 576p each one is magnified several times more than at 2160p. Hold CRF
constant across a mixed library and the small files come out looking the worst,
which is the usual reason people conclude AV1 is weak at low resolution.

`encode.crf` is therefore the value for a 4K source and the most any source
gets; smaller sources get less along a curve over width:

```
crf = clamp(24 + 3.5 * log2(width / 720), 23, 30)     at crf 30, in 0.25 steps
```

The points it passes through were found by eye. 4K blocked in fog above 30.
1080p was blocky in a dark scene at 32 and held at 30; 29 is margin. 720p at 27
and SD at 24 looked like their sources, though nothing higher was tried there.
Those three lie on a log line, 3.4 to 3.6 CRF per doubling of width; 4K sits
below it, which is what the cap at 30 is for. The curve reaches it at about 2360
wide, so 1440p gets 30 too. The settings (`crf_per_doubling`, `crf_drop_at_720`,
`crf_max_drop`) are relative to `encode.crf`.

Other settings change by band, because what fixed blocking at one resolution lost
at another:

| source | CRF | variance boost | dark bias | ac-bias | temporal filter |
|---|---|---|---|---|---|
| 4K | 30 | 2 | off | 1 | 1 (weak) |
| 1080p | 29 | off | 50 | 1 | 1 (weak) |
| 720p | 27 | off | off | off | default |
| 576p and below | 23-25.75 | off | off | off | default |

- **Variance boost** spends more bits on flat areas. It was the only thing that
  cleared blocking in fog and on flat paper in a grainy 4K HDR film. Below 4K it
  lost at every resolution tested: the same size bought a worse picture.
- **Dark bias** (`encode.luminance_qp_bias`, SVT-AV1's `--luminance-qp-bias`)
  lowers the QP of dark frames. A grainy 1080p film smeared its shadows into
  blocks in a dark scene at CRF 32, and neither more bits nor variance boost fixed
  it. Bias 100 at CRF 37 did, for 1.32x the size of CRF 32 without the bias. Bias
  25 or 50, at the lower CRFs needed to match it in that scene, cost more. The
  bias works on whole frames, so a dim video pays for it on most of them.

  Those judgements were made without grain synthesis. With synthesised grain
  drawn over the encode, CRF 29, the two darkest 30-second stretches of eleven
  1080p films (x264 encodes and Blu-ray remuxes, from 1963 black and white to a
  2021 digital production) settled it at 50:

  | bias | size vs 100, median (range) | blocking |
  |---|---|---|
  | 100 | 100% | none |
  | 50 | 85% (76-93%) | none |
  | 35 | 73-89% (three scenes) | one of the three |
  | 0 | 56% (36-78%) | three films |

  The three at 0: the original red wall, a blue-black shadow (visible brightened
  3x, faint at 1.6x), and a fast dark scene in a remux, a 64-pixel grid faintly
  visible even unbrightened. 50 looked like 100 in all three. The saving
  is largest where the bias cost most, on grainy and dim films (bias 0 took one to
  36% of 100's size), and smallest on clean ones.
- **ac-bias and a weak temporal filter** (`encode.ac_bias`, `encode.tf_strength`)
  finished the job variance boost started on the 4K film's fog, which it had
  left blotched: grain smeared into patches tens of pixels across, some of them
  tinted. SVT-AV1's temporal filter averages neighbouring frames' grain into
  exactly those lumps, and ac-bias keeps the encoder from flattening what
  remains. Strength 1 with ac-bias 1 cleared it where CRF 26 and stronger
  variance boost did not; turning the filter off scored higher but looked worse
  in motion. The whole film came out 1.17x the size (82.5% saving instead of
  85%), better in 148 of its 159 three-second windows and never worse by more
  than 0.2 dB. At 1080p the default filter wiped rain out of a second film, and
  CRF 37 smeared faces; strength 1 and ac-bias 1 brought the rain back and CRF 30
  the faces, for 2.5x the bits on its worst stretches. A tf strength of -1 leaves
  the encoder's own default.

These settings take either one number for every source or a table keyed by the
lowest width of each band: 3000 for 4K, 1700 for 1080p, 1100 for 720p, 0 below.

`--crf` still moves everything at once, because the curve is relative to it.
Both the curve and the bands go by **width**: a scope film is cropped to its
picture, so a 4K print can be 3840x1600 or 3836x2072, and going by height would
treat it as 1080p and under-encode it. A picture narrower than 16:9 goes by its
height instead: 4:3 HD at 1440x1080 counts as 1920 wide and 960x720 as 1280.
Non-square pixels count at their shown width, so HDV's 1440x1080 is 1920 wide,
and a DVD counts as 1024 (576 lines) or 853 (480) whatever its shape. Set
`crf_per_doubling` and `crf_drop_at_720` to 0 for one CRF everywhere.

Each row was tuned on one film, so it is only as good as that film was typical;
`autotranscode sample` exists to check it against the rest of a library.

## Why PSNR is not trusted

A 4K HDR encode at CRF 32 scored 50.8 dB luma PSNR — "visually lossless" by the
usual reading — and was visibly blocky in flat areas, with its grain gone. Two
things fooled PSNR:

- **Grain swamps the error.** An encoder that strips grain leaves an error the
  size of the grain at every pixel. The block steps and banding it leaves behind
  are one or two 10-bit code values tall — invisible in that sum, obvious to the
  eye across a flat sky. XPSNR, which weights flat regions up, fares no better:
  it reads the source's grain as texture and forgives errors there.
- **ffmpeg pairs frames by timestamp**, and Matroska rounds timestamps to whole
  milliseconds. Two muxers can round the same frame to 41 and 42 ms, and a frame
  one millisecond late is compared with its predecessor. On the test film that
  produced frames scored at 10 dB that match at 43.7 once paired by index.

So `verify` pairs frames by index, and measures:

- **Low-pass PSNR** — the structural measure. Both files get a slight blur
  (Gaussian, sigma 2), which removes the 1-2 pixel grain and keeps anything 8 px
  and up, then PSNR at 10-bit. What remains is blocking, banding and lost detail,
  with the grain factored out. On the test film, CRF 32 → 27 → 22 moved its 5th
  percentile 51.2 → 52.4 → 53.6 dB, in step with what the eye saw at the worst
  frame.
- **Grain retained** — what a 3x3 median removes from the encode, as a fraction of
  what it removes from the source, with synthesised grain *on*. A median keeps
  step edges, so block edges do not count as grain. The measure has a floor: the
  median also removes fine edges and text, which survive, so an encode with no
  grain left reads well above zero (38% on the test film, at every CRF from 32 to
  22).
- **XPSNR**, for reference only, for the reasons above. It is 8-bit because
  ffmpeg's `xpsnr` is broken for high bit depth (a 10-bit file against itself
  scores 9.98 dB, in ffmpeg 7.1 and jellyfin-ffmpeg 8.1 alike).

Both PSNRs are measured with synthesised film grain switched off in the decoder,
so they score the encode underneath; random synthetic grain never matches the
source pixel for pixel and would otherwise penalise the very fix for lost grain.

### Checking quality

`verify` reports low-pass PSNR, which leaves the grain out (watch its 5th
percentile), how much of the source's grain the encode has (an encode with none still reads around 40%, so read it as
"floor = none, ~100% = like the source"), and snapshots of the worst frames of
both files.

```bash
autotranscode verify SOURCE ENCODED --snapshots ./snaps
autotranscode sample /media/videos -n 3 --minutes 4 --out ./samples
```

`sample` draws `n` files per resolution band, skips openings and end credits,
encodes a few minutes of each with the live config, and writes a `report.md`
with bitrates, savings, scores and snapshots side by side. Run again with the same
`--out`, it finishes the same draw; without `--out`, every run draws anew.

`estimate`'s ranking is good for ordering a library; its numbers are rough.
Files it predicts will miss the minimum saving are skipped without encoding.

## Hardware: the encode in software, decoding where it is exact

**The encoder is SVT-AV1, on the CPU.** The RK3588 this was built on has no AV1
encoder (its video engine encodes H.264, HEVC and MJPEG). GPUs that have one are
not used either: every quality setting here was judged on SVT-AV1 options
(variance boost, `--ac-bias`, `--tf-strength`, the luminance bias) that hardware
encoders do not have.

**Av1an decodes in software**, and that is no loss: at preset 4 the encoder
spends about 151 ms on a 1080p frame against 8.7 ms for a single-threaded
decode, and av1an-core 0.6.0 has no way to ask for hardware decoding anyway.

**The passes autotranscode runs itself decode on hardware where it is exact**:
scene cuts, the grain estimate and calibration, and `verify`, which between them
decode the source several times over. Each compares the source with its encode
pixel by pixel, or finds a stretch of it by its frames' timestamps, so a decoder
only close to software's frames would be wrong where it matters.
`machine.hardware_decode = "auto"` tries, in order, Rockchip's decoders
(`h264_rkmpp`, `hevc_rkmpp`), NVIDIA's (`-hwaccel cuda`), Vulkan video (Intel,
where the driver offers it: "Vulkan on Intel", below), Intel's Quick Sync
(`h264_qsv` and the rest), VA-API (AMD, and Intel after QSV) and VideoToolbox
(macOS), each only if the build has it and its device opens. Vulkan's device opens
without video decoding too, so for Vulkan the driver has to offer the codec. H.264,
HEVC and AV1 are tried: their standards define the decoded picture exactly,
where MPEG-2 and VC-1 allow decoders to differ. AV1 is decoded two ways, with
its film grain and without it (the XPSNR and low-pass passes, and calibration's
grainless stream); only the second goes to a hardware decoder, and the grain is
always drawn by dav1d ("AV1 on the video engine", below).

**The check.** 48 frames from the start of the video and from a seek at 30% and
at 70% of it, decoded by the decoder and by software and compared frame by
frame (framemd5, in the source's own pixel format, with the file's own
timestamps). The start is decoded without a seek, as XPSNR, low-pass PSNR and
grain retention decode it: they pair frames by their place in the video, so a
decoder giving one frame too many or too few there would put every pair out of
step without failing. The first decoder
that matches is used for that video; one that differs, or fails, is logged and
the next tried, and with none left the video is decoded in software. Every
hardware decode that seeks keeps the file's timestamps (`-copyts`), as the check
does: counted from the seek instead, `hevc_qsv` and `h264_qsv` gave one frame
too many at the start, which put the grain probe's windows a frame off
software's. ffmpeg's own H.264 decoder goes to software by itself where
`-hwaccel` cannot take a file (10-bit H.264 on Intel VA-API), so such a file
passes the check and the log names a decoder it is not using; the frames are
software's. Vulkan, which has QSV after it, has to show first that a frame of the
video comes out on its device (`verify._decode_on_vulkan`).

**A decode that fails later runs again in software.** The check covers three
stretches, and a decoder can still fail past them: a seek it cannot take, a
frame it cannot decode, no memory left, a device lost. Left to itself ffmpeg
drops a frame that fails to decode, goes on and exits 0, and a part that takes
a set number of frames then takes a later one in its place. So hardware decodes
run with `-xerror`, which makes any such error fail the command, if the decoder
reports it. Rockchip's mostly do not when they run out of addresses, which takes
more 4K streams at once than autotranscode decodes by itself ("AV1 on the video
engine", below). When a pass, a part or a calibration window fails while it
decodes on hardware, it is run again in software, still with `-xerror`, which
tells whose failure it was:

- The retry succeeds: the decoder was to blame. The retry's result is used, and
  the file goes on to the next decoder that passes the check, or to software
  when none is left. Where a command decodes several files on hardware, all of
  their decoders are passed over, since which one failed cannot be told.
- ffmpeg fails again: the files have decoding errors of their own (a broken
  recording), or something else is wrong, such as a full disk. `-xerror` is one
  option for the whole command, so a software-decoded source with errors fails
  it as well. The files are decoded in software for the rest of the run, without
  `-xerror`, which goes past such errors as a run without hardware does, and the
  work is done a third time that way.
- A frame count comes out wrong again: the source's timestamps, not the decoder.
  The failure stands and the decoders are kept.

Parts running at once fail alike, and the log says so once.

A stop (Ctrl-C) during the retry blames nothing. A decode that hangs is caught
only in calibration, where each window has a time limit.

**Times in the parts' Y4M.** Scene detection and the grain estimate decode a video
in parts, found by the file's own timestamps (`-copyts`), and ffmpeg rounds a Y4M
output's times to whole frames. One film's video starts at 21 ms, after its audio,
which is half a frame at 23.976 fps (20.85 ms). Every frame then fell on the edge
between two, Matroska's rounding to the millisecond tipped 43,367 of 148,688 onto
the same one as the frame before, and `-xerror` failed each part with
"Non-monotonic DTS; previous: 2, current: 2", in software too. The frames
themselves were right, but the film was decoded in software from there on. Each
part's times now count from its first frame (`setpts=PTS-STARTPTS`, after the
selection), which leaves them a fortieth of a frame off at most. Numbering the
frames instead (`setpts=N`) would also hide frames that come out in the wrong
order, which `-xerror` is there to stop at (see Rockchip's below).

`h264_qsv` cannot seek into an open GOP: on iHD 26.3.5 it fails with
"video_get_buffer: image parameters invalid" when the decode starts at a
non-IDR keyframe with no IDR frame since the start of the stream, which Blu-ray
H.264 often has. From the start of the file it decodes those frames exactly. A
video that is all open GOPs fails the check, and goes to VA-API, which seeks
there correctly. Vulkan does too, and where it is on it comes before QSV: from 21
starting points in an open-GOP H.264 clip, Vulkan and VA-API were exact at every
one and QSV failed at 19. One whose IDR frames happen to fall where the check seeks
passes it, and moves to VA-API at the first part that fails. HEVC open GOPs
(CRA frames) decoded exactly on QSV, VA-API and Vulkan from every seek tried.

On an RK3588 the Rockchip decoders were checked more thoroughly before this
existed: `h264_rkmpp` matched software on every frame of two films, and
`hevc_rkmpp` on 1,920 frames of four (8- and 10-bit, 1080p and 4K, HDR10 and
Dolby Vision; 96 frames at five points of each, every one from a seek). There a
decode feeding Y4M runs at about 240 frames/s at 1080p and 65-78 at 4K, against
115 for one software thread at 1080p. NVDEC, VideoToolbox and VA-API on AMD go
through the same per-video check; they have not been measured here. The Rockchip
figures predate the check comparing the file's own timestamps.

**Rockchip's H.264 output order.** MPP's H.264 decoder (jellyfin-ffmpeg 8.1.3,
MPP `jellyfin-mpp-next` 848b885) hands a frame out as soon as its picture order
count is at most the last one out plus `poc_interval`, which starts at 2 and
drops to 1 only once it has seen an odd step (`output_dpb_normal` in
`mpp/codec/dec/h264/h264d_dpb.c`). Most encoders count in steps of 2. One that
counts in steps of 1 and opens with I 0, P 2, B 1 gets the P out before the B
is decoded: frames 0, 2, 1, then the right order from there, `poc_interval`
being 1. ffmpeg's muxer then sees timestamps going back, and under -xerror the
decode fails with "Non-monotonic DTS; previous: 2, current: 1"; without it,
ffmpeg exits 0 with the two frames swapped. Some Blu-ray H.264 counts in steps
of 1 and opens that way. From 30 seeks into such a video none came out of
order, and the regrain's passes start 3 s before the frames they take, so a
swap there would fall in what they drop. At the start of the file the per-film
check fails (`CHECK_AT` starts at 0), so these videos decode in software. Before
0.4.0 the check began at 30%, with no -xerror, so a swap at the start went
unseen; on a film opening with identical black frames it changes nothing.
HEVC is not affected: MPP's H.265 decoder bumps by `num_reorder_pics` and hands
out early only the frame whose count is the next one.

**On Intel, QSV comes before VA-API** because it copies frames back faster than VA-API,
and a hardware decode there is not necessarily faster than software's. On a Core
Ultra 7 258V (Lunar Lake, Linux 7.4.0-rc4, `xe` driver, jellyfin-ffmpeg 8.1.3)
the video engine decodes 4K 10-bit HEVC or AV1 at about 420 frames/s while the
frames stay on the GPU. The passes need them in system memory, and copied there
VA-API gave 46 frames/s for HEVC and 30 for AV1, QSV 76 and 72, software 162
and 192. What that costs depends on the pass. Seconds taken by each:

| pass | software | VA-API, AV1 on dav1d | VA-API, AV1 too | QSV, AV1 too |
|---|---|---|---|---|
| scene detection, 120 s of 4K HEVC | 33 | 26 | 26 | 21 |
| scene detection, 120 s of 1080p H.264 | 8.3 | 6.2 | 6.1 | 5.8 |
| calibration, 48 windows at 4K | 80-84 | 68 | 69 | 64 |
| XPSNR, 30 s at 4K | 19 | 19 | 30 | 19 |
| XPSNR, 60 s at 1080p | 7.5-8.1 | 7.5 | 18 | 7.6 |
| grain retention, 4K AV1 | 72-77 | 76-77 | 75-78 | 77 |
| grain retention, 1080p AV1 | 39 | 40 | 41 | 40 |

(Scene detection in 15-second parts, so that eight ran at once; times without
the per-video check, which takes about 9 s at 4K for each file and way of decoding
it, 1.6 s at 1080p; these runs checked two stretches, 6 s at 4K.) All
gave the same results, but for sums that differ in their last digit with the
order calibration's windows finish in. QSV's frames matched software's in the
per-video check on the two films, the AV1 encode of one and the eight grainy AV1
clips below; the frames it fed SvtFgEssential and av-scenechange were the same
byte for byte from the start, middle and end of an 8-bit H.264 film, a 10-bit
HEVC one and interlaced clips of both field orders through bwdif. Only the Y4M
header of 8-bit video names its chroma siting otherwise, as VA-API's
does, and SvtFgEssential's table came out the same. QSV does not decode 10-bit
H.264, which goes on to VA-API and so to software.

**Vulkan on Intel** comes before QSV where the driver offers it, since it copies
frames back faster still. Mesa's Intel driver (ANV) offers video decoding only
with `ANV_DEBUG=video-decode` in the environment, which autotranscode leaves to the
user (see [Turning on Vulkan on Intel](#turning-on-vulkan-on-intel)). That the Vulkan
device opens says nothing: without the variable it opens too, and ffmpeg then decodes H.264 and
HEVC in software without failing, which would pass the comparison with software
and keep QSV from being tried. So the codecs are read from the device extensions
ffmpeg turns on (`tools._vulkan_video`), one by one. The extensions are the
driver's and say nothing of which Vulkan decoders ffmpeg was built with, and 10-bit
H.264 has the same one as 8-bit. So a frame of each video is first asked
for on the device, which fails where ffmpeg would fall back. `auto` uses Vulkan on
Intel GPUs only, the only ones it was run on.

On a Core Ultra 7 258V (Linux 7.4.0-rc5, jellyfin-ffmpeg 8.1.3) every frame of four
3-minute samples (1080p H.264, 4K 10-bit HEVC, and an AV1 encode of each without
its grain) matched software's, with Mesa 26.0.8 and 26.2.4, and so did 40 decodes
of each run eight at once. Interlaced H.264 was exact as well. Frames/s copied to
system memory, eight decodes at once (one decode alone in brackets):

| | software | VA-API | QSV | Vulkan |
|---|---|---|---|---|
| 1080p H.264 | 528 (578) | 829 (382) | 790 (442) | 946-976 (967-977) |
| 4K 10-bit HEVC | 126 (105) | 145 (44) | 173 (99) | 235-247 (186-205) |
| 1080p 10-bit AV1 | 474 (186) | 513 (96) | 675 (181) | 944-983 (206-215) |
| 4K 10-bit AV1 | 234 (208) | 151 (31) | 177 (67) | 269-278 (89-110) |

The passes were timed on those samples cut into as many parts or windows as keep
every core busy, as a whole video does, two or three rounds of each. Scaled up to
two hours of video, in minutes:

| pass | software | QSV | Vulkan |
|---|---|---|---|
| scene detection, 1080p H.264 | 5.5 | 3.5 | 3.4 |
| grain estimate, 1080p H.264 | 10.2 | 8.3 | 7.5 |
| calibration, 1080p H.264 | 6.6 | 4.8 | 4.2 |
| calibration, 1080p H.264, windows up to the next keyframe | 25.2 | 16.9 | 14.5 |
| scene detection, 4K HEVC | 26.0 | 16.1 | 11.5 |
| grain estimate, 4K HEVC | 53.2 | 44.7 | 40.9 |
| calibration, 4K HEVC | 5.1 | 4.0 | 2.8 |

Every decoder gave the same results, and Vulkan was faster than QSV in every
round. `run` does the estimate and calibration (Av1an finds the cuts): 16.8, 13.1
and 11.6 minutes at 1080p, 58.4, 48.7 and 43.7 at 4K. The two samples differ in
codec as well as in size, so the table does not say which of them makes the
difference between 1080p and 4K.

XPSNR gains nothing from any of them, and is slower with the source and the
encode both decoded on hardware: at 1080p 178 frames/s in software, 115 with QSV,
103 with Vulkan; at 4K 40, 29 and 29. Copying is not what limits it: without the
filter, Vulkan decodes and copies both files at 294 frames/s at 1080p and 81 at
4K. The filter is one thread, and with the decoding gone from the CPU it ran at a
lower clock: 3.3-3.9 GHz with software decoding, 2.6-2.8 with hardware, more of
it on the slow cores. Pinned to a fast core it ran at 1.7 GHz and 87 frames/s at
1080p; two busy loops on other cores brought that to 2.6-2.9 GHz and 150. That
points to the clock this CPU runs at while mostly idle (power profile "balanced"),
not to the decoder; other machines may do otherwise. The earlier runs above had QSV
level with software here.

Where AV1 decodes in software, dav1d is allowed eight frames in flight
(`-max_frame_delay 8`): ffmpeg leaves it at 0, which libdav1d keeps low, and a
1080p 10-bit encode decoded at 43 frames/s on the RK3588's eight cores; with 8,
at 200, the same frames bit for bit, with grain or without.

On Intel's VA-API (Lunar Lake, jellyfin-ffmpeg 8.1.3, iHD 26.3.5), AV1 matched
dav1d with grain on and off: on 48 frames at two points of a 4K 10-bit encode,
and on all 120 frames of eight grainy clips from 626x352 to 3838x1600, 8- and
10-bit, among them widths `av1_rkmpp` breaks. NVDEC, and VA-API on AMD, take
the same per-file check; neither has been run here.

### Turning on Vulkan on Intel

autotranscode does not set `ANV_DEBUG=video-decode` for you. To set it:

- **For one run:** `ANV_DEBUG=video-decode autotranscode run /media/videos`
- **For your shell:** add `export ANV_DEBUG=video-decode` to `~/.profile`
  (or `~/.bashrc`, `~/.zshrc`).
- **For a desktop session started by systemd:** put the line
  `ANV_DEBUG=video-decode` in `~/.config/environment.d/anv-video-decode.conf`,
  then log out and in. Programs started from the desktop get it, video players and
  browsers too. SSH logins do not: set it for your shell, as above.
- **For a systemd service:** `Environment=ANV_DEBUG=video-decode` under
  `[Service]`. A cron job needs the line `ANV_DEBUG=video-decode` in the crontab.
- **In Docker:** set `ANV_DEBUG=video-decode` in `.env`, and the `COMPOSE_FILE` line
  for Intel there.

If `ANV_DEBUG` is set to something already, add to it with a comma:
`ANV_DEBUG=no-sparse,video-decode`.

Check with `autotranscode doctor`: `vulkan` should list `av1, h264, hevc`, or
those your GPU decodes, and `hw decode` should start with `vulkan`. If `vulkan`
says `none`, the variable did not reach autotranscode, or the driver cannot
decode video. To turn it off again, unset the variable.

On other GPUs Vulkan is untested, and used only with
`machine.hardware_decode = "vulkan"`.

### AV1 on the video engine

No hardware decoder draws AV1 film grain for autotranscode: wherever the grain
is applied, dav1d decodes, on every machine. A hardware decoder may still decode
AV1 with the grain left off, where it can (Vulkan, QSV, VA-API), after the same
check.
`av1_rkmpp` cannot leave the grain off, so it is not used at all.

It passed every check it was given. Decoding one stream at a time, its frames
and grain matched dav1d's exactly over whole films (below). But calibration
decodes a window per core, eight at once, and on a 4K 10-bit encode measured
eight times that way on `av1_rkmpp`, three runs got less grain in one or two of
their windows than the other five, and than dav1d every time (38.17 against
35.41, 36.22 and 37.33, with single windows down from 23.6 to 16.8); the source
and the grainless encode, decoded alongside, did not vary. Missing grain reads to
calibration as grain too weak, so the factor goes up: the first run on that
film, denoised before the encode, calibrated at x2 or more and shipped grain at
167% of the source's, where reruns gave x0.70 and grain within a few percent of
it. The per-file check decodes one stretch at a time and cannot see this, so
the grain is drawn in software, whose decode is the same every time. dav1d at
`-max_frame_delay 8` is fast enough that nothing waits on it.

It was not the grain that went missing, but whole pictures. The video engine's
AV1 decoder has 4 GiB of addresses, shared by every stream it decodes, and the
kernel starts each buffer at a multiple of its size rounded up to a power of
two. A 3840x2160 10-bit stream holds 20 frame buffers of 16.4 or 20 MiB, so each
takes 32 MiB of addresses, and 6.4 streams fit. When a buffer does not, the
kernel logs `dma_buf_map_attachment fd N failed(-12)` and drops the job, but
tells MPP all went well, and MPP's RK3588 AV1 code hands out whatever the buffer
held, unmarked. Later frames are predicted from it. A clip of 192 frames, every
stream compared with dav1d:

| streams at once | frames wrong in each | jobs dropped |
|---|---|---|
| 3840x2160, 1 and 6 | 0 | 0 |
| 3840x2160, 7 | 136-156 | 114 |
| 3840x2160, 8 | 162-170 | 246 |
| 3840x1600 (96 frames), 10 | 0 | 0 |

ffmpeg exited with 0 and printed nothing, `-xerror` or not. The last row uses
more memory than the seven streams that failed, but its buffers fit in 16 MiB,
so it is the addresses that run out.

`hevc_rkmpp` has the same limit in an address space of its own. A 3840x2160
10-bit stream takes about 330 MiB of it, so 12 fit: 11 at once were exact, and of
13, nine lost frames, 82 to 179 of 192. MPP does mark those, and ffmpeg leaves
them out, again without a word in eight of the nine. On the RK3588's eight cores
autotranscode decodes at most eight at once, unless `grain.svtfg_jobs` is set
higher, which leaves room for about four 4K streams of another program, such as
Jellyfin.

Before that, `av1_rkmpp` was used only with the grain on and only at frame sizes
it decodes correctly. On jellyfin-ffmpeg 8.1.3-2, compared with dav1d frame by
frame (framemd5) over whole films, all with grain on every frame:

| encode | frames | differing |
|---|---|---|
| 1920x1080 | 42,509 | 0 |
| 1918x802 | 138,448 | 0 |
| 954x720 | 105,668 | 0 |
| 1202x720 | 152,518 | 151,522 |

On the 1202-wide one, keyframes match exactly; from the next frame the chroma is
wrong, and on most inter frames the luma too, so the error is in the decoded
picture, not the grain. Over its first 2,000 frames, luma PSNR against dav1d had
a median of 16.9 dB and a minimum of 4.9 dB. To the eye, the first frame after a
keyframe has a green band along the top and blocky smears over its lower half;
24 frames on, the title card at 35 s is solid green, and 42 frames after a
keyframe the opening logo is a flat purple gradient. Nothing of the picture
comes back until the next keyframe. The three that match show the
grain is now applied exactly (see below). What keeps AV1 off the video engine is
the frame width, the addresses running out with seven 4K streams at once (above),
and that `av1_rkmpp` cannot leave the grain off.

The cause is in MPP's `hal_av1d_vdpu.c`. The decoder stores each reference frame
as rows of 4x4 tiles over the width padded to a multiple of 8 pixels, but
`vdpu_av1d_setup_tile_bufs` sizes the planes from the unpadded width, rounded up
to a multiple of 128 bits. At 1202 wide and 10 bits a tile row needs
1208 x 4 x 10 / 8 = 6,040 bytes and gets 6,016, so luma runs about 4 KB into
chroma, and chroma about 2 KB into the motion vectors. The frame on screen comes
out right, because the post-processor writes it as it is decoded; only the copy
later frames predict from is damaged, which is why keyframes match and the next
frame does not. With w the width and ALIGN(x, n) rounding x up to a multiple of
n, it breaks whenever ALIGN(w, 8) x 5 > ALIGN(10w, 128) / 2. For even widths
that is w mod 64 in {10, 12, 34, 36, 38, 50}, about one in five. 8-bit video,
and any width that is a multiple of 8, are never affected. The formula picked
out the broken widths exactly: 9 of 26 test clips from 626 to 1912 wide, and of
31 film encodes (first 2,000 frames each) only the one 1202 wide. Padding the width
to 8 before sizing the planes, a one-line change, made MPP's own `mpi_dec_test`
match dav1d on every frame of five broken test clips and of the 1202-wide film,
grain included. autotranscode skipped those sizes (`rkmpp_breaks_av1`) until it
stopped decoding AV1 on `av1_rkmpp` altogether, above; the bug still matters to
anyone playing such an encode on the board's video engine.

Decoding was never the bottleneck anyway. The blur and PSNR filters are, and the
kernel keeps their threads on the A55 cores. Pinned to the A76s with a thread
each, 3,000 SD frames took 52 s instead of 144 s. Hardware decoding contributed
only about 8% of that. Only cores with less than half the fastest one's
capacity are left out, though: an A55 has about 0.4 of an A76, but an Intel
Core Ultra 7 258V's E-cores have two-thirds of its P-cores, and there `verify`
runs on all eight.

**Why `verify` decodes each file three times.** Its four passes (XPSNR,
low-pass PSNR, grain in the source, grain in the encode) each decode what they
measure, so the source and the encode are decoded three times each. One graph
that splits the source three ways and the encode two ways, with the encode's
grain left to a second pass, decodes the source once and the encode twice. It
gave the same scores on every frame of three pairs, and saved little, because
the filters, not decoding, set the pace:

| pair | four passes | two passes | peak memory |
|---|---|---|---|
| 1080p H.264 on `h264_rkmpp`, 1,645 frames | 297 s | 281 s | 216 → 294 MiB |
| 1080p HEVC HDR, 533 frames | 133 s | 114 s | 320 → 412 MiB |
| 4K HEVC HDR, 409 frames | 281 s | 251 s | 802 → 1,115 MiB |

Folding the fourth pass in too, so that one ffmpeg decoded the encode twice,
hung on jellyfin-ffmpeg 8.1.3-2: with the source on `h264_rkmpp`, every
measurement stopped near frame 200 and ffmpeg sat for two hours on 77 s of CPU.
The same graph with the source decoded in software finished. A 5-14% saving
was not worth a hang nobody could explain, nor a quarter to two-fifths more
memory, so the passes stay separate.

### Film grain on the RK3588's AV1 decoder

The RK3588's AV1 decoder can apply film grain itself; the hardware was never the
problem. Rockchip's MPP library did not tell it to: in `hal_av1d_vdpu.c` the line
that would set `sw_apply_grain` was commented out, so the flag stayed at 0 and
every frame came out without grain. The bug and a one-line fix are in
[rockchip-linux/mpp#974](https://github.com/rockchip-linux/mpp/issues/974).

Rockchip merged the fix on 2026-11-03, as commit `9b56348` on MPP's `develop`
branch ("fix[hal_av1d]: Enable film grain on VDPU output"). jellyfin-ffmpeg links
its own MPP statically, built from nyanmisaka's `jellyfin-mpp-next` branch, and
shipped the fix in 8.1.3-2 (tagged 2026-11-04; MPP commit `3bcf8c98`). With it,
`av1_rkmpp`'s grain matched dav1d's bit for bit on three whole films (the table
above). A player on the system's MPP still needs an MPP release after 1.1.0, or
one built from `develop`; on an older MPP it shows none of the synthesised grain,
which brings back the flat look the grain was added to hide.

The fix does not cure the wrong pictures at some 10-bit frame sizes, above, which
is a separate MPP bug in buffer sizing. Judge these encodes in a player that
decodes AV1 in software (dav1d: mpv, VLC, most desktop browsers), or check the
width first: a multiple of 8 is always safe.

### Why jellyfin-ffmpeg

`tonemapx` is in Jellyfin's fork and not upstream, and it is what makes Dolby
Vision profile 5 transcodable at all here. libplacebo could reach HDR10 from
profile 5, but needs a Vulkan device the RK3588's Mali GPU does not provide.

## Toolchain choices

### Installing the tools

`scripts/bootstrap.sh` installs everything, or only the stages named
(`./scripts/bootstrap.sh ffmpeg svtav1`):

| | Debian / Ubuntu | macOS |
|---|---|---|
| jellyfin-ffmpeg 8 | Jellyfin's apt repository, or its portable build | its portable build |
| SVT-AV1, VapourSynth, L-SMASH-Works | built from source into `~/.local` | SVT-AV1 and L-SMASH-Works built; VapourSynth from Homebrew |
| Av1an, grav1synth (patched), av-scenechange | `cargo install` | Av1an from Homebrew; the others `cargo install` |
| SvtFgEssential | built from SVT-AV1-Essential's source | the same |
| mkvtoolnix, Python 3.11+ | apt | Homebrew |
| numpy | `pip install -e .`, or a run installs it into the venv | the same |

Every version comes from [autotranscode/toolchain.toml](autotranscode/toolchain.toml):
one release, one tested toolchain. `run` refuses tools that differ from it
(`[tools] versions = "warn"` runs anyway), and `autotranscode update` moves both
forward together. Run again, the script skips whatever is already installed at
those versions; `--force` installs it anyway. On macOS, Homebrew's ffmpeg puts its
own SVT-AV1 on `PATH`; set `paths.svtav1encapp` to the pinned build.

On another Linux distribution, use [Docker](README.md#docker). The script can be
tried there, but may need work by hand: install what `./scripts/bootstrap.sh deps`
lists, then run it with the other stages named. They use no package manager, and
ffmpeg is Jellyfin's portable build. On Fedora 44 that gave everything but two tools:
Av1an was built but could not load VapourSynth ("VSScript API not available"), and
grav1synth did not compile against Fedora's ffmpeg 8.1.

`python3 -m autotranscode` works from the repository root without installing the
package. Its one Python dependency is numpy (1.24 or newer), for the default grain
texture. Without it, a run in a virtual environment installs it. Elsewhere the run
warns and draws grain with the estimate's texture (`grain.texture = "estimate"`).

Any ffmpeg 7.1 or newer can do the encodes. jellyfin-ffmpeg adds `tonemapx`
(Dolby Vision profile 5 to SDR) and Rockchip's hardware decoders. Tools that
are not on `PATH` go in `[paths]`.

### One version, one toolchain

[autotranscode/toolchain.toml](autotranscode/toolchain.toml) names the version of
every tool this release of autotranscode was tested with. `scripts/bootstrap.sh`
installs from it, and `doctor` compares what is installed against it, so the
installer and the app cannot drift apart. Changing a pin calls for a release.

Passing on capability is not enough. An SVT-AV1 with every option the settings
use can still be a release whose CRF lands elsewhere, and an Av1an that runs can
still read its flags differently. So each pin says what else passes for it:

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

Two of them cannot say what they are. Stock grav1synth has no `--version`, so the
patch adds one that names itself (`0.2.0+autotranscode.1`), which also tells a
patched build from a stock one. The L-SMASH-Works plugin carries no version at all;
bootstrap writes the commit it built into `LSMASHSource.commit` beside it, and
`doctor` finds it through the path VapourSynth loaded the plugin from.

### Releases

A release is an annotated tag `vX.Y.Z` on `main`, on the commit whose
`__version__` is X.Y.Z. `update` reads only those: it fetches the tags, takes the
highest version, reads that tag's `toolchain.toml` to say which tools it rebuilds,
and installs it by fast-forwarding the checkout's branch to the tag. Commits on
`main` after the last release reach no machine until the next one, so `main` can
carry unfinished work.

A release reaches `main` by pull request. On its branch, clean and not behind
`origin/main`, `scripts/release.sh X.Y.Z` checks that X.Y.Z is above the last
release, sets `__version__`, runs the tests (and stops if they fail) and commits.
Once the pull request is merged, `scripts/release.sh X.Y.Z --publish NOTES.md` on an
up-to-date `main` runs the tests again, tags, with the tools that changed since the
last release in the tag's message, pushes the tag and makes the GitHub release page
from NOTES.md and that list of tools. The tag is what counts; the page is for
people. If a step fails once the tag is made, the same command again keeps the tag
and does the rest, with the same text on the page.

### How a queued update is installed

`autotranscode update` queues a newer release, or installs it straight away when nothing
is running; `--check` only says whether there is one (exit code 1 when there is). A
checkout with changes of its own is left alone. jellyfin-ffmpeg and mkvmerge come from
the system's package manager, not from `update`. In Docker, run
`git pull` in the checkout and then `docker compose pull`, with `AUTOTRANSCODE_VERSION`
in `.env` changed or emptied if it names a release, or `docker compose build` if you
build the image yourself (`compose.build.yaml`). A container that is running keeps the old image until
you stop it and run it again.

`update` writes `update.queued` into the work directory and nothing else. `run`
notes the videos that already had work under way when it began, which go first.
Before each video it checks for the file, and before any video not among those, it
installs the update instead of starting it. So a video is only ever encoded by
one toolchain: the half-done one finishes on the old tools, and only new videos
meet the new ones.

To install, the run removes the file (a failed build is not retried before every
video), fast-forwards the checkout, runs the bootstrap stages that the new
`toolchain.toml` and the installed tools disagree on, apt's left out, with their
output in `update.log`, and execs its own command line again (`sys.orig_argv`). It
holds `run.lock` throughout, so nothing else starts meanwhile. Python opens files
close-on-exec, so the lock goes with the old image and the new one takes it, and
the log file is opened for appending, so the log carries on.

### Why SVT-AV1 is pinned

Distributions lag far behind: Debian 13 ships 2.3.0, which lacks the dark bias that
1080p's CRF depends on. The per-resolution settings were judged by eye on 4.0.0.
On the same 1080p excerpts at the same settings, 4.2.0 came out 2% smaller and
0.2 dB lower (within what a CRF step moves), and encoded 5-10% faster on the
RK3588, where 4.1 and 4.2 added NEON kernels.

4.3.0 and 4.3.1 changed none of the options these settings pass, nor their
defaults. 4.3.1, the pin now, is a speed release: at these settings on the RK3588
it writes the same bitstream as 4.3.0, byte for byte (three 1080p excerpts and a
4K HDR10 clip), 2-6% faster, most at 4K.

### Why SvtFgEssential is pinned

Its analysis decides how strong the grain is at each brightness, and a release can
change that. 1.1.0, the pin now, reworked it around scene cuts, fast motion, flashes
and black bars, so it was compared with 1.0.0 on 16 excerpts of 600 to 1,200 frames
from ten videos, nine in 1080p and one in 4K HDR10. Each went through the estimate
and the calibration of 0.4.6 (a factor per scene, the curve not corrected), with both releases on the same encode:

| | 1.0.0 | 1.1.0 |
|---|---|---|
| CPU time a frame, 1080p | 13-19 ms | 5-11 ms |
| CPU time a frame, 4K | 68 ms | 37 ms |
| strength against the source's across brightness, mean error | 0.086 | 0.071 |
| strength against the source's from frame to frame, spread | 0.191 | 0.192 |

The CPU times are the estimator's alone, on a Core Ultra 7 258V that was also
encoding. The error is the rms, over five bands of luma weighted by their flat
pixels, of the log of the grain added over the grain the encode lost; the spread is
the standard deviation of the same log over frames.

The error fell in ten excerpts, rose in four and stayed in two. Most of the gain is
one black-and-white film, whose shadows had 32% and 48% too much grain in two
excerpts and now have 4% and 23%. Without it the mean error is 0.065 and 0.070: no
real difference. The worst step back was an excerpt whose darkest flat areas went
from 4% too much grain to 26%. In the two frames compared by eye that could not be
seen at normal brightness, and only just at four times it.

What the parts rely on still holds: over 752 frames with seven scenes, parts joined
differed from one pass in 13 frames, by 0.03% of luma's strength on average over
all of them.

A new pin makes every encode due again for `regrain`. This one alone would be no
reason to run it, but the correction at each brightness came with it, and that is
(see "Strength by brightness" under [Grain texture](#grain-texture)).

### Why grav1synth is patched

0.2.0, the latest release, writes a broken sequence header whenever the header's
last field ends a byte. With the usual flags that is any width from 513 to 1024 at
a height from 257 to 512 -- 640x480, NTSC DVD, 854x480 -- and every such file
failed at the grain step with "Error when reformatting data of a packet".

It also marks every frame's grain `clip_to_restricted_range`, which tells the
decoder to clamp the picture to 16-235 wherever it adds grain. Harmless on a
limited-range film; on a full-range phone clip it crushed the shadows and clipped
the highlights. The patch clips only when the stream is limited range.

And it finds each frame's segment of the table by searching from the first, so
a table with a segment per frame, which lag-1 texture writes to give every frame
its chosen seed (see [Grain texture](#grain-texture)), cost time with the square
of the video's length: 230 s for 160,000 frames, every time the table is applied.
For a table whose segments are in time order and do not overlap -- at most one
covers a frame -- the patch searches on from the last one found: 1.5 s, the video
packets byte for byte the same. Any other table is searched as before.

And it gives every frame in a packet the grain of the packet's timestamp. An
AV1 packet carries the frame it shows and, before it, frames decoded early and
shown later (SVT-AV1's alternate references, up to 16 frames ahead), which a
later packet only points to; their grain is the one written when they were
decoded. So wherever the table changed, frames shown after the change kept the
grain from before it: in a dark shot of Film B, single frames got ten times the
grain of their neighbours, and the strength went on and off. Seeds were off too:
the packet's segment was used twice and the hidden frame's own not at all, so in
a 108-second excerpt 1,934 of 2,593 frames carried a seed other than the one
chosen, and 409 another frame's scaling. The patch looks the grain of a hidden
frame up where it will be shown: as many frames after the last one shown as its
order hint is ahead, half a frame in (Matroska rounds timestamps to the
millisecond, and aiming at the frame's start fell into the one before about half
the time), at the frame interval measured between frames shown one after the
other (the stream's frame rate before that). In the same excerpt every frame then
carries its own seed and scaling.

Upstream has merged the range fix (rust-av/grav1synth#47); the header fix (#44)
is still open, and neither is released, so the patch stays whole. The
hidden-frame fix is autotranscode's own.

A grav1synth from plain `cargo install` still works for limited-range sources at
any other size, but `run` refuses it: it has no `--version`, which the patch adds,
so there is no telling it from the broken build. `tools.versions = "warn"` lets it
through.

### Why chunks come from L-SMASH-Works

To cut a video into chunks, Av1an needs frame-exact access to it. With `hybrid`,
the only method that needs nothing but FFmpeg, it first lists every keyframe with
`ffprobe -show_frames`, which decodes the whole video on a single core: 21 minutes
for a 5-minute 4K excerpt, about ten hours for a 4K feature, before the first chunk
starts. It then copies the video stream into split files. L-SMASH-Works indexes
the same excerpt in 1.4 seconds and seeks to exact frames; the frames it hands
over matched ffmpeg's own decode wherever they were checked. The index goes into
the work directory (Av1an's `--cache-mode temp`), never next to the source.

### Why Av1an's `ffmpeg` is a wrapper script

Av1an cuts each chunk with `ffmpeg -vf select=between(n,a,b) -f yuv4mpegpipe -`
and no `-fps_mode`, so ffmpeg pads the selection to constant frame rate. On a
23.976 fps Matroska source that duplicates a frame, and Av1an rejects the chunk
with `FRAME MISMATCH: chunk 1: 238/237` — three times, then the whole file fails.
The encode therefore runs with `<work_dir>/bin/ffmpeg` first on Av1an's PATH: a
few lines of shell that add `-fps_mode passthrough` to y4m pipes and hand
everything else to the real ffmpeg unchanged. The `Failed to read y4m frame
delimeter` line printed alongside is not an error; it is SVT-AV1 reaching the end
of its input while it is still encoding the frames it has read ahead. This only
concerns the `hybrid` chunk method; with `lsmash` the frames come from `vspipe`.

### Why Av1an's progress bar is redrawn

Av1an's bar is one line of about 120 columns before the bar itself gets any. On a
narrower terminal the line wraps, Av1an's redraws stop clearing what they drew,
and the bar ends up nowhere to be seen. Its layout cannot be changed, so on a
terminal Av1an runs on a pseudo-terminal 300 columns wide, and autotranscode
reads its bar back and draws its own to the real terminal's width: one line when
everything fits, else the bar and time left on one line and the other figures that
fit on a second. Other lines Av1an prints, and autotranscode's own log, appear
above it. When the output is not a terminal, Av1an is run as before and draws no
bar. Nor does Av1an 0.6.0 draw one when `TERM` is `dumb` (0.5.2 drew it anyway):
then only the lines above the bar appear. `screen`, tmux and terminal emulators
all set a real terminal type.

Text after a bare carriage return replaces the line it returned over, as on a
terminal. L-SMASH draws its "Creating lwi index file N%" that way, and joined, its
hundred draws wrapped over 30 rows. While scene detection runs in parts (see
[Resuming](#resuming-in-detail)), the bar's title names the part, and Av1an's
`INFO` lines, its "Scene detection" heading and the index's progress are dropped,
the bar erased when the part ends: printed for every part, they left five lines a
part, 55 for a 58-minute episode. Anything else Av1an says, an error above all, is
still shown.

Without the bar, under Docker or systemd, the log said nothing between
"encoding" and "done", which for a 4K film is days. So with no terminal a line
goes to the log once an hour: frames done, the speed, the time left, and the
projected size when the early saving check has one. It reads Av1an's
`done.json`, as that check does, so it moves a chunk at a time. The speed counts
only this run's chunks; those finished before a restart would make it look
faster than it is.

### Locales

A C++ tool, usually mkvmerge, aborts with `_S_create_c_locale name not valid` when
given a locale the machine has never generated. Every child process autotranscode
starts is given a locale verified to exist, so transcodes are immune. Usually an SSH
client has sent the names of locales the machine does not have; `doctor` lists them.

## Resuming, in detail

| | |
|---|---|
| `Ctrl-C`, `kill <pid>`, a closed SSH session | Stop and checkpoint (exit code 130). Run the same command again to resume. |
| `Ctrl-C` twice | Give up on a tool that is slow to stop. Finished chunks are still kept. |
| `kill -STOP` / `-CONT` on Av1an's process group | Pause in place without losing anything (`ps -o pgid= -C av1an`). |
| Power cut | As Ctrl-C, less the chunk in flight. |

What a stop keeps, and what starts again:

- **Within a file**: Av1an keeps completed chunks under `work_dir`, so an
  interrupted encode restarts from the chunk it was on.
- **After the encode**, Av1an joins the chunks into `encoded.mkv` and deletes them,
  and the grain estimate, calibration and the mux are still to come. The encode's
  size is then noted in `encode.json`, and a rerun that finds it whole goes
  straight to the grain. Up to 0.4.4 every run began by deleting `encoded.mkv`, so a
  stop during the grain estimate encoded the video again from its first frame.
- **The scene list** is kept beside the chunks, not inside Av1an's temp directory.
  Av1an resumes only once it has written its chunk list, which comes after scene
  detection (and, with `hybrid`, after its keyframe scan and split). Stopped before
  that, it found no chunk list and detected the scenes again, hours for a 4K film,
  though its own `scenes.json` was still there. It is now passed `--scenes`, which
  it reads whenever the file exists. The file is named by a digest of the source's
  size and duration and the settings scene detection uses (chunk method,
  `sc_method`, `min_scene_len`, `extra_split_sec`, `sc_downscale_height`), so one of
  those changing detects the scenes afresh; CRF and the other encoder flags do not.
- **Scene detection itself** is all or nothing in Av1an: it keeps nothing until the
  whole video is decoded, which for 4K on an RK3588 can take more than a day. With a
  VapourSynth chunk method (`lsmash`, `ffms2`, `bestsource`), autotranscode
  therefore runs it in five-minute parts: Av1an's own detector (`--sc-only`) with
  the encode's detection settings, on a script that serves one part from the same
  index the encode uses. Each part is kept as it finishes, so a stop loses the part
  in flight, and the parts are merged into the scene list once all are done. Every
  part starts a new scene, which costs one keyframe per five minutes of video. A
  video shorter than ten minutes, an ffmpeg-based chunk method, or a part that
  fails leaves detection to Av1an in one go, as before. The probe's frame count
  plans only the first part: each part's script writes down the frames the decoder
  finds in the whole video, and the rest are planned on that, so a container that
  overstates its length cannot plan parts past the end. Each part's progress bar
  is drawn as progress through the whole video, with the time left for all of it,
  and a line is logged at every 10% of the video (parts kept from an earlier run
  count as done, not toward the speed).
- **The keyframe scan** of the `hybrid` method (`ffprobe -show_frames` over the
  whole video) is kept the same way, by an `ffprobe` wrapper on Av1an's PATH that
  saves the scan once it completes and replays it on a rerun.
- **The grain probe and table** are kept beside the chunks, with a digest of the
  grain settings, the encoder flags SVT's estimate uses, and the source's size and
  duration. A rerun reuses them unless one of those changed.
- **The staged copy** is kept when a run does not finish; the next run checks the
  size still matches and reuses it.
- **Across a library**: a JSON ledger records every finished file. A source that
  changed size is treated as new. Commands can share it: each entry is written
  under a lock (`state.json.lock` beside it) against the file as it is on disk
  then, so an `estimate` started beside a long `run` loses nothing of either's.
  A run counts the files earlier ones settled before it starts, so its count goes
  on from theirs: checked as the loop reached them, the 124 done files of a
  397-file queue sorted by estimate sat anywhere in it, and a restart began at
  `[1/397]`. A skip for what the file is (codec, length, bits per pixel, Dolby
  Vision) is recorded with a digest of the settings that decided it and stands
  while they do; one recorded without, as before, was probed for again on every
  run. An unreadable pixel format is not kept: a newer ffprobe may read it. An
  output already at the path this run would write counts without opening the
  source, so a video encoded by another machine, or in Docker, whose paths and
  ledger differ, is not numbered among the videos to do. The outputs the ledger
  records are left out of the queue: written beside their sources, they were
  found with the library and probed, each run, to be skipped as AV1.
- **One `run` per work directory.** A second `run` would start on the video the
  first is encoding, since videos already under way go first, then resume from the
  same chunks, share one staged copy and one output, and delete the staged source
  under the other when it finished. So `run` holds an `flock` on `run.lock` in the
  work directory and stops at once if another holds it, naming that run's pid.
  The kernel drops the lock with the process, however it ends; a pid in a file
  outlives `kill -9` and may later name another process. `--dry-run` takes no
  lock, since it writes nothing.

The work directory is named by the source path. Av1an resumes whatever chunk list
it finds there without checking it: each chunk keeps the encoder flags it was
listed with, while the filters and pixel format come from the new command line.
So every encode leaves `encode.json` beside the chunks: the source's size and
duration, the file Av1an reads, and its `-v`, `--pix-format`, `-m` and `-f`. On a
rerun, before anything else:

- a source with another size or duration discards the chunks and the index;
- a file Av1an was reading that is gone -- a staged copy deleted while staging is
  off -- discards them too, since its script names that file;
- changed flags discard them silently if no chunk had finished, and otherwise
  follow `library.on_changed_settings`: `ask` on the terminal (without one, leave
  the file for now), `restart` keeping the index, `continue` with the stored flags
  put back on the command line (remembered, so a rerun does not ask again), or
  `skip`. A file left for now keeps its chunks and its staged copy. After `continue`,
  the grain step and the settings noted in the file go by those flags too: the source
  is compared through the same deinterlacing and tonemapping, and a denoised encode
  gets its grain back even if `grain.mode` is `never` by then.

A finished encode follows the same rules, except that the file Av1an was reading
may be gone. It keeps the scene list it was cut by, whatever the scene settings
are now, since its grain is drawn scene by scene. `encode.json` holds its size in
bytes, so one cut short is made again, and every run compares its length with the
source's (`encode.keep_source_timing`). One whose frames turn out not to be the
source's, or that ffprobe cannot read, is not kept. While the source's frame times
are being put into it, both the old and the new file's sizes are noted, so a stop
between the two keeps it. Damage inside the file is not looked for.

Staging does not change the work directory, the output path or the ledger entry,
so switching it on or off keeps half-finished work for as long as the file it was
reading is still there.

The output is muxed under a `.part` name and renamed into place only once it is
complete, so a half-written file can never be read as "already transcoded". With
staging on, the mux is written to the staging directory, usually another
filesystem, so moving it is a copy: that copy also goes to `.part` beside the
destination and is renamed once whole. A stop partway through removes the
`.part`; a power cut leaves it for `clean`. It is flushed to the disk before the
rename, since the encode it was made from is deleted next, and the source too with
`output.replace_source`. The source then goes only if the output reads back within
a second, or a thousandth, of its length.

`clean` removes work directories, staged copies and half-written outputs that no run
will use again. It keeps work that can be resumed, a stopped `regrain`'s included
(`--all` removes it too), and never touches the video a run is working on. Work whose
source's folder is missing or empty stays as well: the disk may not be mounted.

A `state.json` that cannot be read is moved to `state.json.unreadable` before the
next change is saved. It used to be overwritten, so a comma lost in a hand edit
cost the record of every file.

The one weak spot is a power cut, not a signal. Av1an rewrites `done.json` in place
after each chunk (`File::create` then `write_all`, with no rename), so losing power
inside that write leaves a file it later refuses to parse, and the video restarts
from zero. The window is a fraction of a millisecond per chunk against hours of
encoding, and the cost is one video, so this is worth knowing rather than worth
engineering around. A UPS closes it entirely.

### Interlaced sources

Combing encoded into AV1 stays: players deinterlace MPEG-2 and H.264 flagged
interlaced, but an AV1 stream from this pipeline is progressive. So
`encode.deinterlace` puts bwdif first in the filter chain, ahead of the tonemap
and any denoise, since it needs the fields as they were shot.

`mode=send_frame`, one frame per frame, because chunks, the keyframe list, the
grain windows and verify all count frames. Field doubling (`send_field`) would
keep 50i's motion but break each of them.

The field order is set rather than read from frame flags, and every frame is
deinterlaced (`deint=all`). The flags lie: of the 37 files `run` would pick up whose
field order ffprobe could not give, capture.avi was the one with interlaced
picture. It is flagged progressive, and idet
counted 39,019 frames bottom field first, 25,128 top field first and 33,600
progressive. Told nothing, bwdif takes such a frame as top field first, wrong for
most of that film. Frame flags may also not survive Av1an's VapourSynth pipe. So
`auto` takes the order from ffprobe's `field_order` (`tt` and `bt` show the top
field first, `bb` and `tb` the bottom), and `tff` / `bff` force it. On 3,000
frames of capture.avi, idet found 2,229 combed before bwdif and fewer than 60 after,
with either order, and the frame count unchanged; idet cannot say which order
is right, only motion seen by eye can. bwdif ran at 110 fps on that 720x480 film,
far above what the encoder manages.

Everything that compares the encode with its source deinterlaces the source the
same way: the size estimate's samples, the grain probe, the lossless grain
excerpts, calibration (combing is pixel-scale texture and would be asked of the
grain) and `verify` and `sample`, where every combed frame would otherwise count
as damage the encoder did. The setting stays out of the settings digest while it
is off, so its arrival kept every estimate.

Of 523 video files in a test library, the 86 flagged interlaced are all DVD `.VOB`s,
which `library.extensions` leaves out.

## Dolby Vision

A Dolby Vision title is an ordinary HEVC (or AV1) video plus an RPU carrying
per-shot metadata. The RPU cannot be kept: Av1an's chunked pipeline does not
carry it through, and it would not survive the re-encode in any case. What matters
is the base layer underneath, and for every profile but 5 that is a complete
picture on its own. This is the same trade Jellyfin makes when it transcodes these
files on the fly, and the classification follows Jellyfin's own
(`MediaStream.GetVideoColorRange`), including its sanity check: a file claiming
HDR10 compatibility while tagged something else is out of spec, so the colour tags
are believed rather than the claim.

Profile 5 has no such base layer (it is IPT-PQ-C2) and decodes to badly skewed
colour without the RPU. `tonemapx` reads the RPU on the CPU, but only writes
BT.709, which is why converting profile 5 means converting to SDR.

## Docker

Containers need a Linux kernel, so on a Mac every Docker runtime runs a Linux VM,
arm64 on Apple silicon. The encoder runs the same arm64 code with the same NEON
kernels there, so CPU speed is close to native Linux. macOS's split into
performance and efficiency cores is hidden from the VM, so the big-core pinning
that `verify` does on an RK3588 does not happen, and does not need to. The VM
cannot use VideoToolbox or the GPU, which nothing here needs.

On an RK3588, `compose.rk3588.yaml` passes the video engine through, for
`verify`'s H.264 decoding, and mounts the device tree, which Docker otherwise
hides, so that `machine.profile = "auto"` finds `rk3588`. A container on Linux is
an ordinary process with its own view of the system, not a VM, so encoding in it
should run at native speed.

### The images on Docker Hub

`urostor/autotranscode` has a tag for each release, `X.Y.Z`, and `latest` for the newest.
`edge`, when there is one, is a trial build from before a release. Each is one name for
two images, and Docker takes the one for the machine: `X.Y.Z-amd64` and `X.Y.Z-arm64`.

`scripts/docker-publish.sh` makes them, once the release is tagged. Both architectures
are built on a machine of their own, as emulating one takes hours:

```bash
git fetch --tags && git switch --detach vX.Y.Z
scripts/docker-publish.sh build X.Y.Z     # on each of the two: build, run doctor
scripts/docker-publish.sh push X.Y.Z      # on each of the two: upload (docker login first)
scripts/docker-publish.sh join X.Y.Z      # once: make X.Y.Z, and move latest to it
```

Distributing the image means distributing the tools in it. Their licences, where their
source is, and the script and patch they were built with are in
`/usr/share/doc/autotranscode`, which `scripts/image-licenses.sh` fills during the build.
