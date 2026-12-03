# Motorola Talkabout CTCSS subtones

Source: [Motorola MU Series User Guide, page 1](https://www.motorolasolutions.com/content/dam/msi/docs/business/products/consumertwo-wayradios/mu350r/_static_files/mu350_series_user_guide.pdf),
table **INTERFERENCE ELIMINATOR TONE / CODE VALUES**.

These are the analog Interference Eliminator codes, also called subcodes,
subtones, or privacy codes. They are not the selectable audible call/ringer tones.
The guide lists **1–38 as CTCSS** and **39–121 as DCS**. Code 0 turns tone/code
squelch off; it is not a transmitted CTCSS tone.

| Talkabout code | CTCSS Hz | Talkabout code | CTCSS Hz |
|---:|---:|---:|---:|
| 1 | 67.0 | 20 | 131.8 |
| 2 | 71.9 | 21 | 136.5 |
| 3 | 74.4 | 22 | 141.3 |
| 4 | 77.0 | 23 | 146.2 |
| 5 | 79.7 | 24 | 151.4 |
| 6 | 82.5 | 25 | 156.7 |
| 7 | 85.4 | 26 | 162.2 |
| 8 | 88.5 | 27 | 167.9 |
| 9 | 91.5 | 28 | 173.8 |
| 10 | 94.8 | 29 | 179.9 |
| 11 | 97.4 | 30 | 186.2 |
| 12 | 100.0 | 31 | 192.8 |
| 13 | 103.5 | 32 | 203.5 |
| 14 | 107.2 | 33 | 210.7 |
| 15 | 110.9 | 34 | 218.1 |
| 16 | 114.8 | 35 | 225.7 |
| 17 | 118.8 | 36 | 233.6 |
| 18 | 123.0 | 37 | 241.8 |
| 19 | 127.3 | 38 | 250.3 |

Other brands or model families can number codes differently. Check the radio's
manual rather than assuming a commercial Motorola PL-code chart is equivalent.

## Recording filenames

New recordings use the measured tone, not the configured required tone:

```text
115017-20.mp3        one detected 131.8 Hz tone → Talkabout code 20
115017-20.json       metadata, including ctcss.talkabout_code = 20
115017-20.txt        transcription, when completed
115017.mp3           no unambiguous mapped Talkabout CTCSS tone
115017-20-dup02.mp3  same timestamp/code collision; never overwrite
115017-dup02.mp3     collision without a mapped tone
```

If evidence is insufficient, multiple tones occur, a CTCSS frequency has no
Talkabout 1–38 mapping, or a DCS code is in use, no numeric tone suffix is added.
The JSON retains actual CTCSS measurements/status; no suffix does **not** prove
there was no tone. DCS decoding is not implemented.

Codes are not zero-padded: 88.5 Hz is `-8`, not `-08`. Duplicate suffixes always
use the distinct `-dupNN` form so they cannot be confused with tone codes.
Existing recordings are not renamed. Older recordings may still have the previous
`-02` duplicate suffix; consult their JSON before interpreting an old suffix.
