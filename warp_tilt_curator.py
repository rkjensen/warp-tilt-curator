#!/usr/bin/env python3
"""Manual, non-destructive image review and backed-up editing of Warp tomoSTARs."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import math
import hashlib
import json
import threading
import os
from pathlib import Path
import stat
import tempfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import numpy as np
import mrcfile

APP = 'Warp Tilt Curator v1.4.0'
REVIEW_FILE = '.warp_tilt_curator_reviews.json'
PRELOAD_BYTES = 128 * 1024**2
BACKUPS = 'tomostar_backups'
TOL = 0.02  # Absolute angle tolerance (degrees) for rawtlt/tomoSTAR differences.


class ReviewError(Exception):
    pass


def tokens(line):
    """Single-line STAR tokens, preserving backslashes and quoted spaces."""
    result = []
    i = 0
    while i < len(line):
        if line[i].isspace():
            i += 1
            continue
        if line[i] == '#':
            break
        if line[i] in "\"'":
            quote = line[i]
            j = i + 1
            while j < len(line) and not (line[j] == quote and
                    (j + 1 == len(line) or line[j + 1].isspace())):
                j += 1
            if j == len(line):
                raise ReviewError('Unterminated quoted STAR value.')
            result.append(line[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < len(line) and not line[j].isspace():
                j += 1
            result.append(line[i:j])
            i = j
    return tuple(result)


@dataclass(frozen=True)
class Tilt:
    line: int
    values: tuple
    movie: str
    angle: float
    dose: float


@dataclass
class Tomostar:
    path: Path
    raw: bytes
    lines: list
    rows: list[Tilt]
    columns: tuple
    encoding: str

    @classmethod
    def read(cls, path):
        path = Path(path)
        raw = path.read_bytes()
        encoding = 'utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'
        try:
            lines = raw.decode(encoding).splitlines(keepends=True)
        except UnicodeDecodeError as exc:
            raise ReviewError('Expected a UTF-8 tomoSTAR.') from exc
        # Warp emits a single loop, with one complete tilt on each line. Reject
        # unsupported syntax rather than accidentally deleting the wrong row.
        loops = [i for i, line in enumerate(lines) if line.strip().lower() == 'loop_']
        if len(loops) != 1:
            raise ReviewError('Expected one Warp tomoSTAR loop (one tilt per line).')
        i = loops[0] + 1
        columns = []
        while i < len(lines):
            s = lines[i].strip()
            if not s or s.startswith('#'):
                i += 1
                continue
            if not s.startswith('_'):
                break
            columns.append(s.split()[0].lower())
            i += 1
        required = ('_wrpmoviename', '_wrpangletilt', '_wrpdose')
        if len(set(columns)) != len(columns) or not all(c in columns for c in required):
            raise ReviewError('Missing or duplicated required Warp columns.')
        m, a, d = (columns.index(c) for c in required)
        rows = []
        movies = set()
        ended = False
        for index in range(i, len(lines)):
            s = lines[index].strip()
            if not s or s.startswith('#'):
                continue
            if s.lower() == 'stop_' and not ended:
                ended = True
                continue
            if ended or s.startswith((';', '_')) or s.lower().startswith(('data_', 'save_', 'loop_')):
                raise ReviewError(f'Unsupported STAR syntax at line {index + 1}.')
            vals = tokens(lines[index])
            if len(vals) != len(columns):
                raise ReviewError(f'Line {index + 1}: expected {len(columns)} columns, got {len(vals)}.')
            try:
                angle, dose = float(vals[a]), float(vals[d])
            except ValueError as exc:
                raise ReviewError(f'Invalid tilt angle or dose on line {index + 1}.') from exc
            if not math.isfinite(angle) or not math.isfinite(dose) or vals[m] in movies or vals[m] in ('', '?', '.'):
                raise ReviewError(f'Invalid or repeated movie/angle/dose on line {index + 1}.')
            movies.add(vals[m])
            rows.append(Tilt(index, vals, vals[m], angle, dose))
        if not rows:
            raise ReviewError('No tilt rows found.')
        return cls(path, raw, lines, rows, tuple(columns), encoding)

    def without(self, movies):
        movies = set(movies)
        known = {r.movie for r in self.rows}
        if not movies <= known:
            raise ReviewError('Attempted to remove a movie not in the current tomoSTAR.')
        if len(known - movies) < 1:
            raise ReviewError('Cannot remove every tilt in a series.')
        skip = {r.line for r in self.rows if r.movie in movies}
        return ''.join(line for i, line in enumerate(self.lines) if i not in skip).encode(self.encoding)


def read_angles(path):
    try:
        angles = [float(t) for line in path.read_text(encoding='utf-8-sig').splitlines()
                  for t in line.split('#', 1)[0].split()]
    except ValueError as exc:
        raise ReviewError(f'Invalid angle in {path.name}.') from exc
    if not angles or not all(math.isfinite(a) for a in angles):
        raise ReviewError(f'No valid angles in {path.name}.')
    return angles


def match_rows(rows, angles):
    """Match each stack slice to a unique tomoSTAR row by absolute angle.

    rawtlt defines stack order; tomoSTAR row order need not match it.
    Require one candidate per slice and never reuse a row. Do not infer
    sign inversions, offsets, or a nearest match outside the tolerance.
    """
    if not rows or not angles:
        raise ReviewError('No tilt angles available for mapping.')
    mapping = []
    used = set()
    for slice_index, angle in enumerate(angles, 1):
        candidates = [i for i, row in enumerate(rows)
                      if abs(row.angle - angle) <= TOL + 1e-9]
        if not candidates:
            nearest = min(rows, key=lambda row: abs(row.angle - angle))
            delta = abs(nearest.angle - angle)
            raise ReviewError(
                f'No matching tomoSTAR angle for stack slice {slice_index}: '
                f'rawtlt {angle:.6g} degrees, nearest tomoSTAR '
                f'{nearest.angle:.6g} degrees (difference {delta:.6g}; '
                f'tolerance {TOL:g} degrees). '
                f'Stack: {len(angles)} angles; tomoSTAR: {len(rows)} rows. '
                'Check that the stack and angle file belong to this tomoSTAR '
                'and that Warp metadata are current.')
        if len(candidates) != 1:
            values = ', '.join(f'{rows[i].angle:.6g}' for i in candidates)
            raise ReviewError(
                f'Ambiguous mapping for stack slice {slice_index} '
                f'({angle:.6g} degrees): tomoSTAR candidates {values}. '
                'No edits allowed.')
        i = candidates[0]
        if i in used:
            raise ReviewError(
                f'Ambiguous mapping: stack slice {slice_index} '
                f'({angle:.6g} degrees) matches a tomoSTAR row already used '
                'by another slice. No edits allowed.')
        used.add(i)
        mapping.append(rows[i])
    return mapping


def backup_paths(path):
    return sorted((path.parent / BACKUPS / path.name).glob('*.bak'), reverse=True)


def is_subsequence(current, previous):
    if current.columns != previous.columns:
        return False
    it = iter(previous.rows)
    return all(any(old.values == row.values for old in it) for row in current.rows)


def map_stack(doc, angles):
    """Reopen an unchanged old stack after edits using this app's backups."""
    try:
        return match_rows(doc.rows, angles), False
    except ReviewError as original:
        candidates = {}
        for path in backup_paths(doc.path):
            try:
                old = Tomostar.read(path)
                if not is_subsequence(doc, old):
                    continue
                mapping = match_rows(old.rows, angles)
                candidates[tuple(r.values for r in mapping)] = mapping
            except (OSError, ReviewError):
                continue
        if len(candidates) == 1:
            return next(iter(candidates.values())), True
        if len(candidates) > 1:
            raise ReviewError('Several backups give different mappings; regenerate the stack.')
        raise original


