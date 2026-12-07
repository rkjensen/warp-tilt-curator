"""Opt-in main-view QC usability regressions using synthetic data."""
import os
import shutil
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import warp_tilt_curator as w
from test_curator import fixture
from test_qc import xml


class QCAssistTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        env = patch.dict(os.environ, {'WARP_CURATOR_CACHE': str(folder/'cache')})
        env.start(); self.addCleanup(env.stop)
        self.star, self.stack, _ = fixture(folder, angles=tuple(range(-30, 31, 5)))
        for p in (self.star, self.stack, self.stack.with_suffix('.rawtlt')):
            shutil.copyfile(p, p.with_name('TS_2' + p.suffix))
        for i, row in enumerate(w.Tomostar.read(self.star).rows):
            path = w.movie_xml_path(row.movie, self.star.parent)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(xml(res=25 if i == 4 else 4, motion=12 if i == 9 else 1))
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest('No Tk display')
        self.app = w.App(self.root)
        self.addCleanup(self.dispose)
        self.app.stars.set(str(self.star.parent))
        self.app.stacks.set(str(self.stack.parent.parent))
        self.app.preload_enabled.set(False)
        self.app.load_folders()
        self.root.update()

    def dispose(self):
        a = self.app
        worker = a.qc_worker; writer = a.session_writer
        a.shutdown()
        if worker: worker.worker.join(5)
        if writer: writer.worker.join(5)
        a.preloader.worker.join(5)

    def wait(self, predicate, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            if predicate(): return True
            time.sleep(.015)
        return False

    def enable(self):
        self.app.qc_assist_check.invoke()
        self.assertTrue(self.wait(self.app.qc_ready))

    def test_opt_in_and_filter_without_mutating_or_reordering_manual_navigation(self):
        a = self.app
        original = self.star.read_bytes()
        self.assertFalse(a.qc_assist.get())
        self.assertIsNone(a.qc_worker)
        self.assertFalse(a.qc_inline.winfo_manager())
        a.step_series(1); a.step_series(-1); a.step(1)
        self.assertIsNone(a.qc_worker)
        self.enable()
        self.assertIsNone(a.qc_win)
        self.assertIn('CTF fit', a.qc_flags[4])
        self.assertIn('Motion', a.qc_flags[9])
        self.assertFalse(a.dirty())
        a.show(0)
        a.qc_tilt_filter.set('Flag: CTF fit'); a.qc_tilt_filter_changed()
        candidates = set(a.qc_candidates())
        self.assertEqual(candidates, {4})
        self.assertEqual(a.tilt_tree.get_children(), ('0', '4'))
        a.next_flagged(); self.assertEqual(a.current.index, 4)
        self.assertIn('CTF fit', a.qc_inline_reason.get())
        a.step(1); self.assertEqual(a.current.index, 5)
        self.assertEqual(a.tilt_tree.get_children(), ('4', '5'))
        a.previous_flagged(); self.assertEqual(a.current.index, 4)
        a.mark(True)
        self.assertEqual(a.current.state(4), 'Reject')
        self.assertFalse(a.qc_candidates())
        a.qc_tilt_filter.set('Pending rejects'); a.qc_tilt_filter_changed()
        self.assertEqual(a.tilt_tree.get_children(), ('4',))
        a.qc_assist_check.invoke()
        self.assertEqual(a.current.index, 4)
        self.assertEqual(len(a.tilt_tree.get_children()), 13)
        self.assertIsNone(a.qc_worker)
        self.assertFalse(a.qc_inline.winfo_manager())
        self.assertEqual(self.star.read_bytes(), original)
        self.assertEqual(len(a.dirty()), 1)
        a.undo(); self.assertFalse(a.dirty())

    def test_shared_worker_cancel_and_reuse_cached_measurements(self):
        a = self.app
        self.enable()
        worker = a.qc_worker
        old = a.qc_cache[a.quality_key()][0]
        with patch.object(w, 'quality_metrics', side_effect=AssertionError('recomputed')), \
             patch.object(w, 'cached_xml', side_effect=AssertionError('XML reread')):
            a.sensitivity.set('8'); a.apply_sensitivity()
            self.assertTrue(self.wait(a.qc_ready))
            self.assertEqual(old, a.qc_cache[a.quality_key()][0])
        a.open_quality()
        self.assertIs(a.qc_worker, worker)
        a.close_quality()
        self.assertIs(a.qc_worker, worker)
        self.assertTrue(self.wait(a.qc_ready))
        a.qc_tilt_filter.set('Flagged retained'); a.qc_tilt_filter_changed()
        a.step_series(1); a.step_series(-1); a.step_series(1)
        self.assertTrue(self.wait(a.qc_ready))
        self.assertEqual(a.current.path.stem, 'TS_2')
        self.assertEqual(len(a._tilt_ids), 13)
        a.refresh_quality(); self.assertFalse(a.qc_ready())
        a.qc_assist_check.invoke()
        self.assertIsNone(a.qc_worker)
        self.assertIsNone(a.qc_job); self.assertIsNone(a.qc_poll)
        self.assertEqual(len(a.tilt_tree.get_children()), 13)
        self.root.update()
        self.assertFalse(a.dirty())

    def test_detail_table_follows_viewer_and_navigation_without_feedback(self):
        a = self.app
        # Synchronization also works when inline assist has never been enabled.
        a.show(2)
        a.open_quality()
        self.assertTrue(self.wait(lambda: a.qc_ready() and a.qc_tree.exists('2')))
        self.assertEqual(a.qc_tree.selection(), ('2',))
        a.canvas.focus_force()
        self.root.update()
        with patch.object(a, 'show', wraps=a.show) as show:
            a.step(1)
            self.root.update()
            self.assertEqual(a.qc_tree.selection(), ('3',))
            self.assertEqual(a.qc_tree.focus(), '3')
            self.assertEqual(show.call_count, 1)
            self.assertIs(self.root.focus_get(), a.canvas)
        a.next_flagged()
        self.root.update()
        self.assertEqual(a.current.index, 4)
        self.assertEqual(a.qc_tree.selection(), ('4',))
        a.qc_tree.selection_set('9')
        self.root.update()
        self.assertEqual(a.current.index, 9)
        self.assertEqual(a.tilt_tree.selection(), ('9',))
        a.qc_tree.configure(height=2)
        a.qc_win.geometry('900x380')
        self.root.update()
        a.show(12)
        self.root.update()
        self.assertEqual(a.qc_tree.selection(), ('12',))
        self.assertTrue(a.qc_tree.bbox('12'))
        a.refresh_quality()
        a.show(5)  # user navigates during background analysis
        self.assertTrue(self.wait(lambda: a.qc_ready() and a.qc_tree.exists('5')))
        self.assertEqual(a.qc_tree.selection(), ('5',))
        a.step_series(1)
        a.show(7)
        self.assertTrue(self.wait(lambda: a.qc_ready() and a.qc_tree.exists('7')))
        self.assertEqual(a.current.path.stem, 'TS_2')
        self.assertEqual(a.qc_tree.selection(), ('7',))
        self.assertFalse(a.dirty())
        a.close_quality()
        a.step(1)
        self.assertEqual(a.current.index, 8)
        self.assertIsNone(a.qc_worker)

    def test_dataset_filter_combines_with_existing_filters_and_can_be_cleared(self):
        a = self.app
        self.enable()
        a.qc_sort_rows = {
            str(a.series[0].path): dict(medians=[5, 1, 1, 1], error='', matched=13, flags=['CTF']),
            str(a.series[1].path): dict(medians=[4, 1, 1, 1], error='', matched=0, flags=[]),
        }
        a.qc_series_filter.set('Flagged series'); a.qc_series_changed()
        self.assertEqual(a.visible_indices(), [0])
        a.search_var.set('TS_2'); a.finish_search()
        self.assertEqual(a.visible_indices(), [])
        self.assertIsNone(a.current)
        a.clear_search(); self.assertEqual(a.visible_indices(), [0])
        a.qc_series_filter.set('No usable QC'); a.qc_series_changed()
        self.assertEqual(a.visible_indices(), [1])
        self.assertIs(a.current, a.series[1])
        a.go_series(0)  # explicit restore/undo/navigation can escape filters
        self.assertEqual(a.qc_series_filter.get(), 'All series')
        a.qc_assist_check.invoke()
        self.assertEqual(a.visible_indices(), [0, 1])
        self.assertIsNone(a.qc_worker)


if __name__ == '__main__':
    unittest.main()
