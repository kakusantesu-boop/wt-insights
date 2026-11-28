# 2560×1600 scoreboard OCR calibration

The bundled profiles describe 16 nickname slots per team for UI scales of 75% and 100%. Rectangles below use game-frame pixel coordinates at 2560×1600.

| Profile | Left nickname ROI | Right nickname ROI | First row | Row pitch | Row height | Last row bottom |
|---|---:|---:|---:|---:|---:|---:|
| UI 75% | x=870..1243 | x=1320..1710 | y=495 | 36 px | 38 px | y=1073 |
| UI 100% | x=748..1243 | x=1320..1844 | y=393 | 48 px | 42 px | y=1155 |

The profiles permit a 0.4× to 2.0× uniform-height transform anchored at the top center. The automatic selector checks accepted row counts, adjacent duplicates, score margin and consecutive frames before publishing a roster. Coordinates can differ with display scaling, window placement, and game UI updates. Use `validate-ocr` for geometry and `ocr-image --image ... --calibration ...` to test your own screenshot.