def atomic_edit(path, expected, replacement):
    """Write a unique durable backup, then atomically replace the original."""
    path = Path(path)
    if path.is_symlink():
        raise ReviewError('Refusing to replace a symlinked tomoSTAR; use its actual folder.')
    if path.read_bytes() != expected:
        raise ReviewError(f'{path.name} changed on disk; reload before saving.')
    if expected == replacement:
        return None
    folder = path.parent / BACKUPS / path.name
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    fd, backup = tempfile.mkstemp(prefix=stamp + '_', suffix='.bak', dir=folder)
    with os.fdopen(fd, 'wb') as f:
        f.write(expected)
        f.flush()
        os.fsync(f.fileno())
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(replacement)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        if path.read_bytes() != expected:
            raise ReviewError(f'{path.name} changed during saving; no replacement performed.')
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return Path(backup)


def archive_series(path, expected):
    """Atomically move the entire tomoSTAR to a unique deletion archive."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ReviewError('Expected a regular, non-symlink tomoSTAR file.')
    if path.read_bytes() != expected:
        raise ReviewError(f'{path.name} changed on disk; reload before deleting.')
    folder = path.parent / BACKUPS / path.name
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    fd, archive = tempfile.mkstemp(prefix=stamp + '_', suffix='.deleted', dir=folder)
    os.close(fd)
    try:
        if path.is_symlink() or path.read_bytes() != expected:
            raise ReviewError(f'{path.name} changed during deletion; reload first.')
        os.replace(path, archive)
    except BaseException:
        Path(archive).unlink(missing_ok=True)
        raise
    return Path(archive)


def restore_deleted_series(folder, archive):
    """Restore a deleted tomoSTAR without overwriting an active file."""
    folder, archive = Path(folder).resolve(), Path(archive).resolve()
    if (archive.suffix != '.deleted' or archive.parent.suffix != '.tomostar'
            or archive.parent.parent != folder / BACKUPS):
        raise ReviewError('Choose a deletion archive from this tomoSTAR folder.')
    target = folder / archive.parent.name
    if target.exists() or target.is_symlink():
        raise ReviewError(f'{target.name} already exists; no files overwritten.')
    raw = archive.read_bytes()
    fd, tmp = tempfile.mkstemp(prefix='.' + target.name + '.', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(archive.stat().st_mode))
        # Atomic no-overwrite publication; the deletion archive stays independent.
        os.link(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return target


def signature(path):
    s = path.stat()
    return s.st_size, s.st_mtime_ns, s.st_ino


class ReviewStore:
    """Dataset-local review marks, tied to the exact metadata and stack version."""
    def __init__(self, folder):
        self.path = Path(folder) / REVIEW_FILE
        self.entries = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('reviews'), dict):
                raise ReviewError('Unsupported review-state file; leave it untouched.')
            self.entries = data['reviews']

    @staticmethod
    def fingerprint(s):
        return {'star': hashlib.sha256(s.path.read_bytes()).hexdigest(),
                'stack': str(s.stack.resolve()), 'stack_sig': list(signature(s.stack)),
                'angles': hashlib.sha256(s.angle_path.read_bytes()).hexdigest()}

    def reviewed(self, s):
        if not s.stack or s.path.name not in self.entries:
            return False
        try:
            return self.entries[s.path.name] == self.fingerprint(s)
        except OSError:
            return False

    def set(self, s, value):
        entries = self.entries.copy()
        if value:
            entries[s.path.name] = self.fingerprint(s)
        else:
            entries.pop(s.path.name, None)
        if entries == self.entries:
            return
        fd, tmp = tempfile.mkstemp(prefix='.curator-review-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({'version': 1, 'reviews': entries}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        self.entries = entries


@dataclass
class UndoAction:
    kind: str
    series: object
    movie: str = ''
    before: bytes | None = None
    after: bytes | None = None
    archive: Path | None = None
    reviewed: bool = False


class Preloader:
    """One daemon worker, one next-series cache, no Tk calls or file edits."""
    def __init__(self, budget=PRELOAD_BYTES):
        self.budget = budget
        self.cv = threading.Condition()
        self.requested = None
        self.cache = None
        self.generation = 0
        self.closed = False
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def request(self, path=None, start=0):
        with self.cv:
            self.generation += 1
            self.cache = None
            self.requested = (self.generation, path, start) if path else None
            self.cv.notify()

    def take(self, path):
        with self.cv:
            cache = self.cache
            self.generation += 1
            self.requested = self.cache = None
            self.cv.notify()
        if cache and cache[0] == path and cache[1] == signature(path):
            return cache[2]
        return {}

    def close(self):
        with self.cv:
            self.closed = True
            self.generation += 1
            self.cache = self.requested = None
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.closed or self.requested is not None)
                if self.closed:
                    return
                generation, path, start = self.requested
                self.requested = None
            try:
                sig = signature(path)
                with mrcfile.mmap(str(path), mode='r') as m:
                    data = m.data
                    if data.ndim not in (2, 3) or data.dtype.kind not in 'iuf':
                        continue
                    n = 1 if data.ndim == 2 else len(data)
                    size = data.nbytes // n
                    count = min(n, self.budget // max(1, size))
                    for offset in range(count):
                        with self.cv:
                            if self.closed or generation != self.generation:
                                break
                        i = (start + offset) % n
                        image = np.array(data if data.ndim == 2 else data[i], copy=True)
                        if signature(path) != sig:
                            with self.cv:
                                if generation == self.generation:
                                    self.cache = None
                            break
                        with self.cv:
                            if self.closed or generation != self.generation:
                                break
                            if self.cache is None:
                                self.cache = (path, sig, {})
                            self.cache[2][i] = image
            except Exception:
                # Preload is optional. The normal foreground loader reports errors.
                with self.cv:
                    if generation == self.generation:
                        self.cache = None
            finally:
                # Drop the worker's reference even after cancellation.
                image = None
                data = None


@dataclass
class Series:
    path: Path
    stack: Path | None
    problem: str = ''
    doc: Tomostar | None = None
    mapping: list[Tilt] | None = None
    angles: list[float] | None = None
    from_backup: bool = False
    rejected: set | None = None
    index: int = 0
    stack_sig: tuple | None = None
    angle_sig: tuple | None = None
    saved: bool = False
    reviewed: bool = False

    @property
    def angle_path(self):
        return self.stack.with_suffix('.rawtlt')

    def load(self):
        if self.stack is None:
            raise ReviewError(self.problem)
        doc = Tomostar.read(self.path)
        stsig, asig = signature(self.stack), signature(self.angle_path)
        angles = read_angles(self.angle_path)
        with mrcfile.mmap(str(self.stack), mode='r') as m:
            shape = m.data.shape
            if len(shape) not in (2, 3) or m.data.dtype.kind not in 'iuf':
                raise ReviewError(f'Unsupported MRC shape or mode: {shape}, {m.data.dtype}.')
            count = 1 if len(shape) == 2 else shape[0]
            if count != len(angles):
                raise ReviewError(f'{count} stack images but {len(angles)} rawtlt angles.')
        mapping, from_backup = map_stack(doc, angles)
        if signature(self.stack) != stsig or signature(self.angle_path) != asig:
            raise ReviewError('Stack or angle file changed while loading.')
        self.doc, self.mapping, self.angles = doc, mapping, angles
        self.from_backup = from_backup
        self.stack_sig, self.angle_sig = stsig, asig
        self.rejected = set()
        self.index = min(self.index, len(mapping) - 1)

    def validate(self):
        if self.doc is None or self.stack is None:
            raise ReviewError('Series has not been validated.')
        if signature(self.stack) != self.stack_sig or signature(self.angle_path) != self.angle_sig:
            raise ReviewError(f'{self.path.name}: stack/angles changed. Reload first.')
        if self.path.read_bytes() != self.doc.raw:
            raise ReviewError(f'{self.path.name}: tomoSTAR changed. Reload first.')
        if self.rejected:
            self.doc.without(self.rejected)

    @property
    def present(self):
        return {r.movie for r in self.doc.rows} if self.doc else set()

    def state(self, i):
        movie = self.mapping[i].movie
        if movie not in self.present:
            return 'Removed'
        if movie in self.rejected:
            return 'Reject'
        return 'Keep'

    def save(self):
        self.validate()
        if not self.rejected:
            return None
        backup = atomic_edit(self.path, self.doc.raw, self.doc.without(self.rejected))
        self.doc = Tomostar.read(self.path)
        self.rejected.clear()
        self.saved = True
        self.reviewed = True
        return backup


def discover(tomostar_dir, stack_dir):
    stars = sorted(Path(tomostar_dir).glob('*.tomostar'), key=lambda p: p.name.casefold())
    by_name = {}
    for p in Path(stack_dir).rglob('*'):
        if p.suffix.lower() in ('.st', '.mrc', '.mrcs') and p.is_file():
            by_name.setdefault(p.stem, []).append(p)
    series = []
    for star in stars:
        candidates = [p for p in by_name.get(star.stem, []) if p.with_suffix('.rawtlt').is_file()]
        if len(candidates) == 1:
            series.append(Series(star, candidates[0]))
        else:
            reason = 'No matching stack + .rawtlt found.' if not candidates else 'Multiple matching stacks; remove ambiguity.'
            series.append(Series(star, None, reason))
    return series


def reduced(image, max_side):
    """Area bin before nearest resize, avoiding extreme memory usage."""
    h, w = image.shape
    b = min(h, w, max(1, int(max(h, w) / max(1, max_side))))
    if b > 1:
        image = image[:h // b * b, :w // b * b].reshape(h // b, b, w // b, b).mean(axis=(1, 3), dtype=np.float32)
    return np.asarray(image, dtype=np.float32)


def limits(image, clip):
    sample = image[::max(1, image.shape[0] // 350), ::max(1, image.shape[1] // 350)]
    valid = sample[np.isfinite(sample)]
    if not valid.size:
        return 0., 1.
    lo, hi = np.percentile(valid, (clip, 100 - clip))
    if hi <= lo:
        lo, hi = float(valid.min()), float(valid.max())
    if hi <= lo:
        hi = lo + 1.
    return float(lo), float(hi)


def pixels(image, width, height, clip=1., invert=False, fixed=None):
    arr = reduced(image, max(width, height))
    lo, hi = fixed if fixed is not None else limits(arr, clip)
    with np.errstate(invalid='ignore', over='ignore'):
        arr = np.nan_to_num(np.clip((arr - lo) / (hi - lo), 0, 1), nan=0.5)
    arr = (arr * 255).astype(np.uint8)
    if invert:
        arr = 255 - arr
    ys = np.minimum((np.arange(height) * arr.shape[0] / height).astype(int), arr.shape[0] - 1)
    xs = np.minimum((np.arange(width) * arr.shape[1] / width).astype(int), arr.shape[1] - 1)
    arr = arr[np.ix_(ys, xs)]
    return f'P5\n{width} {height}\n255\n'.encode() + arr.tobytes()


def configure_appearance(root, classic=False):
    """Set native Tk styles once; no custom drawing or runtime theme work."""
    style = ttk.Style(root)
    style.configure('Treeview', rowheight=25)
    style.configure('Title.TLabel', font=('TkDefaultFont', 15, 'bold'))
    if classic or 'clam' not in style.theme_names():
        return
    style.theme_use('clam')
    bg, surface, ink, muted = '#f1f5f9', '#ffffff', '#182638', '#526477'
    border, accent = '#cbd5e1', '#245b93'
    root.configure(background=bg)
    style.configure('.', background=bg, foreground=ink, bordercolor=border,
                    lightcolor=surface, darkcolor=border, troughcolor='#e2e8f0')
    style.configure('Title.TLabel', font=('TkDefaultFont', 15, 'bold'), foreground=ink)
    style.configure('Section.TLabel', font=('TkDefaultFont', 10, 'bold'), foreground=ink)
    style.configure('Muted.TLabel', foreground=muted)
    style.configure('TButton', background=surface, padding=(7, 4), relief='flat', borderwidth=1)
    style.map('TButton', background=[('disabled', bg), ('pressed', '#dbe6f2'), ('active', '#e6eef7')],
              foreground=[('disabled', '#8391a1')], bordercolor=[('focus', accent)])
    style.configure('Accent.TButton', background=accent, foreground='white', bordercolor=accent)
    style.map('Accent.TButton', background=[('disabled', '#dbe4ed'), ('pressed', '#19436d'), ('active', '#326da7')],
              foreground=[('disabled', muted), ('!disabled', 'white')])
    style.configure('Reject.TButton', foreground='#a12638')
    style.configure('Keep.TButton', foreground='#176747')
    style.configure('TEntry', fieldbackground=surface, padding=(5, 3), insertcolor=ink)
    style.map('TEntry', bordercolor=[('focus', accent)])
    style.configure('TCheckbutton', padding=(0, 1))
    style.configure('Treeview', background=surface, fieldbackground=surface,
                    foreground=ink, rowheight=25, borderwidth=1, relief='flat')
    style.map('Treeview', background=[('selected', '#dceafa')],
              foreground=[('selected', '#183e66')])
    style.configure('Treeview.Heading', background='#e2e8f0', foreground=ink,
                    font=('TkDefaultFont', 9, 'bold'), padding=(5, 4), relief='flat')
    style.map('Treeview.Heading', background=[('active', '#d7e2ee')])
    style.configure('Vertical.TScrollbar', arrowsize=11, background='#cbd5e1',
                    troughcolor='#e8eef5', borderwidth=0)
    style.configure('Horizontal.TScale', background=surface, troughcolor='#dce6f0')
    style.configure('Sash', sashthickness=5, background='#d5dee9')


class App:
    def __init__(self, root, tomostar='', tiltstack='', classic=False):
        self.root = root
        self.root.title(APP)
        self.root.geometry('1250x820')
        self.root.minsize(850, 580)
        self.stars = tk.StringVar(value=tomostar)
        self.stacks = tk.StringVar(value=tiltstack)
        self.clip = tk.DoubleVar(value=1.0)
        self.invert = tk.BooleanVar(value=False)
        self.lock = tk.BooleanVar(value=False)
        self.skip_delete_confirmation = tk.BooleanVar(value=False)
        self.fixed = None
        self.series = []
        self.review_store = None
        self.undo_history = []
        self.preloader = Preloader()
        self.cached_frames = {}
        self.preload_enabled = tk.BooleanVar(value=True)
        self.reviewed_var = tk.BooleanVar(value=False)
        self.loaded_folders = None
        self.current = None
        self.mrc = None
        self.photo = None
        self.zoom = 1.
        self.center = (.5, .5)
        self.drag = None
        self.render_job = None
        self.montage = None
        self.montage_job = None
        self.montage_tiles = {}
        self.syncing = False
        self.status = tk.StringVar(value='Select the two input folders.')
        self.info = tk.StringVar(value='No series loaded')
        self.details = tk.StringVar(value='')
        self.summary = tk.StringVar(value='')
        self.classic = classic
        self.build()
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        if tomostar and tiltstack:
            self.root.after(100, self.load_folders)

    def build(self):
        configure_appearance(self.root, self.classic)
        section = 'TLabel' if self.classic else 'Section.TLabel'
        muted = 'TLabel' if self.classic else 'Muted.TLabel'
        accent = 'TButton' if self.classic else 'Accent.TButton'
        top = ttk.Frame(self.root, padding=(12, 8))
        top.pack(fill='x')
        ttk.Label(top, text=APP, style='Title.TLabel').grid(row=0, column=0, sticky='w', columnspan=3, pady=(0, 7))
        ttk.Label(top, textvariable=self.summary, style=muted).grid(row=0, column=3, sticky='e')
        for row, name, var in [(1, 'TomoSTAR folder', self.stars), (2, 'Tiltstack folder', self.stacks)]:
            ttk.Label(top, text=name).grid(row=row, column=0, sticky='w', padx=(0, 8), pady=2)
            ttk.Entry(top, textvariable=var).grid(row=row, column=1, columnspan=2, sticky='ew', pady=2)
            ttk.Button(top, text='Browse…', command=lambda v=var: self.choose(v)).grid(row=row, column=3, sticky='ew', padx=(6, 0), pady=2)
        ttk.Button(top, text='Load / reload folders', command=self.load_folders, style=accent).grid(row=1, column=4, rowspan=2, sticky='ns', padx=(8, 0))
        top.columnconfigure(2, weight=1)
        body = ttk.Panedwindow(self.root, orient='horizontal')
        body.pack(fill='both', expand=True, padx=12, pady=(0, 6))
        left = ttk.Frame(body, padding=(0, 0, 7, 0))
        middle = ttk.Frame(body)
        right = ttk.Frame(body, padding=(7, 0, 0, 0))
        body.add(left, weight=1)
        body.add(middle, weight=5)
        body.add(right, weight=2)
        ttk.Label(left, text='Tilt series', style=section).pack(anchor='w', pady=(0, 5))
        self.series_tree = self.tree(left, ('state',), ('Status',), (95,), name='Name', name_width=150)
        self.series_tree.bind('<<TreeviewSelect>>', self.select_series)
        self.series_tree.bind('<Button-3>', self.delete_series)
        ttk.Label(left, text='Right-click a series to delete it.', style=muted).pack(anchor='w', pady=(3, 0))
        ttk.Checkbutton(left, text='Skip deletion confirmation',
                        variable=self.skip_delete_confirmation).pack(anchor='w', pady=(3, 0))
        self.review_check = ttk.Checkbutton(left, text='Reviewed', variable=self.reviewed_var,
                                           command=self.toggle_reviewed)
        self.review_check.pack(anchor='w', pady=(3, 0))
        ttk.Checkbutton(left, text='Preload next series', variable=self.preload_enabled,
                        command=self.schedule_preload).pack(anchor='w', pady=(3, 0))
        self.undo_button = ttk.Button(left, text='Undo deletion (Ctrl+Z)', command=self.undo)
        self.undo_button.pack(fill='x', pady=3)
        self.undo_button.state(['disabled'])
        row = ttk.Frame(left)
        row.pack(fill='x', pady=5)
        ttk.Button(row, text='Previous', command=lambda: self.step_series(-1)).pack(side='left', expand=True, fill='x')
        ttk.Button(row, text='Next', command=lambda: self.step_series(1)).pack(side='left', expand=True, fill='x', padx=(4, 0))
        ttk.Button(left, text='Restore backup…', command=self.restore).pack(fill='x', pady=3)
        ttk.Button(left, text='Restore deleted series…', command=self.restore_deleted).pack(fill='x', pady=3)
        ttk.Label(middle, textvariable=self.info, style=section, wraplength=600).pack(anchor='w', pady=(0, 5))
        self.canvas = tk.Canvas(middle, bg='#14171c', highlightthickness=2, highlightbackground='#505761')
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Configure>', lambda e: self.schedule_render())
        self.canvas.bind('<MouseWheel>', lambda e: self.change_zoom(1.25 if e.delta > 0 else .8))
        self.canvas.bind('<Button-4>', lambda e: self.change_zoom(1.25))
        self.canvas.bind('<Button-5>', lambda e: self.change_zoom(.8))
        self.canvas.bind('<ButtonPress-1>', self.pan_start)
        self.canvas.bind('<B1-Motion>', self.pan_move)
        self.canvas.bind('<Double-Button-1>', lambda e: self.reset_zoom())
        controls = ttk.Frame(middle)
        controls.pack(fill='x', pady=5)
        ttk.Button(controls, text='−', width=3, command=lambda: self.change_zoom(.8)).pack(side='left')
        ttk.Button(controls, text='+', width=3, command=lambda: self.change_zoom(1.25)).pack(side='left')
        ttk.Button(controls, text='Fit', width=5, command=self.reset_zoom).pack(side='left', padx=4)
        ttk.Label(controls, text='Clip %').pack(side='left', padx=(5, 0))
        ttk.Scale(controls, from_=0, to=10, variable=self.clip, command=self.contrast_changed, length=100).pack(side='left')
        ttk.Checkbutton(controls, text='Invert', variable=self.invert, command=self.invert_changed).pack(side='left', padx=4)
        ttk.Checkbutton(controls, text='Lock range', variable=self.lock, command=self.lock_changed).pack(side='left')
        ttk.Button(controls, text='Montage', command=self.open_montage).pack(side='right')
        ttk.Label(middle, textvariable=self.details, style=muted, wraplength=700).pack(anchor='w', pady=(0, 4))
        nav = ttk.Frame(middle)
        nav.pack(fill='x', pady=(0, 4))
        for txt, fn in [('◀ Previous tilt', lambda: self.step(-1)), ('Reject [D]', lambda: self.mark(True, True)), ('Keep [K]', lambda: self.mark(False, True)), ('Next tilt ▶', lambda: self.step(1))]:
            ttk.Button(nav, text=txt, command=fn, style=('TButton' if self.classic else {'Reject [D]': 'Reject.TButton', 'Keep [K]': 'Keep.TButton'}.get(txt, 'TButton'))).pack(side='left', fill='x', expand=True, padx=2)
        ttk.Label(right, text='Stack slices', style=section).pack(anchor='w', pady=(0, 5))
        self.tilt_tree = self.tree(right, ('angle', 'state', 'dose'), ('Angle °', 'State', 'Dose'), (65, 75, 58), name='Slice', name_width=45)
        self.tilt_tree.bind('<<TreeviewSelect>>', self.select_tilt)
        self.tilt_tree.bind('<Double-Button-1>', lambda e: self.toggle())
        for tree in (self.series_tree, self.tilt_tree):
            for tag, color in [('Reject', '#b91c1c'), ('Removed', '#777777'), ('Pending', '#b91c1c'), ('Saved', '#157347'), ('Blocked', '#b91c1c'), ('Reviewed', '#157347')]:
                tree.tag_configure(tag, foreground=color)
        ttk.Button(right, text='Clear pending rejects', command=self.clear_rejected).pack(fill='x', pady=4)
        ttk.Button(right, text='Save current + next', command=self.save_next).pack(fill='x', pady=3)
        ttk.Button(right, text='Save current (Ctrl+S)', command=lambda: self.save(False)).pack(fill='x', pady=3)
        ttk.Button(right, text='Save all pending', command=lambda: self.save(True)).pack(fill='x', pady=3)
        ttk.Button(right, text='Save & Exit', command=self.save_and_exit, style=accent).pack(fill='x', pady=(10, 3))
        bottom = ttk.Frame(self.root, padding=(12, 5, 12, 8))
        bottom.pack(fill='x')
        ttk.Label(bottom, text='←/→ navigate tilts   •   Enter next series   •   Space toggle   •   D reject & next   •   K keep & next   •   Mouse wheel zoom / drag pan').pack(anchor='w')
        ttk.Label(bottom, textvariable=self.status, style=muted, wraplength=1100).pack(anchor='w', pady=(4, 0))
        for key, fn in [('<Left>', lambda: self.step(-1)), ('<Right>', lambda: self.step(1)), ('<Return>', lambda: self.step_series(1)), ('<KP_Enter>', lambda: self.step_series(1)), ('<space>', self.toggle), ('<Key-d>', lambda: self.mark(True, True)), ('<Key-k>', lambda: self.mark(False, True)), ('<Control-z>', self.undo), ('<Control-s>', lambda: self.save(False)), ('<Control-Shift-S>', lambda: self.save(True))]:
            self.root.bind(key, lambda e, f=fn: self.shortcut(e, f))

    def tree(self, parent, cols, headings, widths, name, name_width):
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        tree = ttk.Treeview(frame, columns=cols, selectmode='browse', show='tree headings')
        tree.heading('#0', text=name)
        tree.column('#0', width=name_width, minwidth=40, stretch=True)
        for col, heading, width in zip(cols, headings, widths):
            tree.heading(col, text=heading)
            tree.column(col, width=width, minwidth=40, anchor='center', stretch=False)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        return tree

    def shortcut(self, event, fn):
        if isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Scale)):
            return
        # Space on buttons should retain normal accessibility behavior.
        if event.keysym == 'space' and isinstance(event.widget, (ttk.Button, ttk.Checkbutton)):
            return
        fn()
        return 'break'

    def choose(self, var):
        result = filedialog.askdirectory(initialdir=var.get() or str(Path.cwd()), parent=self.root)
        if result:
            var.set(result)

    def dirty(self):
        return [s for s in self.series if s.rejected]

    def discard_ok(self):
        return not self.dirty() or messagebox.askyesno(APP, 'Discard all unsaved tilt rejections?', parent=self.root)

    def close_stack(self):
        if self.render_job is not None:
            self.root.after_cancel(self.render_job)
            self.render_job = None
        self.close_montage()
        if self.mrc is not None:
            self.mrc.close()
            self.mrc = None
        self.photo = None
        self.cached_frames = {}

    def load_folders(self):
        if not self.discard_ok():
            return
        if not self.stars.get().strip() or not self.stacks.get().strip():
            messagebox.showerror(APP, 'Select both folders.', parent=self.root)
            return
        star, stack = Path(self.stars.get()).expanduser(), Path(self.stacks.get()).expanduser()
        if not star.is_dir() or not stack.is_dir():
            messagebox.showerror(APP, 'Both paths must be existing directories.', parent=self.root)
            return
        try:
            series = discover(star.resolve(), stack.resolve())
        except OSError as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)
            return
        self.close_stack()
        self.current = None
        self.loaded_folders = (star.resolve(), stack.resolve())
        self.series = series
        self.preloader.request()
        self.undo_history.clear()
        self.review_store = None
        try:
            self.review_store = ReviewStore(star.resolve())
            for s in series:
                s.reviewed = self.review_store.reviewed(s)
        except Exception as exc:
            messagebox.showwarning(APP, f'Review tracking unavailable: {exc}\nCuration remains available.', parent=self.root)
        self.rebuild_series_tree()
        if series:
            self.go_series(next((i for i, s in enumerate(series) if s.stack), 0))
        else:
            self.clear_view()
            self.status.set('No active tomoSTAR files. You can restore a deleted series.')

    def rebuild_series_tree(self):
        self.series_tree.delete(*self.series_tree.get_children())
        for i, s in enumerate(self.series):
            self.series_tree.insert('', 'end', iid=str(i), text=s.path.stem)
        self.refresh_series()
        if self.current is not None:
            i = next((i for i, s in enumerate(self.series) if s is self.current), None)
            if i is not None:
                self.series_tree.selection_set(str(i))
                self.series_tree.see(str(i))

    def clear_view(self):
        self.close_stack()
        self.current = None
        self.tilt_tree.delete(*self.tilt_tree.get_children())
        self.canvas.delete('all')
        self.info.set('No series loaded')
        self.details.set('')
        self.schedule_preload()
        self.refresh_series()

    def delete_series(self, event):
        iid = self.series_tree.identify_row(event.y)
        if not iid:
            return 'break'
        i = int(iid)
        s = self.series[i]
        try:
            expected = s.doc.raw if s.doc is not None else s.path.read_bytes()
            pending = '\nUnsaved tilt selections for this series will be discarded.' if s.rejected else ''
            if not self.skip_delete_confirmation.get() and not messagebox.askyesno(APP,
                    f'Delete entire tilt series {s.path.stem}?\n\n'
                    f'{s.path.name} will be moved into the backup folder. '
                    'All stack, movie and Warp XML files will remain untouched.' + pending,
                    parent=self.root):
                return 'break'
            archive = archive_series(s.path, expected)
        except Exception as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)
            return 'break'
        self.undo_history.append(UndoAction('series', s, archive=archive, reviewed=s.reviewed))
        was_current = self.current is s
        if was_current:
            self.clear_view()
        self.series.pop(i)
        self.rebuild_series_tree()
        if was_current and self.series:
            self.go_series(min(i, len(self.series) - 1))
        else:
            self.schedule_preload()
        self.status.set(f'Deleted {s.path.name}. Recoverable archive: {archive.name} in {BACKUPS}/{s.path.name}/.')
        return 'break'

    def restore_deleted(self):
        if self.loaded_folders is None:
            messagebox.showinfo(APP, 'Load the input folders first.', parent=self.root)
            return
        star, stack = self.loaded_folders
        folder = star / BACKUPS
        if not folder.is_dir() or not any(folder.glob('*/*.deleted')):
            messagebox.showinfo(APP, 'No deleted series archives found.', parent=self.root)
            return
        chosen = filedialog.askopenfilename(parent=self.root, initialdir=folder,
                    title='Choose a deleted tilt-series archive', filetypes=[('Deleted series', '*.deleted')])
        if not chosen:
            return
        try:
            target = restore_deleted_series(star, chosen)
            restored = next(s for s in discover(star, stack) if s.path == target)
            self.undo_history = [a for a in self.undo_history if a.series.path != target]
            self.set_reviewed(restored, False)
            self.series.append(restored)
            self.series.sort(key=lambda s: s.path.name.casefold())
            self.rebuild_series_tree()
            self.go_series(next(i for i, s in enumerate(self.series) if s is restored))
            self.status.set(f'Restored {target.name}. The deletion archive is retained.')
        except Exception as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)

    def refresh_series(self):
        for i, s in enumerate(self.series):
            state = ('Blocked' if s.problem else f'{len(s.rejected)} pending' if s.rejected else 'Reviewed' if s.reviewed else 'Unreviewed')
            tag = 'Pending' if s.rejected else state
            self.series_tree.item(str(i), values=(state,), tags=(tag,))
        self.summary.set(f'{sum(s.reviewed and not s.problem and not s.rejected for s in self.series)}/{len(self.series)} reviewed  |  {sum(len(s.rejected or ()) for s in self.series)} pending tilts')
        self.reviewed_var.set(bool(self.current and self.current.reviewed and not self.current.problem))
        self.review_check.state(['!disabled'] if self.current and self.mrc is not None else ['disabled'])
        self.undo_button.state(['!disabled'] if self.undo_history else ['disabled'])

    def select_series(self, event=None):
        sel = self.series_tree.selection()
        if not self.syncing and sel:
            i = int(sel[0])
            if self.current is not self.series[i]:
                self.go_series(i)

    def go_series(self, i):
        if not 0 <= i < len(self.series):
            return
        self.close_stack()
        s = self.series[i]
        self.current = s
        self.series_tree.selection_set(str(i))
        self.series_tree.see(str(i))
        self.tilt_tree.delete(*self.tilt_tree.get_children())
        self.zoom, self.center, self.fixed = 1., (.5, .5), None
        self.lock.set(False)
        try:
            if s.doc is None:
                s.load()
            else:
                s.validate()
            self.mrc = mrcfile.mmap(str(s.stack), mode='r')
            self.cached_frames = self.preloader.take(s.stack)
            if signature(s.stack) != s.stack_sig:
                raise ReviewError('Stack changed while opening; reload first.')
            if s.reviewed and self.review_store and not self.review_store.reviewed(s):
                s.reviewed = False
            s.problem = ''
            for j in range(len(s.mapping)):
                self.tilt_tree.insert('', 'end', iid=str(j), text=str(j + 1))
            self.refresh_tilts()
            self.show(s.index)
            missing = len(s.present - {r.movie for r in s.mapping})
            note = f'{missing} tomoSTAR tilts not in stack (left unchanged). ' if missing else ''
            if s.from_backup:
                note += 'Mapping uses a previous backup; already removed tilts are read-only. '
            self.status.set(note + f'Opened {s.stack.name}.')
        except Exception as exc:
            s.problem = str(exc)
            self.close_stack()
            self.canvas.delete('all')
            self.canvas.create_text(15, 15, text='Cannot safely load this series.\n' + str(exc), fill='white', anchor='nw', width=max(300, self.canvas.winfo_width() - 30))
            self.info.set(s.path.name)
            self.details.set('')
            self.status.set(str(exc))
        self.refresh_series()
        self.schedule_preload()

    def set_reviewed(self, s, value):
        s.reviewed = bool(value)
        if self.review_store is not None:
            try:
                self.review_store.set(s, value)
                return True
            except Exception as exc:
                messagebox.showwarning(APP, f'Could not persist review status: {exc}', parent=self.root)
        return False

    def toggle_reviewed(self):
        s = self.current
        if s is None or self.mrc is None:
            return
        value = self.reviewed_var.get()
        if value and s.rejected:
            self.status.set('Save or clear pending rejections before marking reviewed.')
        else:
            try:
                s.validate()
                persisted = self.set_reviewed(s, value)
                self.status.set(('Marked reviewed.' if value else 'Marked unreviewed.') +
                                ('' if persisted else ' Session only: review-state file unavailable.'))
            except Exception as exc:
                messagebox.showerror(APP, str(exc), parent=self.root)
        self.refresh_series()

    def schedule_preload(self):
        if self.preload_enabled.get() and self.current is not None:
            i = self.series.index(self.current) + 1
            if i < len(self.series) and self.series[i].stack:
                s = self.series[i]
                self.preloader.request(s.stack, s.index)
                return
        self.preloader.request()

    def undo(self):
        if not self.undo_history:
            self.status.set('Nothing to undo in this loaded session.')
            return
        a = self.undo_history[-1]
        s = a.series
        try:
            if a.kind == 'series':
                # The original object retains pending selections and navigation state.
                restore_deleted_series(s.path.parent, a.archive)
                self.series.append(s)
                self.series.sort(key=lambda t: t.path.name.casefold())
                # Do not re-certify a stack changed while the series was archived.
                self.set_reviewed(s, a.reviewed and not s.rejected and
                                  (self.review_store is None or self.review_store.reviewed(s)))
                self.rebuild_series_tree()
            elif a.kind == 'saved':
                if s.rejected:
                    raise ReviewError('Clear or undo pending tilt rejections for this series first.')
                atomic_edit(s.path, a.after, a.before)
                s.doc = None
                s.rejected = set()
                s.saved = False
                self.set_reviewed(s, False)
            elif a.kind == 'pending':
                s.validate()
                s.rejected.discard(a.movie)
                if a.reviewed and not s.rejected:
                    self.set_reviewed(s, True)
                s.index = next(i for i, row in enumerate(s.mapping) if row.movie == a.movie)
            self.undo_history.pop()
            self.go_series(next(i for i, t in enumerate(self.series) if t is s))
            self.status.set(f'Undid {a.kind} deletion: {s.path.name}. Existing backups retained.')
        except Exception as exc:
            messagebox.showerror(APP, f'Undo failed: {exc}', parent=self.root)
        self.refresh_series()

    def step_series(self, delta):
        if self.current:
            i = self.series.index(self.current) + delta
            if 0 <= i < len(self.series):
                self.go_series(i)

    def refresh_tilts(self):
        s = self.current
        if not s or not s.mapping:
            return
        for i, row in enumerate(s.mapping):
            state = s.state(i)
            self.tilt_tree.item(str(i), values=(f'{s.angles[i]:+.2f}', state, f'{row.dose:.2f}'), tags=(state,))
        self.refresh_series()
        self.update_montage_labels()

    def select_tilt(self, event=None):
        sel = self.tilt_tree.selection()
        if sel and self.mrc is not None and int(sel[0]) != self.current.index:
            self.show(int(sel[0]))

    def show(self, i):
        if self.mrc is None or not 0 <= i < len(self.current.mapping):
            return
        s = self.current
        s.index = i
        self.tilt_tree.selection_set(str(i))
        self.tilt_tree.see(str(i))
        self.update_info()
        self.schedule_render()

    def update_info(self):
        s = self.current
        i = s.index
        row = s.mapping[i]
        state = s.state(i)
        self.info.set(f'{s.path.stem}   |   Slice {i + 1}/{len(s.mapping)}   |   {s.angles[i]:+.2f}°   |   {state.upper()}')
        self.details.set(f'{row.movie}\nCumulative dose: {row.dose:.2f} e⁻/Å²   |   {len(s.rejected)} pending removal(s)   |   {len(s.present)} currently in tomoSTAR')
        self.canvas.configure(highlightbackground={'Reject': '#e34b4b', 'Removed': '#909090', 'Keep': '#3d9465'}[state])

    def step(self, delta):
        if self.mrc is not None:
            self.show(min(max(self.current.index + delta, 0), len(self.current.mapping) - 1))

    def toggle(self):
        if self.mrc is not None:
            self.mark(self.current.state(self.current.index) != 'Reject', False)

    def mark(self, reject, advance=False):
        s = self.current
        if self.mrc is None or not s:
            return
        movie = s.mapping[s.index].movie
        if movie not in s.present:
            self.status.set('This tilt is already removed on disk. Restore a backup to recover it.')
        elif reject and movie not in s.rejected and len(s.present - s.rejected) <= 1:
            self.status.set('Cannot reject every tilt in a series.')
            return
        elif reject and movie not in s.rejected:
            self.undo_history.append(UndoAction('pending', s, movie=movie, reviewed=s.reviewed))
            s.rejected.add(movie)
            self.set_reviewed(s, False)
        elif not reject and movie in s.rejected:
            s.rejected.discard(movie)
            self.undo_history = [a for a in self.undo_history
                                 if not (a.kind == 'pending' and a.series is s and a.movie == movie)]
        self.refresh_tilts()
        self.update_info()
        if advance:
            self.step(1)
        self.canvas.focus_set()

    def clear_rejected(self):
        if self.mrc is not None:
            self.current.rejected.clear()
            self.undo_history = [a for a in self.undo_history if not (a.kind == 'pending' and a.series is self.current)]
            self.refresh_tilts()
            self.update_info()

    def frame(self, i):
        if i in self.cached_frames:
            return self.cached_frames[i]
        data = self.mrc.data
        return data if data.ndim == 2 else data[i]

    def schedule_render(self):
        if self.render_job is not None:
            self.root.after_cancel(self.render_job)
        self.render_job = self.root.after(20, self.render)

    def render(self):
        self.render_job = None
        if self.mrc is None:
            return
        try:
            arr = self.frame(self.current.index)
            h, w = arr.shape
            cw, ch = max(1, self.canvas.winfo_width() - 5), max(1, self.canvas.winfo_height() - 5)
            scale = min(cw / w, ch / h) * self.zoom
            # Crop before resampling; fixed zoom/center across neighboring tilts.
            vw, vh = min(w, max(1, int(cw / scale))), min(h, max(1, int(ch / scale)))
            x = min(max(int(self.center[0] * w - vw / 2), 0), w - vw)
            y = min(max(int(self.center[1] * h - vh / 2), 0), h - vh)
            dw, dh = max(1, min(cw, round(vw * scale))), max(1, min(ch, round(vh * scale)))
            clip = self.clip.get()
            fixed = self.fixed if self.lock.get() else limits(arr, clip)
            pgm = pixels(arr[y:y + vh, x:x + vw], dw, dh, clip, self.invert.get(), fixed)
            self.photo = tk.PhotoImage(data=pgm, format='PPM')
            self.canvas.delete('all')
            self.canvas.create_image((cw + 5) / 2, (ch + 5) / 2, image=self.photo)
            self.canvas.create_text(10, 10, text=f'{self.zoom:.2f}× fit', fill='#ffffff', anchor='nw')
        except Exception as exc:
            self.canvas.delete('all')
            self.canvas.create_text(15, 15, text=f'Image display failed: {exc}', fill='white', anchor='nw', width=max(250, self.canvas.winfo_width() - 30))
            self.status.set(f'Image display failed: {exc}')

    def reset_zoom(self):
        self.zoom, self.center = 1., (.5, .5)
        self.schedule_render()

    def change_zoom(self, multiplier):
        self.zoom = min(16., max(1., self.zoom * multiplier))
        self.schedule_render()

    def pan_start(self, e):
        self.canvas.focus_set()
        self.drag = (e.x, e.y, self.center)

    def pan_move(self, e):
        if self.drag is None or self.mrc is None or self.zoom <= 1:
            return
        x, y, center = self.drag
        h, w = self.frame(self.current.index).shape
        scale = min(self.canvas.winfo_width() / w, self.canvas.winfo_height() / h) * self.zoom
        self.center = (min(1., max(0., center[0] - (e.x - x) / (scale * w))), min(1., max(0., center[1] - (e.y - y) / (scale * h))))
        self.schedule_render()

    def contrast_changed(self, *args):
        if self.lock.get() and self.mrc is not None:
            self.fixed = limits(self.frame(self.current.index), self.clip.get())
        self.schedule_render()
        if self.montage:
            self.close_montage()  # reopen to refresh thumbnails with current settings

    def invert_changed(self):
        self.schedule_render()
        self.close_montage()

    def lock_changed(self):
        self.fixed = limits(self.frame(self.current.index), self.clip.get()) if self.lock.get() and self.mrc is not None else None
        self.schedule_render()
        self.close_montage()

    def open_montage(self):
        if self.mrc is None:
            return
        if self.montage:
            self.montage.lift()
            return
        win = self.montage = tk.Toplevel(self.root)
        win.title('Montage — ' + self.current.path.stem)
        win.geometry('920x650')
        win.protocol('WM_DELETE_WINDOW', self.close_montage)
        ttk.Label(win, text='Click to inspect • Right-click to toggle rejection • Red = pending, grey = already removed', padding=8).pack(anchor='w')
        frame = ttk.Frame(win)
        frame.pack(fill='both', expand=True)
        cv = tk.Canvas(frame, background='#20242b', highlightthickness=0)
        bar = ttk.Scrollbar(frame, orient='vertical', command=cv.yview)
        cv.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        cv.pack(side='left', fill='both', expand=True)
        grid = tk.Frame(cv, bg='#20242b')
        cv.create_window((0, 0), window=grid, anchor='nw')
        grid.bind('<Configure>', lambda e: cv.configure(scrollregion=cv.bbox('all')))
        def wheel(e):
            cv.yview_scroll(-1 if (getattr(e, 'delta', 0) > 0 or getattr(e, 'num', 0) == 4) else 1, 'units')
        for event in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
            win.bind(event, wheel)
        win.bind('<Control-z>', lambda e: self.shortcut(e, self.undo))
        s = self.current
        self.montage_tiles = {}
        def add(i=0):
            self.montage_job = None
            if self.montage is not win or self.current is not s or i >= len(s.mapping):
                return
            try:
                arr = self.frame(i)
                h, w = arr.shape
                scale = min(138 / w, 102 / h)
                pgm = pixels(arr, max(1, round(w * scale)), max(1, round(h * scale)), self.clip.get(), self.invert.get(), self.fixed if self.lock.get() else None)
                photo = tk.PhotoImage(data=pgm, format='PPM')
                cell = tk.Frame(grid, bg='#31404b', padx=3, pady=3)
                cell.grid(row=i // 6, column=i % 6, padx=4, pady=4)
                label = tk.Label(cell, image=photo, bg='#14171c', width=138, height=102)
                label.image = photo
                label.pack()
                caption = tk.Label(cell, fg='white', bg='#31404b', font=('TkDefaultFont', 9))
                caption.pack(fill='x')
                for widget in (label, caption):
                    widget.bind('<Button-1>', lambda e, j=i: self.show(j))
                    widget.bind('<Button-3>', lambda e, j=i: (self.show(j), self.toggle()))
                self.montage_tiles[i] = (cell, caption)
                self.update_montage_labels()
            except Exception as exc:
                self.status.set(f'Montage error: {exc}')
                return
            self.montage_job = self.root.after(1, lambda: add(i + 1))
        add()

    def update_montage_labels(self):
        if not self.montage or not self.current:
            return
        for i, (cell, caption) in self.montage_tiles.items():
            state = self.current.state(i)
            color = {'Keep': '#31404b', 'Reject': '#a52e38', 'Removed': '#62666b'}[state]
            cell.configure(bg=color)
            caption.configure(bg=color, text=f'{i + 1:02d}   {self.current.angles[i]:+.2f}°   {state}')

    def close_montage(self):
        if self.montage_job is not None:
            self.root.after_cancel(self.montage_job)
            self.montage_job = None
        if self.montage is not None:
            self.montage.destroy()
            self.montage = None
        self.montage_tiles = {}

    def save(self, all_pending=False, *, confirm=True):
        pending = self.dirty() if all_pending else ([self.current] if self.current and self.current.rejected else [])
        if not pending:
            self.status.set('No pending rejections to save.')
            return True
        count = sum(len(s.rejected) for s in pending)
        try:
            for s in pending:
                s.validate()
        except Exception as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)
            return False
        if confirm and not messagebox.askyesno(APP, f'Remove {count} tilt row(s) from {len(pending)} tomoSTAR file(s)?\n\nA unique backup will be created before each edit. Stacks and Warp XML files will not be modified.\n\nBefore further Warp processing, use fresh tilt-series metadata (see README).', parent=self.root):
            return False
        done = []
        try:
            for s in pending:
                before = s.doc.raw
                replacement = s.doc.without(s.rejected)
                done.append(s.save())
                self.undo_history = [a for a in self.undo_history if not (a.kind == 'pending' and a.series is s)]
                self.undo_history.append(UndoAction('saved', s, before=before, after=replacement))
                self.set_reviewed(s, True)
        except Exception as exc:
            messagebox.showerror(APP, f'Saving stopped after {len(done)} successful file(s).\n{exc}\nBackups of successful edits are retained.', parent=self.root)
            return False
        finally:
            if self.mrc is not None:
                self.refresh_tilts()
                self.update_info()
            else:
                self.refresh_series()
        self.status.set(f'Saved {len(done)} file(s), removed {count} tilt(s). Backups: {BACKUPS}/. Use fresh Warp tilt-series metadata before processing.')
        return True

    def save_next(self):
        if self.current and self.mrc is not None and self.save(False):
            self.set_reviewed(self.current, True)
            self.refresh_series()
            self.step_series(1)

    def restore(self):
        s = self.current
        if not s:
            return
        paths = backup_paths(s.path)
        if not paths:
            messagebox.showinfo(APP, 'No backups for this series.', parent=self.root)
            return
        p = filedialog.askopenfilename(parent=self.root, initialdir=paths[0].parent, title='Select a backup of ' + s.path.name, filetypes=[('Backup', '*.bak')])
        if not p:
            return
        p = Path(p)
        if p.resolve() not in {x.resolve() for x in paths}:
            messagebox.showerror(APP, 'Choose a backup belonging to this series.', parent=self.root)
            return
        try:
            replacement = Tomostar.read(p)
            current = Tomostar.read(s.path)
            if not messagebox.askyesno(APP, f'Restore {len(replacement.rows)} tilt rows from {p.name}?\nThe current file will be backed up first and pending changes for this series will be discarded.', parent=self.root):
                return
            atomic_edit(s.path, current.raw, replacement.raw)
            s.doc = None
            s.rejected = set()
            s.saved = False
            self.set_reviewed(s, False)
            self.undo_history = [a for a in self.undo_history if a.series.path != s.path]
            self.go_series(self.series.index(s))
            self.status.set('Backup restored. Rebuild Warp tilt-series processing metadata as needed.')
        except Exception as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)

    def shutdown(self):
        self.preloader.close()
        self.close_stack()
        self.root.destroy()

    def save_and_exit(self):
        # The explicitly labelled button is the user's confirmation to save.
        if self.save(True, confirm=False):
            self.shutdown()

    def close(self):
        # Closing via the window manager still offers a deliberate discard.
        if not self.dirty():
            self.shutdown()
            return
        choice = messagebox.askyesnocancel(
            APP, 'Save all pending tilt rejections before exiting?\n\n'
                 'Yes: Save & Exit. No: Discard pending changes. Cancel: Keep working.',
            parent=self.root)
        if choice is True:
            self.save_and_exit()
        elif choice is False:
            self.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tomostar', default='', help='Folder containing .tomostar files')
    parser.add_argument('--tiltstack', default='', help='Warp ts_stack output folder')
    parser.add_argument('--classic', action='store_true', help='Use the original native Tk appearance')
    args = parser.parse_args()
    root = tk.Tk()
    App(root, args.tomostar, args.tiltstack, classic=args.classic)
    root.mainloop()


if __name__ == '__main__':
    main()
