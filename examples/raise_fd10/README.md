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
