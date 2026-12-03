# autotranscode

Shrinks a video library to AV1 without losing the film grain. Encoders smooth
grain away and leave a waxy picture; autotranscode encodes with SVT-AV1 at
settings that keep texture, then measures, scene by scene, how much grain the
encode lost, and puts it back with AV1 grain synthesis. It takes any kind of
video: films, series, documentaries, home recordings. One without grain is
encoded the same way and gets none.

| Film | Source | AV1 | Smaller |
|---|---:|---:|---:|
| 4K HDR, Blu-ray encode | 20.0 GB | 2.5 GB | 88% |
| 1080p Blu-ray remux | 42.6 GB | 4.2 GB | 90% |
| 1080p Blu-ray encode | 14.9 GB | 3.4 GB | 77% |
| 1080p web release | 1.2 GB | 0.7 GB | 40% |

Whole files, audio and subtitles included; web releases are compressed hard
already and save the least. On the four public-domain excerpts below, the grain
put back is 94-105% as strong as the grain the encode lost.
It is a CPU encode at a slow preset: a 1080p film takes about 7 hours on an
RK3588 board.

## Try it on one video

```bash
git clone https://github.com/lukaszsobala/autotranscode && cd autotranscode
./scripts/bootstrap.sh                 # builds the tools: long, once
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/autotranscode plan video.mkv  # what it would do, without encoding
.venv/bin/autotranscode run video.mkv   # writes video.av1.mkv next to it
```

## Four public-domain examples

Each image is one frame at 2x: the source, the AV1 encode decoded with its grain
left out, and the encode as a player shows it. Both numbers cover the whole
excerpt. "Fine texture without the grain" is how much of the source's
pixel-level detail (what a 3x3 median filter removes) the encode keeps on its
own. "Grain put back" compares, in the flattest parts of every frame, the grain
the player adds with the grain the encode lost: 100% is the same strength.

All four were encoded with the default settings. The grain probe finds each of
them grainy, so autotranscode smooths some of the grain away before encoding, and
grain synthesis makes up for it. That makes the files smaller and the encode
without its grain softer.

Film grain is drawn by the player. dav1d (mpv, VLC, desktop browsers) draws it;
a hardware AV1 decoder may not, and then shows the flatter picture the grain
was put back to hide.

**Night of the Living Dead** (1968), two minutes of the 1080p Blu-ray (H.264,
24 Mbps). 79% smaller; fine texture 60% without the grain; grain put back 102%.

![Night of the Living Dead: an eye and cheek in the source, the AV1 encode without grain, and as played](docs/grain-notld.png)

*Without the grain the skin goes smooth. In this crop the grain put back is
stronger than what was lost (124%); over the excerpt it is 102%.*

**Apollo 11** (NASA, 1969), 87 seconds of 16mm landing footage, a 720p MPEG-2
transfer at 50 Mbps. 83% smaller; fine texture 80% without the grain; grain put
back 94%.

![Apollo 11: the lunar surface in the source, the AV1 encode without grain, and as played](docs/grain-apollo11.png)

*The encode alone keeps most of the texture here, so the difference is small; the
grain brings back the fine speckle on the surface.*

**John F. Kennedy at Rice University** (NASA, 1962), one minute of 16mm colour
film, a 720p ProRes 422 transfer. Fine texture 81% without the grain; grain put
back 97%. The AV1 file is 98% smaller, which says more about ProRes, an editing
format, than about AV1.

![John F. Kennedy at Rice University: the source, the AV1 encode without grain, and as played](docs/grain-jfk.png)

*Subtle again: the encode without grain is slightly softer on the face and hair.*

**Charade** (1963, public domain in the US), one minute of the 4K disc (HEVC,
96 Mbps). 30% smaller; fine texture 83% without the grain; grain put back 105%.
Its grain is expensive to encode: with the smoothing off
(`grain.denoise_before_encode = false`) the encode was heading for 8% smaller,
below the 10% a video must save, and autotranscode left the file alone.

![Charade: a payphone dial in the source, the AV1 encode without grain, and as played](docs/grain-charade.png)

*The encode without grain is smooth and blotchy; as played, the grain is back at
about the source's strength.*

