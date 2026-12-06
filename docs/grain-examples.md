# Grain examples

Four public-domain excerpts, and what AV1's synthetic grain does for each.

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
24 Mbps). 79% smaller; fine texture 60% without the grain; grain put back 101%.

![Night of the Living Dead: an eye and cheek in the source, the AV1 encode without grain, and as played](grain-notld.png)

*Without the grain the skin goes smooth. In this crop the grain put back is
stronger than what was lost (123%); over the excerpt it is 101%.*

**Apollo 11** (NASA, 1969), 87 seconds of 16mm landing footage, a 720p MPEG-2
transfer at 50 Mbps. 83% smaller; fine texture 80% without the grain; grain put
back 94%.

![Apollo 11: the lunar surface in the source, the AV1 encode without grain, and as played](grain-apollo11.png)

*The encode alone keeps most of the texture here, so the difference is small; the
grain brings back the fine speckle on the surface.*

**John F. Kennedy at Rice University** (NASA, 1962), one minute of 16mm colour
film, a 720p ProRes 422 transfer. Fine texture 81% without the grain; grain put
back 96%. The AV1 file is 98% smaller, which says more about ProRes, an editing
format, than about AV1.

![John F. Kennedy at Rice University: the source, the AV1 encode without grain, and as played](grain-jfk.png)

*Subtle again: the encode without grain is slightly softer on the face and hair.*

**Charade** (1963, public domain in the US), one minute of the 4K disc (HEVC,
96 Mbps). 30% smaller; fine texture 83% without the grain; grain put back 107%.
Its grain is expensive to encode: with the smoothing off
(`grain.denoise_before_encode = false`) the encode was heading for 8% smaller,
below the 10% a video must save, and autotranscode left the file alone.

![Charade: a payphone dial in the source, the AV1 encode without grain, and as played](grain-charade.png)

*The encode without grain is smooth and blotchy; as played, the grain is back at
about the source's strength.*

## The grain on its own

The same four crops, brightness only, with the picture taken out and the
difference amplified 8x. Left, the source minus the encode without grain: mostly
the grain that was smoothed away, before and during the encode. Right, the encode
as played minus the encode without grain: exactly what the player adds.

![Night of the Living Dead: the grain the encode lost next to the synthetic grain, amplified](grain-only-notld.png)

*Night of the Living Dead: stronger than what was lost in this crop (2.7 against
2.2, RMS in 8-bit levels), and finer than the film's own grain, which is
softer and clumpier.*

![Apollo 11: the grain the encode lost next to the synthetic grain, amplified](grain-only-apollo11.png)

*Apollo 11: weaker than what was lost in this crop (2.6 against 3.8; 94% over the
excerpt). The shot shares one strength, which here is less than this frame's
own estimate (3.2 before 0.4.8). The left side is not all film grain: it also
holds the MPEG-2 transfer's own noise, sharper and more speckled.*

![John F. Kennedy at Rice University: the grain the encode lost next to the synthetic grain, amplified](grain-only-jfk.png)

*JFK: weaker in this crop (1.8 against 2.2; 96% over the excerpt), and finer
than the film's grain. In the dark hair, where the film has little grain, there is
little on the right too. The crop is face, hair and crowd rather than flat areas,
so the left side holds some picture detail as well.*

![Charade: the grain the encode lost next to the synthetic grain, amplified](grain-only-charade.png)

*Charade: slightly weaker in this crop (2.4 against 2.5; 107% over the excerpt),
finer again, and with faint diagonal lines (see below). The left side also holds
some of the dial's edges, where the encode differs from the source in more than
grain.*

## What AV1 grain cannot do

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
- **Its strength is matched on a few frames of each scene.** AV1 lets grain vary
  with brightness, and autotranscode matches that too, but only in flat areas of the
  frames it measures. A brightness that is rare there can get somewhat too much or
  too little.
- **The player has to draw it**, as above. A player that does not shows the
  smoother encode.

How the grain is measured, drawn and calibrated is in
[TECHNICAL.md](../TECHNICAL.md#why-film-grain-gets-special-treatment).
