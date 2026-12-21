# Live PCB photography with AnyCamera and FFmpeg

Implemented in `src/kicad_mcp/board_scan.py`, with `board_scan_guide` for the
operator's setup. Tested on a real board (a CAN board) streamed from an iPhone
with AnyCamera. Still open: the macOS and Linux acceptance runs.
This extends [board photo reverse](2026-12-20-board-photo-reverse-design.md).
The static photo workflow remains available without capture dependencies.

## Reference workflow

The earlier canbusford capture script (raise/strumenti/cattura_nitidi.py)
received an RTMP push directly in FFmpeg. OpenCV ranked five frames per
second in groups of five using the variance of the Laplacian. Reuse this
baseline without depending on that checkout. All session controls, file
formats and limits below are proposed for KiCad MCP.

    iPhone / AnyCamera RTMP Streamer
        -> private LAN -> desktop FFmpeg listener and decoder
        -> bounded frame queue -> sharpness ranking -> operator review
        -> accepted front and back PNGs -> prepare_board_photos

Target Windows, macOS and Linux desktops. The phone is an external publisher.
No relay, browser service, mobile app development or cloud processing is needed.
Live capture ends at reviewed photographs. Copper tracing and electrical
confirmation belong to later stages of the board model.

## Operator workflow

1. Select the desktop LAN interface and a writable capture directory. Check
   FFmpeg availability, RTMP listen support, image processing dependencies,
   available space and port conflicts before asking the operator to stream.
2. Start the listener first. Display the destination using the selected
   desktop address, for example `rtmp://<desktop-ip>:1935/live/iphone`.
   For split settings use application `live` and stream name `iphone`.
3. In AnyCamera select the rear camera, disable overlays and start publishing.
   Prefer 4K when available. Start with H.264 and allow a lower resolution on
   slower networks. Report actual decoded dimensions. Ignore audio.
4. Choose front or back. Fill the frame with the entire board, include a
   known distance in the board plane and use diffuse light. Check fine pin
   labels at native resolution. Record scale endpoints and millimetres per
   face. A change of zoom or viewpoint invalidates previous calibration.
5. Capture a fresh burst, inspect the candidate and accept or retake.
   Flip the board, select the other face and repeat. Preserve original
   orientation and record corresponding landmarks for later alignment.
6. Stop to release the port. Export accepted images even when only one face
   is available. Require both faces and valid scale for paired preparation.

## Proposed MCP contract

| Tool | Inputs | Result |
|---|---|---|
| start_board_scan | output_dir, local_address, port (1935), duration_s (1800) | session_id, destination, expiry, state |
| board_scan_status | session_id, preview (false) | state, dimensions, frame age, dropped frames, last error, optional reduced JPEG |
| capture_board_face | session_id, face (front/back) | candidate_id, score, dimensions, warnings, preview |
| review_board_face | session_id, candidate_id, accept, optional scale endpoints and length_mm, optional landmarks | saved revision or discarded candidate, calibration status |
| stop_board_scan | session_id | final manifest path, accepted faces, missing inputs |

Start returns immediately in listening state. Wait up to 60 seconds for the
first frame. Transition to streaming on decode. After five seconds without
a frame mark the source stale, clear the queue and disable capture. Restart
the listener within the original deadline and show that the phone must
republish. A new connection or face change resets the scoring window.
Reject stale candidate IDs and concurrent captures. Stop is idempotent.
On cancellation, expiry or server exit terminate and reap only the owned
decoder, close pipes, release the port and discard unaccepted temporary data.

## Decoder and image quality

Use an optional FFmpeg executable invoked directly with an argument array.
Bind the selected local address in RTMP listen mode, decode only the first
video stream and pipe sampled frames losslessly to the worker. Drain stderr
independently with bounded diagnostics. Cap decoded frames at 3840 × 2160
pixels in either orientation. Keep only the newest pending frame and current
winner. Drop older pending frames under load and report effective sample rate.

At capture time start a new five-sample window at 5 Hz. Time out after
three seconds if incomplete. Rank on a consistent grayscale board region,
using the same working scale throughout the burst. Keep the winning frame
at decoded resolution. Break ties in favour of the newest frame. Warn about
clipped highlights, darkness and motion. A sharpness score ranks a burst
only. Operator review is required because glare and silkscreen edges can
score well while markings remain unreadable.

## Storage and boundaries

Create a unique session directory under an allowed output root. Write
immutable numbered PNGs such as `front-001.png` and `back-001.png`.
Atomically replace `manifest.json` only after a successful image write.
Record schema version, face, revision, relative filename, capture time,
dimensions, score, warnings, scale with its endpoints, named landmarks and
active revision per face. Preserve
earlier accepted images on retake, disconnect, cancellation or disk errors.
Do not record continuous video. Return previews only on request or review.
No schematic or PCB is modified by capture.

Restrict the first version to local MCP sessions and one publisher at a
time. Accept a validated local interface and port, never arbitrary decoder
arguments. RTMP is unencrypted. Use a trusted private network and narrow
inbound TCP access to the publisher where supported. Never change firewall
rules automatically. Distinguish bind errors, missing publisher, unsupported
codec and interrupted stream. Avoid claiming a timeout proves a firewall block.

## Acceptance tests

Run the same checklist on Windows, macOS and Linux. Record OS, FFmpeg build,
resolution, measured sample rate and results separately for each platform.

- Use a local synthetic RTMP publisher with sharp and blurred test frames.
  Verify the sharp frame wins, dimensions survive, and previews are reduced.
- Repeat with AnyCamera over a private LAN. Check front/back separation,
  retakes, readable markings, calibration and export with a real board.
- Disconnect during a burst, reconnect and verify no stale frame can win.
  Change face while previewing and check that the previous face is absent.
- Exercise missing dependencies, occupied port, invalid scale, full disk,
  expired session, duplicate stop and server shutdown. Verify port reuse
  and byte-for-byte preservation of previously accepted images.
- Run static photo import with FFmpeg absent. Confirm the capture module
  remains optional and existing schematic import behaviour is unchanged.
