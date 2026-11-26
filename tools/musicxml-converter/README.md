# PDF → MusicXML converter

Runs on a PC. Finds PDFs in ChurchMouse that have no MusicXML yet, converts
each one with [Audiveris](https://github.com/Audiveris/audiveris) (optical
music recognition), uploads the `.mxl` to R2 and records it against the PDF.
This is phase 1 of transposition: phase 2 will transpose from these files.

It talks only to the app's own API, so the PC needs no Cloudflare or R2 keys —
just one token, which can only do these converter operations.

## One-time setup

Run these from the project folder (`D:\churchmouse\music`) unless noted.

**1. Sign Wrangler in** (it opens a browser):

```
npx wrangler login
```

**2. Add the database columns** — skip if already done:

```
npm run db:migrate:002
```

A "duplicate column name: musicxml_r2_key" error means it was already applied.

**3. Create the converter token.** Generate a random value:

```
py -c "import secrets; print(secrets.token_urlsafe(32))"
```

Give it to the worker (paste the value when prompted):

```
npx wrangler secret put CONVERTER_TOKEN
```

**4. Deploy the worker** — after step 2, never before: the delete routes read
the new columns.

```
npx wrangler deploy
```

**5. Configure the converter.** In `tools\musicxml-converter`, copy
`converter.env.example` to `converter.env` and set `CONVERTER_TOKEN` to the
same value as step 3. `converter.env` is gitignored.

**6. Install Audiveris** from its
[releases page](https://github.com/Audiveris/audiveris/releases) (the Windows
installer). The converter looks for it under `C:\Program Files`; if it is
somewhere else, set `AUDIVERIS_CMD` in `converter.env`.

## Running it

From `tools\musicxml-converter`:

| Command | Does |
|---|---|
| `py convert.py --dry-run` | List what would be converted |
| `py convert.py --limit 1 --verbose --keep-work` | Convert one, show the Audiveris command, keep its files |
| `py convert.py --limit 20` | Convert the next 20 |
| `py convert.py` | Convert everything outstanding |
| `py convert.py --retry-failed` | Also retry PDFs that failed before |
| `py convert.py --title "Ps 1" --title "Ps 100"` | Only the PDFs of these music records (exact titles) |
| `py convert.py --typeset-only` | Skip scanned PDFs, leaving them for later |
| `py convert.py --pdf <id>` | Convert one PDF; refuses if it already has MusicXML |
| `py convert.py --pdf <id> --force` | Convert one PDF, replacing the MusicXML it has |
| `py convert.py --import <id> <file>` | Attach your own `.mxl` or `.musicxml` file to a PDF |

Options combine: `--typeset-only --limit 50` converts the next 50 typeset PDFs.

Do the `--limit 1` run first: it is the real check that Audiveris is installed
and invoked correctly. `--keep-work` leaves the temp folder (path is logged)
with Audiveris' own output in `out\audiveris.log`.

It processes oldest first and is safe to stop with Ctrl+C at any point — the
PDF in progress is left untouched and picked up next run. Each run writes a log
to `logs\`.

## Typeset versus scanned PDFs

Recognition is far better on **typeset** PDFs (made by notation software;
sharp at any zoom) than on **scans** (a picture of a printed page). Typeset
barlined music converts cleanly; scans of the hymnal give rough drafts.

`--typeset-only` looks inside each downloaded PDF and skips scans without
recording anything, so they stay available for later. Scans it finds are
remembered in `known_scans.json` (gitignored), so later runs skip them without
downloading them again. Delete that file to have them re-checked.

## Correcting a piece

Automatic results are drafts. For a piece you need to rely on — for example
before transposing it:

1. Convert it with `--keep-work`; the log prints the work folder holding the `.mxl`.
2. Open that file in [MuseScore](https://musescore.org), fix it against the PDF,
   and export it via **File → Export → MusicXML** (compressed or not).
3. Attach it: `py convert.py --import <pdf-id> "C:\path\to\Psalm 1.mxl"`

The import replaces the draft. Afterwards `--pdf <id>` will not overwrite it
without `--force`, and bulk runs never touch PDFs that already have MusicXML.

## What gets recorded

Each PDF row has:

| Column | Meaning |
|---|---|
| `musicxml_r2_key` | R2 key of the `.mxl` (`musicxml/<master>/<pdf>.mxl`) |
| `musicxml_status` | empty = not tried, `done`, or `failed` |
| `musicxml_error` | why the last attempt failed |
| `musicxml_updated_at` | when it was last attempted |

Failed PDFs are **not** retried automatically, so a bad scan is not
re-processed every run. To review them:

```
npx wrangler d1 execute churchmouse-db --remote --command "SELECT p.id, m.title, p.description, substr(p.musicxml_error, 1, 120) FROM pdf_detail p JOIN music_master m ON m.id = p.master_id WHERE p.musicxml_status = 'failed';"
```

## Free-rhythm music (the Genevan psalms)

The psalms are printed without barlines. Audiveris then treats each whole
system as one measure, cannot fit it to the time signature, and drops every
chord it cannot place in time — on Psalm 1 it kept 59 of about 230 notes.

The converter handles this automatically: if Audiveris reports chords it could
not place, it runs a second pass with time signatures ignored and keeps
whichever pass found more notes. You will see a line like
`notes: 59 with time signature, 231 ignoring it -> keeping the free-rhythm pass`.
Barlined music needs only the first pass and keeps its time signature.

## Known limitations

- **Recognition is not perfect.** Audiveris works best on clean, printed scores.
  Expect failures and errors on faint scans and handwriting — check a converted
  file before relying on it for transposition. MuseScore (free) opens `.mxl`.
- **Free-rhythm results have untidy voices.** Without barlines Audiveris splits
  each staff into several voices. The pitches are what transposition needs, but
  the score can look cluttered when displayed.
- **Lyrics and titles are not read.** Audiveris logs "No installed OCR
  languages". Not needed for transposing; installing Tesseract language data
  for Audiveris would add them.
- **Multi-movement scores are recorded as failed.** If Audiveris splits a PDF
  into several movements (e.g. a first and second melody), there is one column
  to store the result in, so it is marked failed with an explanation rather
  than silently keeping only the first.
- **Run one copy at a time.** Two copies would pick up the same PDFs.
- Deleting a PDF or music record in the app also deletes its MusicXML.
