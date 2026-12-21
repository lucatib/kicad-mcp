# Undocumented boards

Photograph a real board from a phone, then record its parts and connections.

## Photographing a board from a phone

A phone streams video to the computer over RTMP; FFmpeg decodes 5 frames a
second and the server keeps, from each burst of 5, the sharpest (variance of
the Laplacian on the central half). Local (stdio) sessions only.

- On the computer: FFmpeg (`winget install Gyan.FFmpeg`, `brew install
  ffmpeg`, `sudo apt install ffmpeg`, or `KICAD_MCP_FFMPEG`) and
  `pip install -e ".[image]"`. Allow inbound TCP 1935 on the private network
  only; nothing changes firewall rules for you.
- On the phone: AnyCamera RTMP Streamer (iOS), tested on iPhone with a real
  board; it streams every camera mode the phone has. Any RTMP publisher works,
  such as Larix Broadcaster (iOS and Android). Stream to the `destination`
  `start_board_scan` returns (`rtmp://<address>:1935/live/iphone`).
- For the best pictures: rear main or telephoto camera, 4K H.264 at
  25-40 Mbit/s, keyframe 1 s, audio, overlays and stabilisation off. Phone on
  a stand, parallel to the board and square above it; diffuse light from two
  sides, no flash; focus and exposure locked; a ruler in the board plane for
  the scale. `board_scan_guide` gives the full checklist.

Then `capture_board_face` for `front`, check the preview, and
`review_board_face` to accept it with `scale_points` and `length_mm`, and
`landmarks` (holes or pins visible on both faces, same names on each); flip
the board and do `back`; `stop_board_scan` releases the port. Accepted faces
are `front-001.png`, `back-001.png` (a retake adds `-002`, never overwrites)
and `manifest.json` in a `board-scan-<time>` folder. A score only ranks a
burst: glare can score well on unreadable markings, so look before accepting.
RTMP is unencrypted: use a trusted private network.

The [Raise RZ-FD10 example](../examples/raise_fd10/README.md) is a real board
taken from photos and measurements to a schematic.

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