### The grain on its own

The same four crops, brightness only, with the picture taken out and the
difference amplified 8x. Left, the source minus the encode without grain: mostly
the grain that was smoothed away, before and during the encode. Right, the encode as played minus the encode
without grain: exactly what the player adds.

![Night of the Living Dead: the grain the encode lost next to the synthetic grain, amplified](docs/grain-only-notld.png)

*Night of the Living Dead: stronger than what was lost in this crop (2.7 against
2.2, RMS in 8-bit levels), and finer than the film's own grain, which is
softer and clumpier.*

![Apollo 11: the grain the encode lost next to the synthetic grain, amplified](docs/grain-only-apollo11.png)

*Apollo 11: weaker than what was lost in this crop (3.3 against 3.8; 94% over the
excerpt). The left side is not all film grain: it also holds the MPEG-2
transfer's own noise, sharper and more speckled.*

![John F. Kennedy at Rice University: the grain the encode lost next to the synthetic grain, amplified](docs/grain-only-jfk.png)

*JFK: weaker in this crop (1.7 against 2.2; 97% over the excerpt), and finer
than the film's grain. The crop is face, hair and crowd rather than flat areas,
so the left side holds some picture detail as well.*

![Charade: the grain the encode lost next to the synthetic grain, amplified](docs/grain-only-charade.png)

*Charade: the same strength (2.5 against 2.5), finer again, and with faint
diagonal lines (see below). The left side also holds some of the dial's edges,
where the encode differs from the source in more than grain.*

### What AV1 grain cannot do

- **It repeats within a frame.** AV1 draws a frame's grain from one small random
  pattern, 82 by 73 pixels, and fills the picture with 32-pixel pieces of it.
  Shapes that happen to be in the pattern turn up all over the frame: the faint
  lines in the Charade crop. Every frame gets a new pattern, so no such shape
  lasts longer than one frame, and a paused frame shows them more than playback
  does. autotranscode uses patterns chosen for showing the least of this, but
  none is free of it.
- **Film grain is often coarser than it can be.** AV1 can draw coarser grain, but
  only with longer filters, and the longer the filter, the plainer the repeats:
  blotches, arcs, swirls. autotranscode stops before they show, so where the source's
  grain is coarse, the grain put back is finer.
- **Its strength is matched scene by scene, not by brightness.** AV1 lets grain
  vary with brightness, and the estimate of the source's grain sets that curve;
  calibration only scales it. In Charade the result is about right in the darkest
  areas and a fifth too strong in lighter ones.
- **The player has to draw it**, as above. A player that does not shows the
  smoother encode.

## How it works

It drives tools that already do the hard parts well:

