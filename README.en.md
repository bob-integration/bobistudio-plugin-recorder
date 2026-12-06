# Recorder — the recorder of Bobi.Studio

*[Version française](README.md)*

Records an MXL flow, picture and sound, to a file. Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `plugins/recorder/`.

## What it does

One video input, 1 to 8 audio inputs and one timecode input, wired from the Cables page. Picture and sound are read **by time index**: each frame takes exactly the samples of the same time slice, on every track. The file is therefore in sync by construction, whatever the delays of the sources.

What is missing is **replaced, never skipped**: repeated picture, silence, or a dropped frame if the encoder cannot keep up with real time. Each case is counted and shown.

Interlaced sources are recorded as they are, without deinterlacing.

![Recorder console during a recording](docs/console.png)

## Profiles

| Family | Profiles |
| --- | --- |
| H.264 / FFV1 | Proxy (8 Mb/s), Mezzanine (50 Mb/s), Archive (lossless) |
| ProRes | Proxy, LT, 422, HQ, 4444 |
| DNxHD / DNxHR | SQ, HQ (1080), HQX 10-bit (any resolution) |

Containers: MOV, MP4, MKV, MXF. Audio as multichannel, stereo or mono tracks, as you choose.

## Readable while recording

The file can be opened while it grows, to edit or play back with a delay:

- **Fragmented MOV**, one fragment per second: the lightest, played back by the Player;
- **Growing MXF OP1a**, written by bmx with one indexed partition per second: the format broadcast editing software expects;
- **MXF OP-Atom**, one file per track, in DNxHD SQ and HQ.

An XML sidecar gives the recording state and the duration reached, updated every second.

## Segments, new clip and loop

- **Segments**: a new file every 10 min, 30 min or 1 h. The switch happens on a frame boundary: put end to end, the files form a continuous stream.
- **New clip**: closes the current file and carries on without losing a frame.
- **Loop**: keeps only the last N minutes. **Save loop** puts the window aside, to come back to an event afterwards.

## Timecode

Counter from zero, timecode read from an ST 2110-40 ancillary flow (a Player's, for example), or time of day from the PTP clock.

## Media library

No folder to choose: each clip enters the media library as soon as recording starts, in the recorder's project, and in a bin if one is set. The name follows a template (`%date%`, `%heure%`, `%n%`).

## Presets and operation

The page only keeps what operation needs: source, name of the next clip, duration, free space, REC and STOP. Technical settings are stored as **presets**, applied to several recorders at once and exported from one installation to another. Applying a preset never interrupts a recording.

The **All recorders** tab drives a whole fleet; **Create several…** deploys one recorder per source.

## Macros and external control

Eight actions are exposed to macros and triggers — start, stop, REC toggle, new clip, save loop, apply a preset — and the state can be read in conditions: preset, bin, name, duration, free space.

## Requirements

Media image `bobi-media` on the node. The container must belong to a project.

## Resources

Four pinned cores, 2 GiB declared. Each profile must keep up with real time on these cores.

## License

GNU GPL v3 or later — see `LICENSE`.
