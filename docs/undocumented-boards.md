# Undocumented boards

Photograph a real board from a phone, then record its parts and connections.

## Photographing a board from a phone

A phone streams video to the computer; FFmpeg decodes 5 frames a second and the
server keeps, from each burst of 5, the sharpest (variance of the Laplacian on the
central half). Local (stdio) sessions only. The camera is PWA Camera, a web page
on the phone; an RTMP app is the alternative.

On the computer: FFmpeg (`winget install Gyan.FFmpeg`, `brew install ffmpeg`,
`sudo apt install ffmpeg`, or `KICAD_MCP_FFMPEG`) and `pip install -e ".[image]"`.

For the best pictures: rear main or telephoto camera, the phone on a stand,
parallel to the board and square above it; diffuse light from two sides, no flash;
focus and exposure locked; a ruler in the board plane for the scale.
`board_scan_guide` gives the full checklist.

### PWA Camera, a web page

The companion [PWA Camera](https://lucatib.github.io/pwa-camera/) ([source](https://github.com/lucatib/pwa-camera))
sends the phone's video from its browser: no app, no address to type, no
certificate to install. The same capture, ranking, preview, light sweep,
review and calibration tools are used with both sources.

1. Once: `install_phone_relay`. It downloads [MediaMTX](https://mediamtx.org/) for Windows, macOS
   or Linux. The tunnel uses the system's `ssh`, which all three have.
2. `start_board_scan(output_dir="/path/to/boards", camera_source="pwa")`. After some ten
   seconds it returns a QR code (`qr_code`, also a picture in the scan's folder; after
   `enable_dialogs` it opens on the PC's screen).
3. Scan the code with the phone's own camera, open the link, confirm the address and
   allow the camera: streaming starts by itself. (With PWA Camera already open, **Start
   with QR** reads the same code.) Wait for `board_scan_status` to report streaming.
4. For each face: `capture_board_face` of the whole face, `review_board_face` to
   accept it, [`guide_board_face`](#close-ups-grabbed-while-the-phone-moves) for the
   close-ups, `combine_board_photos` to put them together. Then `stop_board_scan`.

If the phone disconnects, the scan stays alive: open the same link again. Each new
scan has a new address: scan its QR code.

How it works: a browser gives a page the camera, and lets it reach a receiver, only
over HTTPS. `ssh` opens a tunnel to [srv.us](https://docs.srv.us/), or to
[localhost.run](https://localhost.run/docs/) if that does not answer: free services
that need no account and give this computer a random public HTTPS address. Phone and
computer agree on the connection through it; on one network the video then goes
straight from one to the other. From another network, or on mobile data, it cannot:
after some seconds PWA Camera sends JPEG frames through the tunnel instead, up to 5 a
second, and `board_scan_status` says `through_tunnel`. The service could see those
frames, and they use mobile data, up to a megabyte or so a second; localhost.run is
too slow for them, and serves one network only. Both devices need the internet, and the
computer's network must let SSH out (TCP 22). The address also has a random secret path,
held by the QR code: do not share it while a scan is running. Address and programs go
away with the scan, also if the server crashes. Neither service gives any guarantee.

If the video goes through the tunnel although both are on the same network, allow
MediaMTX in the computer's firewall (UDP 8189, private network) and check the network
does not keep its devices apart, as guest networks do. Without internet use an RTMP app, below.

PWA Camera asks for Full HD. Its next version, not published yet, asks for 4K by
default, with Full HD as a choice in Settings. Resolution, codec and camera controls
depend on the phone's browser. `KICAD_MCP_MEDIAMTX` names a MediaMTX you installed
yourself.

#### Your own relay instead

With a MediaMTX you run yourself nothing goes through a tunnel, but the phone has to
trust its HTTPS certificate. Install it on the computer running KiCad MCP. It receives HTTPS WHIP from the browser and exposes the video over
RTSP to the existing FFmpeg decoder. Start MediaMTX before the scan. Use a
certificate trusted by the phone, matching the relay hostname or IP. The
following example is for a trusted private LAN; replace the example phone IP,
relay IP and certificate paths. Limit firewall access to that phone.

```yaml
rtsp: true
rtspAddress: 127.0.0.1:8554
rtspTransports: [tcp]
rtmp: false
hls: false
srt: false
moq: false
webrtc: true
webrtcAddress: 192.168.1.20:8889
webrtcEncryption: true
webrtcServerKey: /path/to/relay.key
webrtcServerCert: /path/to/relay.crt
webrtcAllowOrigins: ["https://lucatib.github.io"]
webrtcLocalUDPAddress: 192.168.1.20:8189
webrtcAdditionalHosts: ["192.168.1.20"]
authMethod: internal
authInternalUsers:
  - user: any
    ips: ["192.168.1.21/32"] # phone only
    permissions:
      - action: publish
        path: pcb
  - user: any
    ips: ["127.0.0.1"]
    permissions:
      - action: read
        path: pcb
paths:
  pcb:
    source: publisher
    overridePublisher: false
```

See the [MediaMTX configuration reference](https://mediamtx.org/docs/references/configuration-file).
Allow TCP 8889 (HTTPS signaling) and UDP 8189 (ICE media) from the phone; RTSP
8554 remains local. The browser requires CORS and an exposed Location header
for WHIP session cleanup. Do not expose this unauthenticated PWA prototype
to the internet. Modern browsers may require local-network permission; accept
only for the intended local relay. No firewall or TLS settings are changed by MCP.

1. Call `board_scan_guide(camera_source="pwa")`.
2. Call `start_board_scan(output_dir="/path/to/boards", camera_source="pwa", whip_endpoint="https://192.168.1.20:8889/pcb/whip")`.
   Use your trusted relay address; `rtsp_port` defaults to 8554.
3. The result has a QR code (`qr_code`, also a picture in the scan's folder; after
   `enable_dialogs` it opens on the PC's screen). On the phone, open PWA Camera,
   press **Start with QR** and point it at the code: it reads the address
   and starts streaming. Wait for
   `board_scan_status` to report streaming.
4. Use the existing capture/review tools. Stop the scan, then disconnect in
   PWA Camera; MCP stops only its own FFmpeg decoder, not the shared relay.

If the publisher or relay disconnects, MCP clears stale frames and retries reading
the same loopback stream until the session expires or stops.

### Close-ups grabbed while the phone moves

`guide_board_face(session_id, face)` photographs a whole face close up with no
chat turn per shot. Capture and accept the [whole face](#capture-and-review) first,
and tell the operator before the call to hold the phone close (about 8 cm on a
41 x 63 mm board). The operator moves the phone over the board; the server finds
each frame on the picture of the whole face (OpenCV, SIFT and a homography) and
saves it when it is close (at least about twice the whole picture's detail),
sharp and shows board not yet covered. Nothing is reviewed on the spot: the
close-ups are read afterwards, together.

The board is split into numbered squares, 4 along its short side (4 x 6 on a
41 x 63 mm board). A shot counts when a square nearly fills the picture, so larger
squares (`columns`, `rows`) let shots from further away cover the board. PWA Camera
shows the map with what is covered, outlines the square asked for on the live
picture and says which way to go: move, closer, slower; the next version shows this
as a one-line guide. **Take**, which the next version no longer has, saves the frame
in front of the camera, **Skip** drops a square. A frame that cannot be placed
(glare, a very close view) is still saved now and then, when it is mostly board
and new.

- The picture of the whole face is the newest accepted one showing the whole
  board; `source` gives another (with `corners` when the board's corners are not
  certain); with neither, the guide takes it first, so turning the board over and
  calling it for `back` is enough.
- The call waits up to `wait_s`, reporting progress; call it again to wait for
  the rest. Use short waits (about 20 s): during a long one the assistant cannot
  answer an operator who talks to it. `tiles=[5, 7]` covers those squares again.
- If the phone disconnects, the scan and its close-ups stay: open the same link
  again.
- Close-ups go to `guided/<face>-NNN.png`, listed under `guided` in
  `manifest.json` with where each one lies on the whole picture. They are not
  revisions of the face. The result has the files, the map and one sheet of all
  of them.
- `combine_board_photos(sources=files, output=..., onto=reference, detail=2)`
  makes one detailed picture of the face out of them, for `prepare_board_photos`.
  It lays them on the plane of the board, so tall parts (electrolytics, crystals,
  connectors) can come out doubled: read those on the close-ups.

The instructions appear on the phone only with PWA Camera through the scan's own
relay; with another source the frames are grabbed all the same.

### Capture and review

To make the tracks stand out, `capture_board_face` with `light_sweep_s` (5 to
40) takes a frame a second while the operator moves a low lamp once round the
board, phone and board still, and makes one picture of them, each part from the
frames that light it best. `combine_board_photos` does the same with pictures
already on disk.

Then `capture_board_face` for `front`, check the preview, and
`review_board_face` to accept it with `scale_points` and `length_mm`, and
`landmarks` (holes or pins visible on both faces, same names on each); flip
the board and do `back`; `stop_board_scan` releases the port. Accepted faces
are `front-001.png`, `back-001.png` (a retake adds `-002`, never overwrites)
and `manifest.json` in a `board-scan-<time>` folder. A score only ranks a
burst: glare can score well on unreadable markings, so look before accepting.

The [Raise RZ-FD10 example](../examples/raise_fd10/README.md) is a real board
taken from photos and measurements to a schematic.

### Alternative: an RTMP app (AnyCamera, Larix)

Call `start_board_scan` with `camera_source="rtmp"` and allow inbound TCP 1935 on
the private network only; nothing changes firewall rules for you.

- On the phone: AnyCamera RTMP Streamer (iOS), tested on iPhone with a real board;
  it streams every camera mode the phone has. Any RTMP publisher works, such as
  Larix Broadcaster (iOS and Android). Stream to the `destination`
  `start_board_scan` returns (`rtmp://<address>:1935/live/iphone`).
- Settings: 4K H.264 at 25-40 Mbit/s, keyframe 1 s; audio, overlays and
  stabilisation off.

A 4K stream may decode only one frame a second: the burst then waits up to 12 s
and settles for 3 frames. RTMP is unencrypted: use a trusted private network.

## Preparing the photos

`prepare_board_photos` takes the front and back pictures, or a scan's folder,
and makes them ready to be read:

- the corners of a green or blue board are found by its colour, also under
  connectors and on a table, those of others on a plain background. When they
  are not certain the photo comes back and they are given as `corners`;
- the perspective is removed and the picture put to scale, from `board_size_mm`
  or from two `scale_points` a known `length_mm` apart on either face;
- the two faces are lined up by `landmarks` they share, and
  `back-through-front.png` shows the back as seen through the front;
- both are cut into `tiles/`, each with its place on the board in mm. With a
  board model as `path`, every part that has a position gets a tile too.

A blurred, burnt-out, tilted or too small photo is refused with the reason;
`force` uses it anyway. Reflections spread over a face can go unreported. Lens
distortion is not removed. The tool recognises nothing: the AI reads the tiles
and records what it sees as hypotheses.

## Letting the server lead

`next_board_step` goes from the prepared photos to the point where the schematic
can be drawn, one question at a time. The server decides the order, checks each
answer against the photos and does the rest by itself:

1. It shows the board piece by piece and asks for the parts: printed name,
   package, marking, place. KiCad's footprint of the package is laid on the metal
   seen in the photo; parts that do not match, and pads no part explains, are
   told back.
2. It follows the tracks of both faces, from the pads and vias. A track that
   vanishes under a part and comes out opposite, in line, is supposed to go
   straight on, with a low confidence.
3. When too few pads show a track it asks the operator for closer photos, a lamp
   moved round, or the phone tilted beside tall parts. `combine_board_photos`
   with `onto` and `detail` lays these on the picture of the whole face.
4. It asks which pad the vias it could not settle go to, on one picture for each
   piece, then the pin names and the pairs to measure.

Then `generate_schematic_from_model` draws the schematic, and
`generate_board_from_model` a board with the outline, the parts in place and the
tracks followed. Pins without a connection are unknown, not unconnected. Between
the parts of a crowded face tracks often cannot be read at all.

During a camera session the server says (through the assistant, or in a dialog
after `enable_dialogs`) when the picture arrives, when
the stream stops, when it is back, and when the session is closed.

`view_board_photo` has filters (`look`): relief, gaps and colour.

## Finding tracks on the photos

`trace_board_tracks` looks at a prepared face by itself for tracks, lanes with a
gap on both sides, and says which vias and named pins each one joins, with a
picture of the nets numbered. It is made for the face without parts, usually the
back. On the back of a CAN decoder photographed by lamp light it found 22 of 28
joins read by eye, in seconds, and added 2 wrong ones between tracks side by
side; on the front of the same board, crowded with parts, most of what it found
was no track. A pin under a blob of solder is given where its track leaves the
solder: the shadow round the blob hides the gaps. Joins between pins named in `pins` are saved as hypotheses.

With both faces prepared, `vias_on_both_mm` lists the vias the other face shows
in the same place. On that board, photographed under a moving lamp, about a
quarter of the vias in nets were seen there too, against 1 in 100 points taken
at random: one listed is a via, one missing is most often under a part or print.

What it leaves out is followed one track at a time, as below.

## Following tracks on the photos

The AI reads a track, the server checks it. `view_board_photo` shows a piece of
a prepared face enlarged, with more contrast and a grid in millimetres; the AI
reads where each track goes and passes it to `propose_connections_from_photo`,
which follows the copper along that route:

| Verdict | Meaning |
|---|---|
| `followed` | the copper goes on all along: saved as a hypothesis with a confidence |
| `interrupted` | the track is cut, runs under a part, or the route slipped onto the next one |
| `no_via` | no via in the same place on both faces where the route changes face |
| `hidden` | printed text or glare covers the gaps beside the track |
| `unreadable` | copper and gaps look the same |

Only `followed` routes are saved, and never over a measurement; the others say
where they fail. The check is on the copper, not on which pin a route starts
from, so every proposal still needs the multimeter. Boards recorded with more
than two layers are refused. On the Raise board true tracks held, and routes
drawn onto the next track, 0.35 mm away, did not. Tracks as light as the gaps,
as under black solder mask, cannot be followed.

## Modelling a board without documentation

`update_board_model` records what is known of a real board in a
`board_model.json`: parts, pins, connections and notes. A connection from a
multimeter (`source: continuity`) is a confirmed fact; one read from a photo is
a hypothesis with a confidence, and never confirms or replaces a measured one.
Ends are `REF.PIN`, or `J1.1.3` for row 1, column 3 of a connector. A change
that would leave errors is not written.

`check_board_model` lists errors, warnings, the nets (each confirmed or still a
hypothesis) and `to_measure`, the guesses to check with the multimeter, least
certain first.

`import_continuity_table` reads a multimeter's table, markdown or CSV, into the
model:

| Position | Connected to | Rest voltage | Notes |
|---|---|---|---|
| J1.1.3 | U1.7 | 2.5 V | twisted pair |
| J1.1.1 | GND | 0 | |
| J1.1.5 | NC | | |

`Connected to` takes pins, a net name, or `NC` for a pin measured as open. A
bare position (`1.3` or `R1-C3`) belongs to the connector the heading above the
table names, or gives the size of (`2x10`, `20 pin`). A photo guess is dropped
when the tester found the pin open or on another named net, and kept as a guess
otherwise. Every conflict, every row that could not be used and every row still
empty is listed.

`generate_schematic_from_model` draws the model as a new KiCad project: a box
for each part with its known pins, joined by net labels and framed by the part's
`function` (CAN, Power...). What is not confirmed stays visible:

- a net that a photo guess helped to make has a name ending in `?`, and the pins
  only guessed carry it in orange;
- a part without a confirmed number has a `?` value and an orange `Verify` field;
- a guess that would join two differently named nets is not drawn but listed.

The report, also in `board_report.json`, lists the unconfirmed connections and
parts and the pins nobody measured (ERC shows those as not connected). Measure,
update the model and generate again; `overwrite` replaces the drawn schematic.

To make the drawing easy to read, give the boxes their real symbols with
`change_symbols`, and lay it out in titled blocks with
`auto_layout_schematic(mode="rails", blocks=[...])` ([more](advanced-design.md)).
