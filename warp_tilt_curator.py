#!/usr/bin/env python3
"""Manual, non-destructive image review and backed-up editing of Warp tomoSTARs."""
from __future__ import annotations

import argparse
import locale
import sys
import csv
import warnings
from dataclasses import dataclass
from datetime import datetime
import math
import hashlib
import json
import threading
import queue
from collections import OrderedDict, Counter
from functools import lru_cache
import os
from pathlib import Path, PureWindowsPath
import stat
import sqlite3
import time
import tempfile
import xml.etree.ElementTree as ET
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog, font as tkfont

import numpy as np
import mrcfile

APP = 'Warp Tilt Curator v1.8.2'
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
        return cls.from_bytes(path,path.read_bytes())

    @classmethod
    def from_bytes(cls,path,raw):
        path=Path(path)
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


HISTORY_FILE = '.warp_tilt_curator_history.jsonl'


def record_edit(path, kind, before, after, archive):
    """Best-effort append after a committed edit; recovery still uses exact backups.

    One record per file operation with before/after hashes and changed movie rows.
    A failure cannot undo an already committed edit; warn rather than report failure.
    """
    try:
        def rows(raw):
            if raw is None: return {}
            try: return {r.movie:r for r in Tomostar.from_bytes(path,raw).rows}
            except ReviewError: return {}  # Archive/restore may concern a blocked series.
        old,new=rows(before),rows(after)
        changed=[]
        for action,source,other in [('Removed',old,new),('Restored',new,old)]:
            for movie,r in source.items():
                if movie not in other:
                    changed.append(dict(action=action,movie=movie,angle=r.angle,dose=r.dose))
        event=dict(timestamp=datetime.now().astimezone().isoformat(),version=APP,series=path.name,
                   operation=kind,backup=str(Path(archive).resolve().relative_to(path.parent.resolve())),
                   before_sha256=hashlib.sha256(before).hexdigest() if before is not None else '',
                   after_sha256=hashlib.sha256(after).hexdigest() if after is not None else '',
                   changes=changed)
        with (path.parent/HISTORY_FILE).open('a',encoding='utf-8') as f:
            f.write(json.dumps(event,ensure_ascii=False)+'\n'); f.flush(); os.fsync(f.fileno())
    except Exception as exc:
        try: warnings.warn(f'Edit committed but curation history could not be written: {exc}',RuntimeWarning)
        except RuntimeWarning: pass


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
    record_edit(path,'Edit',expected,replacement,backup)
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
    record_edit(path,'Archive series',expected,None,archive)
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
    record_edit(target,'Restore series',None,raw,archive)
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
        self.replace_entries(entries)

    def clear_many(self,series):
        names={s.path.name for s in series}
        self.replace_entries({k:v for k,v in self.entries.items() if k not in names})

    def replace_entries(self,entries):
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
    movies: tuple = ()


def atomic_json(path, payload):
    fd, tmp = tempfile.mkstemp(prefix='.curator-session-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f, separators=(',', ':'), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class SessionWriter:
    """Coalesce journal snapshots off the Tk thread; flush explicitly on exit/reload."""
    def __init__(self):
        self.cv = threading.Condition()
        self.requested = None
        self.generation = 0
        self.completed = 0
        self.error = ''
        self.closed = False
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def submit(self, path, payload):
        with self.cv:
            self.generation += 1
            self.requested = self.generation, path, payload
            self.cv.notify()
            return self.generation

    def result(self, generation, wait=False):
        with self.cv:
            if wait:
                self.cv.wait_for(lambda: self.completed >= generation or self.closed)
            if self.completed < generation:
                return None
            return self.error

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()

    def run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.closed or self.requested is not None)
                if self.closed and self.requested is None:
                    return
                generation, path, payload = self.requested
                self.requested = None
            try:
                atomic_json(path, payload)
                error = ''
            except Exception as exc:
                error = str(exc)
            with self.cv:
                self.completed = generation
                self.error = error
                self.cv.notify_all()


def session_path(star, stack):
    key = hashlib.sha256(os.fsencode(str(stack.resolve()))).hexdigest()[:16]
    return star / f'.warp_tilt_curator_session_{key}.json'


def session_fingerprint(s):
    return {'star': hashlib.sha256(s.doc.raw).hexdigest(),
            'stack': str(s.stack), 'stack_sig': list(s.stack_sig),
            'angle_sig': list(s.angle_sig)}


def initial_slice(angles, mapping, present):
    return min(range(len(angles)), key=lambda i: (mapping[i].movie not in present, abs(angles[i]), i))


def lowest_dose_slice(mapping, present):
    """Earliest recorded exposure among represented, retained tilts."""
    return min(range(len(mapping)), key=lambda i: (mapping[i].movie not in present, mapping[i].dose, i))


def angular_summary(s):
    present = s.present
    rejected = s.rejected or set()
    kept = sorted(a for a, row in zip(s.angles, s.mapping)
                  if row.movie in present and row.movie not in rejected)
    gap = max((b - a for a, b in zip(kept, kept[1:])), default=0.)
    return kept, gap, len(present - {row.movie for row in s.mapping})


def spectrum(image, maximum=512):
    """Windowed, central, native-pixel crop (not a whole-image FFT)."""
    h, w = image.shape
    n = min(h, w, maximum)
    y, x = (h - n) // 2, (w - n) // 2
    a = np.array(image[y:y+n, x:x+n], dtype=np.float32, copy=True)
    finite = np.isfinite(a)
    if n < 8 or not finite.any():
        raise ReviewError('Insufficient finite pixels for a power spectrum.')
    a[~finite] = np.median(a[finite])
    a -= a.mean()
    win = np.hanning(n).astype(np.float32)
    a *= win[:, None] * win[None, :]
    return np.abs(np.fft.fftshift(np.fft.fft2(a))) ** 2


def quality_metrics(image, include_ice=False):
    """Raw descriptive metrics, not CTF resolution or a calibrated quality score."""
    h, w = image.shape
    sample = image[::max(1, math.ceil(h/256)), ::max(1, math.ceil(w/256))]
    sample = np.asarray(sample, dtype=np.float64)
    finite = sample[np.isfinite(sample)]
    if not finite.size:
        return (None,) * (5 if include_ice else 4)
    median = float(np.median(finite))
    contrast = float(np.median(np.abs(finite - median)))
    try:
        power = spectrum(image, 256)
    except ReviewError:
        return (median, contrast, None, None) + ((None,) if include_ice else ())
    n = power.shape[0]
    f = np.fft.fftshift(np.fft.fftfreq(n))
    fy, fx = np.meshgrid(f, f, indexing='ij')
    radius = np.hypot(fx, fy)
    band = (radius >= .05) & (radius <= .45)
    total = float(power[band].sum())
    if not total or not math.isfinite(total):
        return (median, contrast, None, None) + ((None,) if include_ice else ())
    high = float(power[band & (radius >= .25)].sum() / total)
    # Second angular moment in the mid/high band: 0 isotropic, 1 directional.
    annulus = (radius >= .15) & (radius <= .45)
    weights = power[annulus]
    denom = float(weights.sum())
    direction = np.arctan2(fy[annulus], fx[annulus])
    anisotropy = float(abs(np.sum(weights * np.exp(2j * direction))) / denom) if denom else None
    return (median, contrast, high, anisotropy) + ((ice_peak_score(power),) if include_ice else ())


@lru_cache(maxsize=4)
def ice_geometry(n):
    """Read-only radial-bin indices, reused for identical FFT crop sizes."""
    y,x=np.indices((n,n),dtype=float); x-=n//2; y-=n//2
    x=x.ravel(); y=y.ravel(); r=np.hypot(x,y); shells=np.rint(r).astype(int)
    indices=np.flatnonzero((shells>=math.ceil(.1*n)) & (shells<=math.floor(.45*n)))
    indices=indices[np.argsort(shells[indices],kind='stable')]
    cuts=np.flatnonzero(np.diff(shells[indices]))+1
    groups=np.split(indices,cuts)
    band=np.flatnonzero((r>=.1*n)&(r<=.45*n))
    half=(y>0)|((y==0)&(x>0))
    return x,y,r,groups,band,half


def ice_peak_score(power):
    """Two independent localized Fourier peak pairs, relative to radial background.

    Unitless heuristic in cycles/pixel, not an ice lattice identification.
    Integrate a 3x3 neighbourhood to reduce sensitivity to subpixel peak position.
    """
    n = power.shape[0]
    if n < 96 or not np.isfinite(power).all() or power.max() <= 0:
        return None
    sm=(np.roll(power,-1,axis=1)+power+np.roll(power,1,axis=1))/3.
    sm=((np.roll(sm,-1,axis=0)+sm+np.roll(sm,1,axis=0))/3.).ravel()
    x,y,r,groups,band,half=ice_geometry(n)
    ratio=np.zeros_like(sm,dtype=float)
    floor=max(float(np.median(sm[band]))*.01,float(sm.max())*1e-12,1e-30)
    for group in groups:
        values=sm[group]
        ratio[group]=values/max(float(np.median(values)),floor)
    # Reject tiny leakage peaks in a spectrum dominated by very low frequencies.
    ratio[(~half)|(9*sm<1e-4*float(power.sum()))]=0
    i=int(np.argmax(ratio)); first=float(ratio[i]); denom=r*r[i]
    independent=(np.abs(x*x[i]+y*y[i])<.866*denom)&(r>0)
    second=float(np.max(np.where(independent,ratio,0)))
    return min(first,second)


QC_NAMES = ('Median', 'MAD', 'HF fraction', 'Anisotropy', 'CTF fit', 'Motion', 'Defocus', 'Astigmatism', 'Ice-like peaks')
QC_DIRECTIONS = (0, 0, -1, 1, 1, 1, 0, 1)  # 0: both, -1: low, 1: high


def movie_stem(movie):
    return Path(movie.replace(chr(92), '/')).stem


def movie_xml_path(movie, star_dir):
    """Resolve a movie path relative to its original tomoSTAR directory."""
    path = Path(movie.replace(chr(92), '/'))
    if path.is_absolute():
        return path.with_suffix('.xml')
    if PureWindowsPath(movie).drive or star_dir is None:
        return None  # Foreign drive or no trustworthy relative-path base.
    return (Path(star_dir) / path).with_suffix('.xml')


def warp_xml_metrics(folder, movie, star_dir=None, allow_fallback=True):
    """Prefer the full movie path; use a unique basename fallback if missing."""
    missing = (None,) * 4
    path = movie_xml_path(movie, star_dir)
    if path is None or not path.is_file():
        if not folder or not allow_fallback:
            return missing
        path = Path(folder) / (movie_stem(movie) + '.xml')
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError):
        return missing
    if root.tag != 'Movie':
        return missing

    def number(value, lower=None, strict=False):
        try:
            x = float(value)
            if math.isfinite(x) and (lower is None or x > lower or (x == lower and not strict)):
                return x
        except (ValueError, TypeError, OverflowError):
            pass
        return None

    ctf = root.find('CTF')
    params = {} if ctf is None else {p.get('Name'): p.get('Value') for p in ctf.findall('Param')}
    fitted = root.find('OptionsCTF') is not None
    res = number(root.get('CTFResolutionEstimate'), 0, True) if fitted else None
    motion = number(root.get('MeanFrameMovement'), 0) if root.find('OptionsMovement') is not None else None
    df = number(params.get('Defocus')) if fitted else None
    astig = number(params.get('DefocusDelta')) if fitted else None
    return res, motion, df, abs(astig) if astig is not None else None


def quality_flags(angles, values, threshold=3.5):
    """Conservative leave-one-out local angle trend, with robust residual scale.

    At least eight finite measurements per metric; fit to up to ten nearest
    angular peers, use median pairwise slope and MAD residuals. A 5% local
    magnitude floor avoids dividing by near-zero numerical noise. Heuristic only.
    """
    flags = [list() for _ in angles]
    for col, (name, direction) in enumerate(zip(QC_NAMES, QC_DIRECTIONS)):
        valid = [(i, float(row[col])) for i, row in enumerate(values)
                 if col < len(row) and row[col] is not None and math.isfinite(row[col])]
        if len(valid) < 8:
            continue
        for i, value in valid:
            peers = sorted(((j, v) for j, v in valid if j != i),
                           key=lambda p: (abs(angles[p[0]] - angles[i]), p[0]))[:10]
            x = np.array([angles[j] - angles[i] for j, _ in peers], dtype=float)
            y = np.array([v for _, v in peers], dtype=float)
            a, b = np.triu_indices(len(peers), 1)
            dx = x[b] - x[a]
            good = np.abs(dx) > 1e-8
            if not good.any():
                continue
            slope = float(np.median((y[b][good] - y[a][good]) / dx[good]))
            baseline = float(np.median(y - slope*x))
            residual = y - slope*x - baseline
            scale = max(1.4826 * float(np.median(np.abs(residual))),
                        .05 * float(np.median(np.abs(y))), 1e-8)
            delta = (value - baseline) / scale
            score = abs(delta) if direction == 0 else direction*delta
            if score > threshold:
                flags[i].append(name)
    return tuple(tuple(names) for names in flags)


class DiskCache:
    """Best-effort local cache; optional batch connection, short transactions."""
    def __init__(self):
        base = Path(os.environ.get('XDG_CACHE_HOME', str(Path.home() / '.cache')))
        self.path = Path(os.environ.get('WARP_CURATOR_CACHE', str(base / 'warp-tilt-curator'))) / 'v17.sqlite3'
        self.db = None
        self.pending = {}

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=.08)
        try:
            db.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload BLOB, touched REAL)')
            return db
        except BaseException:
            db.close(); raise

    def __enter__(self):
        try: self.db = self.connect()
        except (OSError, sqlite3.Error): pass
        return self

    def __exit__(self, *args):
        self.flush()
        if self.db is not None:
            self.db.close(); self.db = None

    @staticmethod
    def key(kind, parts):
        return kind + ':' + hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()

    def get(self, key):
        if key in self.pending: return self.pending[key]
        db = self.db
        try:
            if db is None: db = self.connect()
            row = db.execute('SELECT payload FROM cache WHERE key=?', (key,)).fetchone()
            return row[0] if row else None
        except (OSError, sqlite3.Error):
            return None
        finally:
            if db is not None and db is not self.db: db.close()

    def put(self, key, payload):
        if len(payload) > 1024**2: return
        self.pending[key] = payload
        if self.db is None or len(self.pending)>=128: self.flush()

    def flush(self):
        if not self.pending: return
        db=self.db
        try:
            if db is None: db=self.connect()
            with db:
                now=time.time()
                db.executemany('INSERT OR REPLACE INTO cache VALUES (?,?,?)',((k,v,now) for k,v in self.pending.items()))
                # Logical bound; freed SQLite pages are reused rather than vacuumed on the UI thread.
                db.execute('DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY touched DESC LIMIT -1 OFFSET 65536)')
                total=db.execute('SELECT coalesce(sum(length(payload)),0) FROM cache').fetchone()[0]
                while total>64*1024**2:
                    db.execute('DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY touched LIMIT 512)')
                    total=db.execute('SELECT coalesce(sum(length(payload)),0) FROM cache').fetchone()[0]
        except (OSError,sqlite3.Error): pass
        finally:
            self.pending.clear()
            if db is not None and db is not self.db: db.close()


