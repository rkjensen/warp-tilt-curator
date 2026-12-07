# v1.8.2 — optional QC review toolbar (preview branch)

The preview branch adds opt-in main-view QC controls, reason-specific tilt filtering, dataset snapshot filtering and bidirectional flagged navigation. It keeps existing manual navigation, QC detail and dataset windows, rendering, caches, scientific algorithms, file formats, backups, history and saving behavior. Filtering changes presentation only. The current tilt remains visible regardless of the tilt filter, and flagged navigation skips pending or already removed images. No automatic rejection or full-dataset scan is introduced.

The assistant is off by default at every launch. No new dependencies. Only one per-tilt QC worker is used, including when both the toolbar and detailed QC window are open. Disabling QC assist restores the full tilt list and original controls; cached results remain usable as before. Dataset QC snapshots are not live, and a series without usable measurements is not classified as good. Threshold/model changes use cached measurements when available; refresh revalidates input signatures. Outlier flags remain unvalidated heuristics, not scientific ground truth.

## Linked selection

The detailed Quality table follows the current tilt in the main viewer, highlights its row and scrolls it into view. Selecting a table row or a plot point still navigates the main viewer. Synchronization does not steal keyboard focus or trigger additional QC work, and works whether or not inline QC assist is enabled. After analysis or a series change, the table highlights the tilt currently displayed.

## Verification

Linux/Xvfb, synthetic test stacks: 59 tests (55 existing + 4 new). New tests cover opt-in behavior, filter composition, retained selection, original manual navigation, no implicit metadata edits, undo, reason-specific navigation, reuse of measurements, cancellation and sharing the worker with the detailed window.

```bash
xvfb-run -a python -m unittest -v test_curator test_gui test_workflow test_qc test_v17 test_v18 test_font_compat test_qc_assist
```

Manual navigation benchmark, QC assist and preloading disabled, 356 entries with 21 synthetic 1024 x 1024 images per series. The immediate rendering measurements exclude the normal GUI scheduling delay; below are means of two independent run medians using the existing `benchmark_v17.py` navigation procedure (XML-scan portion omitted).

| Operation | v1.8.1 | QC preview |
|---|---:|---:|
| First-pass tilt navigation | 20.54 ms | 19.84 ms |
| Cached tilt navigation | 3.42 ms | 3.39 ms |
| New series navigation | 32.55 ms | 33.06 ms |

These are local synthetic timings with ordinary run-to-run variation, not evidence of speed improvement or remote-desktop performance. QC work is optional and may contend with storage/CPU while enabled. Layout was visually checked at 1340 x 850 and 1000 x 700; very narrow panes can still clip existing controls/columns, so adjust panel dividers or enlarge the window.
