# From photos and a multimeter to a schematic

A real board without documentation: a Raise RZ-FD10 CAN box, photographed with a
phone and probed with a multimeter. The schematic holds what is known so far,
not the whole board.

![The front, squared, and the back seen through it](prepared.jpg)

| File | What it is |
|---|---|
| `front.jpg`, `back.jpg` | the photos, cropped around the board |
| `prepared.jpg` | both faces squared and lined up, the back as seen through the front |
| `measurements.csv` | what the multimeter found |
| `board_model.json` | parts, pins, connections and notes |
| `kicad/` | the schematic drawn from the model |

## How it was made

1. `update_board_model` recorded the parts read on the photos and two guessed
   connections.
2. `import_continuity_table` added `measurements.csv` as confirmed connections.
3. `prepare_board_photos` squared the photos and cut a tile around each part.
   The corners were found; the scale is the 18 mm between the first and last pin
   of a row of the 20-pin connector, assuming its pitch is 2.0 mm; the landmarks
   are the mounting holes and the ends of the 5-hole header:

   ```json
   {
     "sources": ["front.jpg", "back.jpg"],
     "scale_points": {"back": [[500, 424], [934, 427]]},
     "length_mm": 18,
     "landmarks": {
       "front": {"h1": [456, 723], "h2": [1597, 733], "h3": [504, 2456], "h4": [1593, 2383],
                 "swd1": [869, 1916], "swd5": [1147, 1905]},
       "back": {"h1": [1090, 578], "h2": [332, 570], "h3": [1073, 1719], "h4": [326, 1717],
                "swd1": [831, 1365], "swd5": [643, 1365]}
     },
     "path": "board_model.json"
   }
   ```

4. `generate_schematic_from_model` drew it. Orange is still to be verified:

![The schematic](schematic.png)

## How well the photos alone read this board

All of these were measured against the multimeter, after the schematic above
was drawn. The scripts are not part of the repository; the numbers are.

| What | Result |
|---|---|
| Parts placed in the model | 11 of 11 within about 1 mm on the photos (the model holds 11 of about 100 parts) |
| Part markings | U1 reads "2056AFA" on the photo; the model has "205GAFA" |
| Vias matched front to back | 19 of 24 picked by eye; offset median 0.15 mm, worst 0.32 mm |
| Via check on its own | says "via" at 38 % (front) and 48 % (back) of random points: use it only on points picked by eye |
| Measured connections followed pin to pin | 0 of 4 that could be read by eye; 9 more could not even be read by eye |
| Track pieces followed (pad, via or bend to the next) | 5 of 7 |
| Wrong routes refused | 8 of 8; 2 of them only because the photo showed nothing there |

`view_board_photo` and `propose_connections_from_photo` do what they promise
on a piece of track you can see: they follow it or refuse it, and never accept
a wrong one. Whole connections fail where a track goes out of sight:

- under connector J1 and under the printed box of J3;
- under the resistors on the CAN lines;
- around the microcontroller, where tracks change face;
- in the ground pour.

![Pieces followed (green) and refused (red); yellow marks where it stopped](tracks.jpg)

### Joining tracks straight under a part

If a track goes under a part and one comes out on the other side along the
same line, are they the same track? Of the 12 measured connections the rule
applies to 2:

- **CANH, J1.3 to U2.7:** right.
- **CANL, J1.4 to U2.6:** wrong. The line touches J1.3 first, so it would join
  CANL to CANH. 0.3 mm of misalignment between the photos decides whether it
  touches.

Two more joins under U2 are not in the measurements. One would pass over a via
that shows on the back under U2, and so hide a change of face. So there is no
gain on this board. Such a join could only be offered as a guess to measure if:

- it stops at the first pad it touches and is dropped if that pad belongs to
  another pin;
- no via shows on the back along the line.

![Straight joins (orange dashes) between pieces followed on the photo (green)](straight_guesses.jpg)

### What this means for a board like this

The photos give the parts, their places and the pieces of track you can see.
The multimeter gives the connections. What neither shows is left open in the
model, not guessed.
