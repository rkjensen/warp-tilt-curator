"""Regression tests for the v1.5 workflow and analysis features."""
import json
import shutil
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import mrcfile
from test_curator import fixture
from warp_tilt_curator import (App, Tomostar, ReviewError, ReviewStore, discover,
    angular_summary, spectrum, quality_metrics, QualityWorker, SessionWriter,
    signature, session_path, backup_paths)


class AnalysisTests(unittest.TestCase):
    def test_spectrum_and_metrics(self):
        n = 256
        x = np.arange(n)
        high = np.tile(np.sin(2*np.pi*.32*x), (n,1)).astype('f4')
        low = np.tile(np.sin(2*np.pi*.10*x), (n,1)).astype('f4')
        p = spectrum(high)
        self.assertEqual(p.shape, (n,n))
        self.assertTrue(np.all(np.isfinite(p)))
        self.assertGreater(quality_metrics(high)[2], .95)
        self.assertLess(quality_metrics(low)[2], .05)
        self.assertGreater(quality_metrics(high)[3], .9)
        self.assertEqual(quality_metrics(np.ones((32,32))), (1.,0.,None,None))
        self.assertEqual(quality_metrics(np.full((32,32), np.nan)), (None,)*4)

    def test_dose_and_angular_summary(self):
        with tempfile.TemporaryDirectory() as d:
            star, stack, _ = fixture(Path(d), angles=(-6., -3., .01, 3., 6.))
            s, = discover(star.parent, stack.parent.parent)
            s.load(start_at_lowest_dose=True)
            self.assertEqual(s.index, 0)  # first exposure is at -6 degrees
            s.rejected.add(s.mapping[2].movie)
            kept, gap, unrepresented = angular_summary(s)
            self.assertEqual(kept, [-6,-3,3,6])
            self.assertEqual(gap, 6.)
            self.assertEqual(unrepresented, 0)

    def test_dose_prefers_active_slice_after_save(self):
        with tempfile.TemporaryDirectory() as d:
            star, stack, _ = fixture(Path(d), angles=(-6., -3., 0., 3., 6.))
            s, = discover(star.parent, stack.parent.parent)
            s.load()
            s.rejected.add(s.mapping[0].movie)
            s.save()
            s, = discover(star.parent, stack.parent.parent)
            s.load(start_at_lowest_dose=True)
            self.assertEqual(s.index, 1)
            self.assertEqual(s.state(s.index), 'Keep')

    def test_lowest_dose_reordered_partial_stack_and_preload(self):
        from warp_tilt_curator import Preloader
        with tempfile.TemporaryDirectory() as d:
            star, stack, _ = fixture(Path(d), angles=(12., 9., 0., -3., 6.), indices=(2, 0, 4, 1))
            s, = discover(star.parent, stack.parent.parent)
            s.load(start_at_lowest_dose=True)
            self.assertEqual(s.index, 1)
            self.assertEqual(s.angles[s.index], 12.)
            s.rejected.add(s.mapping[1].movie)
            s.save()
            s, = discover(star.parent, stack.parent.parent)
            s.load(start_at_lowest_dose=True)
            self.assertEqual(s.index, 3)
            loader = Preloader(budget=32 * 48 * 4)
            try:
                loader.request(stack, -1, star)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with loader.cv:
                        if loader.cache:
                            break
                    time.sleep(.01)
                self.assertEqual(set(loader.take(stack)), {3})
            finally:
                loader.close()
                loader.worker.join(5)

    def test_rounded_reordered_angles_and_ambiguity(self):
        from warp_tilt_curator import match_rows, Tilt
        rows = [Tilt(i,(str(i),),str(i),a,0.) for i,a in enumerate((6.01,0.01,-6.02,3.))]
        self.assertEqual([r.movie for r in match_rows(rows, [-6.,0.,3.,6.])], ['2','1','3','0'])
        with self.assertRaises(ReviewError):
            match_rows(rows, [-6.1])
        with self.assertRaises(ReviewError):
            match_rows(rows, [6.,6.01])
        ambiguous = rows+[Tilt(4,('4',),'4',6.015,0.)]
        with self.assertRaisesRegex(ReviewError,'Ambiguous'):
            match_rows(ambiguous,[6.])

    def test_worker_latest_request_and_signature(self):
        with tempfile.TemporaryDirectory() as d:
            star, stack, _ = fixture(Path(d))
            worker = QualityWorker()
            try:
                worker.request(stack, signature(stack), 4)
                gen = worker.request(stack, signature(stack), 4)
                g, values, error = worker.results.get(timeout=5)
                self.assertEqual(g, gen)
                self.assertIsNone(error)
                self.assertEqual(len(values), 4)
                gen = worker.request(stack, (0,0,0), 4)
                g, values, error = worker.results.get(timeout=5)
                self.assertEqual(g, gen)
                self.assertIn('changed', error)
            finally:
                worker.close()
                worker.worker.join(5)

    def test_session_writer_coalesces_and_flushes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'state.json'
            worker = SessionWriter()
            try:
                for i in range(50):
                    gen = worker.submit(path, {'n': i})
                self.assertEqual(worker.result(gen, wait=True), '')
                self.assertEqual(json.loads(path.read_text()), {'n': 49})
                gen = worker.submit(Path(d)/'missing'/'state.json', {})
                self.assertTrue(worker.result(gen, wait=True))
            finally:
                worker.close()
                worker.worker.join(5)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.star, self.stack, _ = fixture(Path(self.tmp.name), angles=(-6., -3., 0., 3., 6.))
        for name in ('TS_2','TS_3'):
            shutil.copyfile(self.star, self.star.with_name(name+'.tomostar'))
            for p in (self.stack, self.stack.with_suffix('.rawtlt')):
                shutil.copyfile(p,p.with_name(name+p.suffix))
        self.root = None
        self.addCleanup(self.dispose)
        self.launch()

    def launch(self):
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest('No Tk display')
        self.app = App(self.root)
        self.app.stars.set(str(self.star.parent))
        self.app.stacks.set(str(self.stack.parent.parent))
        self.app.preload_enabled.set(False)
        self.app.load_folders()
        self.root.update()

    def dispose(self, flush=True):
        if self.root is None:
            return
        app = self.app
        if flush:
            app.flush_session()
        else:
            app.cancel_session_callbacks()
        if app.session_writer is not None:
            app.session_writer.close()
            app.session_writer.worker.join(5)
        app.close_fft()
        worker = app.qc_worker
        app.close_quality()
        if worker:
            worker.worker.join(5)
        app.preloader.close()
        app.close_stack()
        self.root.destroy()
        app.preloader.worker.join(5)
        self.root = None

    def wait(self, predicate, seconds=5):
        end = time.monotonic()+seconds
        while time.monotonic()<end:
            self.root.update()
            if predicate():
                return True
            time.sleep(.015)
        return False

    def test_optional_dose_start_and_preloading(self):
        app = self.app
        self.assertFalse(app.start_at_lowest_dose.get())
        self.assertEqual(app.current.index, 0)
        app.preload_enabled.set(True)
        with patch.object(app.preloader, 'request') as request:
            app.schedule_preload()
            request.assert_called_with(app.series[1].stack, 0)
            app.dose_check.invoke()
            request.assert_called_with(app.series[1].stack, -1, app.series[1].path)
        app.preload_enabled.set(False)
        self.assertTrue(app.start_at_lowest_dose.get())
        self.assertEqual(app.current.index, 0)  # no jump on toggle
        # Change acquisition order: slice 3 (angle +3) is the lowest dose.
        star = app.series[1].path
        raw = star.read_bytes()
        star.write_bytes(raw.replace(b'  2.5  ', b'  20.0  ').replace(b'  10.0  ', b'  0.5  '))
        app.step_series(1)
        self.assertEqual(app.current.index, 3)
        app.jump_zero()
        self.assertEqual(app.current.index, 2)  # Home remains angle-based
        app.show(3)
        app.dose_check.invoke()
        app.step_series(1)
        self.assertEqual(app.current.index, 0)
        app.step_series(-1)
        self.assertEqual(app.current.index, 3)  # preserve previous selection
        app.dose_check.invoke()
        self.assertTrue(app.flush_session())
        self.dispose()
        self.launch()
        self.assertTrue(self.app.start_at_lowest_dose.get())
        self.assertEqual(self.app.current.index, 3)

    def test_legacy_zero_preference_migrates(self):
        self.assertTrue(self.app.flush_session())
        path = self.app.session_file
        self.dispose(flush=False)
        data = json.loads(path.read_text())
        data.pop('start_at_lowest_dose', None)
        data['start_at_zero'] = True
        path.write_text(json.dumps(data))
        self.launch()
        self.assertTrue(self.app.start_at_lowest_dose.get())
        self.assertTrue(self.app.session_payload()['start_at_lowest_dose'])
        self.assertEqual(self.app.current.index, 0)

    def test_review_shortcut_and_filter(self):
        app = self.app
        self.assertEqual(app.current.index, 0)
        app.filter_var.set('Unreviewed')
        app.filter_changed()
        self.root.focus_force()
        app.canvas.focus_set()
        self.root.update()
        app.canvas.event_generate('<Shift-Return>')
        self.root.update()
        self.assertEqual(app.current.path.stem, 'TS_2')
        self.assertTrue(ReviewStore(self.star.parent).reviewed(app.series[0]))
        self.assertEqual(app.series_tree.get_children(), ('1','2'))
        app.show(0)
        app.mark(True)
        app.canvas.event_generate('<Return>')
        self.root.update()
        self.assertEqual(app.current.path.stem, 'TS_3')
        self.assertEqual(len(app.series[1].rejected), 1)
        app.filter_var.set('Pending')
        app.filter_changed()
        self.assertEqual(app.current.path.stem, 'TS_2')
        self.assertEqual(app.series_tree.get_children(), ('1',))
        app.filter_var.set('Reviewed')
        app.filter_changed()
        self.assertEqual(app.current.path.stem, 'TS_1')
        app.filter_var.set('All')
        app.filter_changed()
        self.assertEqual(app.series_tree.get_children(), ('0','1','2'))

    def test_shift_enter_with_pending_saves_and_can_cancel(self):
        app = self.app
        app.mark(True)
        original = self.star.read_bytes()
        with patch('warp_tilt_curator.messagebox.askyesno', return_value=False):
            app.save_next()
        self.assertEqual(self.star.read_bytes(), original)
        self.assertEqual(app.current.path, self.star)
        with patch('warp_tilt_curator.messagebox.askyesno', return_value=True):
            app.save_next()
        self.assertEqual(len(Tomostar.read(self.star).rows), 4)
        self.assertEqual(backup_paths(self.star)[0].read_bytes(), original)
        self.assertEqual(app.current.path.stem, 'TS_2')

    def test_cutoff_group_undo_and_coverage(self):
        app = self.app
        original = self.star.read_bytes()
        self.assertEqual(app.apply_cutoff(-3,3), 2)
        self.assertEqual(len(app.current.rejected), 2)
        self.assertEqual(angular_summary(app.current)[:2], ([-3,0,3],3))
        self.assertEqual(self.star.read_bytes(), original)
        self.assertGreater(len(app.coverage.find_all()), 0)
        app.undo()
        self.assertFalse(app.current.rejected)
        with self.assertRaises(ReviewError):
            app.apply_cutoff(10,20)
        self.assertFalse(app.current.rejected)
        self.assertEqual(app.apply_cutoff(-3,3), 2)
        app.show(0)
        app.mark(False)
        app.mark(True)
        app.undo()
        self.assertEqual(len(app.current.rejected), 1)
        app.undo()
        self.assertFalse(app.current.rejected)

    def test_recover_multiple_series_without_star_edits(self):
        app = self.app
        original = self.star.read_bytes()
        app.mark(True)
        app.step_series(1)
        app.show(1)
        app.mark(True)
        app.clip.set(3.0)
        app.invert.set(True)
        path = app.session_file
        self.assertTrue(self.wait(lambda: path.exists() and len(json.loads(path.read_text())['records']) == 2))
        self.dispose(flush=False)  # simulate unclean shutdown after journal write
        self.launch()
        app = self.app
        self.assertEqual(app.current.path.stem,'TS_2')
        self.assertEqual(app.current.index,1)
        self.assertEqual([len(s.rejected or ()) for s in app.series], [1,1,0])
        self.assertEqual(app.clip.get(),3.0)
        self.assertTrue(app.invert.get())
        self.assertEqual(self.star.read_bytes(),original)
        self.assertFalse(backup_paths(self.star))
        app.undo()
        self.assertFalse(app.current.rejected)

    def test_stale_recovery_preserves_record_without_applying(self):
        self.app.mark(True)
        self.app.flush_session()
        self.dispose(flush=False)
        changed = self.star.read_bytes()+b'# external edit\n'
        self.star.write_bytes(changed)
        with patch('warp_tilt_curator.messagebox.showwarning') as warning:
            self.launch()
            warning.assert_called_once()
        self.assertFalse(self.app.current.rejected)
        self.assertEqual(self.star.read_bytes(),changed)
        self.app.flush_session()
        journal=json.loads(self.app.session_file.read_text())
        self.assertIn(self.star.name,journal['stale'])
        self.assertTrue(journal['stale'][self.star.name]['record']['pending'])

    def test_stale_angle_file_recovery(self):
        self.app.mark(True)
        self.app.flush_session()
        self.dispose(flush=False)
        angles = self.stack.with_suffix('.rawtlt')
        angles.write_text(angles.read_text()+'# external edit\n')
        with patch('warp_tilt_curator.messagebox.showwarning'):
            self.launch()
        self.assertFalse(self.app.current.rejected)
        self.assertIn(self.star.name,self.app.session_stale)

    def test_recovery_after_subprocess_crash(self):
        import subprocess, sys
        self.dispose()
        code = """
import os,time,tkinter as tk
from pathlib import Path
from warp_tilt_curator import App
rt=tk.Tk();a=App(rt)
a.stars.set(STAR);a.stacks.set(STACK);a.load_folders();a.mark(True)
end=time.monotonic()+5
while time.monotonic()<end:
    rt.update()
    if a.session_writer and a.session_writer.completed:
        os._exit(71)
    time.sleep(.015)
os._exit(72)
""".replace('STAR',repr(str(self.star.parent))).replace('STACK',repr(str(self.stack.parent.parent)))
        result=subprocess.run([sys.executable,'-c',code],timeout=10,cwd=str(Path(__file__).parent))
        self.assertEqual(result.returncode,71)
        self.launch()
        self.assertEqual(len(self.app.current.rejected),1)
        self.assertEqual(len(Tomostar.read(self.star).rows),5)

    def test_fft_quality_windows_follow_and_cancel(self):
        app = self.app
        self.assertIsNone(app.qc_worker)
        app.toggle_fft()
        self.assertTrue(self.wait(lambda: app.fft_photo is not None))
        self.assertIn('TS_1', app.fft_title.get())
        app.open_quality()
        self.assertTrue(self.wait(lambda: len(app.qc_tree.get_children()) == 5))
        self.assertIn('TS_1', app.qc_title.get())
        app.step_series(1)
        app.step_series(1)
        self.assertTrue(self.wait(lambda: len(app.qc_tree.get_children()) == 5 and 'TS_3' in app.qc_title.get()))
        self.assertIn('TS_3', app.fft_title.get())
        app.qc_tree.selection_set('1')
        self.root.update()
        self.assertEqual(app.current.index,1)
        worker = app.qc_worker
        app.close_quality()
        worker.worker.join(5)
        self.assertFalse(worker.worker.is_alive())
        self.assertIsNone(app.qc_worker)
        app.close_fft()
        self.assertIsNone(app.fft_win)

    def test_filtered_delete_undo_rebuild(self):
        app=self.app
        app.save_next()
        app.filter_var.set('Unreviewed')
        app.filter_changed()
        app.skip_delete_confirmation.set(True)
        self.root.update()
        from types import SimpleNamespace
        x,y,w,h=app.series_tree.bbox('1')
        app.delete_series(SimpleNamespace(y=y+h//2))
        self.assertEqual(app.current.path.stem,'TS_3')
        self.assertEqual(app.series_tree.get_children(),('1',))
        app.undo()
        self.assertEqual(app.current.path.stem,'TS_2')
        self.assertEqual(app.series_tree.get_children(),('1','2'))


if __name__ == '__main__':
    unittest.main()
