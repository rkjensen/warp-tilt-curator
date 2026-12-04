"""Regression tests for the v1.8.1 presentation-only compatibility patch."""
import tempfile
import tkinter as tk
from tkinter import font as tkfont, ttk
import unittest
from pathlib import Path
from test_curator import fixture
import warp_tilt_curator as w


class FontCompatibilityTests(unittest.TestCase):
    def test_scientific_labels(self):
        value = '12° | e⁻/Å² | µm'
        self.assertEqual(w.ui_text(value), value)
        self.assertEqual(w.ui_text(value, True), '12 deg | e-/A^2 | um')

    def test_ascii_gui_and_named_fonts(self):
        with tempfile.TemporaryDirectory() as d:
            star, stack, _ = fixture(Path(d))
            try:
                root = tk.Tk()
            except tk.TclError:
                self.skipTest('No Tk display')
            app = w.App(root, ascii_mode=True)
            try:
                app.stars.set(str(star.parent)); app.stacks.set(str(stack.parent.parent))
                app.preload_enabled.set(False); app.load_folders(); root.update()
                self.assertIn('e-/A^2', app.details.get())
                self.assertIn('deg', app.info.get())
                self.assertTrue(app.tilt_tree.heading('angle', 'text').isascii())
                fonts = root._curator_fonts
                style = ttk.Style(root)
                self.assertEqual(str(style.lookup('Title.TLabel', 'font')), str(fonts['title']))
                self.assertEqual(fonts['title'].actual('family'), tkfont.nametofont('TkDefaultFont', root=root).actual('family'))
                self.assertEqual(fonts['title'].actual('weight'), 'bold')
                app.open_quality(); root.update()
                self.assertTrue(all(app.qc_tree.heading(col, 'text').isascii() for col in app.qc_tree['columns']))
                self.assertTrue(app.current.path.exists())
            finally:
                app.shutdown()


if __name__ == '__main__':
    unittest.main()
