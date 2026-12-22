# autotranscode

Shrinks a video library to AV1 and keeps the film grain. Point it at files or
folders, and it chooses the settings for each video, encodes it with SVT-AV1,
measures how much grain the encode lost, and puts that grain back for the player
to draw. It takes any kind of video: films, series, documentaries, home
recordings. One without grain is encoded the same way and gets none.

- **Your originals stay.** `video.mkv` becomes `video.av1.mkv` beside it.
- **You can stop at any time** and run the same command again to carry on.
- **It takes time.** The encode runs on the CPU at a slow preset. How long depends on
  the CPU and on the video's length and resolution.

## Install

On Debian or Ubuntu (x86-64 or arm64), or macOS with [Homebrew](https://brew.sh):

```bash
git clone https://github.com/lukaszsobala/autotranscode && cd autotranscode
./scripts/bootstrap.sh            # installs and builds the tools: long, but only once
python3 -m venv .venv && .venv/bin/pip install -e .
source .venv/bin/activate         # or call .venv/bin/autotranscode
autotranscode doctor              # what is missing or wrong, and how to fix it
```

It needs Python 3.11 or newer. On other Linux distributions, or to leave your system
as it is, use [Docker](#docker). Where each tool comes from is in
[Installing the tools](TECHNICAL.md#installing-the-tools).

## Use

```bash
autotranscode plan video.mkv      # what it would do, without encoding
autotranscode run video.mkv       # writes video.av1.mkv beside it
autotranscode run /media/videos   # files, folders, or a .txt list of paths
autotranscode status              # done, failed and skipped files, and the space saved
```

Press `Ctrl-C` to stop. Finished work is kept, so the same command resumes where it
was.

| Other commands | |
|---|---|
| `estimate` | Encode short excerpts and rank the library by space saved per hour of encoding; `run` then goes in that order |
| `sample` | Encode a few random minutes of a few files, to judge the settings before a long run |
| `verify SOURCE ENCODED` | Score an encode against its source, with snapshots of the worst frames |
| `regrain` | Give finished encodes the current grain without encoding them again |
| `check` | Read finished encodes through for damage the source does not have; `--fix` puts sound that runs ahead of the picture back in step. `run` checks each new encode the same way |
| `clean` | Remove work no run will use again (`--dry-run` lists it) |
| `forget` | Make `run` encode a video again: delete its encode, then `forget` the encode or its source |
| `update` | Install a newer release, after the video in progress if a run is going |

Options for the encode go before the command: `autotranscode --crf 28 run video.mkv`.
`autotranscode --help` lists them, and `autotranscode COMMAND --help` lists a command's
own options.

**Encodes made by 0.4.10 or earlier** with subtitles, and those `regrain` rewrote, can
go silent for a while after you skip ahead. Run `autotranscode check --fix` once on
the folders that hold them: it rewrites them in step, without encoding them again.

## What to expect

| Film | Source | AV1 | Smaller |
|---|---:|---:|---:|
| 4K HDR, Blu-ray encode | 20.0 GB | 2.5 GB | 88% |
| 1080p Blu-ray remux | 42.6 GB | 4.2 GB | 90% |
| 1080p Blu-ray encode | 14.9 GB | 3.4 GB | 77% |
| 1080p web release | 1.2 GB | 0.7 GB | 40% |

These are whole files, audio and subtitles included. Web releases are compressed
hard already and save the least.

**Time** depends mostly on the CPU, the resolution and the length. A feature-length
1080p film takes 2 hours or less on a recent laptop CPU (Core Ultra 7 258V), and about 7
on a small ARM board (RK3588). 4K takes longer, and a short video less. `estimate`
projects it for your own machine and files, from short excerpts.

**Audio and subtitles** are kept. Efficient audio is copied, and TrueHD, DTS and PCM
become Opus (`audio.mode`).

**Some files are skipped:**

- files already in AV1, or already compressed very hard;
- files that would come out less than 10% or 100 MiB smaller. This is checked early
  in the encode, so it does not cost the whole run;
- files whose output exists already. Nothing is overwritten.

**Dolby Vision** metadata is dropped, and the HDR10 or other picture underneath is
encoded. Profile 5 has none and is skipped, unless you choose to convert it to SDR
(`dolby_vision.profile5`). See [Dolby Vision](TECHNICAL.md#dolby-vision).

**Interlaced video** is encoded as it is, with a warning, and players do not
deinterlace AV1. `autotranscode --deinterlace auto run ...` deinterlaces files flagged
interlaced; for wrongly flagged ones, name the field order with `tff` or `bff`. See
[Interlaced sources](TECHNICAL.md#interlaced-sources).

## Settings

The defaults work without a configuration file. To change some:

```bash
cp config.example.toml ~/.config/autotranscode.toml
```

[config.example.toml](config.example.toml) explains every option. These are the ones
to look at first:

| Option | What it does |
|---|---|
| `encode.crf`, `encode.preset` | Quality and speed; also `--crf` and `--preset` |
| `output.directory` | Write the results somewhere else; also `-o` |
| `output.replace_source` | Delete each original once its encode is complete and checked. Off by default |
| `grain.mode` | `auto`, `always` or `never`; also `--grain` |
| `staging.enabled` | Work from a local copy, for a library on a NAS or a slow disk |

`encode.crf` is the value for 4K; smaller videos get a lower CRF, so that each looks as
good on screen. [Quality scales with resolution](TECHNICAL.md#quality-scales-with-resolution)
explains the curve and the other settings that change with resolution.

## Docker

The image holds the same tools, ready to run on amd64 and arm64. It is
[urostor/autotranscode](https://hub.docker.com/r/urostor/autotranscode) on Docker Hub.
Get the files that set it up:

```bash
git clone https://github.com/lukaszsobala/autotranscode && cd autotranscode
cp .env.example .env
```

Fill in `.env`: paths, time zone, user and hardware. The paths have to exist, and your
user has to be able to write to the folders:

| In `.env` | For example | In the container | What it is |
|---|---|---|---|
| `LIBRARY` | `/media/videos` | the same path | Your videos. Encodes go next to them by default |
| `DATA_DIR` | `/srv/autotranscode` | `/data` | Work in progress and the record of what is done. Keep it, on a fast disk with room |
| `CONFIG_FILE` (optional) | `/home/me/autotranscode.toml` | `/config/autotranscode.toml` | Your settings: a copy of `config.example.toml` with your changes |
| `OUTPUT_DIR` (optional) | `/media/transcodes` | `/transcodes` | Finished encodes, if you want them apart |
| `STAGING_DIR` (optional) | `/mnt/ssd/staging` | `/staging` | Working copies, for a library on a NAS or a slow disk. Room for 1.5 times your largest video |

Then, with your `LIBRARY` in place of `/media/videos`:

```bash
docker compose pull               # download the image; again later to update it
docker compose run --rm autotranscode doctor
docker compose run --rm -d --name transcode autotranscode run /media/videos
docker logs -f transcode          # watch it
docker stop transcode             # like Ctrl-C; run it again to resume
```

`OUTPUT_DIR` and `STAGING_DIR` are used once your `CONFIG_FILE` names them, by their
path in the container. The sections are there already, so change these lines:

```toml
[output]
directory = "/transcodes"

[staging]
enabled = true
directory = "/staging"
```

Leave `paths` as it is. To decode on hardware, remove the `#` from the `COMPOSE_FILE`
line for your machine in `.env`.

To update, `git pull` and `docker compose pull`. If `AUTOTRANSCODE_VERSION` in `.env`
names a release, change it or empty it first: Compose keeps to it. A container that
is running keeps the old image: `docker stop transcode`, then start it as above, and
it resumes with the new one.

To build the image yourself instead, see
[Building the image](TECHNICAL.md#building-the-image-yourself).

## Hardware decoding

The encode always runs on the CPU. The analysis around it decodes H.264, HEVC and AV1
on NVIDIA, Intel, AMD, Rockchip and Apple hardware, where that gives exactly the same
frames as software. This is automatic, and `doctor` lists the decoders it will try.
[Hardware](TECHNICAL.md#hardware-the-encode-in-software-decoding-where-it-is-exact)
explains how each decoder is checked.

On Intel GPUs under Linux, Vulkan is faster than Quick Sync, but Mesa's driver has to
be told to offer it:

```bash
ANV_DEBUG=video-decode autotranscode run /media/videos
```

[Turning on Vulkan on Intel](TECHNICAL.md#turning-on-vulkan-on-intel) shows how to set
this for good, and in Docker.

## Film grain

Encoders smooth grain away and leave a waxy picture. AV1 has an answer: describe the
grain in a few numbers, and let the player draw it again during playback. The hard part
is finding the right numbers. autotranscode doesn't guess them from a preset: it measures
what each encode lost, draws the grain, checks it against the source and corrects it.

**Night of the Living Dead** (1968, public domain), two minutes of the 1080p Blu-ray,
79% smaller. One frame at 2x: the source, the encode without its grain, and the encode
as a player shows it.

![Night of the Living Dead: an eye and cheek in the source, the AV1 encode without grain, and as played](docs/grain-notld.png)

[More examples](docs/grain-examples.md) show Apollo 11, John F. Kennedy at Rice
University and Charade, with measurements and the grain on its own.

[How the grain is made](TECHNICAL.md#how-the-grain-is-made) goes through the steps,
with the measurements behind each.

Against the grain options of SVT-AV1 and its forks on the same four excerpts, scored
by how many times off from the source's grain each is (lower is better; see the
[grain benchmark](TECHNICAL.md#grain-benchmark)):

| Grain | Score | Furthest off in |
|---|---|---|
| **autotranscode** | **1.20** | repeating patterns, texture too fine |
| SVT-AV1-Tritium `--film-grain -1` | 1.34 | repeating patterns, strength |
| SVT-AV1, SVT-AV1-HDR, SVT-AV1-PSY `--film-grain` | 1.78 | strength: far too weak |
| SVT-AV1-HDR `--noise 50` | 1.84 | strength, colour |
| SVT-AV1-Tritium `--photon-noise` | 1.91 | colour, strength |

### Where the grain falls short

- **Some players show no grain.** mpv, VLC and desktop browsers draw it (through
  dav1d). Some hardware decoders ignore it and show the smoother picture underneath.
- **Coarse grain comes out finer.** The softest grain AV1 can draw without visible
  patterns is still crisper than the coarsest film grain.
- **A paused frame can show faint repeating patterns.** The player builds each frame's
  grain from one small tile.
- **Its strength can be a little off in places.** It is matched to the source on a few
  frames of each scene, not on every frame.

## How it works

autotranscode decides what to encode and how, and drives
[SVT-AV1](https://github.com/AOMediaCodec/SVT-AV1),
[Av1an](https://github.com/rust-av/Av1an),
[SvtFgEssential](https://github.com/nekotrix/SVT-AV1-Essential),
[grav1synth](https://github.com/rust-av/grav1synth),
[av-scenechange](https://github.com/rust-av/av-scenechange) and
[jellyfin-ffmpeg](https://github.com/jellyfin/jellyfin-ffmpeg)
([what each does](TECHNICAL.md#the-tools)). [TECHNICAL.md](TECHNICAL.md) explains the
design, how the settings were arrived at, and
[what is kept when a run stops](TECHNICAL.md#resuming-in-detail).

## Development

```bash
python3 -m unittest discover -s tests     # stdlib only
scripts/release.sh X.Y.Z                  # release, by pull request
```

How a release is made is in [Releases](TECHNICAL.md#releases).

## License

0BSD, see [LICENSE](LICENSE). The exception is
`scripts/grav1synth-0.2.0-grain-flag.patch`, a change to grav1synth, which is
MIT-licensed by its authors.
