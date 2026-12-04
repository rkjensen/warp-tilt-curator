# Warp Tilt Curator

**A lightweight desktop app for reviewing cryo-ET tilt series before alignment and reconstruction in WarpTools.**

Open the original `ts_stack` output, step through the tilts, and mark bad images for exclusion. The curator backs up each edited `.tomostar` and removes only the rows you approve. It does not modify the images or Warp XML.

[Quick start](#quick-start) · [Review](#review-a-series) · [Backups](#saving-and-recovery) · [Back to WarpTools](#continue-in-warptools)

![Warp Tilt Curator with a tilt series selected and a red outline around a pending rejection](docs/warp-tilt-curator.webp)

*The red outline marks a rejected tilt. Screenshot from v1.6.3 using synthetic example data.*

## New in v1.7.0

Dataset-wide XML-only QC, sortable series statistics, interactive angle/dose plots, sustained-outlier detection, and bounded image/contrast and persistent QC/thumbnail caches. See [v1.7 release notes and benchmark](V1.7.md). All existing functionality remains available.

## Quick start

Requires **Python 3.10+ with Tk**. NumPy and mrcfile are the only pip dependencies. No GPU or server is needed.

```bash
git clone https://github.com/rkjensen/warp-tilt-curator.git
cd warp-tilt-curator
python -m pip install -r requirements.txt
python warp_tilt_curator.py
```

<details>
<summary>Conda, Tk troubleshooting, and direct launch</summary>

Use Conda if Tk is missing or you want a separate environment:

```bash
conda create -n warp-curator -c conda-forge python=3.12 numpy mrcfile tk
conda activate warp-curator
python warp_tilt_curator.py
```

With a system Python, `python -m tkinter` should open a small test window. If not, install your distribution's `python3-tk` or `python3-tkinter` package. On an HPC node, use a graphical session, X11 forwarding, or run the app locally against accessible project folders.

```bash
python warp_tilt_curator.py \
  --tomostar /path/to/tomostar \
  --tiltstack /path/to/warp_tiltseries/tiltstack
```

Use `--no-restore` to skip reopening the last-used folders, or `--classic` for native Tk styling.

</details>

In the app, select the folder containing your `.tomostar` files and the Warp `tiltstack` folder, then click **Load / reload folders**.

```text
project/
├── tomostar/
│   └── TS_001.tomostar
└── warp_tiltseries/tiltstack/
    └── TS_001/
        ├── TS_001.st
        └── TS_001.rawtlt
```

Use **unaligned** WarpTools `ts_stack` output from the same series. Stacks can be nested or flat; `.st`, `.mrc`, and `.mrcs` are supported. Each needs a matching stem and a same-folder `.rawtlt`. The app searches for stacks recursively, but reads tomoSTAR files only from the selected tomoSTAR folder. It blocks ambiguous or mismatched mappings rather than guessing.

## Review a series

1. **Pick a series** on the left. Use the review filter or `Ctrl+F` to find one by name. **Start at lowest dose** (v1.6.4) is optional and off by default. When enabled, new series open at the retained stack slice with the smallest recorded `_wrpDose`, rather than the angle nearest 0°, so a nonzero acquisition starting angle is supported. If the first exposure was removed, the next lowest-dose retained slice is used. Ties follow stack order. Preloading follows the same selection in its background worker. Existing enabled Start near 0° preferences migrate to the new setting; previously visited series remember their slice. `Home` still jumps to the retained tilt closest to 0°.
2. **Inspect the tilts.** The list on the right shows angle, state and accumulated dose. Use **Montage** for an overview or **FFT** to check the selected tilt. The angular coverage strip shows what would remain if you saved.
3. **Mark bad tilts.** Pending rejections are outlined in red and can still be kept or undone. To mark several at once, use the angular cutoff on the current series.
4. **Save or move on.** **Review + next** lets you save pending rejections, mark the series reviewed, and advance. **Next** alone doesn't save or mark anything reviewed.

| Shortcut | Action |
| --- | --- |
| `←` / `→` | Previous / next tilt |
| `Space` | Toggle pending rejection |
| `D` / `K` | Reject / keep, then advance one tilt |
| `Home` | Jump to the retained tilt closest to 0° |
| `Enter` / `Backspace` | Next / previous visible series |
| `Shift+Enter` | Review + next |
| `F` / `N` | Toggle FFT / jump to next flagged tilt |
| `Ctrl+S` / `Ctrl+Shift+S` | Save current series / all pending rejections |
| `Ctrl+Z` | Undo the last rejection or saved edit |

Zoom with the mouse wheel, drag to pan, and double-click to fit the image again.

### Optional quality checks

Open **Quality…** for image statistics and available **frame-series** Warp XML values: CTF fit resolution, frame movement, defocus and astigmatism. The app looks for the XML next to each movie path recorded in the tomoSTAR; use **Browse…** to set a fallback folder if the XML files are stored elsewhere. Use **Refresh** after reprocessing.

Outliers are flagged relative to nearby tilt angles. **Flags are suggestions, not automatic rejections.** The FFT and image statistics use central crops; neither is a calibrated resolution measurement. On slow shared storage, leave **Quality…** closed during rapid review and try disabling **Preload next series** if navigation stalls.

## Saving and recovery

- **Pending rejections and review marks** are stored separately from your Warp files. Reopening a dataset can recover unsaved selections if the inputs still match. Only a save commits tilt removals to the tomoSTAR.
- **Saving** writes a byte-for-byte backup under `tomostar_backups/` before replacing the tomoSTAR. It preserves retained rows and their accumulated doses: excluded exposures still irradiated the sample. Unrepresented rows are untouched. A save won't remove every row or overwrite a file that has changed externally.
- **Undo** reverses pending rejections individually. After a save, it restores the prior version of the whole tomoSTAR. **Restore backup** also works across sessions.
- **Right-clicking a series** in the left list can archive its entire tomoSTAR. This is immediate after confirmation and doesn't delete the stack, movies or XML. Use **Restore deleted series…** to bring it back.

Try a copied project first. Use one editor per dataset, and stop WarpTools jobs that could write to the same inputs.

## Continue in WarpTools

> [!IMPORTANT]
> Editing a tomoSTAR does **not** reliably invalidate existing Warp tilt-series metadata. Don't reuse pre-curation tilt-series XML, alignment files or stacks with the edited tilt list.

Start from the edited tomoSTAR files in a **fresh tilt-series processing directory**. Regenerate the stacks, rerun alignment and the tilt-series CTF or reconstruction steps that depend on the old tilt list, and verify the new stack and angles match the retained tilts. Keep the original frame-series inputs and XML; their motion correction and CTF estimates can be reused. Don't run `ts_import` into the edited tomoSTAR folder unless you intend to overwrite your selections.

## Testing and reference

```bash
xvfb-run -a python -m unittest -v test_curator test_gui test_workflow test_qc test_v17
```

In a graphical session, run the same command without `xvfb-run -a`. Tests use synthetic stacks; Linux testing does not establish Windows, macOS, or remote-display performance. The parser is for ordinary single-loop Warp tomoSTAR files, not arbitrary STAR dialects.

[Detailed release notes and technical behavior](https://github.com/rkjensen/warp-tilt-curator/blob/4e896f79880bd1e3d18efdcd6ad4f9dfed40e996/README.md) · [WarpTools alignment reference](https://warpem.github.io/warp/reference/warptools/custom_tilt_series_alignments/) · [GPL-3.0 license](LICENSE)
