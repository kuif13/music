#!/usr/bin/env python3
"""
ChurchMouse PDF -> MusicXML converter.

Finds PDFs that have no MusicXML yet, runs each through Audiveris (optical
music recognition), uploads the resulting .mxl to R2 and records it against the
PDF. Runs on a PC and talks only to the app's own API, so it needs no
Cloudflare or R2 credentials - just the CONVERTER_TOKEN from converter.env.

    py convert.py --dry-run          list what would be converted
    py convert.py --limit 5          convert the next five
    py convert.py                    convert everything outstanding
    py convert.py --retry-failed     include PDFs that failed before
    py convert.py --typeset-only     skip scanned PDFs, leaving them for later
    py convert.py --title "Ps 1"     only this music record's PDFs (repeatable)
    py convert.py --pdf <id>         convert one PDF (--force to replace its MusicXML)
    py convert.py --import <id> <file.mxl>   attach your own corrected MusicXML

Standard library only; nothing to pip install. See README.md for setup.
"""

import argparse
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from glob import glob
from pathlib import Path

HERE = Path(__file__).resolve().parent
USER_AGENT = 'churchmouse-musicxml-converter/1.0'
NETWORK_RETRIES = 3
ERROR_TAIL_CHARS = 1500

# Genevan psalms are printed in free rhythm: no barlines, only a final one. Audiveris
# then reads each whole system as a single measure, cannot fit it to the printed
# time signature, and drops every chord it cannot place in time - on Psalm 1 it kept
# about a quarter of the notes. Making every time signature too wide to qualify
# lets it accept measures of free length, which recovered all of them. Barlined
# music recognises the same either way but would lose its time signature, so this
# is only used as a retry when the first pass reports unplaced chords.
FREE_RHYTHM_ARGS = ['-constant', 'org.audiveris.omr.sheet.time.TimeBuilder.maxTimeWidth=0.1']
UNPLACED_CHORD_MARKER = 'No timeOffset'

log = logging.getLogger('converter')


class FatalError(Exception):
    """Stop the whole run: misconfiguration, bad token, or the API unreachable."""


class ConversionError(Exception):
    """This PDF could not be converted. Recorded against it; the run continues."""


class SkippedScan(Exception):
    """--typeset-only and this PDF is a scan. Nothing is recorded; it stays pending."""


# ── Configuration ────────────────────────────────────────────────────────────

def load_config():
    """converter.env beside this script, then real environment variables on top."""
    cfg = {}
    env_file = HERE / 'converter.env'

    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            cfg[key.strip()] = value.strip().strip('"').strip("'")

    for key in ('API_BASE', 'CONVERTER_TOKEN', 'AUDIVERIS_CMD', 'TIMEOUT_MINUTES'):
        if os.environ.get(key):
            cfg[key] = os.environ[key]

    if not cfg.get('API_BASE'):
        raise FatalError(f'API_BASE is not set. Copy converter.env.example to {env_file.name} and fill it in.')
    if not cfg.get('CONVERTER_TOKEN'):
        raise FatalError(f'CONVERTER_TOKEN is not set in {env_file.name}. See README.md, "One-time setup".')

    cfg['API_BASE'] = cfg['API_BASE'].rstrip('/')
    cfg['TIMEOUT_MINUTES'] = float(cfg.get('TIMEOUT_MINUTES') or 15)
    return cfg


def find_audiveris(cfg):
    """The command used to launch Audiveris, as an argument list."""
    if cfg.get('AUDIVERIS_CMD'):
        # posix=False keeps Windows backslashes; strip the quotes it leaves on.
        return [part.strip('"') for part in shlex.split(cfg['AUDIVERIS_CMD'], posix=False)]

    for name in ('Audiveris', 'audiveris'):
        found = shutil.which(name)
        if found:
            return [found]

    for root in (os.environ.get('ProgramFiles', r'C:\Program Files'),
                 os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'),
                 os.environ.get('LOCALAPPDATA', '')):
        if not root:
            continue
        for pattern in ('Audiveris*/Audiveris.exe', 'Audiveris*/bin/Audiveris.bat', 'Audiveris*/**/Audiveris.exe'):
            hits = sorted(glob(os.path.join(root, pattern), recursive=True))
            if hits:
                return [hits[0]]

    raise FatalError('Audiveris not found. Install it, or set AUDIVERIS_CMD in converter.env to its full path.')


# ── API client ───────────────────────────────────────────────────────────────

