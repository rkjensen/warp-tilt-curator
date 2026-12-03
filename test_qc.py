"""Warp XML, local outlier detection and keyboard/navigation regressions."""
import tempfile
import unittest
import time
import shutil
from pathlib import Path
from unittest.mock import patch
import tkinter as tk

import numpy as np
from test_curator import fixture
from warp_tilt_curator import (App, QualityWorker, quality_flags, warp_xml_metrics,
                               signature, movie_stem, movie_xml_path, Tomostar, backup_paths)


def xml(res=4., motion=1., defocus=2., astig=.15, options=True):
    return (f'<Movie CTFResolutionEstimate="{res}" MeanFrameMovement="{motion}">'
            + ('<OptionsCTF/><OptionsMovement/>' if options else '')
            + f'<CTF><Param Name="Defocus" Value="{defocus}"/>'
              f'<Param Name="DefocusDelta" Value="{astig}"/></CTF></Movie>')


class QCTests(unittest.TestCase):
    def test_xml_schema_units_and_movie_basename(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder/'movie name.xml').write_text(xml(4.5, 1.2, 3.1, -.2))
            movie = r'D:\acq\movie name.eer'
            self.assertEqual(movie_stem(movie), 'movie name')
            self.assertEqual(warp_xml_metrics(folder, movie), (4.5, 1.2, 3.1, .2))
            (folder/'movie name.xml').write_text(xml(options=False))
            self.assertEqual(warp_xml_metrics(folder, movie), (None,)*4)
            (folder/'movie name.xml').write_text(xml(0., 0., 'nan', 'inf'))
            self.assertEqual(warp_xml_metrics(folder, movie), (None, 0., None, None))
            (folder/'movie name.xml').write_text('<Movie')
            self.assertEqual(warp_xml_metrics(folder, movie), (None,)*4)
            (folder/'movie name.xml').write_text('<TiltSeries/>')
            self.assertEqual(warp_xml_metrics(folder, movie), (None,)*4)
            self.assertEqual(warp_xml_metrics(folder, 'unknown.eer'), (None,)*4)
            self.assertEqual(warp_xml_metrics('', movie), (None,)*4)

    def test_automatic_xml_paths_and_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            stars = root/'tomostar'; stars.mkdir()
            first = root/'warp_frameseries'; first.mkdir()
            second = root/'other'; second.mkdir()
            fallback = root/'fallback'; fallback.mkdir()
            (first/'same.xml').write_text(xml(res=4.))
            (second/'same.xml').write_text(xml(res=8.))
            (fallback/'same.xml').write_text(xml(res=12.))
            self.assertEqual(movie_xml_path('../warp_frameseries/same.mrc', stars), stars/'../warp_frameseries/same.xml')
            self.assertEqual(warp_xml_metrics('', '../warp_frameseries/same.mrc', stars)[0], 4.)
            self.assertEqual(warp_xml_metrics(fallback, str(second/'same.eer'), stars, False)[0], 8.)
            self.assertEqual(warp_xml_metrics(fallback, '../missing/same.mrc', stars)[0], 12.)
            self.assertEqual(warp_xml_metrics(fallback, '../missing/same.mrc', stars, False), (None,)*4)
            (first/'same.xml').write_text('<Movie')
            self.assertEqual(warp_xml_metrics(fallback, '../warp_frameseries/same.mrc', stars), (None,)*4)
            self.assertEqual(warp_xml_metrics('', r'..\other\same.mrc', stars)[0], 8.)

    def test_smooth_angular_trend_and_injected_outliers(self):
        angles = np.linspace(-60,60,41)
        values = [(100*np.cos(np.deg2rad(a)),3.,.3,.2,4+abs(a)/30,1.,2.+.01*a,.15) for a in angles]
        self.assertFalse(any(quality_flags(angles, values)))
        values[14] = (3.,3.,.01,.9,25.,10.,15.,2.)
        flags = quality_flags(angles,values)
        self.assertEqual([i for i,f in enumerate(flags) if f], [14])
        self.assertEqual(set(flags[14]), {'Median','HF fraction','Anisotropy','CTF fit','Motion','Defocus','Astigmatism'})
        # Angle order is irrelevant; a missing metric or sparse peer set is not flagged.
        self.assertEqual(quality_flags(angles[::-1], values[::-1])[26], flags[14])
        self.assertFalse(any(quality_flags(angles[:7], values[:7])))
        self.assertFalse(any(quality_flags(angles, [(None,)*8]*41)))
        # A better CTF fit or high HF fraction alone is not a poor-quality outlier.
        values = [(1.,1.,.1,.1,10.,1.,1.,1.)]*41
        values[14] = (1.,1.,.9,.1,1.,1.,1.,1.)
        self.assertFalse(any(quality_flags(angles,values)))

    def test_background_worker_xml_order_and_duplicate_stems(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            star, stack, _ = fixture(folder)
            movies = tuple(r.movie for r in Tomostar.read(star).rows)
            for i,movie in enumerate(movies):
                (folder/(movie_stem(movie)+'.xml')).write_text(xml(res=4.+i))
            worker = QualityWorker()
            try:
                gen = worker.request(stack, signature(stack), 4, str(folder), movies[::-1], (0.,3.,-3.,6.))
                g,result,error = worker.results.get(timeout=5)
                self.assertEqual(g,gen); self.assertIsNone(error)
                values, flags = result
                self.assertEqual([v[4] for v in values], [7.,6.,5.,4.])
                self.assertFalse(any(flags))
                dup = (movies[0], '/different/tilt 0.eer', movies[2], movies[3])
                gen = worker.request(stack, signature(stack), 4, str(folder), dup, (0.,3.,-3.,6.))
                g,result,error = worker.results.get(timeout=5)
                self.assertEqual(g,gen); self.assertIsNone(error)
                self.assertEqual([v[4] for v in result[0]], [None,None,6.,7.])
            finally:
                worker.close(); worker.worker.join(5)


class QCGUITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.star, self.stack, _ = fixture(root, angles=tuple(range(-30,31,5)))
        for p in (self.star,self.stack,self.stack.with_suffix('.rawtlt')):
            shutil.copyfile(p,p.with_name('TS_2'+p.suffix))
        self.xml_folder = root/'warp_frameseries'; self.xml_folder.mkdir()
        for i,row in enumerate(Tomostar.read(self.star).rows):
            (self.xml_folder/(movie_stem(row.movie)+'.xml')).write_text(xml(res=25. if i==4 else 4., motion=12. if i==9 else 1.))
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest('No Tk display')
        self.app = App(self.root)
        self.addCleanup(self.dispose)
        self.app.stars.set(str(self.star.parent))
        self.app.stacks.set(str(self.stack.parent.parent))
        self.app.preload_enabled.set(False)
        self.app.load_folders()
        self.root.update()

    def dispose(self):
        a=self.app
        worker=a.qc_worker; writer=a.session_writer
        a.shutdown()
        if worker: worker.worker.join(5)
        if writer: writer.worker.join(5)
        a.preloader.worker.join(5)

    def wait(self,predicate):
        end=time.monotonic()+8
        while time.monotonic()<end:
            self.root.update()
            if predicate(): return True
            time.sleep(.015)
        return False

    def test_qc_is_optional_and_flags_are_not_rejections(self):
        a=self.app
        original=self.star.read_bytes()
        self.assertIsNone(a.qc_worker)
        a.step_series(1); a.step_series(-1)
        self.assertIsNone(a.qc_worker)
        a.open_quality(); a.set_xml_folder(str(self.xml_folder))
        self.assertTrue(self.wait(lambda: len(a.qc_tree.get_children())==13))
        self.assertIn('CTF fit',a.qc_flags[4]); self.assertIn('Motion',a.qc_flags[9])
        self.assertEqual(a.tilt_tree.item('4','tags'),('Flagged',))
        self.assertFalse(a.current.rejected)
        a.show(0); a.next_flagged(); self.assertEqual(a.current.index,4)
        a.mark(True); a.next_flagged(); self.assertEqual(a.current.index,9)
        a.close_quality()
        self.assertIsNone(a.qc_worker)
        a.next_flagged(); self.assertEqual(a.current.index,9) # skip rejected tilt 4, wrap
        a.step_series(1)
        self.assertFalse(a.qc_flags)
        a.step_series(-1)
        self.assertIn('CTF fit',a.qc_flags[4])
        self.assertIsNone(a.qc_worker)
        self.assertEqual(self.star.read_bytes(),original)
        self.assertFalse(backup_paths(self.star))
        self.assertEqual(a.session_payload()['xml_folder'],str(self.xml_folder))

    def test_automatic_xml_in_gui(self):
        a = self.app
        # The synthetic fixture references ../frames/tilt N.eer.
        self.xml_folder.rename(self.star.parent.parent/'frames')
        self.assertEqual(a.xml_folder.get(), '')
        a.open_quality()
        self.assertTrue(self.wait(lambda: len(a.qc_tree.get_children()) == 13))
        self.assertIn('CTF fit', a.qc_flags[4])
        self.assertIn('Motion', a.qc_flags[9])
        self.assertIn('13/13', a.qc_title.get())
        self.assertFalse(a.current.rejected)

    def test_rejection_outline_tracks_image_and_state(self):
        a = self.app
        c = a.canvas
        a.show(2)
        self.assertTrue(self.wait(lambda: a.render_job is None and c.bbox('tilt-image') is not None))
        self.assertFalse(c.find_withtag('rejection-outline'))
        photo = a.photo
        a.mark(True)
        self.assertIs(a.photo, photo)  # no image rendering needed for rejection

        def check_outline():
            ids = c.find_withtag('rejection-outline')
            self.assertEqual(len(ids), 1)
            x0, y0, x1, y1 = c.bbox('tilt-image')
            self.assertEqual(c.coords(ids[0]), [x0+2, y0+2, x1-2, y1-2])
            self.assertEqual(c.itemcget(ids[0], 'outline'), '#ef4444')
            self.assertEqual(float(c.itemcget(ids[0], 'width')), 4.)

        check_outline()
        a.show(3)
        self.assertFalse(c.find_withtag('rejection-outline'))
        self.assertTrue(self.wait(lambda: a.render_job is None))
        self.assertFalse(c.find_withtag('rejection-outline'))
        a.show(2)
        self.assertTrue(self.wait(lambda: a.render_job is None))
        check_outline()
        a.change_zoom(2.)
        self.assertTrue(self.wait(lambda: a.render_job is None))
        check_outline()
        self.root.geometry('1000x700')
        self.root.update()
        self.assertTrue(self.wait(lambda: a.render_job is None))
        check_outline()
        a.mark(False)
        self.assertFalse(c.find_withtag('rejection-outline'))
        a.mark(True)
        check_outline()
        self.assertTrue(a.save(False, confirm=False))
        self.assertEqual(a.current.state(2), 'Removed')
        check_outline()
        a.undo()
        self.assertTrue(self.wait(lambda: a.render_job is None))
        self.assertFalse(c.find_withtag('rejection-outline'))

    def test_search_filter_and_shortcuts(self):
        a=self.app
        self.root.focus_force(); a.canvas.focus_set(); self.root.update()
        a.canvas.event_generate('<Control-f>'); self.root.update()
        self.assertEqual(self.root.focus_get(),a.search_entry)
        a.search_var.set('ts_2'); a.search_entry.event_generate('<Return>'); self.root.update()
        self.assertEqual(a.current.path.stem,'TS_2')
        self.assertEqual(a.series_tree.get_children(),('1',))
        a.canvas.event_generate('<Home>'); self.root.update()
        self.assertEqual(a.current.angles[a.current.index],0.)
        a.canvas.event_generate('<BackSpace>'); self.root.update()
        self.assertEqual(a.current.path.stem,'TS_2')
        a.clear_search(); self.root.update()
        a.canvas.event_generate('<BackSpace>'); self.root.update()
        self.assertEqual(a.current.path.stem,'TS_1')
        a.mark(True)
        a.search_var.set('TS_2'); a.finish_search(); self.root.update()
        a.undo(); self.root.update()
        self.assertEqual(a.current.path.stem,'TS_1')
        self.assertFalse(a.search_var.get())
        self.assertFalse(a.current.rejected)
        a.search_var.set('not present'); self.assertTrue(self.wait(lambda: a.current is None))
        self.assertEqual(a.series_tree.get_children(),())
        a.clear_search(); self.root.update()
        self.assertIsNotNone(a.current)


if __name__ == '__main__':
    unittest.main()