| Tool | What it does here |
|---|---|
| [SVT-AV1](https://github.com/AOMediaCodec/SVT-AV1) 4.x | The encoder |
| [Av1an](https://github.com/rust-av/Av1an) | Scene detection, chunking, parallel workers, resume |
| [SvtFgEssential](https://github.com/nekotrix/SVT-AV1-Essential) | Estimates the source's grain, frame by frame (SVT-AV1-Essential's standalone estimator) |
| [grav1synth](https://github.com/rust-av/grav1synth) | Writes the grain table into the finished AV1 stream |
| [av-scenechange](https://github.com/rust-av/av-scenechange) | Finds scene cuts for `regrain` (the detector Av1an uses) |
| [jellyfin-ffmpeg](https://github.com/jellyfin/jellyfin-ffmpeg) 8 | Probing, decoding, muxing, and `tonemapx` for Dolby Vision profile 5 |

This repository is the policy layer: what to encode and with which settings, how
grainy a video is, which audio to keep, what to do when a step fails, and how to
stop and resume. [TECHNICAL.md](TECHNICAL.md) has the details and how the
settings were arrived at.

## Install

On Debian or Ubuntu (x86-64 or arm64) and on macOS with
[Homebrew](https://brew.sh), the bootstrap script installs everything:

```bash
./scripts/bootstrap.sh          # or some stages: ./scripts/bootstrap.sh ffmpeg svtav1
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/autotranscode doctor  # what is installed, what is missing, how to fix it
```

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

On another Linux distribution, install the build tools, mkvtoolnix and Python
3.11+ yourself; the script's other stages use no package manager. The package
has no Python dependencies; `python3 -m autotranscode` works from the repository
root without installing it.

Any ffmpeg 7.1 or newer can do the encodes. jellyfin-ffmpeg adds `tonemapx`
(Dolby Vision profile 5 to SDR) and Rockchip's hardware decoders. Tools that
are not on `PATH` go in `[paths]`.

If a tool aborts with `_S_create_c_locale name not valid`, your SSH client has
sent locales the machine does not have; `doctor` names them.

## Docker

The image holds the same toolchain, built by the same script: arm64 (tested on
an RK3588; also for Apple silicon, in Docker's Linux VM) and amd64 (tested on an
Intel Core Ultra 7).

```bash
cp .env.example .env           # CONFIG_DIR, DATA_DIR, LIBRARY, TZ, UID/GID
cp config.example.toml "$CONFIG_DIR/autotranscode.toml"   # paths inside the container
docker compose build           # tens of minutes
docker compose run --rm autotranscode doctor
docker compose run --rm -d --name transcode autotranscode --log-file /data/logs/run.log run "$LIBRARY"
docker stop transcode          # a checkpoint, like Ctrl-C; run again to resume
```

| Inside | From `.env` | Holds |
|---|---|---|
| `/config` | `CONFIG_DIR` | `autotranscode.toml` |
| `/data` | `DATA_DIR` | the container's home: work directory, state, staging, logs |
| the library's own path | `LIBRARY` | your videos, at the same path as on the host |

Leave `[paths]` tool entries unset in the container. For hardware decoding, add
`-f compose.yaml -f compose.vaapi.yaml` (Intel or AMD GPU) or
`-f compose.yaml -f compose.rk3588.yaml` (RK3588) to each command. Without a
terminal, the log gets a progress line an hour instead of a progress bar.

## Use

```bash
cp config.example.toml ~/.config/autotranscode.toml   # optional; defaults apply without it
autotranscode doctor
autotranscode plan /media/videos       # the decisions and commands, without encoding
autotranscode run  /media/videos       # files, folders, or a .txt list of paths
```

| Command | What it does |
|---|---|
| `doctor` | Check the tools against the tested toolchain, and say how to fix what differs |
| `plan` | Show each file's decisions and the exact Av1an command |
| `run` | Transcode (`--dry-run` probes without encoding or recording anything) |
| `status` | Done, failed and skipped files, and the space saved |
| `estimate` | Encode short excerpts of each file and rank the library by space saved per hour of encoding; `run` then goes in that order |
| `verify SOURCE ENCODED` | Score an encode where the eye looks: low-pass PSNR, grain retained, snapshots of the worst frames |
| `sample` | Encode a few random minutes of a few files per resolution, to check the settings on the rest of a library |
| `regrain` | Give finished encodes the current grain without encoding them again |
| `update` | Say whether a newer release exists and which tools it changes; queue it |
| `clean` | Remove work no run will use again (`--dry-run` lists it) |

`--profile`, `--preset`, `--crf`, `-w/--workers`, `-o/--output-dir`,
`--grain {auto,always,never}` and `--deinterlace {off,auto,tff,bff}` override
the config for one run. `machine.profile = "auto"` picks `rk3588` on that board
and `generic` elsewhere; `workstation` is for many fast cores.

### Film grain

Nothing to set up. A video the grain probe finds grainy is lightly denoised before
the encode (`grain.denoise_before_encode`), which makes the file smaller at the
cost of a little fine detail. After the encode, SvtFgEssential estimates the grain of every
frame of the source, several scenes at a time, one process per core.
autotranscode then measures, in the flattest parts of each scene, the grain the
encode lost: how coarse it is and how strong. The grain put back is drawn as
close to that coarseness as AV1 allows, and scaled scene by scene to that
strength; the estimate supplies how the grain varies with brightness
([TECHNICAL.md](TECHNICAL.md#grain-texture) explains the texture and its limits,
[the whole-video estimate](TECHNICAL.md#the-whole-video-estimate) the measurements). A
clean source ships without grain (`grain.mode = "auto"`); `"always"` keeps a
little, `"never"` skips it.

AV1 carries grain as parameters in the frame headers, so `autotranscode regrain`
gives finished encodes the current grain by rewriting those headers. It
needs each one's source, checks the new file (tracks, packets, tags,
chapters, length) before it replaces the old one, and leaves files whose grain
is already current, so a regrain of a whole library can be stopped and started
again. Every encode keeps its scene cuts inside it, as a small attachment, so a
later regrain does not need to find them again. The same attachment notes how
it was made: the encoder settings, the source, and the grain factors.

### Checking quality

Do not judge an encode by plain PSNR
([why](TECHNICAL.md#why-psnr-is-not-trusted)). `verify` reports low-pass PSNR,
which leaves the grain out (watch its 5th percentile), how much of the source's
grain the encode has (an encode with none still reads around 40%, so read it as
"floor = none, ~100% = like the source"), and snapshots of the worst frames of
both files.

```bash
autotranscode verify SOURCE ENCODED --snapshots ./snaps
autotranscode sample /media/videos -n 3 --minutes 4    # reruns finish the same draw
```

`sample` draws `n` files per resolution band, skips openings and end credits,
encodes a few minutes of each with the live config, and writes a `report.md`
with bitrates, savings, scores and snapshots side by side.

`estimate`'s ranking is good for ordering a library; its numbers are rough.
Files it predicts will miss the minimum saving are skipped without encoding.

## Stopping and resuming

| | |
|---|---|
| `Ctrl-C`, `kill <pid>`, a closed SSH session | Stop and checkpoint (exit code 130). Run the same command again to resume. |
| `Ctrl-C` twice | Give up on a tool that is slow to stop. Finished chunks are still kept. |
| `kill -STOP` / `-CONT` on Av1an's process group | Pause in place without losing anything (`ps -o pgid= -C av1an`). |
| Power cut | As Ctrl-C, less the chunk in flight. |

Finished chunks, the finished encode, scene detection, the grain estimate and the
staged copy are kept, so a stop loses seconds of encoding. If the encoder settings
changed since a video was started, you are asked whether to start again, finish with the old
settings, or leave it; without a terminal, `library.on_changed_settings`
decides. A changed source starts again.

A second `run` on the same work directory refuses to start. Use a different
`paths.work_dir` for each run.

### Updating

```bash
autotranscode update            # is there a newer release? queue it
autotranscode update --check    # only say (exit code 1 when there is one)
```

A run cannot pause halfway through a video, so an update is queued. The run
finishes its current one, installs the update, rebuilds the tools that
changed, and carries on. With nothing running, `update` installs straight away.
A checkout with changes of its own is left alone. jellyfin-ffmpeg and mkvmerge
come from the system's package manager, not from `update`. In Docker, update the
checkout and rebuild the image.

### Cleaning up

```bash
autotranscode clean --dry-run /media/videos   # what would go, what stays, and why
autotranscode clean /media/videos
```

It removes work directories, staged copies and half-written outputs that no run
will use again. It keeps work that can be resumed, a stopped `regrain`'s included
(`--all` removes it too), and never touches the video a run is working on. Work whose
source's folder is missing or empty stays as well: the disk may not be mounted.

## Staging

If the library is on a NAS or a spinning disk, staging copies each source to
local storage once, works from the copy, and writes the result back once it has
passed the saving checks:

```toml
[staging]
enabled = true
directory = ""          # empty: <work_dir>/staging
min_free_multiple = 1.5 # free space needed, as a multiple of the source
```

`regrain` stages too: one read of the source and of the encode, and one write.
At most the source and the encode's video track twice are on local storage at
once. If there is not enough room, or the copy fails, the file is processed in
place.

## Hardware decoding

The encode runs on the CPU. The passes autotranscode runs itself (scene cuts,
the grain estimate and calibration, `verify`) decode H.264, HEVC and AV1 on
hardware where that gives exactly software's frames: Rockchip's decoders, NVIDIA
(NVDEC), Intel (Vulkan if turned on, then Quick Sync, then VA-API), AMD (VA-API),
and Apple (VideoToolbox). Each video is checked before its decoder is used: three
stretches are decoded both ways and compared frame by frame. A video that
differs, or that the hardware cannot decode, goes to the next decoder, or to
software. If the hardware fails later on, where software does not, the failed
work is done again in software and the video moves to the next decoder too.
Rockchip's AV1 decoder is not used. `doctor` lists the decoders it will try;
`machine.hardware_decode = "off"` turns this off.

### Vulkan on Intel

Vulkan copies decoded frames back to memory faster than Quick Sync does, but
Mesa's Intel driver offers video decoding only when the environment has
`ANV_DEBUG=video-decode`. autotranscode does not set it for you. To turn it on:

- **For one run:** `ANV_DEBUG=video-decode autotranscode run /media/videos`
- **For your shell:** add `export ANV_DEBUG=video-decode` to `~/.profile`
  (or `~/.bashrc`, `~/.zshrc`).
- **For a desktop session started by systemd:** put the line
  `ANV_DEBUG=video-decode` in `~/.config/environment.d/anv-video-decode.conf`,
  then log out and in. Programs started from the desktop get it, video players and
  browsers too. SSH logins do not: set it for your shell, as above.
- **For a systemd service:** `Environment=ANV_DEBUG=video-decode` under
  `[Service]`. A cron job needs the line `ANV_DEBUG=video-decode` in the crontab.
- **In Docker:** set `ANV_DEBUG=video-decode` in `.env`, and use
  `compose.vaapi.yaml`.

If `ANV_DEBUG` is set to something already, add to it with a comma:
`ANV_DEBUG=no-sparse,video-decode`.

Check with `autotranscode doctor`: `vulkan` should list `av1, h264, hevc`, or
those your GPU decodes, and `hw decode` should start with `vulkan`. If `vulkan`
says `none`, the variable did not reach autotranscode, or the driver cannot
decode video. To turn it off again, unset the variable.

On other GPUs Vulkan is untested, and used only with
`machine.hardware_decode = "vulkan"`.

## Dolby Vision

The Dolby Vision metadata is dropped and the base layer encoded, as Jellyfin
does when it transcodes; HDR10 metadata is kept. Profiles 7 and 8.x are
encoded, and 10.x when it has a base layer. Profile 5 has none and is skipped, unless
`dolby_vision.profile5 = "tonemap-sdr"` converts it to SDR.
`dolby_vision.mode = "skip"` leaves every Dolby Vision file alone.

## Interlaced sources

Encoded as they are by default, with a warning, because no player deinterlaces
AV1. `encode.deinterlace = "auto"` deinterlaces files flagged interlaced (bwdif,
one frame per frame). For a file flagged wrongly, name the field order
(`--deinterlace tff` or `bff`); `ffmpeg -i FILE -vf idet -f null -` counts it.

## What it skips

- Files already in AV1, and files shorter than `library.min_duration_sec`.
- Results that save less than `output.min_saving_percent` (10%) or
  `output.min_saving_mib` (100 MiB). Once `output.check_saving_after_percent`
  of the frames are encoded, an encode heading for less stops early. A file that
  missed is not tried again until the settings that decide size change.
- Sources already below `library.min_bits_per_pixel` (0.03 by default).
- Files whose tracks the mux would refuse: the mux is tried on 5 seconds first.
- Outputs that already exist: nothing is overwritten. A file that appears under
  the output's name during the encode is kept, and the encode saved beside it.
- Originals are deleted only with `output.replace_source = true`, and then only once
  the output is on the disk and reads back as long as its source.

## Configuration

[config.example.toml](config.example.toml) lists every option, with comments.
`~/.config/autotranscode.toml` is read automatically; `-c` names another file.

## Development

```bash
python3 -m unittest discover -s tests     # stdlib only
scripts/release.sh X.Y.Z                  # release, by pull request; see TECHNICAL.md
```

## License

0BSD, see [LICENSE](LICENSE). The exception is
`scripts/grav1synth-0.2.0-grain-flag.patch`, a change to grav1synth, which is
MIT-licensed by its authors.
