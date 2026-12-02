"""Optional GUI integration tests: run under a real display or xvfb-run."""
import shutil
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from test_curator import fixture
from warp_tilt_curator import App, ReviewStore, Tomostar, backup_paths


class GuiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.star, self.stack, _ = fixture(Path(self.tmp.name))
        self.other = self.star.with_name('TS_2.tomostar')
        shutil.copyfile(self.star, self.other)
        for p in (self.stack, self.stack.with_suffix('.rawtlt')):
            shutil.copyfile(p, p.with_name('TS_2' + p.suffix))
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest('No Tk display')
        self.app = App(self.root)
        self.addCleanup(self.close)
        self.app.stars.set(str(self.star.parent))
        self.app.stacks.set(str(self.stack.parent.parent))
        self.app.load_folders()
        self.root.update()

    def close(self):
        self.app.flush_session()
        if self.app.session_writer is not None:
            self.app.session_writer.close()
            self.app.session_writer.worker.join(5)
        self.app.close_fft()
        self.app.close_quality()
        self.app.preloader.close()
        self.app.close_stack()
        self.root.destroy()
        self.app.preloader.worker.join(5)

    def test_review_undo_and_preload(self):
        app = self.app
        original = self.star.read_bytes()
        app.review_check.invoke()
        self.assertTrue(ReviewStore(self.star.parent).reviewed(app.current))
        app.mark(True)
        self.assertFalse(app.current.reviewed)
        self.assertEqual(len(app.current.rejected), 1)
        self.root.update()
        self.root.focus_force()
        app.canvas.focus_set()
        self.root.update()
        app.canvas.event_generate('<Control-z>')
        self.root.update()
        self.assertFalse(app.current.rejected)
        self.assertTrue(app.current.reviewed)
        app.mark(True)
        app.show(1)
        app.mark(True)
        with patch('warp_tilt_curator.messagebox.askyesno', return_value=True):
            self.assertTrue(app.save())
        self.assertEqual(len(Tomostar.read(self.star).rows), 2)
        self.assertTrue(app.current.reviewed)
        app.undo()
        self.assertEqual(self.star.read_bytes(), original)
        self.assertFalse(app.current.reviewed)
        self.assertEqual(len(backup_paths(self.star)), 2)
        app.review_check.invoke()
        app.load_folders()
        self.assertTrue(app.current.reviewed)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with app.preloader.cv:
                if app.preloader.cache and len(app.preloader.cache[2]) == 4:
                    break
            self.root.update()
            time.sleep(.01)
        app.step_series(1)
        self.assertEqual(app.current.path, self.other)
        self.assertTrue(app.cached_frames)
        np.testing.assert_array_equal(app.frame(1), app.mrc.data[1])
        app.preload_enabled.set(False)
        app.schedule_preload()
        app.step_series(-1)
        self.assertFalse(app.cached_frames)
        self.root.update()

    def test_right_click_undo_restores_pending_and_last_series(self):
        app = self.app
        app.skip_delete_confirmation.set(True)
        app.mark(True)
        def delete(i):
            self.root.update()
            x, y, w, h = app.series_tree.bbox(str(i))
            app.delete_series(SimpleNamespace(y=y+h//2))
        with patch('warp_tilt_curator.messagebox.askyesno', side_effect=AssertionError('unexpected prompt')):
            delete(0)
            self.assertFalse(self.star.exists())
            self.assertEqual(app.current.path, self.other)
            delete(0)
            self.assertFalse(self.other.exists())
            self.assertIsNone(app.current)
            app.undo()
            self.assertTrue(self.other.exists())
            app.undo()
            self.assertTrue(self.star.exists())
            self.assertEqual(len(app.current.rejected), 1)
            app.undo()
            self.assertFalse(app.current.rejected)
            self.root.update()

    def test_undo_refuses_external_edit(self):
        app = self.app
        app.mark(True)
        with patch('warp_tilt_curator.messagebox.askyesno', return_value=True):
            app.save()
        changed = self.star.read_bytes() + b'# external\n'
        self.star.write_bytes(changed)
        with patch('warp_tilt_curator.messagebox.showerror') as error:
            app.undo()
            error.assert_called_once()
        self.assertEqual(self.star.read_bytes(), changed)
        self.assertEqual(len(app.undo_history), 1)


if __name__ == '__main__':
    unittest.main()
