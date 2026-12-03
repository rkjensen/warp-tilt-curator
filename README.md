# Warp Tilt Curator v1.6.3

A small desktop GUI for visually inspecting motion-corrected WarpTools `ts_stack` images and physically removing the corresponding rows from existing `.tomostar` files. No GPU, web server, Qt, matplotlib or STAR parsing dependency is required. The only pip dependencies are NumPy and mrcfile; Tkinter is the GUI (part of Python's standard library, although some Linux distributions package it separately).

## New in v1.6.3

- A 4-pixel red outline follows the displayed image in the main tilt viewer when the tilt is rejected or has already been removed from the tomoSTAR. It updates immediately on Keep/Reject and follows zoom and window resizing. The image data are unchanged; the outline is a separate native Tk canvas item.

## New in v1.6.2

- Minor visual polish: softer neutral palette, highlighted review actions, tinted Keep/Reject buttons, clearer button grouping and an easier-to-read QC toolbar. Existing controls, keyboard bindings, analysis, caching, rendering and data handling are unchanged. No new dependencies. `--classic` remains available for native Tk styling.

## New in v1.6.1

- **Automatic XML discovery:** Open **Quality…** without selecting a folder. Each `_wrpMovieName` path is resolved relative to its original tomoSTAR directory (absolute paths are also accepted), and only the final suffix is replaced by `.xml`. For example, `../warp_frameseries/TS_00032_40.mrc` maps to `../warp_frameseries/TS_00032_40.xml`. Full paths distinguish movies with the same basename in different directories. Browse selects an optional fallback directory for missing paths, using only unambiguous same-series movie stems; an existing but malformed XML is not replaced by a fallback. Clear fallback returns to automatic-only discovery. All XML access remains read-only in the optional background QC worker. Use Refresh after reprocessing.

## New in v1.6.0

- **Warp frame-series XML integration:** Open **Quality…**. Since v1.6.1 the XML is located from the validated movie path automatically; **Browse…** provides an optional fallback directory. It supports the standard Warp `Movie` format: `CTFResolutionEstimate` (Å), `MeanFrameMovement` (Å/frame, Warp's own summary, not total drift), `CTF/Param` with `Name="Defocus"` (µm), and `Name="DefocusDelta"` (absolute magnitude in µm). CTF and motion fields require the corresponding `OptionsCTF` or `OptionsMovement` element. Missing, invalid, unprocessed or ambiguous same-series movie stems display `—`; no XML is modified. Use the correct frame-series processing directory and ensure movie basenames are unique across the dataset. The application cannot establish the provenance of an independently substituted same-name XML file. The directory preference is stored in the dataset session. XML values are snapshots cached with the analysis; use **Refresh** after reprocessing movies or changing XML files. This integration is per-movie (not tilt-series alignment XML or `ts_ctf` results). The schema follows [Warp Movie metadata serialization](https://github.com/warpem/warp/blob/main/WarpLib/Movie/Movie.cs) and [CTF parameter definitions](https://github.com/warpem/warp/blob/main/WarpLib/CTF.cs).
- **Automatic outlier flags:** Image and available Warp metrics are analyzed together in the existing cancellable background QC worker. For each metric, at least eight finite measurements are required. The algorithm fits a robust local linear trend from up to ten nearest angular peers (excluding the target), using the median pairwise slope and median residual scale (1.4826 × MAD, with a 5% local magnitude floor). A residual greater than 3.5 robust scale units is flagged in the adverse direction: high CTF fit resolution, motion, astigmatism or anisotropy; low HF fraction; either direction for median, MAD and defocus. These are exploratory heuristics, not probabilities, validated resolution metrics, or universal quality cutoffs. The model accounts for tilt angle locally but does not explicitly correct for cumulative dose, sample thickness, defocus-dependent spectral power or image normalization. A smooth angle trend need not be flagged; abrupt trends and multiple outliers may still be missed or overflagged. It considers the represented stack tilts (including already removed ones) as peers. No rejection, review mark, or file edit is made automatically. QC rows show specific reasons; retained flagged rows in the main list are marked `Keep !`. The main rejection state remains authoritative.
- **N / Next flagged tilt:** Jump to the next retained flagged slice in stack order, wrapping around at the end; pending and already removed tilts are skipped. If the current series has not been analyzed, N opens Quality; press again when ready. Completed results remain usable after closing Quality and can be revisited from the bounded cache. No new analysis runs with the Quality window closed. **Refresh** clears the cache and recomputes the displayed series. Cached entries are cleared on folder reload.
- **Search:** Ctrl+F focuses the series-name search, which performs a case-insensitive substring match in conjunction with the review filter. Changes are debounced by 200 ms; Enter applies immediately and returns focus to the viewer. Escape or Clear removes the search. Enter/Backspace and preloading follow the visible results. An explicit undo or restore can clear search/filter restrictions to reveal the affected series. Search is not persisted across sessions. **Home** jumps to the non-rejected retained slice closest to 0° without changing the Start near 0° preference. **Backspace** goes to the previous visible series. Existing keyboard shortcuts and all curation/backup safeguards remain unchanged.

### v1.6 verification

Run `xvfb-run -a python -m unittest -v test_curator test_gui test_workflow test_qc` (Linux with Xvfb) or `python -m unittest -v test_curator test_gui test_workflow test_qc` in a graphical session. All 37 tests passed under Linux/Xvfb, including the 32 existing tests and five additional tests for XML format and missing fields, movie order and duplicate stems, smooth angular trends and injected outliers, QC navigation and unchanged TomoSTAR files, and search/keyboard/undo interactions. In a repeat local warm-cache benchmark with 356 entries sharing a synthetic 21 × 1024 × 1024 stack, preloading/analysis disabled and session writes suspended equally in both versions, median render+switch times (median of three alternating trials) were 26.99 ms/34.70 ms for v1.5.1 and 26.77 ms/32.42 ms for v1.6.0 (tilt/series respectively). An earlier run before the empty-search optimization measured 24.88/32.76 ms and 26.59/35.59 ms. These measurements show run-to-run variation; no remote or real-data performance guarantee is implied. QC is optional, uses the existing worker, and has no additional image/metadata I/O during normal review with QC closed. No new packages are required. Actual Warp XML from user datasets and Windows/macOS have not been tested.

## New in v1.5.1

- **Start near 0°** is now an optional checkbox below the tilt-series list, off by default. When unchecked, new series open at the first stack slice. When checked, they open at the retained slice closest to zero. Toggling the option does not change the currently displayed slice or a previously visited series' remembered slice. Preloading follows the setting. The selection is saved in the dataset session journal; older journals without this setting default to off.

## New in v1.5.0

- **Shift+Enter / Review + next:** validate the current series, save any pending rejections (with the normal save confirmation and backup), mark it reviewed and advance to the next visible series. With no pending rejections, no confirmation or tomoSTAR edit is needed. Enter alone advances without saving or marking reviewed. Blocked series cannot be marked reviewed; use Enter to advance past them.
- **Optional start near zero:** newly opened series start at the first slice unless the Start near 0° checkbox is enabled. Previously visited series remember their selected slice within the session; the last selected series/slice can be restored across sessions. The preloader starts at the remembered slice or the configured initial slice for a new stack.
- **Review status filter:** All, Unreviewed (including pending), Reviewed, Pending, Blocked. Previous/Next, Enter and preloading follow the visible list. Blocked means a problem already detected during discovery or opening; the filter does not proactively open every stack. Undo/restore can reveal a hidden series by returning the filter to All.
- **Angular coverage:** a compact, metadata-only strip shows retained (green), pending rejection (red) and already removed (grey) stack angles, the retained range and largest internal angular gap. Unrepresented tomoSTAR rows are reported separately and are not counted as inspected stack tilts. No automatic coverage threshold is enforced.
- **Angular cutoff:** enter an inclusive lower and upper angle in degrees (e.g. `-50, 45`). The current series' represented, still-present stack tilts outside that interval are marked pending. It is not a dataset-wide deletion; existing pending selections are retained. The whole batch is one Ctrl+Z operation until saved. The normal no-empty-file and external-change checks remain active.
- **Fourier power spectrum:** press F or FFT to toggle a separate live window. Log power is calculated from a mean-subtracted Hann-windowed central square crop (up to 512 × 512 native stack pixels). It follows the selected tilt and is only computed while the window is open. This is not a full-image FFT, a fitted CTF or a calibrated resolution estimate; spatially localized features outside the crop can be missed.
- **Quality…:** opens an optional table that automatically analyzes the displayed series in one cancellable background worker. Clicking a row selects that tilt. It reports sampled median intensity, median absolute deviation (MAD), the fraction of band-limited spectral power at high frequencies (0.25–0.45 cycles/pixel divided by power at 0.05–0.45 cycles/pixel), and second angular moment (anisotropy, 0 to 1, over 0.15–0.45 cycles/pixel). FFT metrics use a central crop up to 256 × 256 native pixels. These are descriptive metrics, not CTF resolution or a calibrated quality score. Angle, thickness, accumulated dose, processing normalization and specimen content confound them. No automatic rejection or universal thresholds are applied. Analysis is off when the window is closed; results are cached in memory for up to 16 stack versions, and obsolete work is cancelled between slices. A closed analysis window creates no analysis workload. On slow shared storage, leave it closed during rapid manual screening.

### Persistent session and crash recovery

By default, launching without command-line folders reopens the last-used valid folders (stored in `~/.warp_tilt_curator_last.json`). Use `--no-restore` to disable this automatic reopening; explicit `--tomostar` and `--tiltstack` still work. `--classic` retains native classic Tk styling instead of the modern theme.

The dataset-local `.warp_tilt_curator_session_<stack-folder-hash>.json` stores the current series/slice, filter, clipping, invert, preload and start-near-zero preferences, plus unsaved movie rejections across the dataset. Pending changes are journaled without modifying tomoSTAR files. Writes are coalesced after 250 ms, serialized by a small background worker, and atomically replaced. An unexpected process crash may lose changes made since the last completed journal write; this is not a substitute for saving. Save, normal exit and folder switching flush the journal. Reloading/switching folders with pending changes offers to preserve them in the journal. The window X offers Save, Discard or Cancel; deliberate discard clears pending selections from the journal. Skip-deletion-confirmation intentionally never persists.

Recovery requires an unchanged tomoSTAR SHA-256, resolved stack path, stack size/mtime/inode and rawtlt size/mtime/inode. A changed or missing file, or invalid mapping, is never auto-edited: stale selections are retained under `stale` in the journal with a reason and a warning. A malformed journal is left untouched. Recovery restores pending selections, not the exact chronological undo history; previously committed edits remain recoverable from the existing backup archives. The journal and review-state sidecars are dataset data, not input to WarpTools. Keep them private and use only one curator process per dataset.

### Performance and verification

The existing memory-mapped renderer and 128 MiB next-series cache are retained. The filter avoids redundant tree widget updates; coverage uses only existing metadata; automatic image analysis is optional, bounded and cancellable. The recovery writer performs journal I/O off the Tk thread, with synchronous flushing only on explicit save/exit/reload. No new third-party dependencies.

Tested under Linux/Xvfb with Python 3.13 and synthetic MRC stacks. In three alternating trials with 356 entries and 21 1024×1024 float32 slices per stack (shared cached synthetic data), preloading and analysis windows closed, median render+switch times were about 26.3 ms per tilt and 31.8 ms per series for v1.4, and 26.2 ms and 32.9 ms for v1.5. These are local, warm-cache benchmarks, not a guarantee of network-storage performance. Run `python -m unittest -v test_curator test_workflow` for non-display tests (GUI tests skip without a display); run `xvfb-run -a python -m unittest -v test_curator test_gui test_workflow` on headless Linux for all 32 tests, including a real subprocess crash recovery test.

## Existing functionality (introduced in v1.3 and later)

### Persistent review status

- Tick **Reviewed** beneath the tilt-series list to mark the displayed series complete without changing its tomoSTAR. Untick to reopen for review. **Review + next (Shift+Enter)** marks the series reviewed even when there are no rejected tilts; saving pending rejections also marks that series reviewed (as in the previous version). Opening/browsing alone does not mark a series reviewed.
- The list shows Reviewed, Unreviewed, pending-rejection counts, or Blocked. The top counter tracks reviewed active series. Marking reviewed is disabled for a blocked series and requires saving or clearing pending rejections first. Rejecting a tilt resets the review mark. Undoing a saved edit or manually restoring a backup marks the series unreviewed so you can review it again.
- Marks persist in a dataset-local `.warp_tilt_curator_reviews.json` in the selected tomoSTAR folder, written atomically. No Warp metadata is altered by a review mark. Each mark is tied to the SHA-256 of the tomoSTAR and rawtlt plus the resolved stack path, size, mtime and inode (the stack itself is not hashed). Changes detected on reload or reopening invalidate the mark; moving a dataset to a new path or regenerating a stack may therefore require review again. If the sidecar cannot be read or written, review marks can be session-only. Keep the sidecar with the dataset; use only one curator process at a time.

### Undo deletion (Ctrl+Z)

- Before saving: undo the most recent pending tilt rejection, including in another series. This returns you to the affected series and slice.
- After saving: undo restores the entire previous tomoSTAR version for the last successfully saved file, not just one tilt. A batch save can be undone one file at a time, in reverse save order. Undo is itself backed up; the original backups are retained. The restored series is unreviewed.
- After deleting a whole series: undo restores its archived tomoSTAR to its original name, selects it, and recovers pending selections if any were present before deletion. This also works when no active series remain. Right-click confirmation bypass is unchanged.
- The **Undo deletion (Ctrl+Z)** button works like the keyboard shortcut. Repeated undo steps go backwards through deletion/save history. Keeping a pending tilt or clearing pending rejects removes the relevant pending undo entries; manually restoring a file clears its undo history. Undo refuses to overwrite an externally modified or already-existing file. The chronological undo history is session-local and resets on reloading folders or restarting; recovered pending selections can be undone individually. Existing Restore backup / Restore deleted series controls remain available across sessions. Whole-series undo uses the same hard-link-based restoration as manual restore (see below).

### Background preloading

**Preload next series** is enabled by default; untick it if you are working on particularly slow/shared storage or a memory-constrained workstation. One background thread reads the next series in list order (starting at its previously selected slice, otherwise the first slice, or the nearest-zero slice if Start near 0° is enabled). It caches original full-resolution image arrays, up to 128 MiB per series; larger stacks are partially cached. The current series may hold another 128 MiB of cached images, so the two caches can use up to 256 MiB in total, plus temporary buffers, normal rendering memory and operating-system file caching. Uncached slices are read by memory mapping as before. A single slice exceeding the budget is not cached. Switching series cancels obsolete preload work between slices; already completed cached slices can be used immediately. The normal loader still validates tomoSTAR/rawtlt correspondence and stack signatures before displaying images. The worker never writes metadata or calls Tk. Preload errors fall back to normal loading. Actual speedup depends on stack size, storage bandwidth and how long you spend on each series.

## Installation and launch

First git clone the repository:

```bash
git clone https://github.com/rkjensen/warp-tilt-curator.git
cd warp-tilt-curator
```

### Pip

Python 3.10+ with Tk is required. From the extracted folder:
With pip install as below

```bash
python -m pip install -r requirements.txt
python warp_tilt_curator.py
```

In an existing environment that already has NumPy, mrcfile and Tkinter, simply run the script. Check Tkinter with `python -m tkinter` (a small test window should appear). If absent on Linux, install the distribution's `python3-tk` / `python3-tkinter` package or use a Conda environment without requiring administrator access:


### Conda
With conda install as below:
```bash
conda create -n warp-curator python=3.12 numpy mrcfile tk -c conda-forge
conda activate warp-curator
python warp_tilt_curator.py
```

On an HPC cluster, use a graphical session or X11 forwarding (if available); alternatively run locally against an accessible project folder. Use a single editor at a time; stop WarpTools jobs touching these inputs before review or saving.

## Inputs

Select the two folders using Browse, then Load / reload folders. You can also launch directly with:

```bash
python warp_tilt_curator.py --tomostar /path/to/tomostar --tiltstack /path/to/warp_tiltseries/tiltstack
```

Expected layout:

```text
project/
  tomostar/
    TS_001.tomostar
    TS_002.tomostar
  warp_tiltseries/
    tiltstack/
      TS_001/
        TS_001.st
        TS_001.rawtlt
      TS_002/
        TS_002.st
        TS_002.rawtlt
```

Flat stack folders are supported too. `.mrc` and `.mrcs` are accepted in addition to `.st` if the stem matches the `.tomostar` exactly and the same folder contains a matching `.rawtlt`. Stack discovery is recursive; tomoSTAR discovery is in the selected folder only. Multiple matching stack/angle pairs, missing angles, invalid metadata and mismatched or ambiguous tilt mappings are blocked rather than guessed. Use the original **unaligned** output of `ts_stack`, not a subsequently reordered or filtered stack. The stack should correspond to the same tomoSTAR movie identities; an angle list alone cannot prove movie identity if files were independently replaced or reordered at the same angles.

## Review

- Select a tilt series on the left. The right-hand list shows slice index, angle, pending state, and cumulative dose. The centre shows the image and original movie path.
- Left/right arrows: previous/next slice. Space: toggle pending rejection. D: reject and advance. K: keep and advance. You can also use the buttons and tilt list.
- Mouse wheel: zoom. Drag: pan. Fit or double-click the image: reset zoom. Clip % changes symmetric contrast clipping; Invert reverses grayscale. Lock range holds the intensity limits from the current tilt across other tilts (useful when comparing brightness).
- Montage opens a scrollable thumbnail grid. Click a thumbnail to show that slice in the main window; right-click to toggle rejection. Reopen after changing contrast to refresh the previews.
- Pending changes remain in memory when switching series and are journaled in the background. Clear pending rejects undoes all unsaved exclusions for the current series. No tomoSTAR files are changed until you confirm Save current, Review + next, or Save all pending, or explicitly click Save & Exit. Ctrl+S saves current; Ctrl+Shift+S saves all pending. The app prevents removal of all rows, but makes no automatic decision about how many tilts are scientifically sufficient.

## Delete a whole tilt series

Right-click a row in the **left-hand tilt series list**, then confirm deletion. The selected `.tomostar` is atomically moved to `tomostar_backups/<series>.tomostar/<timestamp>_<unique>.deleted`. It immediately disappears from the active list and the next series opens if you deleted the currently displayed series. No stack, angle, movie, Warp XML or alignment file is deleted. This operation is immediate (no additional Save required); unsaved tilt selections for that series are discarded, while other series' pending selections are retained. Even a series with missing or invalid stack metadata can be removed this way.

**Skip confirmation:** Tick **Skip deletion confirmation** beneath the tilt-series list to archive series immediately with a right-click, without a confirmation dialog. Backups and error checks remain active. Untick to restore the prompt. The setting starts unchecked each time the app launches and applies to all loaded datasets during that session. Unsaved tilt selections on a deleted series are not saved to disk; immediate session undo can recover them.

To recover a deleted series from an archive, click **Restore deleted series…**, open the relevant series subfolder, and select the `.deleted` archive. The original filename is restored, the archived copy remains available, and existing active files are never overwritten. The restore button also works if all series have been deleted, including after reloading the folders. Restoration uses atomic hard-link publication of an independent temporary copy, which requires a filesystem supporting hard links (e.g. most Linux filesystems and NTFS). If unsupported, manually copy the archived file back to its original name while the app and Warp are closed. Use fresh Warp tilt-series metadata before continuing processing, as described below.

## What saving changes

The app checks that the MRC slice count equals the number of `.rawtlt` angles, and matches those angles to unique tomoSTAR rows independently of row order (absolute tolerance 0.02 degrees plus floating-point allowance). `ts_stack` may include only a subset of tomoSTAR rows because of `UseTilt`. Each stack slice must have exactly one matching row, and no row may be reused. Unrepresented rows are left untouched. If an angle convention, pretilt, alignment or stale XML causes a mismatch, the app refuses to edit; it does not guess sign, offset, or a nearest angle.

For every edited tomoSTAR, a byte-for-byte backup is written first, then the original path is atomically replaced. Example:

```text
tomostar/
  TS_001.tomostar                 # now contains only retained rows
  tomostar_backups/
    TS_001.tomostar/
      20261202_120500_123456_abcd.bak
```

Backups are unique and never overwritten. All retained rows, movie paths, column order, accumulated doses, comments and original line endings are preserved. **Accumulated dose is not recalculated**, because rejected exposures still irradiated the sample. The app does not rewrite the stack, rawtlt, movies, Warp XML or alignments. It checks for external modifications before saving; do not run concurrent writers. Each file in a batch is saved separately; if an I/O failure occurs the batch stops and previous successful edits remain backed up.

After saving, the old stack can still be inspected: removed slices are grey and read-only. When reopening the app, its own backups can be used to recover the mapping if the stack still has deleted slices, provided the current rows are an unchanged subset of a matching backup and the mapping is unambiguous. To restore a previously saved version, select the series and click Restore backup. The current file is backed up before restoration too. You may instead manually copy the desired `.bak` back over the `.tomostar` (with Warp and the curator closed).

## Important: downstream WarpTools processing

Warp can load angles, movie names and `UseTilt` from existing per-series XML files. Editing a tomoSTAR alone does **not** reliably invalidate those cached values. The safest approach is to create fresh tilt-series processing metadata after curation: use a new tilt-series processing directory/settings pointing to the edited tomoSTAR folder and the original frame-series inputs, keeping the previous processing directory as a backup. Alternatively back up/move the affected tilt-series XMLs and regenerate relevant tilt-series outputs if you know your Warp version/workflow. Do not remove the frame-series XMLs. Do not rerun `ts_import` into the edited tomoSTAR folder unless you intend to overwrite the manual selections.

Regenerate `ts_stack` (or use your usual WarpTools alignment wrapper), rerun tilt-series alignment and any tilt-series CTF/reconstruction steps that depend on the old tilt count. Verify the fresh stack and angles match the retained rows before using them. Do not mix pre-curation `.xf`, `.tlt` or XML data with the new tilt list. Existing frame-series motion correction/CTF can be reused.

Warp references:
- https://warpem.github.io/warp/reference/warptools/custom_tilt_series_alignments/
- https://github.com/warpem/warp/blob/main/WarpLib/TiltSeries/TiltSeries.StackTilts.cs
- https://github.com/warpem/warp/blob/main/WarpLib/TiltSeries/TiltSeries.cs

## Testing and limitations

The core unit tests use synthetic MRC stacks with Warp-format metadata; see the v1.5 verification section for the current full suite. Run `python -m unittest -v test_curator`. Tests cover whole-series deletion and restoration, refusal to overwrite active files, detection of external edits before deletion, row deletion, exact backups, backup-based reopening, partial stacks, ambiguous/mismatched mappings, concurrent metadata edits, rejecting all rows, unsupported STAR syntax and image conversion. The v1.3 tests additionally cover persistent review marks, invalidation, bounded full-resolution caching and stale-cache rejection. Run `python -m unittest -v test_curator test_gui` with a graphical display (or `xvfb-run -a python -m unittest -v test_curator test_gui` on Linux). GUI integration tests cover the review checkbox, Ctrl+Z before and after saving, right-click deletion and recovery of the last series, external-edit protection and use of cached images. Previous montage functionality is retained. This release has not been tested with your actual Warp data or on Windows/macOS. Try a copied project first. The parser intentionally supports the normal single-loop, one-tilt-per-line Warp tomoSTAR format, not arbitrary multi-loop or multiline STAR dialects. This is a manual rejection tool, not an automatic tilt quality classifier.