class Api:
    def __init__(self, base, token):
        self.base = base
        self.token = token

    def _request(self, method, path, body=None, content_type=None, timeout=120):
        headers = {
            'Authorization': 'Bearer ' + self.token,
            # Cloudflare's bot protection rejects urllib's default User-Agent.
            'User-Agent': USER_AGENT,
        }
        if content_type:
            headers['Content-Type'] = content_type

        last_error = None
        for attempt in range(1, NETWORK_RETRIES + 1):
            req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                detail = _error_text(e)
                if e.code == 401:
                    raise FatalError('The API rejected CONVERTER_TOKEN (401). It must match the '
                                     'CONVERTER_TOKEN secret set on the worker.')
                if e.code == 503:
                    raise FatalError(f'The API says the converter is not configured (503): {detail}. '
                                     'The CONVERTER_TOKEN secret has not been set on the worker.')
                if e.code < 500:
                    raise ApiClientError(e.code, detail)
                last_error = f'HTTP {e.code}: {detail}'
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_error = str(getattr(e, 'reason', e))

            if attempt < NETWORK_RETRIES:
                wait = 5 * attempt
                log.warning('  API %s %s failed (%s); retrying in %ss', method, path, last_error, wait)
                time.sleep(wait)

        raise FatalError(f'API unreachable after {NETWORK_RETRIES} attempts: {method} {path}: {last_error}')

    def pending(self, limit, retry_failed):
        q = f'/converter/pending?limit={limit}' + ('&retryFailed=1' if retry_failed else '')
        return json.loads(self._request('GET', q))

    def download_pdf(self, pdf_id, dest):
        dest.write_bytes(self._request('GET', f'/converter/pdf/{pdf_id}', timeout=300))

    def upload_musicxml(self, pdf_id, data):
        return json.loads(self._request('PUT', f'/converter/pdf/{pdf_id}/musicxml', body=data,
                                        content_type='application/vnd.recordare.musicxml'))

    def mark_failed(self, pdf_id, reason):
        body = json.dumps({'error': reason}).encode('utf-8')
        return json.loads(self._request('POST', f'/converter/pdf/{pdf_id}/failed', body=body,
                                        content_type='application/json'))


class ApiClientError(Exception):
    def __init__(self, status, detail):
        super().__init__(f'HTTP {status}: {detail}')
        self.status = status


def _error_text(http_error):
    try:
        raw = http_error.read().decode('utf-8', 'replace')
        return json.loads(raw).get('error', raw)[:300]
    except Exception:
        return http_error.reason or 'no detail'


# ── Audiveris ────────────────────────────────────────────────────────────────

def run_audiveris(audiveris, pdf_path, out_dir, timeout_s, extra_args=()):
    """Run Audiveris on one PDF; return (the .mxl files it produced, its log text)."""
    cmd = audiveris + ['-batch', '-export', *extra_args, '-output', str(out_dir), '--', str(pdf_path)]
    log.debug('  $ %s', subprocess.list2cmdline(cmd))

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
    try:
        output, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise ConversionError(f'Audiveris timed out after {timeout_s / 60:g} minutes')

    text = output.decode('utf-8', 'replace') if output else ''
    (out_dir / 'audiveris.log').write_text(text, encoding='utf-8')

    # Audiveris writes into a per-book subfolder, and one file per movement
    # (name.mvt1.mxl, name.mvt2.mxl, ...), so search the whole output tree.
    # Its exit code is not a reliable success signal; the files are.
    produced = sorted(out_dir.rglob('*.mxl'))

    if not produced:
        tail = text.strip()[-ERROR_TAIL_CHARS:] or '(no output)'
        raise ConversionError(f'Audiveris produced no MusicXML (exit code {proc.returncode}). Output tail:\n{tail}')

    return produced, text


def count_pitched_notes(mxl_paths):
    """Pitched notes across the given .mxl files; rests are not counted."""
    total = 0
    for path in mxl_paths:
        with zipfile.ZipFile(path) as z:
            for member in z.namelist():
                if member.startswith('META-INF') or not member.endswith('.xml'):
                    continue
                root = ET.fromstring(z.read(member))
                total += sum(1 for el in root.iter()
                             if el.tag.rsplit('}', 1)[-1] == 'note'
                             and any(c.tag.rsplit('}', 1)[-1] == 'pitch' for c in el))
    return total


def _kill_tree(proc):
    # Audiveris.exe launches a separate java.exe; killing only the launcher
    # would leave the JVM running in the background.
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()
    proc.wait()


