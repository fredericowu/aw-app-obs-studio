# Measurements

Mac mini M5 Pro (Apple GPU, VideoToolbox), OBS 33.0.3, 1080p30, H.264 hardware
6000 kbps, real Office page through the relay, **local recording only: no stream
key, no RTMP, no YouTube**, container streamer still running during the runs.
Source: cards `4325bf3b` (PR 2) and `4335bf3b` (PR 3a/3b). Reproduce with
`aw-workspace-cli obs-studio bench <stream> [--with <other>] --seconds 120`.

## Baseline being replaced

Container streamer (aw-app-browser-streamer, SwiftShader software render):
13 to 14 fps at about 824% VM CPU.

## One stream (PR 2, 120 s)

| Check | Threshold | Measured |
|---|---|---|
| WebGL renderer | Apple/Metal, not SwiftShader | ANGLE Metal Renderer: Apple M5 Pro |
| Page fps | >= 29 | avg 30.0, min 30.0 (60 reports) |
| OBS active fps | >= 29.5 | avg 30.0, min 30.0 |
| Render skipped | < 1% | 0.000% (3629 frames) |
| Encoder skipped | < 0.5% | 0.000% (3630 frames) |
| OBS process-tree CPU | < 200% | avg 15.9%, peak 18.6% |

## Two streams, concurrent (PR 3a, 120 s)

Two isolated OBS instances (`CFFIXED_USER_HOME` each), slots 0 and 1, the Office
page twice.

| | office | office2 |
|---|---|---|
| WebGL renderer | ANGLE Metal, Apple M5 Pro | same |
| Page fps avg / min | 30.0 / 30.0 | 30.0 / 30.0 |
| OBS fps avg / min | 30.0 / 30.0 | 30.0 / 30.0 |
| Render skipped | 0.000% (3700 frames) | 0.000% (3699) |
| Encoder skipped | 0.000% (3696) | 0.000% (3696) |
| OBS tree CPU avg / peak | 13.1% / 14.2% | 13.6% / 15.9% |
| RSS peak | 727 MB | 801 MB |

System-wide: OBS RSS total peak 1528 MB; swapouts delta 0; GPU Device
Utilization 8.2% average, 17% peak (14% with both OBS up before recording);
`ps` CPU sum 246% average, 334% peak (whole Mac, including the VMs).
Every v1 threshold passed on both streams.

## Behaviour verified live (dummy keys, local RTMP sink on 127.0.0.1)

| Scenario | Result |
|---|---|
| Start | `sending` in about 25 s, sink received about 5.5 Mbps, 30.0 fps, 0% skipped |
| `kill -9` OBS | `retrying`, back to `sending` in about 15 s, no dialog |
| Browser Source renderer frozen (SIGSTOP) | refresh at about 31 s, OBS restart at about 61 s, sending by about 90 s |
| Sink down 20 s, then up | `retrying`, then `sending` |
| Same key on a second stream | refused (400), second session dropped |
| Real ingest URL without takeover | refused (400), no connection attempted |
| Second start with a changed key | output restarted, sink saw a new connection with the new key |
| Agent restart | adopts the running OBS by pid |

## What is not measured

- Bytes-flat rung and audio-silent state: unit-tested only, never exercised live.
- Three or more streams: do not extrapolate. `max_streams` (default 2) is raised
  only after a concurrent N-stream bench passes every v1 threshold on every
  stream and its table is posted on the card.
- Real YouTube ingest (no test has contacted it), uplink (about 6.2 Mbps per
  1080p30 stream, uplink speed unknown).
- LIVE-pill screenshot was captured on the Mac but not visually confirmed.

## Gotcha found by the bench

Two OBS started about 2 s apart left the second one's Browser Source never
loading; 30 s apart both work. The agent therefore starts instances one at a
time and holds each until its page has reported.
