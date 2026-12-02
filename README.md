# Warp Tilt Curator v1.3

A small desktop GUI for visually inspecting motion-corrected WarpTools `ts_stack` images and physically removing the corresponding rows from existing `.tomostar` files. No GPU, web server, Qt, matplotlib or STAR parsing dependency is required. The only pip dependencies are NumPy and mrcfile; Tkinter is the GUI (part of Python's standard library, although some Linux distributions package it separately).

## New in v1.3

### Persistent review status

- Tick **Reviewed** beneath the tilt-series list to mark the displayed series complete without changing its tomoSTAR. Untick to reopen for review. **Save current + next** marks the series reviewed even when there are no rejected tilts; saving pending rejections also marks that series reviewed (as in the previous version). Opening/browsing alone does not mark a series reviewed.
- The list shows Reviewed, Unreviewed, pending-rejection counts, or Blocked. The top counter tracks reviewed active series. Marking reviewed is disabled for a blocked series and requires saving or clearing pending rejections first. Rejecting a tilt resets the review mark. Undoing a saved edit or manually restoring a backup marks the series unreviewed so you can review it again.
- Marks persist in a dataset-local `.warp_tilt_curator_reviews.json` in the selected tomoSTAR folder, written atomically. No Warp metadata is altered by a review mark. Each mark is tied to the SHA-256 of the tomoSTAR and rawtlt plus the resolved stack path, size, mtime and inode (the stack itself is not hashed). Changes detected on reload or reopening invalidate the mark; moving a dataset to a new path or regenerating a stack may therefore require review again. If the sidecar cannot be read or written, review marks can be session-only. Keep the sidecar with the dataset; use only one curator process at a time.

### Undo deletion (Ctrl+Z)

- Before saving: undo the most recent pending tilt rejection, including in another series. This returns you to the affected series and slice.
- After saving: undo restores the entire previous tomoSTAR version for the last successfully saved file, not just one tilt. A batch save can be undone one file at a time, in reverse save order. Undo is itself backed up; the original backups are retained. The restored series is unreviewed.
- After deleting a whole series: undo restores its archived tomoSTAR to its original name, selects it, and recovers pending selections if any were present before deletion. This also works when no active series remain. Right-click confirmation bypass is unchanged.
- The **Undo deletion (Ctrl+Z)** button works like the keyboard shortcut. Repeated undo steps go backwards through deletion/save history. Keeping a pending tilt or clearing pending rejects removes the relevant pending undo entries; manually restoring a file clears its undo history. Undo refuses to overwrite an externally modified or already-existing file. The undo history is session-local and resets on reloading folders or restarting. Existing Restore backup / Restore deleted series controls remain available across sessions. Whole-series undo uses the same hard-link-based restoration as manual restore (see below).

### Background preloading

**Preload next series** is enabled by default; untick it if you are working on particularly slow/shared storage or a memory-constrained workstation. One background thread reads the next series in list order (starting at its previously selected slice, otherwise the first slice). It caches original full-resolution image arrays, up to 128 MiB per series; larger stacks are partially cached. The current series may hold another 128 MiB of cached images, so the two caches can use up to 256 MiB in total, plus temporary buffers, normal rendering memory and operating-system file caching. Uncached slices are read by memory mapping as before. A single slice exceeding the budget is not cached. Switching series cancels obsolete preload work between slices; already completed cached slices can be used immediately. The normal loader still validates tomoSTAR/rawtlt correspondence and stack signatures before displaying images. The worker never writes metadata or calls Tk. Preload errors fall back to normal loading. Actual speedup depends on stack size, storage bandwidth and how long you spend on each series.

## Installation and launch

Python 3.10+ with Tk is required. From the extracted folder:

```bash
python -m pip install -r requirements.txt
python warp_tilt_curator.py
```

In an existing environment that already has NumPy, mrcfile and Tkinter, simply run the script. Check Tkinter with `python -m tkinter` (a small test window should appear). If absent on Linux, install the distribution's `python3-tk` / `python3-tkinter` package or use a Conda environment without requiring administrator access:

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
- Pending changes remain in memory when switching series. Clear pending rejects undoes all unsaved exclusions for the current series. No files are changed until you confirm Save current, Save current + next, or Save all pending. Ctrl+S saves current; Ctrl+Shift+S saves all pending. The app prevents removal of all rows, but makes no automatic decision about how many tilts are scientifically sufficient.

## Delete a whole tilt series

Right-click a row in the **left-hand tilt series list**, then confirm deletion. The selected `.tomostar` is atomically moved to `tomostar_backups/<series>.tomostar/<timestamp>_<unique>.deleted`. It immediately disappears from the active list and the next series opens if you deleted the currently displayed series. No stack, angle, movie, Warp XML or alignment file is deleted. This operation is immediate (no additional Save required); unsaved tilt selections for that series are discarded, while other series' pending selections are retained. Even a series with missing or invalid stack metadata can be removed this way.

**Skip confirmation:** Tick **Skip deletion confirmation** beneath the tilt-series list to archive series immediately with a right-click, without a confirmation dialog. Backups and error checks remain active. Untick to restore the prompt. The setting starts unchecked each time the app launches and applies to all loaded datasets during that session. Unsaved tilt selections on a deleted series are not saved to disk; immediate session undo can recover them.

To recover a deleted series from an archive, click **Restore deleted series…**, open the relevant series subfolder, and select the `.deleted` archive. The original filename is restored, the archived copy remains available, and existing active files are never overwritten. The restore button also works if all series have been deleted, including after reloading the folders. Restoration uses atomic hard-link publication of an independent temporary copy, which requires a filesystem supporting hard links (e.g. most Linux filesystems and NTFS). If unsupported, manually copy the archived file back to its original name while the app and Warp are closed. Use fresh Warp tilt-series metadata before continuing processing, as described below.

## What saving changes

The app checks that the MRC slice count equals the number of `.rawtlt` angles, and matches those angles to the tomoSTAR rows in their original order (tolerance 0.006 degrees, allowing Warp's two-decimal rounding). `ts_stack` may include only a subset of tomoSTAR rows because of `UseTilt`. The mapping must be a unique order-preserving subsequence. Unrepresented rows are left untouched. If an angle convention, pretilt, alignment or stale XML causes a mismatch, the app refuses to edit; it does not guess sign, offset, or a nearest angle.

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

The core unit tests use synthetic MRC stacks with Warp-format metadata. Run `python -m unittest -v test_curator`. Tests cover whole-series deletion and restoration, refusal to overwrite active files, detection of external edits before deletion, row deletion, exact backups, backup-based reopening, partial stacks, ambiguous/mismatched mappings, concurrent metadata edits, rejecting all rows, unsupported STAR syntax and image conversion. The v1.3 tests additionally cover persistent review marks, invalidation, bounded full-resolution caching and stale-cache rejection. Run `python -m unittest -v test_curator test_gui` with a graphical display (or `xvfb-run -a python -m unittest -v test_curator test_gui` on Linux). GUI integration tests cover the review checkbox, Ctrl+Z before and after saving, right-click deletion and recovery of the last series, external-edit protection and use of cached images. Previous montage functionality is retained. This release has not been tested with your actual Warp data or on Windows/macOS. Try a copied project first. The parser intentionally supports the normal single-loop, one-tilt-per-line Warp tomoSTAR format, not arbitrary multi-loop or multiline STAR dialects. This is a manual rejection tool, not an automatic tilt quality classifier.