# ── Main loop ────────────────────────────────────────────────────────────────

def looks_scanned(pdf_path):
    """True for a scanned page: page images and no fonts at all.

    Typeset PDFs from notation software draw the music with fonts and vector
    paths; a scan is a picture of the page. Recognition is far better on the
    former, so --typeset-only converts those and leaves scans for later.

    Errs towards "typeset": a scan with an OCR text layer has fonts, and a PDF
    that packs its objects into compressed object streams hides both markers.
    Either way the PDF is simply converted, which is harmless.
    """
    data = pdf_path.read_bytes()
    has_images = re.search(rb'/Subtype\s*/Image', data) is not None
    has_fonts = re.search(rb'/BaseFont|/FontDescriptor', data) is not None
    return has_images and not has_fonts


def convert_one(api, audiveris, item, timeout_s, keep_work, typeset_only=False):
    work = Path(tempfile.mkdtemp(prefix='cm-mxl-'))
    try:
        # Named by id: Audiveris names its output after the input file, and the
        # stored file names can contain characters it handles badly.
        pdf_path = work / f"{item['id']}.pdf"
        try:
            api.download_pdf(item['id'], pdf_path)
        except ApiClientError as e:
            # A missing file is permanent: record it so it is not retried on
            # every run. If the row itself is gone, recording fails harmlessly.
            if e.status == 404:
                raise ConversionError(f'Could not download the PDF: {e}')
            raise

        if typeset_only and looks_scanned(pdf_path):
            raise SkippedScan()

        out_dir = work / 'out'
        out_dir.mkdir()

        started = time.monotonic()
        produced, audiveris_log = run_audiveris(audiveris, pdf_path, out_dir, timeout_s)

        unplaced = audiveris_log.count(UNPLACED_CHORD_MARKER)
        if unplaced:
            produced = retry_free_rhythm(audiveris, pdf_path, work, timeout_s, produced, unplaced)

        elapsed = time.monotonic() - started

        if len(produced) > 1:
            # One database column holds one file. Rather than silently keep
            # only the first movement, leave it for review.
            raise ConversionError(
                f'Audiveris split this PDF into {len(produced)} movements '
                f'({", ".join(p.name for p in produced)}); multi-movement scores are not supported yet')

        result = api.upload_musicxml(item['id'], produced[0].read_bytes())
        log.info('  done in %.0fs -> %s (%s bytes)', elapsed, result['musicxml_r2_key'], result['bytes'])
        if keep_work:
            # Name the exact file: after a free-rhythm retry the folder holds
            # both passes, and the discarded one is easy to open by mistake.
            log.info('  uploaded file kept: %s', produced[0])
    except SkippedScan:
        keep_work = False   # nothing worth keeping: no recognition was run
        raise
    finally:
        if keep_work:
            log.info('  work folder kept: %s', work)
        else:
            shutil.rmtree(work, ignore_errors=True)


def retry_free_rhythm(audiveris, pdf_path, work, timeout_s, first, unplaced):
    """Second pass with time signatures ignored; keep whichever pass found more notes."""
    log.info('  %d chords could not be placed in time (free rhythm?); retrying with time signatures ignored',
             unplaced)

    out_dir = work / 'out-free-rhythm'
    out_dir.mkdir()

    try:
        second, _ = run_audiveris(audiveris, pdf_path, out_dir, timeout_s, FREE_RHYTHM_ARGS)
    except ConversionError as e:
        log.warning('  retry produced nothing (%s); keeping the first pass', str(e).splitlines()[0])
        return first

    n_first, n_second = count_pitched_notes(first), count_pitched_notes(second)
    keep_second = n_second > n_first
    log.info('  notes: %d with time signature, %d ignoring it -> keeping %s',
             n_first, n_second, 'the free-rhythm pass' if keep_second else 'the first pass')
    return second if keep_second else first


MXL_MIMETYPE = b'application/vnd.recordare.musicxml'
MXL_CONTAINER = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                 b'<container><rootfiles><rootfile full-path="score.musicxml" '
                 b'media-type="application/vnd.recordare.musicxml+xml"/></rootfiles></container>\n')


def _score_root(xml_bytes, where):
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise FatalError(f'{where} is not valid XML: {e}')
    if root.tag.rsplit('}', 1)[-1] not in ('score-partwise', 'score-timewise'):
        raise FatalError(f'{where} is XML but not a MusicXML score (root element <{root.tag}>)')
    return root


