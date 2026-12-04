"""Synthetic v1.7 regressions; no experimental datasets or network required."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import tkinter as tk
import numpy as np
import warp_tilt_curator as w
from test_curator import fixture
from test_qc import xml


class NewQC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'WARP_CURATOR_CACHE':str(self.root/'cache')}); self.env.start(); self.addCleanup(self.env.stop)

    def test_sustained_run_and_smooth_control(self):
        a = np.linspace(-60,60,41)
        v = [(100*np.cos(np.deg2rad(x)),3.,.3,.2,4+abs(x)/30,1.,2+.01*x,.15) for x in a]
        self.assertFalse(any(w.sustained_flags(a,v,w.quality_flags(a,v))))
        for i in range(14,20): v[i] = (*v[i][:4],20.,*v[i][5:])
        self.assertFalse(any(w.quality_flags(a,v)))
        self.assertEqual([i for i,f in enumerate(w.sustained_flags(a,v,w.quality_flags(a,v))) if f],list(range(14,20)))
        self.assertFalse(any(w.sustained_flags(a,[(None,)*8]*41,[()]*41)))

    def test_dataset_scan_no_mrc_and_cross_series_flags(self):
        paths=[]
        for i in range(9):
            (self.root/str(i)).mkdir()
            star, stack, _ = fixture(self.root/str(i),angles=tuple(range(-12,13,3)))
            paths.append(star); frames=star.parent.parent/'frames'; frames.mkdir()
            for r in w.Tomostar.read(star).rows:
                (frames/(w.movie_stem(r.movie)+'.xml')).write_text(xml(res=20 if i==8 else 4))
        before=[p.read_bytes() for p in paths]
        with patch.object(w.mrcfile,'mmap',side_effect=AssertionError('XML-only')):
            rows=w.scan_dataset(paths,'',threading.Event())
        self.assertEqual([r['flags'] for r in rows],[[]]*8+[['CTF']]); self.assertEqual(before,[p.read_bytes() for p in paths])
        stop=threading.Event(); stop.set(); self.assertIsNone(w.scan_dataset(paths,'',stop))
        # Do not classify a series with very incomplete metadata.
        rows[-1]['coverage'][0]=.1; self.assertFalse(any(w.dataset_flags(rows)))

    def test_persistent_xml_cache_invalidated(self):
        star,_,_=fixture(self.root); frames=self.root/'frames'; frames.mkdir()
        movie=w.Tomostar.read(star).rows[0].movie; path=frames/'tilt 0.xml'; path.write_text(xml(4))
        self.assertEqual(w.cached_xml(w.DiskCache(),'',movie,star.parent)[0],4)
        with patch.object(w,'warp_xml_metrics',side_effect=AssertionError('cache miss')):
            self.assertEqual(w.cached_xml(w.DiskCache(),'',movie,star.parent)[0],4)
        path.write_text(xml(13)); self.assertEqual(w.cached_xml(w.DiskCache(),'',movie,star.parent)[0],13)
        path.unlink(); self.assertEqual(w.cached_xml(w.DiskCache(),'',movie,star.parent),(None,)*4)

    def test_persistent_image_metrics_across_workers(self):
        star,stack,_=fixture(self.root)
        for k in range(2):
            worker=w.QualityWorker()
            try:
                if k: ctx=patch.object(w,'quality_metrics',side_effect=AssertionError('recomputed'))
                else: ctx=patch.object(w,'quality_metrics',wraps=w.quality_metrics)
                with ctx:
                    gen=worker.request(stack,w.signature(stack),4)
                    g,v,e=worker.results.get(timeout=5)
                    self.assertEqual(g,gen); self.assertIsNone(e); self.assertEqual(len(v),4)
            finally: worker.close(); worker.worker.join(5)
        # Read-only / invalid cache path never disables QC.
        bad=self.root/'not-a-dir'; bad.write_text('file')
        with patch.dict(os.environ,{'WARP_CURATOR_CACHE':str(bad)}):
            cache=w.DiskCache(); cache.put('x',b'x'); self.assertIsNone(cache.get('x'))

    def test_gui_render_plot_montage_and_dataset(self):
        star,stack,_=fixture(self.root,angles=tuple(range(-30,31,5)))
        frames=self.root/'frames'; frames.mkdir()
        for i,r in enumerate(w.Tomostar.read(star).rows): (frames/(w.movie_stem(r.movie)+'.xml')).write_text(xml(20 if i==4 else 4))
        try: root=tk.Tk()
        except tk.TclError: self.skipTest('No Tk display')
        app=w.App(root); app.stars.set(str(star.parent)); app.stacks.set(str(stack.parent.parent)); app.preload_enabled.set(False); app.load_folders()
        def wait(pred):
            end=time.monotonic()+8
            while time.monotonic()<end:
                root.update()
                if pred(): return True
                time.sleep(.015)
            return False
        try:
            self.assertTrue(wait(lambda: app.render_job is None and bool(app.render_cache)))
            item=app.canvas.find_withtag('tilt-image'); old=app.photo
            with patch.object(w,'pixels',side_effect=AssertionError('render miss')),patch.object(w,'limits',side_effect=AssertionError('contrast miss')):
                app.render()
                self.assertEqual(item,app.canvas.find_withtag('tilt-image'))
                self.assertIsNot(old,app.photo)
            app.open_quality(); self.assertTrue(wait(lambda: len(app.qc_tree.get_children())==13 and bool(getattr(app,'plot_points',[]))))
            self.assertEqual(app.plot_axis.get(), 'Dose')
            def plot_labels():
                c = app.plot_canvas
                return [c.itemcget(i, 'text') for i in c.find_all() if c.type(i) == 'text']
            self.assertIn('Accumulated dose (e⁻/Å²)', plot_labels())
            app.plot_axis.set('Angle'); app.draw_quality_plot()
            self.assertIn('Tilt angle (°)', plot_labels())
            app.plot_axis.set('Dose'); app.draw_quality_plot(); x,y,i=app.plot_points[4]
            app.select_plot_tilt(SimpleNamespace(x=x,y=y)); self.assertEqual(app.current.index,4)
            app.close_quality(); app.open_dataset_qc(); self.assertTrue(wait(lambda: len(app.dataset_tree.get_children())==1))
            app.sort_dataset_qc('motion'); app.dataset_tree.selection_set('0'); app.open_dataset_selection(); self.assertEqual(app.current.path,star)
            app.close_dataset_qc(); app.open_montage(); self.assertTrue(wait(lambda:len(app.montage_tiles)==13)); app.close_montage()
            with patch.object(w,'pixels',side_effect=AssertionError('thumbnail cache miss')):
                app.open_montage(); self.assertTrue(wait(lambda:len(app.montage_tiles)==13)); app.close_montage()
            self.assertFalse(app.current.rejected)
        finally: app.shutdown()

if __name__=='__main__': unittest.main()