def xml_cache_key(folder, movie, star_dir, allow_fallback):
    paths = [movie_xml_path(movie, star_dir)]
    if folder and allow_fallback:
        paths.append(Path(folder) / (movie_stem(movie) + '.xml'))
    parts = []
    for path in paths:
        if path is None:
            continue
        try:
            st = path.stat()
            parts.append((str(path.absolute()), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
        except OSError:
            parts.append((str(path.absolute()), None))
    return DiskCache.key('xml', parts)


def cached_xml(cache, folder, movie, star_dir, allow_fallback=True):
    key = xml_cache_key(folder, movie, star_dir, allow_fallback)
    raw = cache.get(key)
    if raw is not None:
        try:
            vals = json.loads(raw)
            if len(vals) == 4 and all(v is None or isinstance(v, (int, float)) and math.isfinite(v) for v in vals):
                return tuple(vals)
        except (ValueError, TypeError):
            pass
    vals = warp_xml_metrics(folder, movie, star_dir, allow_fallback)
    if any(v is not None for v in vals) and key == xml_cache_key(folder, movie, star_dir, allow_fallback):
        cache.put(key, json.dumps(vals).encode())
    return vals


def sustained_flags(angles, values, flags, cancelled=lambda: False, threshold=3.5):
    """Find runs of >=3 angular neighbours deviating from a fit excluding the run.

    Fit only bracketed runs, with >=8 external peers; no claim of calibrated accuracy.
    """
    output = [list(f) for f in flags]
    order = sorted(range(len(angles)), key=lambda i: angles[i])
    for col, (name, direction) in enumerate(zip(QC_NAMES, QC_DIRECTIONS)):
        if cancelled(): return tuple(tuple(f) for f in output)
        valid = [i for i in order if col<len(values[i]) and values[i][col] is not None and math.isfinite(values[i][col])]
        if len(valid) < 11:
            continue
        for length in range(3, min(8, len(order)//3)+1):
            for k in range(2, len(order)-length-1):
                run = order[k:k+length]
                if any(i not in valid for i in run):
                    continue
                left = [i for i in valid if angles[i] < angles[run[0]]][-5:]
                right = [i for i in valid if angles[i] > angles[run[-1]]][:5]
                peers = left + right
                if len(peers) < 8 or min(len(left),len(right)) < 2:
                    continue
                x = np.asarray([angles[i] for i in peers]); y = np.asarray([values[i][col] for i in peers])
                center = np.mean(x); span = max(np.ptp(x), 1.)
                x = (x-center)/span
                fit = np.polyfit(x, y, 2)
                residual = y-np.polyval(fit,x)
                scale = max(1.4826*np.median(np.abs(residual)), .05*np.median(np.abs(y)), 1e-8)
                delta = (np.array([values[i][col] for i in run])-np.polyval(fit,(np.array([angles[i] for i in run])-center)/span))/scale
                score = np.abs(delta) if direction == 0 else direction*delta
                if np.all(score > threshold) and (direction != 0 or np.all(delta > 0) or np.all(delta < 0)):
                    for i in run:
                        if name not in output[i] and name + ' (run)' not in output[i]:
                            output[i].append(name + ' (run)')
    return tuple(tuple(f) for f in output)


def dataset_flags(rows, threshold=3.5):
    """Compare series medians for CTF, motion and astigmatism (>=8 peers)."""
    flags = [[] for _ in rows]
    for col, name in ((0,'CTF'), (1,'Motion'), (3,'Astigmatism')):
        valid = [(i,r['medians'][col]) for i,r in enumerate(rows) if r['medians'][col] is not None and r['coverage'][col] >= .5]
        if len(valid) < 8:
            continue
        y = np.array([v for _,v in valid]); center = np.median(y)
        scale = max(1.4826*np.median(np.abs(y-center)), .05*abs(center), 1e-8)
        for i,v in valid:
            if (v-center)/scale > threshold:
                flags[i].append(name)
    return flags


def combined_flags(angles, values, doses=(), threshold=3.5, cancelled=lambda: False, runs=True):
    """Rank-adaptive robust angle/dose trend; otherwise v1.7 fit.

    Leave one tilt out; IRLS with Huber weights limits influence of corrupted peers.
    Quadratic angle and dose terms model smooth trends, not physical dose correction.
    """
    angles = np.asarray(angles, dtype=float)
    d = np.asarray(doses,dtype=float)
    design = None
    if len(d)==len(angles) and len(d)>=16 and np.isfinite(d).all() and np.ptp(d)>0 and np.ptp(angles)>0:
        a=(angles-np.mean(angles))/np.ptp(angles)
        z=(d-d.min())/np.ptp(d)
        # Dose-symmetric acquisition makes dose and |angle| almost collinear.
        # Construct an orthogonal, rank-adaptive basis; prefer dose terms and
        # drop near-duplicate angle terms rather than fitting unstable coefficients.
        basis=[]
        for column in (np.ones(len(a)),z,z*z,np.exp(-10*z),a,a*a):
            residual=column.astype(float).copy()
            for b in basis: residual-=np.dot(b,residual)*b
            norm=np.linalg.norm(residual)
            if norm>0.06*np.linalg.norm(column): basis.append(residual/norm)
        if len(basis)>=3: design=np.column_stack(basis)
    if design is None:
        flags=quality_flags(angles,values,threshold)
        if runs: flags=sustained_flags(angles,values,flags,cancelled,threshold)
        out=[list(f) for f in flags]
    else:
        out=[[] for _ in angles]
        for col,(name,direction) in enumerate(zip(QC_NAMES,QC_DIRECTIONS)):
            if cancelled(): break
            valid=np.array([i for i,v in enumerate(values) if col<len(v) and v[col] is not None and math.isfinite(v[col])],dtype=int)
            if len(valid)<16:
                # Preserve the original test where only a few XML values are available.
                old=quality_flags(angles,values,threshold)
                for i in valid:
                    if name in old[i]: out[i].append(name)
                continue
            for i in valid:
                peer=valid[valid!=i]; X=design[peer]; y=np.array([values[j][col] for j in peer])
                if np.linalg.matrix_rank(X)<design.shape[1] or np.linalg.cond(X)>150: continue
                floor=max(.05*float(np.median(np.abs(y))),1e-8)
                w=np.ones(len(y))
                for _ in range(6):
                    beta=np.linalg.lstsq(X*w[:,None],y*w,rcond=None)[0]
                    residual=y-X@beta
                    scale=max(1.4826*float(np.median(np.abs(residual-np.median(residual)))),floor)
                    w=np.sqrt(np.minimum(1.,1.5*scale/np.maximum(np.abs(residual),1e-12)))
                delta=(values[i][col]-design[i]@beta)/scale
                score=abs(delta) if direction==0 else direction*delta
                if score>threshold: out[i].append(name)
    for i,row in enumerate(values):
        if len(row)>8 and row[8] is not None and row[8]>4*threshold:
            out[i].append('Ice-like peaks')
    return tuple(tuple(f) for f in out)


def scan_dataset(paths, folder, stop, progress=None):
    """XML-only scan of on-disk active rows; never opens an MRC or modifies metadata."""
    rows = []
    with DiskCache() as cache:
        for path in paths:
            if stop.is_set():
                return None
            try:
                doc = Tomostar.read(path)
                stems = Counter(movie_stem(r.movie).casefold() for r in doc.rows)
                values = []
                for r in doc.rows:
                    if stop.is_set():
                        return None
                    values.append(cached_xml(cache, folder, r.movie, path.parent, stems[movie_stem(r.movie).casefold()]==1))
                cols = [[v[c] for v in values if v[c] is not None] for c in range(4)]
                row = dict(path=str(path), count=len(values), matched=sum(any(v is not None for v in r) for r in values),
                           medians=[float(np.median(c)) if c else None for c in cols],
                           coverage=[len(c)/max(1,len(values)) for c in cols],
                           flags=[], error='', star_hash=hashlib.sha256(doc.raw).hexdigest(),
                           movies={r.movie:tuple(v) for r,v in zip(doc.rows,values)})
            except Exception as exc:
                row = dict(path=str(path), count=0, matched=0, medians=[None]*4, coverage=[0.]*4, flags=[], error=str(exc))
            rows.append(row)
            if progress:
                progress(len(rows))
            stop.wait(.002)
    for row, flags in zip(rows, dataset_flags(rows)):
        row['flags'] = flags
    return rows


class QualityWorker:
    """A single latest-request worker. No Tk calls; cancellation between slices."""
    def __init__(self):
        self.cv = threading.Condition()
        self.generation = 0
        self.requested = None
        self.closed = False
        self.results = queue.Queue(maxsize=1)
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def request(self, path=None, sig=None, count=0, xml_folder=None, movies=(), angles=(), star_dir=None, doses=(), threshold=3.5, cached_values=None):
        with self.cv:
            self.generation += 1
            self.requested = (self.generation, path, sig, count, xml_folder, movies, angles, star_dir, doses, threshold, cached_values) if path else None
            self.cv.notify()
            return self.generation

    def close(self):
        with self.cv:
            self.closed = True
            self.generation += 1
            self.requested = None
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.closed or self.requested is not None)
                if self.closed:
                    return
                generation, path, sig, count, xml_folder, movies, angles, star_dir, doses, threshold, cached_values = self.requested
                self.requested = None
            values, error = [], None
            stems = Counter(movie_stem(m).casefold() for m in movies)
            try:
                if signature(path) != sig:
                    raise ReviewError('Stack changed; reload folders.')
                if cached_values is not None:
                    values = list(cached_values)
                else:
                    cache = DiskCache()
                    image_key = cache.key('image-qc-v18-ice2' if movies else 'image-qc', (str(path), sig, count))
                    image_values = None
                    try:
                        raw = cache.get(image_key)
                        candidate = json.loads(raw) if raw is not None else None
                        if isinstance(candidate,list) and len(candidate)==count and all(isinstance(v,list) and len(v)==(5 if movies else 4) and all(x is None or isinstance(x,(int,float)) and math.isfinite(x) for x in v) for v in candidate):
                            image_values = candidate
                    except (ValueError, TypeError):
                        pass
                    if image_values is None:
                        image_values = []
                        with mrcfile.mmap(str(path), mode='r') as m:
                            data = m.data
                            if (1 if data.ndim == 2 else len(data)) != count:
                                raise ReviewError('Stack count changed; reload folders.')
                            for i in range(count):
                                with self.cv:
                                    if self.closed or generation != self.generation:
                                        break
                                image_values.append(quality_metrics(data if data.ndim == 2 else data[i], include_ice=True) if movies else quality_metrics(data if data.ndim == 2 else data[i]))
                                with self.cv:
                                    self.cv.wait_for(lambda: self.closed or generation != self.generation, timeout=.015)
                        if len(image_values)==count and signature(path)==sig:
                            cache.put(image_key,json.dumps(image_values).encode())
                    with cache:
                        for i, metrics in enumerate(image_values):
                            with self.cv:
                                if self.closed or generation != self.generation:
                                    break
                            metrics = tuple(metrics)
                            if movies:
                                metrics = metrics[:4] + cached_xml(cache, xml_folder, movies[i], star_dir,
                                    stems[movie_stem(movies[i]).casefold()] == 1) + metrics[4:]
                            values.append(metrics)
                if signature(path) != sig:
                    raise ReviewError('Stack changed during analysis.')
                if angles and len(values) == count:
                    flags = combined_flags(angles, values, doses, threshold,
                                           lambda: self.closed or generation != self.generation, runs=bool(movies))
                    values = (values, flags)
            except Exception as exc:
                error = str(exc)
            with self.cv:
                if self.closed or generation != self.generation:
                    continue
                if len(values[0] if angles and isinstance(values, tuple) else values) != count and error is None:
                    continue
                try:
                    self.results.get_nowait()
                except queue.Empty:
                    pass
                self.results.put_nowait((generation, values, error))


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

    def request(self, path=None, start=0, star_path=None):
        with self.cv:
            self.generation += 1
            self.cache = None
            self.requested = (self.generation, path, start, star_path) if path else None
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
                generation, path, start, star_path = self.requested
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
                    if start < 0:
                        # Resolve the same validated movie/angle mapping as the viewer.
                        # Do this in the worker, never on the GUI thread.
                        start = 0
                        if star_path is not None:
                            doc = Tomostar.read(star_path)
                            angles = read_angles(path.with_suffix('.rawtlt'))
                            if len(angles) != n:
                                continue
                            mapping, _ = map_stack(doc, angles)
                            start = lowest_dose_slice(mapping, {r.movie for r in doc.rows})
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
    index: int = -1
    stack_sig: tuple | None = None
    angle_sig: tuple | None = None
    saved: bool = False
    reviewed: bool = False

    @property
    def angle_path(self):
        return self.stack.with_suffix('.rawtlt')

    def load(self, start_at_lowest_dose=False):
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
        self.index = ((lowest_dose_slice(mapping, self.present) if start_at_lowest_dose else 0)
                      if self.index < 0 else min(self.index, len(mapping) - 1))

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


def ui_text(text, ascii_mode=False):
    """ASCII fallback for scientific labels, never for movie names or file paths."""
    if not ascii_mode:
        return text
    return text.translate(str.maketrans({'°': ' deg', 'Å': 'A', '²': '^2', 'µ': 'u', '⁻': '-'}))


def configure_fonts(root, classic=False):
    """Use actual Tk named fonts, not a font-family tuple named TkDefaultFont."""
    default = tkfont.nametofont('TkDefaultFont', root=root)
    available = {name.casefold(): name for name in tkfont.families(root)}
    preferences = (('Segoe UI', 'Arial') if sys.platform.startswith('win') else
                   ('Helvetica Neue', 'Helvetica') if sys.platform == 'darwin' else
                   ('DejaVu Sans', 'Liberation Sans', 'Noto Sans', 'Ubuntu'))
    family = next((available[n.casefold()] for n in preferences if n.casefold() in available),
                  default.actual('family'))
    if not classic:
        for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont', 'TkHeadingFont',
                     'TkCaptionFont', 'TkSmallCaptionFont', 'TkIconFont', 'TkTooltipFont'):
            if name in tkfont.names(root):
                tkfont.nametofont(name, root=root).configure(family=family)
    else:
        family = default.actual('family')
    root._curator_fonts = {key: tkfont.Font(root=root, family=family, size=size, weight=weight)
                           for key, size, weight in (('title', 15, 'bold'), ('section', 10, 'bold'),
                           ('heading', 9, 'bold'), ('small', 7, 'normal'), ('caption', 9, 'normal'))}
    return root._curator_fonts


def diagnostics():
    print('Warp Tilt Curator:', APP)
    print('Python:', sys.version.split()[0], 'Executable:', sys.executable)
    print('Platform:', sys.platform)
    print('Locale:', locale.setlocale(locale.LC_CTYPE))
    print('Preferred encoding:', locale.getpreferredencoding(False))
    print('Filesystem encoding:', sys.getfilesystemencoding())
    for key in ('LANG', 'LC_ALL', 'LC_CTYPE', 'DISPLAY', 'WAYLAND_DISPLAY', 'XDG_SESSION_TYPE'):
        print(f'{key}: {os.environ.get(key, "(unset)")}')
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print('Tk display unavailable:', exc)
        return
    root.withdraw()
    try:
        print('Tcl:', root.tk.call('info', 'patchlevel'), 'Tk:', root.tk.call('package', 'provide', 'Tk'))
        print('Tcl system encoding:', root.tk.call('encoding', 'system'))
        print('Window system:', root.tk.call('tk', 'windowingsystem'), 'Scaling:', root.tk.call('tk', 'scaling'))
        print('Original default font:', tkfont.nametofont('TkDefaultFont', root=root).actual())
        configure_fonts(root)
        print('Selected default font:', tkfont.nametofont('TkDefaultFont', root=root).actual())
        print('Selected heading font:', root._curator_fonts['heading'].actual())
    finally:
        root.destroy()


def configure_appearance(root, classic=False):
    """Set native Tk styles once; no custom drawing or runtime theme work."""
    fonts = configure_fonts(root, classic)
    style = ttk.Style(root)
    style.configure('Treeview', rowheight=25)
    style.configure('Title.TLabel', font=fonts['title'])
    if classic or 'clam' not in style.theme_names():
        return
    style.theme_use('clam')
    bg, surface, ink, muted = '#f4f6f8', '#ffffff', '#1c2b3a', '#536475'
    border, accent = '#d1dae4', '#285c82'
    root.configure(background=bg)
    style.configure('.', background=bg, foreground=ink, bordercolor=border,
                    lightcolor=surface, darkcolor=border, troughcolor='#e2e8f0')
    style.configure('Title.TLabel', font=fonts['title'], foreground=ink)
    style.configure('Section.TLabel', font=fonts['section'], foreground=ink)
    style.configure('Muted.TLabel', foreground=muted)
    style.configure('Summary.TLabel', foreground=accent, background='#e3edf5',
                    padding=(9, 4), font=fonts['heading'])
    style.configure('TSeparator', background=border)
    style.configure('TButton', background=surface, padding=(7, 4), relief='flat', borderwidth=1)
    style.map('TButton', background=[('disabled', bg), ('pressed', '#dbe6f2'), ('active', '#e6eef7')],
              foreground=[('disabled', '#8391a1')], bordercolor=[('focus', accent)])
    style.configure('Accent.TButton', background=accent, foreground='white', bordercolor=accent)
    style.map('Accent.TButton', background=[('disabled', '#dbe4ed'), ('pressed', '#19436d'), ('active', '#326da7')],
              foreground=[('disabled', muted), ('!disabled', 'white')])
    style.configure('Reject.TButton', foreground='#962d3e', background='#fae9ec', bordercolor='#e7bcc5')
    style.map('Reject.TButton', background=[('disabled', bg), ('pressed', '#efc3cb'), ('active', '#f4d8de')])
    style.configure('Keep.TButton', foreground='#176747', background='#e5f3ed', bordercolor='#badacd')
    style.map('Keep.TButton', background=[('disabled', bg), ('pressed', '#bedfd0'), ('active', '#d2eade')])
    style.configure('Review.TButton', foreground=accent, background='#e3edf5', bordercolor='#b9ccdc')
    style.map('Review.TButton', background=[('disabled', bg), ('pressed', '#c4d9e8'), ('active', '#d4e4ef')])
    style.configure('TEntry', fieldbackground=surface, padding=(5, 3), insertcolor=ink)
    style.map('TEntry', bordercolor=[('focus', accent)])
    style.configure('TCombobox', padding=(5, 3), fieldbackground=surface, background=surface)
    style.map('TCombobox', fieldbackground=[('readonly', surface)],
              selectbackground=[('readonly', surface)], selectforeground=[('readonly', ink)])
    style.configure('TCheckbutton', padding=(0, 1))
    style.configure('Treeview', background=surface, fieldbackground=surface,
                    foreground=ink, rowheight=25, borderwidth=1, relief='flat')
    style.map('Treeview', background=[('selected', '#dceafa')],
              foreground=[('selected', '#183e66')])
    style.configure('Treeview.Heading', background='#e9eef3', foreground=ink,
                    font=fonts['heading'], padding=(5, 4), relief='flat')
    style.map('Treeview.Heading', background=[('active', '#d7e2ee')])
    style.configure('Vertical.TScrollbar', arrowsize=11, background='#cbd5e1',
                    troughcolor='#e8eef5', borderwidth=0)
    style.configure('Horizontal.TScale', background=surface, troughcolor='#dce6f0')
    style.configure('Sash', sashthickness=5, background='#d5dee9')


def batch_preview(snapshots, criterion, lower, upper, folder, start_lowest, stop, progress=None):
    """Read stack headers and metadata only, never modify live Series objects or files."""
    plans=[]
    with DiskCache() as cache:
        for path,stack,pending,expected in snapshots:
            if stop.is_set(): return None
            record=dict(path=path,source=None,pending=pending,movies=(),error='',missing=0,remaining=0,span=None,gap=None,xml_keys=[])
            try:
                if stack is None: raise ReviewError('No matching stack; skipped.')
                s=Series(path,stack); s.load(start_lowest)
                if expected is not None and s.doc.raw!=expected: raise ReviewError('tomoSTAR changed; reload first.')
                s.rejected=set(pending); s.validate()
                represented={r.movie for r in s.mapping}&s.present
                eligible=represented-s.rejected
                stems=Counter(movie_stem(r.movie).casefold() for r in s.mapping)
                reject=[]
                for angle,r in zip(s.angles,s.mapping):
                    if stop.is_set(): return None
                    if r.movie not in eligible: continue
                    if criterion=='Angle outside range': bad=not lower<=angle<=upper
                    elif criterion=='Dose above': bad=r.dose>upper
                    else:
                        fallback=stems[movie_stem(r.movie).casefold()]==1
                        key=xml_cache_key(folder,r.movie,path.parent,fallback)
                        value=cached_xml(cache,folder,r.movie,path.parent,fallback)[0 if criterion=='CTF resolution worse than' else 1]
                        if key!=xml_cache_key(folder,r.movie,path.parent,fallback): raise ReviewError('XML changed during preview.')
                        record['xml_keys'].append((r.movie,fallback,key))
                        if value is None: record['missing']+=1; continue
                        bad=value>upper
                    if bad: reject.append(r.movie)
                remaining=eligible-set(reject)
                if not remaining: raise ReviewError('Would remove every represented retained tilt; skipped.')
                s.doc.without(s.rejected|set(reject))
                angles=sorted(a for a,r in zip(s.angles,s.mapping) if r.movie in remaining)
                record.update(source=s,movies=tuple(reject),remaining=len(remaining),span=(angles[0],angles[-1]),gap=max((b-a for a,b in zip(angles,angles[1:])),default=0))
            except Exception as exc: record['error']=str(exc)
            plans.append(record)
            if progress: progress(len(plans))
    return plans


def validate_batch(plans, series, folder):
    """Validate every affected series before applying any in-memory selection."""
    by_path={s.path:s for s in series}; affected=[]
    for plan in plans:
        if plan['error'] or not plan['movies']: continue
        s=by_path.get(plan['path']); source=plan['source']
        if s is None or s.stack!=source.stack or set(s.rejected or ())!=set(plan['pending']):
            raise ReviewError('Dataset or pending selections changed after preview; preview again.')
        source.validate()
        if s.doc is not None:
            s.validate()
            if s.doc.raw!=source.doc.raw or s.stack_sig!=source.stack_sig or s.angle_sig!=source.angle_sig:
                raise ReviewError('Loaded metadata changed; reload and preview again.')
        for movie,fallback,key in plan['xml_keys']:
            if xml_cache_key(folder,movie,s.path.parent,fallback)!=key:
                raise ReviewError('XML changed after preview; preview again.')
        source.doc.without(set(plan['pending'])|set(plan['movies']))
        affected.append((s,source,plan['movies']))
    return affected


def write_csv(path,columns,rows):
    """Write complete export atomically; do not allow accidental tomoSTAR overwrite."""
    path=Path(path)
    if path.suffix.lower()!='.csv': raise ReviewError('Choose a .csv output file.')
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='') as f:
            writer=csv.writer(f); writer.writerow(columns); writer.writerows(rows)
        os.replace(tmp,path)
    finally: Path(tmp).unlink(missing_ok=True)


def export_history(folder,path):
    source=folder/HISTORY_FILE; rows=[]
    if source.exists():
        for line in source.read_text(encoding='utf-8').splitlines():
            event=json.loads(line)
            prefix=[event.get(k,'') for k in ('timestamp','version','series','operation','backup','before_sha256','after_sha256')]
            for change in event['changes'] or [{}]:
                rows.append(prefix+[change.get(k,'') for k in ('action','movie','angle','dose')])
    write_csv(path,('timestamp','version','series','operation','backup','before_sha256','after_sha256','action','movie','angle_deg','dose_e_A2'),rows)
    return len(rows)


class App:
    def __init__(self, root, tomostar='', tiltstack='', classic=False, restore_last=False, ascii_mode=False):
        self.root = root
        self.ascii_mode = ascii_mode
        self.last_path = Path.home() / '.warp_tilt_curator_last.json' if restore_last else None
        if self.last_path and not tomostar and not tiltstack:
            try:
                last = json.loads(self.last_path.read_text(encoding='utf-8'))
                if Path(last['tomostar']).is_dir() and Path(last['tiltstack']).is_dir():
                    tomostar, tiltstack = last['tomostar'], last['tiltstack']
            except (OSError, ValueError, KeyError, TypeError):
                pass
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
        self.start_at_lowest_dose = tk.BooleanVar(value=False)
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
        self.filter_var = tk.StringVar(value='All')
        self.sort_var = tk.StringVar(value='Name')
        self.sensitivity = tk.StringVar(value='3.5')
        self.dose_aware = tk.BooleanVar(value=True)
        self.qc_threshold = 3.5
        self.qc_sort_rows = {}
        self.qc_sort_order = None
        self.batch_win = None
        self.batch_job = None
        self.batch_stop = None
        self.search_var = tk.StringVar(value='')
        self.xml_folder = tk.StringVar(value='')
        self.search_job = None
        self.qc_flags = ()
        # Session-only opt-in. Never start QC just by opening a dataset.
        self.qc_assist = tk.BooleanVar(value=False)
        self.qc_tilt_filter = tk.StringVar(value='All tilts')
        self.qc_series_filter = tk.StringVar(value='All series')
        self.qc_inline_status = tk.StringVar(value='No series loaded')
        self.qc_inline_reason = tk.StringVar(value='')
        self.qc_series_note = tk.StringVar(value='Dataset QC not scanned')
        self._qc_notice = 'QC not run'
        self._tilt_ids = ()
        self._tree_ids = ()
        self._tree_states = {}
        self._visible_ids = ()
        self._preload_key = None
        self.session_file = None
        self.session_job = None
        self.session_poll = None
        self.session_writer = None
        self.session_stale = {}
        self.session_suspended = False
        self.session_error = ''
        self.coverage_key = None
        self.fft_win = None
        self.fft_job = None
        self.fft_photo = None
        self.qc_win = None
        self.qc_job = None
        self.qc_poll = None
        self.qc_worker = None
        self.qc_cache = OrderedDict()
        self.qc_target = None
        self.contrast_cache = OrderedDict()
        self.render_cache = OrderedDict()
        self.render_bytes = 0
        self.dataset_win = None
        self.dataset_job = None
        self.dataset_stop = None
        self.dataset_results = None
        self.plot_canvas = None
        self.plot_values = None
        self.build()
        self.search_var.trace_add('write', self.queue_search)
        self.root.bind('<Destroy>', self.cancel_search_on_destroy, add='+')
        for var in (self.clip, self.invert, self.preload_enabled, self.start_at_lowest_dose):
            var.trace_add('write', lambda *_: self.schedule_session())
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
        ttk.Label(top, textvariable=self.summary, style=('TLabel' if self.classic else 'Summary.TLabel')).grid(row=0, column=3, columnspan=2, sticky='e', pady=(0, 7))
        for row, name, var in [(1, 'TomoSTAR folder', self.stars), (2, 'Tiltstack folder', self.stacks)]:
            ttk.Label(top, text=name).grid(row=row, column=0, sticky='w', padx=(0, 8), pady=2)
            ttk.Entry(top, textvariable=var).grid(row=row, column=1, columnspan=2, sticky='ew', pady=2)
            ttk.Button(top, text='Browse...', command=lambda v=var: self.choose(v)).grid(row=row, column=3, sticky='ew', padx=(6, 0), pady=2)
        ttk.Button(top, text='Load / reload folders', command=self.load_folders, style=accent).grid(row=1, column=4, rowspan=2, sticky='ns', padx=(8, 0))
        top.columnconfigure(2, weight=1)
        body = ttk.Panedwindow(self.root, orient='horizontal')
        left = ttk.Frame(body, padding=(0, 0, 7, 0))
        middle = ttk.Frame(body)
        right = ttk.Frame(body, padding=(7, 0, 0, 0))
        body.add(left, weight=1)
        body.add(middle, weight=5)
        body.add(right, weight=2)
        ttk.Label(left, text='Tilt series', style=section).pack(anchor='w', pady=(0, 5))
        selector = ttk.Combobox(left, textvariable=self.filter_var, state='readonly',
                                values=('All', 'Unreviewed', 'Reviewed', 'Pending', 'Blocked'), width=14)
        selector.pack(fill='x', pady=(0, 5))
        selector.bind('<<ComboboxSelected>>', self.filter_changed)
        sorter = ttk.Combobox(left, textvariable=self.sort_var, state='readonly',
                              values=('Name','QC flags','Worst CTF','Highest motion'), width=14)
        sorter.pack(fill='x', pady=(0, 5))
        sorter.bind('<<ComboboxSelected>>', self.sort_main_qc)
        ttk.Label(left, text='Search series (Ctrl+F)', style=muted).pack(anchor='w')
        search = ttk.Frame(left)
        search.pack(fill='x', pady=(0, 5))
        self.search_entry = ttk.Entry(search, textvariable=self.search_var, width=15)
        self.search_entry.pack(side='left', fill='x', expand=True, padx=(0, 4))
        self.search_entry.bind('<Return>', self.finish_search)
        self.search_entry.bind('<Escape>', self.clear_search)
        ttk.Button(search, text='Clear', width=5, command=self.clear_search).pack(side='right')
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
        self.dose_check = ttk.Checkbutton(left, text='Start at lowest dose', variable=self.start_at_lowest_dose,
                                          command=self.schedule_preload)
        self.dose_check.pack(anchor='w', pady=(3, 0))
        if not self.classic:
            ttk.Separator(left, orient='horizontal').pack(fill='x', pady=(4, 1))
        self.undo_button = ttk.Button(left, text='Undo deletion (Ctrl+Z)', command=self.undo)
        self.undo_button.pack(fill='x', pady=3)
        self.undo_button.state(['disabled'])
        row = ttk.Frame(left)
        row.pack(fill='x', pady=5)
        ttk.Button(row, text='Previous', command=lambda: self.step_series(-1)).pack(side='left', expand=True, fill='x')
        ttk.Button(row, text='Next', command=lambda: self.step_series(1)).pack(side='left', expand=True, fill='x', padx=(4, 0))
        ttk.Button(left, text='Restore backup...', command=self.restore).pack(fill='x', pady=3)
        ttk.Button(left, text='Restore deleted series...', command=self.restore_deleted).pack(fill='x', pady=3)
        ttk.Label(middle, textvariable=self.info, style=section, wraplength=600).pack(anchor='w', pady=(0, 5))
        self.canvas = tk.Canvas(middle, bg='#14171c', highlightthickness=2, highlightbackground='#505761')
        self.canvas.pack(fill='both', expand=True)
        self._qc_canvas_height = self.canvas.cget('height')
        self.canvas.bind('<Configure>', lambda e: self.schedule_render())
        self.canvas.bind('<MouseWheel>', lambda e: self.change_zoom(1.25 if e.delta > 0 else .8))
        self.canvas.bind('<Button-4>', lambda e: self.change_zoom(1.25))
        self.canvas.bind('<Button-5>', lambda e: self.change_zoom(.8))
        self.canvas.bind('<ButtonPress-1>', self.pan_start)
        self.canvas.bind('<B1-Motion>', self.pan_move)
        self.canvas.bind('<Double-Button-1>', lambda e: self.reset_zoom())
        controls = ttk.Frame(middle)
        controls.pack(fill='x', pady=5)
        ttk.Button(controls, text='-', width=3, command=lambda: self.change_zoom(.8)).pack(side='left')
        ttk.Button(controls, text='+', width=3, command=lambda: self.change_zoom(1.25)).pack(side='left')
        ttk.Button(controls, text='Fit', width=5, command=self.reset_zoom).pack(side='left', padx=4)
        ttk.Label(controls, text='Clip %').pack(side='left', padx=(5, 0))
        ttk.Scale(controls, from_=0, to=10, variable=self.clip, command=self.contrast_changed, length=100).pack(side='left')
        ttk.Checkbutton(controls, text='Invert', variable=self.invert, command=self.invert_changed).pack(side='left', padx=4)
        ttk.Checkbutton(controls, text='Lock range', variable=self.lock, command=self.lock_changed).pack(side='left')
        ttk.Button(controls, text='Montage', command=self.open_montage).pack(side='right')
        self.coverage = tk.Canvas(middle, height=50, background='#202830', highlightthickness=0)
        self.coverage.pack(fill='x', pady=(0, 4))
        self.coverage.bind('<Configure>', lambda e: self.draw_coverage())
        ttk.Label(middle, textvariable=self.details, style=muted, wraplength=700).pack(anchor='w', pady=(0, 4))
        nav = ttk.Frame(middle)
        nav.pack(fill='x', pady=(0, 4))
        for txt, fn in [('Previous tilt', lambda: self.step(-1)), ('Reject [D]', lambda: self.mark(True, True)), ('Keep [K]', lambda: self.mark(False, True)), ('Next tilt', lambda: self.step(1))]:
            ttk.Button(nav, text=txt, command=fn, style=('TButton' if self.classic else {'Reject [D]': 'Reject.TButton', 'Keep [K]': 'Keep.TButton'}.get(txt, 'TButton'))).pack(side='left', fill='x', expand=True, padx=2)
        slice_header = ttk.Frame(right)
        slice_header.pack(fill='x', pady=(0, 5))
        ttk.Label(slice_header, text='Stack slices', style=section).pack(side='left')
        self.qc_assist_check = ttk.Checkbutton(slice_header, text='QC assist', variable=self.qc_assist,
                                              command=self.toggle_qc_assist)
        self.qc_assist_check.pack(side='right')
        # Keep the optional toolbar in the flexible central pane, not in the
        # already crowded stack/action column. It takes no space while off.
        self.qc_inline = ttk.Frame(middle)
        top_qc = ttk.Frame(self.qc_inline)
        top_qc.pack(fill='x')
        ttk.Label(top_qc, textvariable=self.qc_inline_status, style=section).pack(side='left', padx=(0, 8))
        ttk.Button(top_qc, text='Refresh', width=8, command=self.refresh_quality).pack(side='right')
        ttk.Label(top_qc, textvariable=self.qc_inline_reason, style=muted,
                  wraplength=285).pack(side='left', fill='x', expand=True)
        filters = ttk.Frame(self.qc_inline)
        filters.pack(fill='x', pady=(3, 0))
        ttk.Label(filters, text='Tilts').grid(row=0, column=0, sticky='w', padx=(0, 4))
        self.qc_filter_box = ttk.Combobox(filters, textvariable=self.qc_tilt_filter,
                                          values=('All tilts', 'Flagged retained', *(f'Flag: {n}' for n in QC_NAMES),
                                                  'Pending rejects', 'Removed', 'Unflagged retained'),
                                          state='readonly', width=15)
        self.qc_filter_box.grid(row=0, column=1, sticky='ew', padx=(0, 8))
        self.qc_filter_box.bind('<<ComboboxSelected>>', self.qc_tilt_filter_changed)
        ttk.Label(filters, text='Series').grid(row=0, column=2, sticky='w', padx=(0, 4))
        qc_series = ttk.Combobox(filters, textvariable=self.qc_series_filter,
                                 values=('All series', 'Flagged series', 'Scanned, no flags', 'No usable QC'),
                                 state='readonly', width=15)
        qc_series.grid(row=0, column=3, sticky='ew')
        qc_series.bind('<<ComboboxSelected>>', self.qc_series_changed)
        filters.columnconfigure(1, weight=1); filters.columnconfigure(3, weight=1)
        tuning = ttk.Frame(self.qc_inline)
        tuning.pack(fill='x', pady=(3, 5))
        ttk.Label(tuning, text='Threshold').pack(side='left')
        spin = ttk.Spinbox(tuning, from_=1, to=10, increment=.5, textvariable=self.sensitivity, width=4)
        spin.pack(side='left', padx=3)
        spin.bind('<Return>', self.apply_sensitivity_event)
        ttk.Button(tuning, text='Apply', width=6, command=self.apply_sensitivity).pack(side='left', padx=(0, 6))
        ttk.Checkbutton(tuning, text='Dose-aware', variable=self.dose_aware,
                        command=self.apply_sensitivity).pack(side='left')
        ttk.Label(tuning, textvariable=self.qc_series_note, style=muted,
                  wraplength=180).pack(side='right')
        self.tilt_tree = self.tree(right, ('angle', 'state', 'dose'), ('Angle °', 'State', 'Dose'), (65, 75, 58), name='Slice', name_width=45)
        self.tilt_tree.bind('<<TreeviewSelect>>', self.select_tilt)
        self.tilt_tree.bind('<Double-Button-1>', lambda e: self.toggle())
        for tree in (self.series_tree, self.tilt_tree):
            for tag, color in [('Reject', '#b91c1c'), ('Removed', '#777777'), ('Pending', '#b91c1c'), ('Saved', '#157347'), ('Blocked', '#b91c1c'), ('Reviewed', '#157347'), ('Flagged', '#b45309')]:
                tree.tag_configure(tag, foreground=color)
        extras = ttk.Frame(right)
        extras.pack(fill='x', pady=(4, 0))
        ttk.Button(extras, text='FFT [F]', command=self.toggle_fft).pack(side='left', fill='x', expand=True)
        ttk.Button(extras, text='Quality...', command=self.open_quality).pack(side='left', fill='x', expand=True, padx=(4, 0))
        ttk.Button(right, text='Dataset QC...', command=self.open_dataset_qc).pack(fill='x', pady=(4, 0))
        tools=ttk.Frame(right); tools.pack(fill='x',pady=(4,0))
        ttk.Button(tools,text='Batch...',command=self.open_batch).pack(side='left',fill='x',expand=True)
        ttk.Button(tools,text='Export...',command=self.export_dialog).pack(side='left',fill='x',expand=True,padx=(4,0))
        flag_nav = ttk.Frame(right)
        flag_nav.pack(fill='x', pady=(4, 0))
        self.previous_flagged_button = ttk.Button(flag_nav, text='Prev flag', command=self.previous_flagged)
        self.next_flagged_button = ttk.Button(flag_nav, text='Next flagged tilt [N]', command=self.next_flagged)
        self.next_flagged_button.pack(side='right', fill='x', expand=True)
        ttk.Button(right, text='Angular cutoff...', command=self.cutoff_dialog).pack(fill='x', pady=(4, 0))
        ttk.Button(right, text='Clear pending rejects', command=self.clear_rejected).pack(fill='x', pady=4)
        if not self.classic:
            ttk.Separator(right, orient='horizontal').pack(fill='x', pady=(2, 1))
        ttk.Button(right, text='Review + next (Shift+Enter)', command=self.save_next,
                   style=('TButton' if self.classic else 'Review.TButton')).pack(fill='x', pady=3)
        ttk.Button(right, text='Save current (Ctrl+S)', command=lambda: self.save(False)).pack(fill='x', pady=3)
        ttk.Button(right, text='Save all pending', command=lambda: self.save(True)).pack(fill='x', pady=3)
        ttk.Button(right, text='Save & Exit', command=self.save_and_exit, style=accent).pack(fill='x', pady=(10, 3))
        bottom = ttk.Frame(self.root, padding=(12, 5, 12, 8))
        bottom.pack(side='bottom', fill='x')
        ttk.Label(bottom, text=self.ui('Left/Right Tilts  |  Enter Next series  |  Shift+Enter Review & next  |  F FFT  |  N Flagged  |  Home 0°  |  Backspace Previous series\n'
                               'Space Toggle  |  D Reject & next  |  K Keep & next  |  Wheel Zoom  |  Drag Pan'),
                  style=muted, wraplength=820).pack(anchor='w')
        ttk.Label(bottom, textvariable=self.status, style=muted, wraplength=820).pack(anchor='w', pady=(4, 0))
        body.pack(fill='both', expand=True, padx=12, pady=(0, 6))
        for key, fn in [('<Left>', lambda: self.step(-1)), ('<Right>', lambda: self.step(1)), ('<Return>', lambda: self.step_series(1)), ('<KP_Enter>', lambda: self.step_series(1)), ('<Shift-Return>', self.save_next), ('<Shift-KP_Enter>', self.save_next), ('<Key-f>', self.toggle_fft), ('<Key-n>', self.next_flagged), ('<Home>', self.jump_zero), ('<BackSpace>', lambda: self.step_series(-1)), ('<space>', self.toggle), ('<Key-d>', lambda: self.mark(True, True)), ('<Key-k>', lambda: self.mark(False, True)), ('<Control-z>', self.undo), ('<Control-s>', lambda: self.save(False)), ('<Control-Shift-S>', lambda: self.save(True))]:
            self.root.bind(key, lambda e, f=fn: self.shortcut(e, f))
        self.root.bind('<Control-f>', self.focus_search)

    def ui(self, text):
        return ui_text(text, self.ascii_mode)

    def tree(self, parent, cols, headings, widths, name, name_width):
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        tree = ttk.Treeview(frame, columns=cols, selectmode='browse', show='tree headings', height=4)
        tree.heading('#0', text=name)
        tree.column('#0', width=name_width, minwidth=40, stretch=True)
        for col, heading, width in zip(cols, headings, widths):
            tree.heading(col, text=self.ui(heading))
            tree.column(col, width=width, minwidth=40, anchor='center', stretch=False)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        return tree

    def shortcut(self, event, fn):
        if isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Scale, ttk.Combobox)):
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
        self.cancel_quality()
        if self.fft_job is not None:
            self.root.after_cancel(self.fft_job)
            self.fft_job = None
        if self.render_job is not None:
            self.root.after_cancel(self.render_job)
            self.render_job = None
        self.close_montage()
        if self.mrc is not None:
            self.mrc.close()
            self.mrc = None
        self.photo = None
        self.cached_frames = {}
        self.schedule_fft()

    def schedule_session(self):
        if self.session_suspended or self.session_file is None:
            return
        if self.session_job is None:
            self.session_job = self.root.after(250, self.queue_session)

    def session_payload(self):
        records = {}
        for s in self.series:
            if s.doc is not None and (s.rejected or s is self.current):
                records[s.path.name] = {'index': s.index,
                    'fingerprint': session_fingerprint(s), 'pending': sorted(s.rejected or ())}
        return {'version': 1, 'current': self.current.path.name if self.current else None,
                'clip': self.clip.get(), 'invert': self.invert.get(),
                'preload': self.preload_enabled.get(), 'start_at_lowest_dose': self.start_at_lowest_dose.get(),
                'filter': self.filter_var.get(), 'xml_folder': self.xml_folder.get(), 'qc_threshold': self.qc_threshold, 'dose_aware': self.dose_aware.get(),
                'records': records, 'stale': dict(self.session_stale)}

    def cancel_session_callbacks(self):
        for name in ('session_job', 'session_poll'):
            job = getattr(self, name)
            if job is not None:
                self.root.after_cancel(job)
                setattr(self, name, None)

    def session_result(self, error):
        self.session_error = error
        if error:
            self.status.set(f'Session recovery unavailable: {error}. Use Save to commit changes.')
        return not error

    def submit_session(self):
        if self.session_writer is None:
            self.session_writer = SessionWriter()
        return self.session_writer.submit(self.session_file, self.session_payload())

    def queue_session(self):
        self.cancel_session_callbacks()
        if self.session_suspended or self.session_file is None:
            return
        try:
            generation = self.submit_session()
            self.poll_session(generation)
        except Exception as exc:
            self.session_result(str(exc))

    def poll_session(self, generation):
        self.session_poll = None
        error = self.session_writer.result(generation)
        if error is None:
            self.session_poll = self.root.after(100, lambda: self.poll_session(generation))
        else:
            self.session_result(error)

    def flush_session(self):
        self.cancel_session_callbacks()
        if self.session_suspended or self.session_file is None:
            return False
        try:
            generation = self.submit_session()
            return self.session_result(self.session_writer.result(generation, wait=True))
        except Exception as exc:
            return self.session_result(str(exc))

    def recover_session(self):
        self.session_stale = {}
        if not self.session_file.exists():
            return None, 0, 0
        data = json.loads(self.session_file.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('records'), dict):
            raise ReviewError('Unsupported session file; left untouched.')
        self.session_stale = dict(data.get('stale', {}))
        clip = data.get('clip', 1.)
        if isinstance(clip, (int, float)) and math.isfinite(clip):
            self.clip.set(min(10., max(0., clip)))
        self.invert.set(bool(data.get('invert', False)))
        self.preload_enabled.set(bool(data.get('preload', True)))
        self.start_at_lowest_dose.set(bool(data.get('start_at_lowest_dose', data.get('start_at_zero', False))))
        self.dose_aware.set(bool(data.get('dose_aware',True)))
        threshold=data.get('qc_threshold',3.5)
        if isinstance(threshold,(int,float)) and math.isfinite(threshold) and 1<=threshold<=10:
            self.qc_threshold=float(threshold); self.sensitivity.set(str(threshold))
        folder = data.get('xml_folder', '')
        self.xml_folder.set(folder if isinstance(folder, str) else '')
        filter_name = data.get('filter', 'All')
        self.filter_var.set(filter_name if filter_name in ('All', 'Unreviewed', 'Reviewed', 'Pending', 'Blocked') else 'All')
        current_name = data.get('current')
        by_name = {s.path.name: s for s in self.series}
        recovered = stale = 0
        for name, rec in data['records'].items():
            if not isinstance(rec, dict) or not isinstance(rec.get('pending'), list):
                raise ReviewError('Invalid session record; left untouched.')
            pending = rec['pending']
            s = by_name.get(name)
            if not pending and name != current_name:
                # Avoid reading all previously visited stacks on startup. Restore
                # their remembered index lazily only after validating their metadata.
                if s is not None:
                    s.session_record = rec
                continue
            try:
                if s is None:
                    raise ReviewError('Series is no longer active.')
                s.load(start_at_lowest_dose=self.start_at_lowest_dose.get())
                if session_fingerprint(s) != rec.get('fingerprint'):
                    raise ReviewError('Metadata or stack changed.')
                movies = set(pending)
                if not movies <= (s.present & {row.movie for row in s.mapping}) or not s.present - movies:
                    raise ReviewError('Invalid recovered movie selection.')
                s.index = min(max(0, int(rec.get('index', s.index))), len(s.mapping)-1)
                s.rejected = movies
                if movies:
                    s.reviewed = False
                    self.undo_history.extend(UndoAction('pending', s, movie=m) for m in sorted(movies))
                recovered += len(movies)
            except Exception as exc:
                if pending:
                    self.session_stale[name] = {'record': rec, 'reason': str(exc)}
                    stale += len(pending)
        return current_name, recovered, stale

    def load_folders(self):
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
        if self.loaded_folders is not None:
            if self.dirty() and not messagebox.askyesno(APP,
                    'Keep pending rejections in the session journal and reload/switch folders? ', parent=self.root):
                return
            if not self.flush_session() and self.dirty():
                messagebox.showerror(APP, 'Could not preserve pending changes. Save them before reloading.', parent=self.root)
                return
        self.session_suspended = True
        self.close_dataset_qc()
        self.close_batch()
        self.qc_sort_rows.clear(); self.qc_sort_order=None; self.sort_var.set('Name')
        self.qc_tilt_filter.set('All tilts'); self.qc_series_filter.set('All series')
        self.qc_threshold=3.5; self.sensitivity.set('3.5'); self.dose_aware.set(True)
        self.render_cache.clear(); self.contrast_cache.clear(); self.render_bytes = 0
        self.cancel_search()
        if self.search_var.get():
            self.search_var.set('')
        self.xml_folder.set('')
        self.qc_cache.clear()
        self.close_stack()
        self.current = None
        self.loaded_folders = (star.resolve(), stack.resolve())
        self.session_file = session_path(*self.loaded_folders)
        self.session_error = ''
        self.filter_var.set('All')
        self._preload_key = None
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
        name, recovered, stale = None, 0, 0
        try:
            name, recovered, stale = self.recover_session()
        except Exception as exc:
            self.session_error = str(exc)
            self.session_file = None  # Do not overwrite an unreadable journal.
            messagebox.showwarning(APP, f'Session journal unavailable: {exc}', parent=self.root)
        self.rebuild_series_tree()
        visible = self.visible_indices()
        if visible:
            i = next((i for i in visible if series[i].path.name == name),
                     next((i for i in visible if series[i].stack), visible[0]))
            self.go_series(i)
        else:
            self.clear_view()
            self.status.set('No matching active tilt series. Change the filter or restore a deleted series.')
        self.session_suspended = False
        if self.last_path is not None:
            try:
                atomic_json(self.last_path, {'tomostar': str(self.loaded_folders[0]), 'tiltstack': str(self.loaded_folders[1])})
            except OSError as exc:
                self.status.set(f'Could not remember last folders: {exc}')
        self.schedule_session()
        if recovered or stale:
            self.status.set(f'Recovered {recovered} pending tilt(s); {stale} stale selection(s) preserved but NOT applied.')
        if stale:
            messagebox.showwarning(APP, f'{stale} pending selection(s) could not be safely recovered. Their records remain in the journal under stale.', parent=self.root)

    @staticmethod
    def series_status(s):
        return 'Blocked' if s.problem else 'Pending' if s.rejected else 'Reviewed' if s.reviewed else 'Unreviewed'

    def visible_indices(self):
        mode = self.filter_var.get()
        query = self.search_var.get().strip().casefold()
        ordered = self.qc_order()
        qc_mode = self.qc_series_filter.get() if self.qc_assist.get() else 'All series'
        if not query and mode == 'All' and qc_mode == 'All series':
            return ordered
        visible = []
        for i in ordered:
            s = self.series[i]
            if query and query not in s.path.name.casefold():
                continue
            if qc_mode != 'All series' and not self.qc_series_matches(s, qc_mode):
                continue
            state = self.series_status(s)
            if mode == 'All' or state == mode or (mode == 'Unreviewed' and state == 'Pending'):
                visible.append(i)
        return visible

    def qc_order(self):
        mode=self.sort_var.get()
        if mode=='Name' or not self.qc_sort_rows: return list(range(len(self.series)))
        key=(mode,tuple(str(s.path) for s in self.series))
        if self.qc_sort_order is None or self.qc_sort_order[0]!=key:
            def rank(i):
                r=self.qc_sort_rows.get(str(self.series[i].path))
                v=None if r is None or r['error'] else (len(r['flags']) if mode=='QC flags' and r['matched'] else r['medians'][0 if mode=='Worst CTF' else 1] if mode!='QC flags' else None)
                return (v is None, -(v or 0),i)
            self.qc_sort_order=(key,sorted(range(len(self.series)),key=rank))
        return self.qc_sort_order[1]

    def sort_main_qc(self,event=None):
        self.qc_sort_order=None
        if self.sort_var.get()!='Name' and not self.qc_sort_rows:
            self.status.set('Scan Dataset QC first; QC sorting uses the last completed scan.')
        self.refresh_series(); self.schedule_preload()

    def cancel_search(self):
        if self.search_job is not None:
            self.root.after_cancel(self.search_job)
            self.search_job = None

    def cancel_search_on_destroy(self, event):
        if event.widget is self.root:
            self.cancel_search()

    def queue_search(self, *args):
        self.cancel_search()
        if not self.session_suspended:
            self.search_job = self.root.after(200, self.apply_search)

    def apply_search(self):
        self.search_job = None
        self.filter_changed()

    def finish_search(self, event=None):
        self.cancel_search()
        self.apply_search()
        self.canvas.focus_set()
        return 'break'

    def clear_search(self, event=None):
        self.search_var.set('')
        return self.finish_search()

    def focus_search(self, event=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, 'end')
        return 'break'

    def jump_zero(self):
        if self.mrc is not None:
            s = self.current
            self.show(initial_slice(s.angles, s.mapping, s.present - s.rejected))

    def filter_changed(self, event=None):
        self.refresh_series()
        visible = self.visible_indices()
        if not visible:
            self.clear_view()
            self.status.set('No tilt series match the active filters.')
        elif self.current is None or self.series.index(self.current) not in visible:
            self.go_series(visible[0])
        self.schedule_preload()
        self.schedule_session()

    def rebuild_series_tree(self):
        if self._tree_ids:
            self.series_tree.delete(*self._tree_ids)  # includes detached rows
        self._tree_states = {}
        self._visible_ids = ()
        self._tree_ids = tuple(str(i) for i in range(len(self.series)))
        for i, s in enumerate(self.series):
            self.series_tree.insert('', 'end', iid=str(i), text=s.path.stem)
        self.refresh_series()
        if self.current is not None:
            i = next((i for i, s in enumerate(self.series) if s is self.current), None)
            if i is not None and str(i) in self._visible_ids:
                self.series_tree.selection_set(str(i))
                self.series_tree.see(str(i))

    def clear_view(self):
        self.close_stack()
        self.current = None
        self.clear_tilt_rows()
        self.canvas.delete('all')
        self.info.set('No series loaded')
        self.details.set('')
        self.draw_coverage()
        self.schedule_quality()
        self.schedule_preload()
        self.refresh_series()
        self.schedule_session()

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
            visible = self.visible_indices()
            if visible:
                self.go_series(next((j for j in visible if j >= i), visible[-1]))
        self.schedule_preload()
        self.schedule_session()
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
            tag = self.series_status(s)
            state = f'{len(s.rejected)} pending' if tag == 'Pending' else tag
            if self._tree_states.get(str(i)) != (state, tag):
                self.series_tree.item(str(i), values=(state,), tags=(tag,))
                self._tree_states[str(i)] = (state, tag)
        visible = tuple(str(i) for i in self.visible_indices())
        if visible != self._visible_ids or self.series_tree.get_children() != visible:
            self.series_tree.set_children('', *visible)
            self._visible_ids = visible
        self.summary.set(f'{sum(s.reviewed and not s.problem and not s.rejected for s in self.series)}/{len(self.series)} reviewed  |  {sum(len(s.rejected or ()) for s in self.series)} pending tilts')
        self.reviewed_var.set(bool(self.current and self.current.reviewed and not self.current.problem))
        self.review_check.state(['!disabled'] if self.current and self.mrc is not None else ['disabled'])
        self.undo_button.state(['!disabled'] if self.undo_history else ['disabled'])
        if self.qc_assist.get():
            self.update_qc_series_note()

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
        if str(i) not in self._visible_ids:
            self.filter_var.set('All')  # explicit undo/restore must be visible
            self.qc_series_filter.set('All series')
            if self.search_var.get():
                self.search_var.set('')
                self.cancel_search()
            self.refresh_series()
        self.series_tree.selection_set(str(i))
        self.series_tree.see(str(i))
        self.clear_tilt_rows()
        self.zoom, self.center, self.fixed = 1., (.5, .5), None
        self.lock.set(False)
        try:
            if s.doc is None:
                s.load(start_at_lowest_dose=self.start_at_lowest_dose.get())
            else:
                s.validate()
            rec = getattr(s, 'session_record', None)
            if rec is not None:
                if session_fingerprint(s) == rec.get('fingerprint'):
                    s.index = min(max(0, int(rec.get('index', s.index))), len(s.mapping)-1)
                del s.session_record
            self.mrc = mrcfile.mmap(str(s.stack), mode='r')
            self.cached_frames = self.preloader.take(s.stack)
            self._preload_key = None
            if signature(s.stack) != s.stack_sig:
                raise ReviewError('Stack changed while opening; reload first.')
            if s.reviewed and self.review_store and not self.review_store.reviewed(s):
                s.reviewed = False
            s.problem = ''
            for j in range(len(s.mapping)):
                self.tilt_tree.insert('', 'end', iid=str(j), text=str(j + 1))
            self._tilt_ids = tuple(str(j) for j in range(len(s.mapping)))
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
        self.draw_coverage()
        self.schedule_preload()
        self.schedule_quality()
        self.schedule_session()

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
        self.schedule_preload()
        self.schedule_session()

    def schedule_preload(self):
        target = None
        if self.preload_enabled.get() and self.current is not None:
            current_i = self.series.index(self.current)
            visible = self.visible_indices()
            if current_i in visible:
                remaining = visible[visible.index(current_i)+1:]
            else:
                ordered=self.qc_order(); remaining=[i for i in ordered[ordered.index(current_i)+1:] if i in visible]
            i = next((i for i in remaining if self.series[i].stack), None)
            if i is not None:
                s = self.series[i]
                start = s.index if s.index >= 0 else (-1 if self.start_at_lowest_dose.get() else 0)
                target = (s.stack, start, s.path) if start < 0 else (s.stack, start)
        if target != self._preload_key:
            self._preload_key = target
            self.preloader.request(*target) if target else self.preloader.request()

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
            elif a.kind in ('pending', 'pending_batch'):
                s.validate()
                s.rejected.difference_update(a.movies if a.kind == 'pending_batch' else (a.movie,))
                if a.reviewed and not s.rejected:
                    self.set_reviewed(s, True)
                s.index = next((i for i, row in enumerate(s.mapping) if row.movie == a.movie or row.movie in a.movies), s.index)
            self.undo_history.pop()
            self.go_series(next(i for i, t in enumerate(self.series) if t is s))
            self.status.set(f'Undid {a.kind} deletion: {s.path.name}. Existing backups retained.')
        except Exception as exc:
            messagebox.showerror(APP, f'Undo failed: {exc}', parent=self.root)
        self.refresh_series()
        self.schedule_session()
        self.schedule_preload()

    def step_series(self, delta):
        visible = self.visible_indices()
        if self.current:
            i = self.series.index(self.current)
            if i in visible:
                pos=visible.index(i)+delta
                if 0<=pos<len(visible): self.go_series(visible[pos])
            else:
                # Current series may have become hidden after review/filtering.
                ordered=self.qc_order(); pos=ordered.index(i)
                candidates=[j for j in (ordered[pos+1:] if delta>0 else ordered[:pos][::-1]) if j in visible]
                if candidates: self.go_series(candidates[0])
        elif visible:
            self.go_series(visible[0] if delta > 0 else visible[-1])

    def refresh_tilts(self):
        s = self.current
        if not s or not s.mapping:
            return
        for i, row in enumerate(s.mapping):
            state = s.state(i)
            flagged = state == 'Keep' and i < len(self.qc_flags) and bool(self.qc_flags[i])
            self.tilt_tree.item(str(i), values=(f'{s.angles[i]:+.2f}', 'Keep !' if flagged else state, f'{row.dose:.2f}'),
                                tags=('Flagged' if flagged else state,))
        if self.qc_assist.get():
            self.update_inline_qc()
        self.refresh_series()
        self.update_montage_labels()
        if self.plot_canvas is not None:
            self.draw_quality_plot()
        self.draw_coverage()
        self.schedule_session()
        self.schedule_preload()

    def select_tilt(self, event=None):
        sel = self.tilt_tree.selection()
        if sel and self.mrc is not None and int(sel[0]) != self.current.index:
            self.show(int(sel[0]))

    def show(self, i):
        if self.mrc is None or not 0 <= i < len(self.current.mapping):
            return
        s = self.current
        s.index = i
        if self.qc_assist.get():
            self.update_inline_qc()
        self.tilt_tree.selection_set(str(i))
        self.tilt_tree.see(str(i))
        self.sync_quality_selection()
        self.update_info()
        self.schedule_render()
        self.schedule_fft()
        if self.plot_canvas is not None:
            self.draw_quality_plot()
        self.schedule_session()

    def update_info(self):
        s = self.current
        i = s.index
        row = s.mapping[i]
        state = s.state(i)
        self.info.set(f'{s.path.stem}   |   Slice {i + 1}/{len(s.mapping)}   |   ' + self.ui(f'{s.angles[i]:+.2f}°   |   {state.upper()}'))
        self.details.set(f'{row.movie}\n' + self.ui(f'Cumulative dose: {row.dose:.2f} e⁻/Å²   |   {len(s.rejected)} pending removal(s)   |   {len(s.present)} currently in tomoSTAR'))
        self.canvas.configure(highlightbackground={'Reject': '#e34b4b', 'Removed': '#909090', 'Keep': '#3d9465'}[state])
        self.update_rejection_outline()

    def update_rejection_outline(self):
        """Overlay the displayed image only; never resample pixels for a state change."""
        canvas = self.canvas
        canvas.delete('rejection-outline')
        s = self.current
        if (self.mrc is None or s is None or
                getattr(self, '_displayed_tilt', None) != (id(s), s.index) or
                s.state(s.index) not in ('Reject', 'Removed')):
            return
        bounds = canvas.bbox('tilt-image')
        if bounds is None:
            return
        x0, y0, x1, y1 = bounds
        if x1 - x0 > 4 and y1 - y0 > 4:
            canvas.create_rectangle(x0+2, y0+2, x1-2, y1-2,
                                    outline='#ef4444', width=4,
                                    tags=('rejection-outline',))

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
            for a in self.undo_history:
                if a.kind == 'pending_batch' and a.series is s:
                    a.movies = tuple(m for m in a.movies if m != movie)
            self.undo_history = [a for a in self.undo_history if a.kind != 'pending_batch' or a.movies]
        self.refresh_tilts()
        self.update_info()
        if advance:
            self.step(1)
        self.canvas.focus_set()

    def clear_rejected(self):
        if self.mrc is not None:
            self.current.rejected.clear()
            self.undo_history = [a for a in self.undo_history if not (a.kind in ('pending', 'pending_batch') and a.series is self.current)]
            self.refresh_tilts()
            self.update_info()

    def draw_coverage(self):
        c = self.coverage
        s = self.current
        w = max(1, c.winfo_width())
        if self.mrc is None or s is None or not s.mapping:
            if self.coverage_key != ('empty', w):
                c.delete('all')
                c.create_text(w/2, 22, text='Angular coverage - no validated series', fill='#cbd5e1')
                self.coverage_key = ('empty', w)
            return
        key = (id(s), w, tuple(s.angles), frozenset(s.present), frozenset(s.rejected))
        if key == self.coverage_key:
            return
        self.coverage_key = key
        c.delete('all')
        present, rejected = s.present, s.rejected
        kept, gap, unrepresented = angular_summary(s)
        span = f'{kept[0]:+.1f}° ... {kept[-1]:+.1f}°' if kept else 'none'
        gap_text = f'{gap:.1f}°' if len(kept) >= 2 else '-'
        suffix = f' | {unrepresented} not in stack' if unrepresented else ''
        c.create_text(8, 3, anchor='nw', fill='#f1f5f9',
                      text=self.ui(f'{len(kept)}/{len(s.angles)} stack tilts retained   |   {span}   |   max gap {gap_text}{suffix}'))
        extent = max(60., max(abs(a) for a in s.angles))
        left, right = 18, max(19, w-18)
        def x(a):
            return left + (a + extent)/(2*extent)*(right-left)
        c.create_line(left, 29, right, 29, fill='#697785')
        for a, row in zip(s.angles, s.mapping):
            color = '#8291a1' if row.movie not in present else '#ed7676' if row.movie in rejected else '#62c4a0'
            c.create_line(x(a), 21, x(a), 35, fill=color, width=3)
        for a in (-extent, 0, extent):
            c.create_text(x(a), 37, anchor='n', text=self.ui(f'{a:g}°'), fill='#cbd5e1', font=self.root._curator_fonts['small'])

    def apply_cutoff(self, lower, upper):
        s = self.current
        if self.mrc is None or s is None:
            return 0
        if not (math.isfinite(lower) and math.isfinite(upper) and lower <= upper):
            raise ReviewError('Enter a finite lower and upper angle, with lower <= upper.')
        s.validate()
        present = s.present
        movies = tuple(row.movie for a, row in zip(s.angles, s.mapping)
                       if not lower <= a <= upper and row.movie in present and row.movie not in s.rejected)
        if not movies:
            return 0
        s.doc.without(s.rejected | set(movies))  # never leave an empty tomoSTAR
        self.undo_history.append(UndoAction('pending_batch', s, reviewed=s.reviewed, movies=movies))
        s.rejected.update(movies)
        self.set_reviewed(s, False)
        self.refresh_tilts()
        self.update_info()
        self.status.set(self.ui(f'Marked {len(movies)} tilt(s) outside [{lower:g}, {upper:g}]°. Undo with Ctrl+Z; Save to commit.'))
        return len(movies)

    def cutoff_dialog(self):
        if self.mrc is None:
            return
        text = simpledialog.askstring(APP, 'Keep tilt angles inside this inclusive range (degrees).\n'
                                      'Enter lower and upper separated by a comma.\n'
                                      'Only the current series is affected; changes remain pending.',
                                      initialvalue='-50, 50', parent=self.root)
        if text is None:
            return
        try:
            lower, upper = map(float, text.split(','))
            if self.apply_cutoff(lower, upper) == 0:
                self.status.set('No additional tilts outside the specified range.')
        except Exception as exc:
            messagebox.showerror(APP, str(exc), parent=self.root)

    def toggle_fft(self):
        if self.fft_win is not None:
            self.close_fft()
            return
        if self.mrc is None:
            return
        win = self.fft_win = tk.Toplevel(self.root)
        win.title('Fourier power spectrum')
        win.geometry('560x600')
        win.protocol('WM_DELETE_WINDOW', self.close_fft)
        win.bind('<Key-f>', lambda e: self.close_fft())
        win.bind('<Escape>', lambda e: self.close_fft())
        self.fft_title = tk.StringVar(value='')
        ttk.Label(win, textvariable=self.fft_title, padding=8).pack(anchor='w')
        self.fft_canvas = tk.Canvas(win, background='#14171c', highlightthickness=0)
        self.fft_canvas.pack(fill='both', expand=True, padx=8, pady=4)
        self.fft_canvas.bind('<Configure>', lambda e: self.schedule_fft())
        ttk.Label(win, text=self.ui('Log power | Hann window | central native-pixel crop <=512²\n'
                            'Frequencies are relative to the input stack sampling.'), padding=8).pack(anchor='w')
        self.schedule_fft()

    def schedule_fft(self):
        if self.fft_win is None:
            return
        if self.fft_job is not None:
            self.root.after_cancel(self.fft_job)
        self.fft_job = self.root.after(80, self.draw_fft)

    def draw_fft(self):
        self.fft_job = None
        if self.fft_win is None:
            return
        c = self.fft_canvas
        c.delete('all')
        if self.mrc is None:
            self.fft_title.set('No validated tilt')
            return
        try:
            s = self.current
            a = np.log1p(spectrum(self.frame(s.index)))
            side = max(1, min(c.winfo_width(), c.winfo_height()))
            pgm = pixels(a, side, side, 1., False)
            self.fft_photo = tk.PhotoImage(data=pgm, format='PPM')
            c.create_image(c.winfo_width()/2, c.winfo_height()/2, image=self.fft_photo)
            self.fft_title.set(f'{s.path.stem} | ' + self.ui(f'{s.angles[s.index]:+.2f}° | {a.shape[0]} x {a.shape[1]} pixels'))
        except Exception as exc:
            self.fft_title.set(f'FFT unavailable: {exc}')

    def close_fft(self):
        if self.fft_job is not None:
            self.root.after_cancel(self.fft_job)
            self.fft_job = None
        if self.fft_win is not None:
            self.fft_win.destroy()
            self.fft_win = None
        self.fft_photo = None

    def open_quality(self):
        if self.qc_win is not None:
            self.qc_win.lift()
            return
        win = self.qc_win = tk.Toplevel(self.root)
        win.title('Per-tilt image quality')
        win.geometry(f'{min(1190, win.winfo_screenwidth()-40)}x{min(650, win.winfo_screenheight()-80)}')
        win.protocol('WM_DELETE_WINDOW', self.close_quality)
        self.qc_title = tk.StringVar(value='')
        ttk.Label(win, textvariable=self.qc_title, padding=(10, 8, 10, 2),
                  style=('TLabel' if self.classic else 'Section.TLabel'),
                  wraplength=max(300, min(1100, win.winfo_screenwidth()-70))).pack(fill='x')
        ttk.Label(win, text='Automatic analysis while this window is open. Click a row to inspect the tilt.\n'
                            'Median/MAD are sampled image intensities; spectral metrics use a central crop.\n'
                            'Angle, dose and specimen content affect these metrics. No automatic rejection.',
                  padding=(10, 2, 10, 4), style=('TLabel' if self.classic else 'Muted.TLabel'),
                  wraplength=max(300, min(1100, win.winfo_screenwidth()-70))).pack(fill='x')
        controls = ttk.Frame(win, padding=(10, 4, 10, 8))
        controls.pack(fill='x')
        source = ttk.Frame(controls)
        source.pack(fill='x', pady=(0, 4))
        ttk.Label(source, text='XML: automatic | Optional fallback:').pack(side='left', padx=(0, 8))
        ttk.Label(source, textvariable=self.xml_folder, wraplength=440,
                  style=('TLabel' if self.classic else 'Muted.TLabel')).pack(side='left', fill='x', expand=True)
        actions = ttk.Frame(controls)
        actions.pack(fill='x')
        ttk.Button(actions, text='Browse...', command=self.choose_xml).pack(side='left', padx=(0, 4))
        ttk.Button(actions, text='Clear fallback', command=lambda: self.set_xml_folder('')).pack(side='left')
        ttk.Button(actions, text='Next flagged [N]', command=self.next_flagged,
                   style=('TButton' if self.classic else 'Review.TButton')).pack(side='right')
        ttk.Button(actions, text='Refresh', command=self.refresh_quality).pack(side='right', padx=(0, 4))
        self.qc_tree = self.tree(win, ('angle', 'dose', 'median', 'mad', 'hf', 'aniso', 'ctf', 'motion', 'df', 'astig', 'ice', 'flags'),
                                 ('Angle °', 'Dose', 'Median', 'MAD', 'HF fraction', 'Anisotropy', 'CTF Å', 'Motion Å/frame', 'Defocus µm', 'Astig. µm', 'Ice peaks', 'Flags'),
                                 (68, 55, 75, 75, 95, 98, 68, 132, 105, 90, 85, 210), name='Slice', name_width=55)
        hbar = ttk.Scrollbar(self.qc_tree.master, orient='horizontal', command=self.qc_tree.xview)
        self.qc_tree.configure(xscrollcommand=hbar.set)
        hbar.pack(side='bottom', fill='x', before=self.qc_tree)
        self.qc_tree.tag_configure('Flagged', foreground='#b45309')
        win.bind('<Key-n>', lambda e: self.shortcut(e, self.next_flagged))
        self.qc_tree.bind('<<TreeviewSelect>>', self.select_quality_tilt)
        plotbar = ttk.Frame(win, padding=(8,2))
        plotbar.pack(side='top', fill='x', before=self.qc_tree.master)
        self.plot_metric = tk.StringVar(value='CTF fit')
        self.plot_axis = tk.StringVar(value='Dose')
        for var, options in ((self.plot_metric, QC_NAMES), (self.plot_axis, ('Dose','Angle'))):
            chooser = ttk.Combobox(plotbar, textvariable=var, values=options, state='readonly', width=14)
            chooser.pack(side='left', padx=4)
            chooser.bind('<<ComboboxSelected>>', lambda e: self.draw_quality_plot())
        ttk.Button(plotbar, text='Show / hide plot', command=self.toggle_quality_plot).pack(side='left')
        ttk.Label(plotbar,text='Threshold:').pack(side='left',padx=(8,2))
        ttk.Spinbox(plotbar,from_=1,to=10,increment=.5,textvariable=self.sensitivity,width=5).pack(side='left')
        ttk.Button(plotbar,text='Apply',command=self.apply_sensitivity).pack(side='left',padx=4)
        ttk.Checkbutton(plotbar,text='Dose-aware',variable=self.dose_aware,command=self.apply_sensitivity).pack(side='left')
        self.plot_canvas = tk.Canvas(win, height=135, background='#ffffff', highlightthickness=0)
        self.plot_canvas.bind('<Configure>', lambda e: self.draw_quality_plot())
        self.plot_canvas.bind('<Button-1>', self.select_plot_tilt)
        self.plot_canvas.pack(fill='x', padx=8, before=self.qc_tree.master)
        if self.qc_worker is None:
            self.qc_worker = QualityWorker()
        self.schedule_quality()

    def apply_sensitivity_event(self, event=None):
        self.apply_sensitivity()
        return 'break'

    def apply_sensitivity(self):
        try:
            threshold=float(self.sensitivity.get())
            if not math.isfinite(threshold) or not 1<=threshold<=10: raise ValueError()
        except ValueError:
            self.sensitivity.set(str(self.qc_threshold)); self.status.set('Threshold must be between 1 and 10.'); return
        self.qc_threshold=threshold
        key=self.quality_key(); result=self.qc_cache.get(key)
        self.qc_cache.clear()
        if self.qc_active() and key is not None:
            self.cancel_quality(); self.qc_target=key
            if self.mrc is not None:
                self.refresh_tilts()
            self.start_quality(cached_values=result[0] if result is not None else None)
        if self.qc_sort_rows:
            rows=list(self.qc_sort_rows.values())
            for row,flags in zip(rows,dataset_flags(rows,threshold)): row['flags']=flags
            self.qc_sort_order=None
            if self.dataset_win is not None and self.dataset_rows: self.display_dataset_qc()
            self.refresh_series(); self.schedule_preload()
        self.schedule_session()

    def toggle_quality_plot(self):
        c = self.plot_canvas
        if c.winfo_manager():
            c.pack_forget()
        else:
            c.pack(fill='x', padx=8, before=self.qc_tree.master)
            self.draw_quality_plot()

    def draw_quality_plot(self):
        c = self.plot_canvas
        if c is None or not c.winfo_manager():
            return
        c.delete('all'); self.plot_points = []
        if self.plot_values is None or self.mrc is None or self.current is None:
            return
        s = self.current; col = QC_NAMES.index(self.plot_metric.get())
        dose = self.plot_axis.get() == 'Dose'
        points = [(i, s.mapping[i].dose if dose else s.angles[i], row[col]) for i,row in enumerate(self.plot_values) if row[col] is not None and math.isfinite(row[col])]
        if not points:
            c.create_text(12,12,anchor='nw',text='No measurements available'); return
        w,h = c.winfo_width(), c.winfo_height()
        if w < 100 or h < 70: return
        xs=[x for _,x,y in points]; ys=[y for _,x,y in points]
        lo,hi=min(xs),max(xs); low,high=min(ys),max(ys)
        if hi==lo: hi=lo+1
        if high==low: high=low+max(abs(low)*.1,1e-6)
        c.create_line(65,10,65,h-26,w-16,h-26,fill='#8190a0')
        for v in (low,(low+high)/2,high):
            y=h-26-(v-low)/(high-low)*(h-36)
            c.create_line(65,y,w-16,y,fill='#e1e6eb')
            c.create_text(60,y,text=f'{v:.3g}',anchor='e',fill='#475569')
        c.create_text(65,h-12,text=f'{lo:.3g}',anchor='w'); c.create_text(w-16,h-12,text=f'{hi:.3g}',anchor='e')
        c.create_text(w/2,h-12,text=self.ui('Accumulated dose (e⁻/Å²)' if dose else 'Tilt angle (°)'))
        for i,x,y in points:
            px=65+(x-lo)/(hi-lo)*(w-81); py=h-26-(y-low)/(high-low)*(h-36)
            self.plot_points.append((px,py,i))
            flagged = i<len(self.qc_flags) and self.qc_flags[i]
            color = '#b91c1c' if flagged else '#397ca9'
            if s.state(i) != 'Keep': color='#9ca3af'
            radius=5 if i==s.index else 3
            c.create_oval(px-radius,py-radius,px+radius,py+radius,fill=color,outline='#182638' if i==s.index else color)

    def select_plot_tilt(self, event):
        if self.plot_values is None or not getattr(self,'plot_points',None): return
        x,y,i=min(self.plot_points,key=lambda p:(p[0]-event.x)**2+(p[1]-event.y)**2)
        if (x-event.x)**2+(y-event.y)**2 <= 144:
            self.show(i)

    def open_batch(self):
        if self.batch_win is not None: self.batch_win.lift(); return
        if not self.series: self.status.set('Load a dataset first.'); return
        win=self.batch_win=tk.Toplevel(self.root); win.title('Batch rejection preview'); win.geometry('850x530')
        win.transient(self.root); win.grab_set(); win.protocol('WM_DELETE_WINDOW',self.close_batch)
        frame=ttk.Frame(win,padding=10); frame.pack(fill='x')
        ttk.Label(frame,text='Preview only. Applying marks pending rejections; Save commits them.').pack(anchor='w')
        controls=ttk.Frame(frame); controls.pack(fill='x',pady=6)
        self.batch_criterion=tk.StringVar(value='Angle outside range')
        ttk.Combobox(controls,textvariable=self.batch_criterion,values=('Angle outside range','Dose above','CTF resolution worse than','Motion above'),state='readonly',width=26).pack(side='left')
        self.batch_lower=tk.StringVar(value='-50'); self.batch_upper=tk.StringVar(value='50')
        ttk.Label(controls,text='Lower (angle only)').pack(side='left',padx=4)
        ttk.Entry(controls,textvariable=self.batch_lower,width=7).pack(side='left')
        ttk.Label(controls,text='Upper / maximum').pack(side='left',padx=4)
        ttk.Entry(controls,textvariable=self.batch_upper,width=7).pack(side='left')
        self.batch_scope=tk.BooleanVar(value=True)
        ttk.Checkbutton(frame,text='Only series matching the main search/review filter',variable=self.batch_scope).pack(anchor='w')
        ttk.Label(frame,text=self.ui('Units: angle °, dose e⁻/Å², CTF Å, motion Å/frame. Missing QC is never rejected.')).pack(anchor='w')
        actions=ttk.Frame(frame); actions.pack(fill='x',pady=5)
        ttk.Button(actions,text='Preview',command=self.start_batch).pack(side='left')
        ttk.Button(actions,text='Cancel / close',command=self.close_batch).pack(side='right')
        self.batch_apply=ttk.Button(actions,text='Apply preview as pending',command=self.apply_batch,state='disabled'); self.batch_apply.pack(side='right',padx=4)
        self.batch_status=tk.StringVar(value='Set criteria, then Preview.')
        ttk.Label(frame,textvariable=self.batch_status,wraplength=790).pack(anchor='w')
        self.batch_tree=self.tree(win,('reject','remaining','range','gap','missing','error'),('New rejects','Retained','Range °','Max gap °','Missing QC','Status'),(85,65,95,85,80,240),'Series',120)
        self.batch_plans=None

    def start_batch(self):
        try:
            upper=float(self.batch_upper.get()); criterion=self.batch_criterion.get()
            lower=float(self.batch_lower.get()) if criterion=='Angle outside range' else 0.
            if not math.isfinite(upper) or not math.isfinite(lower) or lower>upper: raise ValueError()
        except ValueError:
            self.batch_status.set('Invalid finite range or maximum.'); return
        if self.batch_stop is not None: self.batch_stop.set()
        if self.batch_job is not None: self.root.after_cancel(self.batch_job)
        selected=[self.series[i] for i in self.visible_indices()] if self.batch_scope.get() else self.series
        snapshots=[(s.path,s.stack,frozenset(s.rejected or ()),s.doc.raw if s.doc else None) for s in selected]
        stop=self.batch_stop=threading.Event(); results=self.batch_results=queue.Queue()
        folder=self.batch_folder=self.xml_folder.get(); start=self.start_at_lowest_dose.get()
        self.batch_settings=(self.batch_criterion.get(),self.batch_lower.get(),self.batch_upper.get(),self.batch_scope.get())
        self.batch_plans=None; self.batch_apply.state(['disabled']); self.batch_tree.delete(*self.batch_tree.get_children())
        self.batch_status.set(f'Previewing {len(snapshots)} series...')
        def work():
            try: result=batch_preview(snapshots,criterion,lower,upper,folder,start,stop,lambda n:results.put(('progress',n)))
            except Exception as exc: results.put(('error',str(exc))); return
            results.put(('done',result))
        threading.Thread(target=work,daemon=True).start()
        self.batch_job=self.root.after(100,lambda:self.poll_batch(len(snapshots)))

    def poll_batch(self,total):
        self.batch_job=None
        if self.batch_win is None: return
        while True:
            try: kind,result=self.batch_results.get_nowait()
            except queue.Empty: break
            if kind=='error': self.batch_status.set(result); return
            if kind=='done':
                if result is None: return
                self.batch_plans=result
                for r in result:
                    span=r['span']; label=f'{span[0]:g}...{span[1]:g}' if span else '-'
                    self.batch_tree.insert('','end',text=r['path'].stem,values=(len(r['movies']),r['remaining'],label,f'{r["gap"]:g}' if r['gap'] is not None else '-',r['missing'],r['error'] or 'OK'))
                count=sum(len(r['movies']) for r in result); skipped=sum(bool(r['error']) for r in result)
                self.batch_status.set(f'{count} new pending tilts in {sum(bool(r["movies"]) for r in result)} series; {skipped} skipped. Inspect coverage before applying. Preview is a snapshot.')
                if count: self.batch_apply.state(['!disabled'])
                return
            self.batch_status.set(f'Previewing {result}/{total} series...')
        self.batch_job=self.root.after(100,lambda:self.poll_batch(total))

    def apply_batch(self):
        if self.batch_plans is None: return
        try:
            if self.batch_settings!=(self.batch_criterion.get(),self.batch_lower.get(),self.batch_upper.get(),self.batch_scope.get()): raise ReviewError('Criteria changed; preview again.')
            if self.batch_folder!=self.xml_folder.get(): raise ReviewError('XML folder changed; preview again.')
            planned=[r for r in self.batch_plans if not r['error'] and r['movies']]
        except Exception as exc:
            self.batch_status.set(str(exc)); self.batch_apply.state(['disabled']); return
        count=sum(len(r['movies']) for r in planned)
        if not count or not messagebox.askyesno(APP,f'Mark {count} tilts in {len(planned)} series as pending rejections? Nothing is saved yet.',parent=self.batch_win): return
        try: affected=validate_batch(self.batch_plans,self.series,self.batch_folder)
        except Exception as exc:
            self.batch_status.set(str(exc)); self.batch_apply.state(['disabled']); return
        for s,source,movies in affected:
            if s.doc is None:
                for key in ('doc','mapping','angles','from_backup','stack_sig','angle_sig','index','rejected'):
                    setattr(s,key,getattr(source,key))
            self.undo_history.append(UndoAction('pending_batch',s,reviewed=s.reviewed,movies=movies))
            s.rejected.update(movies); s.reviewed=False
        if self.review_store is not None:
            try: self.review_store.clear_many(s for s,_,_ in affected)
            except Exception as exc: messagebox.showwarning(APP,f'Pending selections applied; review marks could not be persisted: {exc}',parent=self.batch_win)
        self.close_batch()
        if self.mrc is not None: self.refresh_tilts(); self.update_info()
        else: self.refresh_series()
        self.schedule_session(); self.schedule_preload()
        self.status.set(f'Marked {count} tilts in {len(affected)} series. Undo per series; Save all pending to commit.')

    def close_batch(self):
        if self.batch_stop is not None: self.batch_stop.set(); self.batch_stop=None
        if self.batch_job is not None: self.root.after_cancel(self.batch_job); self.batch_job=None
        if self.batch_win is not None: self.batch_win.destroy(); self.batch_win=None
        self.batch_plans=None
        self.batch_results=None

    def export_dialog(self):
        if self.loaded_folders is None: self.status.set('Load a dataset first.'); return
        choice=messagebox.askyesnocancel(APP,'Export current active tilts with available QC snapshots?\nYes: tilt CSV. No: committed curation history CSV. Cancel: neither.',parent=self.root)
        if choice is None: return
        path=filedialog.asksaveasfilename(parent=self.root,defaultextension='.csv',filetypes=[('CSV','*.csv')],initialfile='curation.csv' if choice else 'curation_history.csv')
        if not path: return
        try:
            count=self.export_tilts(path) if choice else export_history(self.loaded_folders[0],path)
            self.status.set(f'Exported {count} rows to {path}')
        except Exception as exc: messagebox.showerror(APP,f'Export failed: {exc}',parent=self.root)

    def export_tilts(self,path):
        rows=[]
        for s in self.series:
            doc=Tomostar.read(s.path); digest=hashlib.sha256(doc.raw).hexdigest()
            valid=s.doc is not None and s.doc.raw==doc.raw
            if valid: s.validate()
            if s.rejected and not valid: raise ReviewError(f'{s.path.name} changed; resolve pending edits before exporting.')
            represented={r.movie for r in s.mapping} if valid else set()
            scan=self.qc_sort_rows.get(str(s.path),{}); xml=scan.get('movies',{}) if scan.get('star_hash')==digest else {}
            cached={}
            if valid:
                key=(s.stack,s.stack_sig,s.angle_sig,len(s.mapping),self.xml_folder.get(),tuple(r.movie for r in s.mapping),s.path.parent)
                result=self.qc_cache.get(key)
                if result is not None: cached={r.movie:(v,f) for r,v,f in zip(s.mapping,*result)}
            for r in doc.rows:
                state='Pending rejection' if r.movie in (s.rejected or ()) else 'Retained'
                coverage='Yes' if r.movie in represented else 'No' if valid else 'Unknown'
                metrics,flags=cached.get(r.movie,((None,)*4+tuple(xml.get(r.movie,(None,)*4))+(None,),()))
                provenance='Per-tilt QC snapshot' if r.movie in cached else 'Dataset XML snapshot' if r.movie in xml else 'Not analysed'
                rows.append((s.path.name,r.movie,r.angle,r.dose,state,coverage,s.reviewed,digest,provenance,APP,self.qc_threshold,self.dose_aware.get(),*metrics,', '.join(flags)))
        write_csv(path,('series','movie','angle_deg','dose_e_A2','state','represented_in_stack','reviewed','tomostar_sha256','qc_source','version','threshold','dose_aware',*QC_NAMES,'flags'),rows)
        return len(rows)

    def open_dataset_qc(self):
        if self.dataset_win is not None:
            self.dataset_win.lift(); return
        if not self.series:
            self.status.set('Load a dataset first.'); return
        win = self.dataset_win = tk.Toplevel(self.root)
        win.title('Dataset QC - Warp XML only'); win.geometry('970x520')
        win.protocol('WM_DELETE_WINDOW',self.close_dataset_qc)
        self.dataset_title=tk.StringVar(value='')
        ttk.Label(win,textvariable=self.dataset_title,padding=8,wraplength=900).pack(fill='x')
        toolbar=ttk.Frame(win,padding=6); toolbar.pack(fill='x')
        ttk.Button(toolbar,text='Scan / refresh',command=self.start_dataset_qc).pack(side='left')
        ttk.Button(toolbar,text='Cancel scan',command=self.cancel_dataset_qc).pack(side='left',padx=4)
        ttk.Button(toolbar,text='Open series',command=self.open_dataset_selection).pack(side='right')
        ttk.Button(toolbar,text='XML fallback...',command=self.choose_dataset_xml).pack(side='right',padx=4)
        self.dataset_tree=self.tree(win,('count','matched','ctf','motion','df','astig','flags'),('Tilts','XML','CTF Å','Motion Å/frame','Defocus µm','Astig. µm','Series flags'),(55,70,75,105,90,90,160),'Series',130)
        self.dataset_tree.bind('<Double-Button-1>',lambda e:self.open_dataset_selection())
        self.dataset_tree.tag_configure('Flagged',foreground='#b45309')
        self.dataset_rows=[]
        self.dataset_sort=('ctf',True)
        for col in ('#0','count','matched','ctf','motion','df','astig','flags'):
            self.dataset_tree.heading(col,command=lambda c=col:self.sort_dataset_qc(c))
        self.start_dataset_qc()

    def choose_dataset_xml(self):
        folder=filedialog.askdirectory(parent=self.dataset_win)
        if folder:
            self.set_xml_folder(folder); self.start_dataset_qc()

    def start_dataset_qc(self):
        self.cancel_dataset_qc()
        paths=tuple(s.path for s in self.series); folder=self.xml_folder.get()
        self.dataset_rows=[]; self.dataset_tree.delete(*self.dataset_tree.get_children())
        stop=self.dataset_stop=threading.Event(); results=self.dataset_results=queue.Queue()
        def work():
            rows=scan_dataset(paths,folder,stop,lambda n:results.put(('progress',n)))
            results.put(('done',rows))
        threading.Thread(target=work,daemon=True).start()
        self.dataset_title.set(f'Scanning 0/{len(paths)} series...')
        self.dataset_job=self.root.after(100,lambda:self.poll_dataset_qc(len(paths)))

    def poll_dataset_qc(self,total):
        self.dataset_job=None
        if self.dataset_win is None: return
        while True:
            try: kind,value=self.dataset_results.get_nowait()
            except queue.Empty: break
            if kind=='done':
                if value is not None:
                    for row,flags in zip(value,dataset_flags(value,self.qc_threshold)): row['flags']=flags
                    self.dataset_rows=value
                    self.qc_sort_rows={r['path']:r for r in value}; self.qc_sort_order=None
                    self.display_dataset_qc()
                    if self.sort_var.get() != 'Name' or self.qc_assist.get():
                        self.sort_main_qc()
                    self.dataset_title.set(f'{len(value)} series | {sum(bool(r["flags"]) for r in value)} flagged | On-disk rows only; refresh after edits. Double-click to inspect.')
                return
            self.dataset_title.set(f'Scanning {value}/{total} series...')
        self.dataset_job=self.root.after(100,lambda:self.poll_dataset_qc(total))

    def sort_dataset_qc(self,col):
        old,reverse=self.dataset_sort; self.dataset_sort=(col,not reverse if old==col else col!='#0')
        self.display_dataset_qc()

    def display_dataset_qc(self):
        col,reverse=self.dataset_sort
        def value(r):
            if col=='#0':return Path(r['path']).stem.casefold()
            if col in ('count','matched'):return r[col]
            if col=='flags':return len(r['flags'])
            return r['medians'][('ctf','motion','df','astig').index(col)]
        known=[r for r in self.dataset_rows if value(r) is not None]; missing=[r for r in self.dataset_rows if value(r) is None]
        rows=sorted(known,key=value,reverse=reverse)+missing
        self.dataset_tree.delete(*self.dataset_tree.get_children()); self.dataset_paths={}
        for i,r in enumerate(rows):
            self.dataset_paths[str(i)]=r['path']
            self.dataset_tree.insert('','end',iid=str(i),text=Path(r['path']).stem,values=(r['count'],f'{r["matched"]}/{r["count"]}',*('-' if v is None else f'{v:.3g}' for v in r['medians']),r['error'] or ', '.join(r['flags'])),tags=('Flagged',) if r['flags'] else ())

    def open_dataset_selection(self):
        selection=self.dataset_tree.selection()
        if selection:
            path=self.dataset_paths.get(selection[0])
            for i,s in enumerate(self.series):
                if str(s.path)==path:
                    self.go_series(i); self.root.lift(); return
            self.dataset_title.set('Series no longer active; refresh scan.')

    def cancel_dataset_qc(self):
        if self.dataset_stop is not None: self.dataset_stop.set()
        if self.dataset_job is not None:
            self.root.after_cancel(self.dataset_job); self.dataset_job=None
        if self.dataset_win is not None: self.dataset_title.set('Scan cancelled. Refresh to restart.')

    def close_dataset_qc(self):
        self.cancel_dataset_qc()
        if self.dataset_win is not None:
            self.dataset_win.destroy(); self.dataset_win=None

    def choose_xml(self):
        folder = filedialog.askdirectory(parent=self.qc_win, initialdir=self.xml_folder.get() or str(self.loaded_folders[0].parent if self.loaded_folders else Path.cwd()))
        if folder:
            self.set_xml_folder(folder)

    def set_xml_folder(self, folder):
        if folder!=self.xml_folder.get():
            self.qc_sort_rows.clear(); self.qc_sort_order=None
            self.qc_series_filter.set('All series')
            if self.dataset_win is not None:
                self.cancel_dataset_qc(); self.dataset_rows=[]; self.display_dataset_qc()
            self.refresh_series(); self.schedule_preload()
        self.xml_folder.set(folder)
        self.refresh_quality()
        self.schedule_session()

    def refresh_quality(self):
        self.qc_cache.clear()
        self.schedule_quality()

    def qc_active(self):
        return self.qc_win is not None or self.qc_assist.get()

    def qc_ready(self):
        return (self.mrc is not None and self.qc_target is not None and
                self.qc_target == self.quality_key() and
                len(self.qc_flags) == len(self.current.mapping))

    def qc_notice(self, message):
        self._qc_notice = 'QC failed - see status' if message.startswith('QC failed:') else message
        if self.qc_assist.get() and message.startswith('QC failed:'):
            self.status.set(message)
        if self.qc_win is not None:
            self.qc_title.set(f'{self.current.path.stem} - {message}' if self.mrc is not None else message)
        if self.qc_assist.get():
            self.update_inline_qc()

    def qc_series_matches(self, s, mode):
        row = self.qc_sort_rows.get(str(s.path))
        usable = bool(row and not row.get('error') and row.get('matched'))
        flagged = usable and bool(row.get('flags'))
        return (mode == 'All series' or
                (mode == 'Flagged series' and flagged) or
                (mode == 'Scanned, no flags' and usable and not flagged) or
                (mode == 'No usable QC' and not usable))

    def update_qc_series_note(self):
        scanned = sum(str(s.path) in self.qc_sort_rows for s in self.series)
        flagged = sum(self.qc_series_matches(s, 'Flagged series') for s in self.series) if scanned else 0
        self.qc_series_note.set(f'Dataset QC snapshot: {flagged} flagged' if scanned else
                                'Dataset QC not scanned')

    def qc_series_changed(self, event=None):
        self.filter_changed()
        self.canvas.focus_set()

    def clear_tilt_rows(self):
        # Treeview detaches filtered rows; delete them too before IDs are reused.
        ids = self._tilt_ids or self.tilt_tree.get_children()
        if ids:
            self.tilt_tree.delete(*ids)
        self._tilt_ids = ()

    def qc_candidates(self):
        if not self.qc_ready():
            return []
        reason = self.qc_tilt_filter.get().removeprefix('Flag: ') if self.qc_assist.get() else 'All tilts'
        s = self.current
        retained = s.present - s.rejected
        return [i for i, names in enumerate(self.qc_flags)
                if names and s.mapping[i].movie in retained and
                (reason not in QC_NAMES or reason in names)]

    def update_inline_qc(self):
        if not self.qc_assist.get():
            return
        if self.mrc is None or self.current is None:
            self.qc_inline_status.set('No validated tilt series')
            self.qc_inline_reason.set('')
            self.previous_flagged_button.state(['disabled'])
            self.next_flagged_button.state(['disabled'])
            return
        s = self.current
        ready = self.qc_ready()
        mode = self.qc_tilt_filter.get()
        selected_reason = mode.removeprefix('Flag: ')
        present, rejected = s.present, s.rejected
        states = ['Removed' if r.movie not in present else 'Reject' if r.movie in rejected else 'Keep'
                  for r in s.mapping]
        if ready:
            count = sum(bool(names) and state == 'Keep' for names, state in zip(self.qc_flags, states))
            self.qc_inline_status.set(f'{count} flagged / {states.count("Keep")} retained')
            names = self.qc_flags[s.index]
            reason = 'Current: ' + (', '.join(names) if names else 'no flags')
        else:
            self.qc_inline_status.set(self._qc_notice)
            reason = 'Current: QC not ready'
        def matches(i):
            if mode == 'Pending rejects': return states[i] == 'Reject'
            if mode == 'Removed': return states[i] == 'Removed'
            if not ready or mode == 'All tilts': return True
            if mode == 'Unflagged retained': return states[i] == 'Keep' and not self.qc_flags[i]
            return states[i] == 'Keep' and bool(self.qc_flags[i]) and (selected_reason not in QC_NAMES or selected_reason in self.qc_flags[i])
        matching = {i for i in range(len(states)) if matches(i)}
        visible = tuple(str(i) for i in range(len(states)) if i in matching or i == s.index)
        if visible != self.tilt_tree.get_children():
            self.tilt_tree.set_children('', *visible)
            self.tilt_tree.see(str(s.index))
        suffix = '' if mode == 'All tilts' else f' | {len(matching)} match'
        if not ready and mode not in ('All tilts', 'Pending rejects', 'Removed'):
            suffix = ' | Filter waiting for QC'
        elif s.index not in matching:
            suffix += ' (+ current)'
        self.qc_inline_reason.set(reason + suffix)
        enabled = ['!disabled'] if self.qc_candidates() else ['disabled']
        self.previous_flagged_button.state(enabled)
        self.next_flagged_button.state(enabled)

    def qc_tilt_filter_changed(self, event=None):
        self.update_inline_qc()
        self.canvas.focus_set()

    def toggle_qc_assist(self):
        if self.qc_assist.get():
            self.qc_inline.pack(fill='x', before=self.canvas)
            self.tilt_tree.configure(height=1)
            self.series_tree.configure(height=1)
            self.canvas.configure(height=1)
            self.previous_flagged_button.pack(side='left', fill='x', expand=True, padx=(0, 3))
            self.next_flagged_button.configure(text='Next flag [N]')
            self.update_qc_series_note()
            self.schedule_quality()
        else:
            self.qc_inline.pack_forget()
            self.tilt_tree.configure(height=4)
            self.series_tree.configure(height=4)
            self.canvas.configure(height=self._qc_canvas_height)
            self.previous_flagged_button.pack_forget()
            self.next_flagged_button.configure(text='Next flagged tilt [N]')
            self.next_flagged_button.state(['!disabled'])
            self.qc_tilt_filter.set('All tilts')
            self.qc_series_filter.set('All series')
            if self._tilt_ids:
                self.tilt_tree.set_children('', *self._tilt_ids)
                if self.mrc is not None:
                    self.tilt_tree.selection_set(str(self.current.index))
                    self.tilt_tree.see(str(self.current.index))
            if self.qc_win is None:
                self.close_quality()
                if self.mrc is not None:
                    self.refresh_tilts()
            self.refresh_series()
            if self.current is None and self.visible_indices():
                self.filter_changed()
            else:
                self.schedule_preload()
        self.canvas.focus_set()

    def next_flagged(self):
        self.navigate_flagged(1)

    def previous_flagged(self):
        self.navigate_flagged(-1)

    def navigate_flagged(self, delta):
        if self.mrc is None:
            return
        if not self.qc_ready():
            if self.qc_assist.get():
                self.status.set('QC not ready. Wait for analysis or use Refresh.')
            elif self.qc_win is None:
                self.open_quality()
                self.status.set('Quality analysis opened; press N again when ready.')
            else:
                self.status.set('Quality analysis not ready; press N again when complete.')
            return
        s = self.current
        candidates = self.qc_candidates()
        if not candidates:
            self.status.set('No retained tilts flagged by the selected criterion.')
            return
        if delta > 0:
            i = next((i for i in candidates if i > s.index), candidates[0])
        else:
            i = next((i for i in reversed(candidates) if i < s.index), candidates[-1])
        self.show(i)
        self.status.set('Flagged: ' + ', '.join(self.qc_flags[i]))
        if self.qc_assist.get():
            self.canvas.focus_set()

    def quality_key(self):
        s = self.current
        return (s.stack, s.stack_sig, s.angle_sig, len(s.mapping), self.xml_folder.get(), tuple(r.movie for r in s.mapping), s.path.parent) if self.mrc is not None and s is not None else None

    def cancel_quality(self):
        for name in ('qc_job', 'qc_poll'):
            job = getattr(self, name)
            if job is not None:
                self.root.after_cancel(job)
                setattr(self, name, None)
        if self.qc_worker is not None:
            self.qc_worker.request()
        self.qc_target = None
        self.qc_flags = ()
        self.plot_values = None
        if self.plot_canvas is not None:
            self.draw_quality_plot()

    def schedule_quality(self):
        if not self.qc_active():
            self.qc_flags, self.qc_target = (), None
            # Cached results can be browsed with N even after the analysis window closes.
            if self.qc_cache:
                key = self.quality_key()
                if key in self.qc_cache:
                    self.qc_target = key
                    _, self.qc_flags = self.qc_cache[key]
                    self.refresh_tilts()
            return
        self.cancel_quality()
        self._qc_notice = 'QC queued...'
        if self.mrc is not None:
            self.refresh_tilts()
        if self.qc_win is not None:
            self.qc_tree.delete(*self.qc_tree.get_children())
        key = self.quality_key()
        if key is None:
            self.qc_notice('No validated tilt series')
            return
        self.qc_target = key
        # Revalidate XML signatures in the worker, even for an in-memory result.
        self.qc_notice('QC queued...')
        self.qc_job = self.root.after(350, self.start_quality)

    def start_quality(self,cached_values=None):
        self.qc_job = None
        key = self.qc_target
        if not self.qc_active() or key is None or key != self.quality_key():
            return
        if self.qc_worker is None:
            self.qc_worker = QualityWorker()
        path, sig, _, count, folder, movies, star_dir = key
        generation = self.qc_worker.request(path, sig, count, folder, movies, tuple(self.current.angles), star_dir,
                                            tuple(r.dose for r in self.current.mapping) if self.dose_aware.get() else (), self.qc_threshold, cached_values)
        self.qc_notice(f'Analysing {count} tilts...')
        self.qc_poll = self.root.after(100, lambda: self.poll_quality(generation, key))

    def poll_quality(self, generation, key):
        self.qc_poll = None
        if not self.qc_active() or key != self.qc_target or key != self.quality_key():
            return
        try:
            result_gen, values, error = self.qc_worker.results.get_nowait()
        except queue.Empty:
            result_gen = None
        if result_gen != generation:
            self.qc_poll = self.root.after(100, lambda: self.poll_quality(generation, key))
            return
        if error:
            self.qc_notice(f'QC failed: {error}')
            return
        self.qc_cache[key] = values
        self.qc_cache.move_to_end(key)
        while len(self.qc_cache) > 16:
            self.qc_cache.popitem(last=False)
        self.display_quality(values)

    def display_quality(self, result):
        if not self.qc_active() or self.mrc is None:
            return
        s = self.current
        values, self.qc_flags = result
        if self.qc_win is None:
            self.refresh_tilts()
            return
        self.plot_values = values
        self.draw_quality_plot()
        self.qc_tree.delete(*self.qc_tree.get_children())
        for i, metrics in enumerate(values):
            formatted = tuple('-' if v is None or not math.isfinite(v) else f'{v:.4g}' for v in metrics)
            names = self.qc_flags[i]
            self.qc_tree.insert('', 'end', iid=str(i), text=str(i+1),
                                values=(f'{s.angles[i]:+.2f}', f'{s.mapping[i].dose:.2f}', *formatted, ', '.join(names)),
                                tags=('Flagged',) if names else ())
        self.sync_quality_selection()
        matched = sum(any(v is not None for v in row[4:8]) for row in values)
        self.qc_title.set(f'{s.path.stem} - {len(values)} tilts analysed, {sum(bool(f) for f in self.qc_flags)} flagged; '
                          f'Warp metrics available for {matched}/{len(values)}. Heuristic, not automatic rejection.')
        self.refresh_tilts()

    def sync_quality_selection(self):
        """Follow the main viewer without stealing keyboard focus or rerunning QC."""
        if self.qc_win is None or self.plot_values is None or not self.qc_ready():
            return
        iid = str(self.current.index)
        tree = self.qc_tree
        if not tree.exists(iid):
            return
        if tree.selection() != (iid,):
            tree.selection_set(iid)
        tree.focus(iid)
        tree.see(iid)

    def select_quality_tilt(self, event=None):
        if self.qc_win is None or self.plot_values is None or not self.qc_ready():
            return
        sel = self.qc_tree.selection()
        # Programmatic selection generates a queued TreeviewSelect event too.
        # Ignore it if the viewer is already on that slice.
        if sel and int(sel[0]) != self.current.index:
            self.show(int(sel[0]))

    def close_quality(self):
        # The detail window and inline panel share a single worker. Closing the
        # detail window must not disable explicitly enabled inline review.
        if self.qc_assist.get():
            if self.qc_win is not None:
                self.plot_canvas = None
                self.plot_values = None
                self.qc_win.destroy()
                self.qc_win = None
            return
        key, flags = self.qc_target, self.qc_flags
        self.cancel_quality()
        if key is not None and key == self.quality_key() and flags:
            self.qc_target, self.qc_flags = key, flags
        if self.qc_worker is not None:
            self.qc_worker.close()
            self.qc_worker = None
        if self.qc_win is not None:
            self.plot_canvas = None
            self.plot_values = None
            self.qc_win.destroy()
            self.qc_win = None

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
            identity = (self.current.stack, self.current.stack_sig, self.current.index)
            contrast_key = (identity, clip)
            if self.lock.get():
                fixed = self.fixed
            else:
                fixed = self.contrast_cache.get(contrast_key)
                if fixed is None:
                    fixed = limits(arr, clip); self.contrast_cache[contrast_key] = fixed
                    if len(self.contrast_cache)>512: self.contrast_cache.popitem(last=False)
                else: self.contrast_cache.move_to_end(contrast_key)
            key = (identity, x,y,vw,vh,dw,dh,clip,self.invert.get(),fixed)
            pgm = self.render_cache.get(key)
            if pgm is None:
                pgm = pixels(arr[y:y + vh, x:x + vw], dw, dh, clip, self.invert.get(), fixed)
                if len(pgm)<=32*1024**2:
                    self.render_cache[key]=pgm; self.render_bytes+=len(pgm)
                    while self.render_bytes>32*1024**2 or len(self.render_cache)>128:
                        self.render_bytes-=len(self.render_cache.popitem(last=False)[1])
            else: self.render_cache.move_to_end(key)
            photo = tk.PhotoImage(data=pgm, format='PPM')
            if self.canvas.find_withtag('tilt-image'):
                self.canvas.itemconfigure('tilt-image', image=photo)
                self.canvas.coords('tilt-image',(cw+5)/2,(ch+5)/2)
            else:
                self.canvas.delete('all')
                self.canvas.create_image((cw + 5) / 2, (ch + 5) / 2, image=photo,tags=('tilt-image',))
            self.photo = photo
            self._displayed_tilt = (id(self.current), self.current.index)
            self.update_rejection_outline()
            self.canvas.delete('zoom-label')
            self.canvas.create_text(10, 10, text=f'{self.zoom:.2f}x fit', fill='#ffffff', anchor='nw', tags=('zoom-label',))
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
        win.title('Montage - ' + self.current.path.stem)
        win.geometry('920x650')
        win.protocol('WM_DELETE_WINDOW', self.close_montage)
        ttk.Label(win, text='Click to inspect | Right-click to toggle rejection | Red = pending, grey = already removed', padding=8).pack(anchor='w')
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
                h,w = self.mrc.data.shape[-2:]
                scale = min(138 / w, 102 / h)
                dw,dh = max(1,round(w*scale)),max(1,round(h*scale))
                fixed = self.fixed if self.lock.get() else None
                cache = DiskCache()
                key = cache.key('thumbnail',(str(s.stack),s.stack_sig,i,dw,dh,self.clip.get(),self.invert.get(),fixed))
                pgm = cache.get(key)
                header = f'P5\n{dw} {dh}\n255\n'.encode()
                if pgm is None or not pgm.startswith(header) or len(pgm)!=len(header)+dw*dh:
                    pgm = pixels(self.frame(i),dw,dh,self.clip.get(),self.invert.get(),fixed)
                    cache.put(key,pgm)
                photo = tk.PhotoImage(data=pgm, format='PPM')
                cell = tk.Frame(grid, bg='#31404b', padx=3, pady=3)
                cell.grid(row=i // 6, column=i % 6, padx=4, pady=4)
                label = tk.Label(cell, image=photo, bg='#14171c', width=138, height=102)
                label.image = photo
                label.pack()
                caption = tk.Label(cell, fg='white', bg='#31404b', font=self.root._curator_fonts['caption'])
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
            caption.configure(bg=color, text=self.ui(f'{i + 1:02d}   {self.current.angles[i]:+.2f}°   {state}'))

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
                self.undo_history = [a for a in self.undo_history if not (a.kind in ('pending', 'pending_batch') and a.series is s)]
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
            self.flush_session()
        self.status.set(f'Saved {len(done)} file(s), removed {count} tilt(s). Backups: {BACKUPS}/. Use fresh Warp tilt-series metadata before processing.')
        return True

    def save_next(self):
        if self.current and self.mrc is not None:
            try:
                self.current.validate()
            except Exception as exc:
                messagebox.showerror(APP, str(exc), parent=self.root)
                return
            if self.save(False):
                self.set_reviewed(self.current, True)
                self.refresh_series()
                self.schedule_session()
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
        self.cancel_search()
        self.close_dataset_qc()
        self.close_batch()
        self.flush_session()
        if self.session_writer is not None:
            self.session_writer.close()
        self.close_fft()
        self.qc_assist.set(False)
        self.close_quality()
        if self.qc_worker is not None:
            self.qc_worker.close()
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
            pending = [(s, set(s.rejected)) for s in self.dirty()]
            for s, _ in pending:
                s.rejected.clear()
            if self.session_file is not None and not self.flush_session():
                for s, movies in pending:
                    s.rejected = movies
                messagebox.showerror(APP, 'Could not clear the recovery journal. Pending selections retained; save or retry before exiting.', parent=self.root)
                return
            self.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tomostar', default='', help='Folder containing .tomostar files')
    parser.add_argument('--tiltstack', default='', help='Warp ts_stack output folder')
    parser.add_argument('--classic', action='store_true', help='Use the original native Tk appearance')
    parser.add_argument('--no-restore', action='store_true', help='Do not reopen last-used folders automatically')
    parser.add_argument('--ascii', action='store_true', help='Use ASCII scientific labels and units')
    parser.add_argument('--diagnostics', action='store_true', help='Print locale, Tk and font information and exit')
    args = parser.parse_args()
    if args.diagnostics:
        diagnostics()
        return
    root = tk.Tk()
    App(root, args.tomostar, args.tiltstack, classic=args.classic, restore_last=not args.no_restore, ascii_mode=args.ascii)
    root.mainloop()


if __name__ == '__main__':
    main()