def _count_notes(root):
    return sum(1 for el in root.iter()
               if el.tag.rsplit('}', 1)[-1] == 'note'
               and any(c.tag.rsplit('}', 1)[-1] == 'pitch' for c in el))


def prepare_import(path):
    """Read a MusicXML file for upload; return (.mxl bytes, pitched-note count).

    Accepts compressed .mxl, or uncompressed .musicxml/.xml - MuseScore exports
    either - and packs the latter into a .mxl, which is what the API stores.
    """
    if not path.is_file():
        raise FatalError(f'File not found: {path}')
    data = path.read_bytes()

    if data[:5] == b'%PDF-':
        raise FatalError(f'{path.name} is a PDF. --import needs the MusicXML file (.mxl or .musicxml) '
                         'exported from MuseScore or similar.')

    if data[:4] == b'PK\x03\x04':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                container = ET.fromstring(z.read('META-INF/container.xml'))
                rootfile = next(e.get('full-path') for e in container.iter() if e.get('full-path'))
                root = _score_root(z.read(rootfile), f'{path.name}:{rootfile}')
        except (zipfile.BadZipFile, KeyError, StopIteration, ET.ParseError) as e:
            raise FatalError(f'{path.name} is a zip but not a valid .mxl file ({e})')
        return data, _count_notes(root)

    root = _score_root(data, path.name)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        # The MusicXML spec puts an uncompressed mimetype entry first.
        z.writestr(zipfile.ZipInfo('mimetype'), MXL_MIMETYPE, compress_type=zipfile.ZIP_STORED)
        z.writestr('META-INF/container.xml', MXL_CONTAINER, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr('score.musicxml', data, compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue(), _count_notes(root)


def import_musicxml(api, pdf_id, path):
    """Attach an existing MusicXML file to a PDF, replacing any automatic draft."""
    data, notes = prepare_import(path)
    if notes == 0:
        raise FatalError(f'{path.name} contains no notes; refusing to attach an empty score')
    try:
        result = api.upload_musicxml(pdf_id, data)
    except ApiClientError as e:
        raise FatalError(f'Upload refused: {e}' + (' (no PDF with that id)' if e.status == 404 else ''))
    log.info('Attached %s to PDF %s: %d notes -> %s (%s bytes)',
             path.name, pdf_id, notes, result['musicxml_r2_key'], result['bytes'])


# Scans found by --typeset-only are remembered here, so later runs skip them
# without downloading each one again just to look inside.
KNOWN_SCANS_FILE = HERE / 'known_scans.json'


def load_known_scans():
    try:
        return set(json.loads(KNOWN_SCANS_FILE.read_text(encoding='utf-8')))
    except (FileNotFoundError, ValueError):
        return set()


def save_known_scans(ids):
    KNOWN_SCANS_FILE.write_text(json.dumps(sorted(ids), indent=0), encoding='utf-8')


def describe(item):
    title = item.get('title') or '?'
    desc = item.get('description') or ''
    return f'{title} - {desc}' if desc else title


def main():
    parser = argparse.ArgumentParser(description='Convert ChurchMouse PDFs to MusicXML with Audiveris.')
    parser.add_argument('--limit', type=int, default=0, help='convert at most N PDFs (default: all)')
    parser.add_argument('--retry-failed', action='store_true', help='also retry PDFs that failed before')
    parser.add_argument('--dry-run', action='store_true', help='list what would be converted, then stop')
    parser.add_argument('--title', action='append', metavar='TITLE',
                        help='only PDFs of the music record with exactly this title; repeatable')
    parser.add_argument('--typeset-only', action='store_true',
                        help='skip scanned PDFs, leaving them for later; convert only typeset ones')
    parser.add_argument('--pdf', metavar='ID', help='convert just this PDF id')
    parser.add_argument('--force', action='store_true',
                        help='with --pdf: replace MusicXML it already has (e.g. a corrected import)')
    parser.add_argument('--import', dest='import_args', nargs=2, metavar=('ID', 'FILE'),
                        help='attach an existing MusicXML file (.mxl or .musicxml) to PDF ID')
    parser.add_argument('--keep-work', action='store_true', help='keep each temp folder for inspection')
    parser.add_argument('--verbose', action='store_true', help='log the Audiveris command line')
    args = parser.parse_args()

    setup_logging(args.verbose)

    try:
        cfg = load_config()
        api = Api(cfg['API_BASE'], cfg['CONVERTER_TOKEN'])
        timeout_s = cfg['TIMEOUT_MINUTES'] * 60

        if args.import_args:
            pdf_id, file_name = args.import_args
            import_musicxml(api, pdf_id, Path(file_name))
            return 0

        # The worklist: PDFs without MusicXML. --pdf also consults it, with
        # failures included, to tell whether that PDF already has a file.
        data = api.pending(5000, args.retry_failed or bool(args.pdf))
        items, total = data['items'], data['total']

        if args.pdf:
            match = [i for i in items if i['id'] == args.pdf]
            if not match and not args.force:
                raise FatalError(
                    f'PDF {args.pdf} already has MusicXML (or does not exist). Converting it again '
                    'would replace that file, including any corrected version you imported. '
                    'Add --force to replace it anyway.')
            items = match or [{'id': args.pdf, 'title': args.pdf}]

        if args.title:
            wanted = {t.strip().lower() for t in args.title}
            items = [i for i in items if (i.get('title') or '').strip().lower() in wanted]

        known_scans = load_known_scans() if args.typeset_only else set()
        if known_scans:
            before = len(items)
            items = [i for i in items if i['id'] not in known_scans]
            if before != len(items):
                log.info('Skipping %d PDF(s) already known to be scans.', before - len(items))

        if args.limit:
            items = items[:args.limit]

        scope = []
        if args.retry_failed: scope.append('including earlier failures')
        if args.title: scope.append('titles: ' + ', '.join(args.title))
        if args.typeset_only: scope.append('typeset only')
        log.info('%d PDF(s) need MusicXML; processing %d%s.',
                 total, len(items), f" ({'; '.join(scope)})" if scope else '')

        if args.dry_run:
            for item in items:
                note = '  [failed before]' if item.get('musicxml_status') == 'failed' else ''
                log.info('  %s  %s%s', item['id'], describe(item), note)
            if args.typeset_only:
                log.info('(Scans are only identified once downloaded, so some of these may be skipped.)')
            return 0

        if not items:
            return 0

        audiveris = find_audiveris(cfg)
        log.info('Audiveris: %s', subprocess.list2cmdline(audiveris))

    except FatalError as e:
        log.error('%s', e)
        return 2

    done = failed = skipped = 0
    run_started = time.monotonic()

    try:
        for n, item in enumerate(items, 1):
            log.info('[%d/%d] %s  (%s)', n, len(items), describe(item), item['id'])
            try:
                convert_one(api, audiveris, item, timeout_s, args.keep_work, args.typeset_only)
                done += 1
            except SkippedScan:
                skipped += 1
                known_scans.add(item['id'])
                save_known_scans(known_scans)
                log.info('  skipped: scanned PDF (left for later)')
            except ConversionError as e:
                failed += 1
                log.warning('  FAILED: %s', str(e).splitlines()[0])
                try:
                    api.mark_failed(item['id'], str(e))
                except ApiClientError as mark_error:
                    log.warning('  could not record the failure: %s', mark_error)
            except ApiClientError as e:
                # e.g. the PDF was deleted since the list was fetched.
                failed += 1
                log.warning('  skipped: %s', e)

    except FatalError as e:
        log.error('Stopping: %s', e)
        return finish(done, failed, skipped, run_started, code=2)
    except KeyboardInterrupt:
        log.warning('Interrupted. The PDF in progress was left untouched and will be picked up next run.')
        return finish(done, failed, skipped, run_started, code=130)

    return finish(done, failed, skipped, run_started)


def finish(done, failed, skipped, started, code=0):
    minutes = (time.monotonic() - started) / 60
    extra = f', {skipped} scans skipped' if skipped else ''
    log.info('Finished: %d converted, %d failed%s, in %.1f minutes.', done, failed, extra, minutes)
    return code


def setup_logging(verbose):
    # A console that cannot encode a title (e.g. "dié") must not crash the run.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')

    logs = HERE / 'logs'
    logs.mkdir(exist_ok=True)
    logfile = logs / time.strftime('run-%Y%m%d-%H%M%S.log')

    fmt = logging.Formatter('%(asctime)s %(message)s', '%H:%M:%S')
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    to_file = logging.FileHandler(logfile, encoding='utf-8')
    to_file.setFormatter(fmt)

    log.addHandler(console)
    log.addHandler(to_file)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)


if __name__ == '__main__':
    sys.exit(main())
