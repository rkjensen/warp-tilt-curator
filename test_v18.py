"""Synthetic v1.8 regression tests. No network or experimental data required."""
import csv
import json
import os
import shutil
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import warp_tilt_curator as w
from test_curator import fixture
from test_qc import xml


class V18Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir=Path(self.tmp.name)
        env=patch.dict(os.environ,{'WARP_CURATOR_CACHE':str(self.dir/'cache')}); env.start(); self.addCleanup(env.stop)

    def test_dose_aware_smooth_and_corrupted_run(self):
        a=np.arange(-60,61,3,dtype=float)
        order=sorted(range(len(a)),key=lambda i:(abs(a[i]),a[i]<0))
        dose=np.empty(len(a)); dose[order]=np.arange(len(a))*3+3
        values=[(100+.01*x*x,3,.6-.003*d,.2,4+.0005*x*x+.02*d,1+3*np.exp(-d/10),2+.01*x,.15,None) for x,d in zip(a,dose)]
        self.assertTrue(any(w.combined_flags(a,values,())))  # angle-only sees expected early motion
        self.assertFalse(any(w.combined_flags(a,values,dose)))
        for i in range(13,19): values[i]=(*values[i][:4],20.,*values[i][5:])
        flags=w.combined_flags(a,values,dose)
        self.assertEqual([i for i,f in enumerate(flags) if 'CTF fit' in f],list(range(13,19)))
        self.assertTrue(all(set(f2)<=set(f1) for f1,f2 in zip(w.combined_flags(a,values,dose,2),w.combined_flags(a,values,dose,6))))

    def test_ice_peak_controls_and_two_peak_pairs(self):
        n=256; rng=np.random.default_rng(42); y,x=np.indices((n,n)); noise=rng.normal(size=(n,n))
        single=noise+2*np.sin(2*np.pi*x*.25)
        two=single+2*np.sin(2*np.pi*(x+y)*.19)
        for image in (noise,single,x+y): self.assertLess(w.quality_metrics(image,True)[-1],14)
        score=w.quality_metrics(two,True)[-1]; self.assertGreater(score,14)
        self.assertIsNone(w.quality_metrics(np.ones((32,32)),True)[-1])
        self.assertIn('Ice-like peaks',w.combined_flags([0],[(None,)*8+(score,)])[0])

    def test_batch_preview_and_stale_guard(self):
        star,stack,_=fixture(self.dir,angles=(-6.,-3.,0.,3.,6.),indices=(0,2,3,4))
        s,=w.discover(star.parent,stack.parent.parent); original=star.read_bytes()
        snaps=[(star,stack,frozenset(),None)]
        plans=w.batch_preview(snaps,'Angle outside range',-3,3,'',False,threading.Event())
        self.assertEqual(len(plans[0]['movies']),2); self.assertEqual(plans[0]['remaining'],2)
        self.assertEqual(star.read_bytes(),original); self.assertIsNone(s.doc)
        self.assertEqual(len(w.validate_batch(plans,[s],'')),1)
        all_bad=w.batch_preview(snaps,'Dose above',0,0,'',False,threading.Event())
        self.assertIn('every represented',all_bad[0]['error'])
        star.write_bytes(original+b'# external\n')
        with self.assertRaises(w.ReviewError): w.validate_batch(plans,[s],'')
        stop=threading.Event(); stop.set(); self.assertIsNone(w.batch_preview(snaps,'Dose above',0,5,'',False,stop))

    def test_xml_batch_missing_and_changed_metadata(self):
        star,stack,_=fixture(self.dir); s,=w.discover(star.parent,stack.parent.parent)
        frames=self.dir/'frames'; frames.mkdir(); p=frames/'tilt 1.xml'; p.write_text(xml(20))
        plans=w.batch_preview([(star,stack,frozenset(),None)],'CTF resolution worse than',0,10,'',False,threading.Event())
        self.assertEqual(plans[0]['missing'],3); self.assertEqual(len(plans[0]['movies']),1)
        p.write_text(xml(4))
        with self.assertRaisesRegex(w.ReviewError,'XML changed'): w.validate_batch(plans,[s],'')

    def test_history_committed_edits_and_restore(self):
        star,stack,_=fixture(self.dir); s,=w.discover(star.parent,stack.parent.parent); s.load(); original=s.doc.raw
        movie=s.mapping[1].movie; s.rejected.add(movie); s.save()
        w.atomic_edit(star,star.read_bytes(),original)
        archive=w.archive_series(star,star.read_bytes()); w.restore_deleted_series(star.parent,archive)
        events=[json.loads(line) for line in (star.parent/w.HISTORY_FILE).read_text().splitlines()]
        self.assertEqual([e['operation'] for e in events],['Edit','Edit','Archive series','Restore series'])
        self.assertEqual(events[0]['changes'][0]['movie'],movie); self.assertEqual(events[1]['changes'][0]['action'],'Restored')
        out=self.dir/'history.csv'; self.assertEqual(w.export_history(star.parent,out),10)
        with out.open() as f: self.assertEqual(len(list(csv.DictReader(f))),10)

    def test_gui_sensitivity_batch_export_and_sort(self):
        star,stack,_=fixture(self.dir,angles=tuple(range(-30,31,5)))
        for n in ('TS_2','TS_3'):
            for p in (star,stack,stack.with_suffix('.rawtlt')): shutil.copyfile(p,p.with_name(n+p.suffix))
        frames=self.dir/'frames'; frames.mkdir()
        for i,r in enumerate(w.Tomostar.read(star).rows): (frames/(w.movie_stem(r.movie)+'.xml')).write_text(xml(20 if i==4 else 4))
        try: root=tk.Tk()
        except tk.TclError: self.skipTest('No Tk display')
        app=w.App(root); app.stars.set(str(star.parent)); app.stacks.set(str(stack.parent.parent)); app.preload_enabled.set(False); app.load_folders()
        def wait(pred):
            end=time.monotonic()+10
            while time.monotonic()<end:
                root.update()
                if pred(): return True
                time.sleep(.015)
            return False
        try:
            app.open_quality(); self.assertTrue(wait(lambda:len(app.qc_tree.get_children())==13))
            old=app.plot_values; self.assertEqual(len(old[0]),9)
            with patch.object(w,'quality_metrics',side_effect=AssertionError('recomputed')),patch.object(w,'cached_xml',side_effect=AssertionError('XML reread')):
                app.sensitivity.set('10'); app.apply_sensitivity()
                self.assertTrue(wait(lambda:app.plot_values is not None and app.qc_poll is None))
                self.assertEqual(old,app.plot_values)
            app.close_quality()
            app.qc_sort_rows={str(s.path):dict(medians=[c,1,1,1],error='',matched=13,flags=[]) for s,c in zip(app.series,(5,10,7))}
            app.sort_var.set('Worst CTF'); app.sort_main_qc(); self.assertEqual(app.visible_indices(),[1,2,0])
            app.go_series(1); app.step_series(1); self.assertIs(app.current,app.series[2]); app.step_series(-1); self.assertIs(app.current,app.series[1])
            app.open_batch(); app.batch_lower.set('-20'); app.batch_upper.set('20'); app.start_batch()
            self.assertTrue(wait(lambda:app.batch_plans is not None)); before=[s.path.read_bytes() for s in app.series]
            self.assertFalse(app.dirty())
            with patch.object(w.messagebox,'askyesno',return_value=True): app.apply_batch()
            self.assertEqual([len(s.rejected) for s in app.series],[4,4,4]); self.assertEqual(before,[s.path.read_bytes() for s in app.series])
            dest=self.dir/'curation.csv'; self.assertEqual(app.export_tilts(dest),39)
            with dest.open() as f: rows=list(csv.DictReader(f))
            self.assertEqual(sum(r['state']=='Pending rejection' for r in rows),12)
            app.undo(); self.assertEqual(sum(len(s.rejected) for s in app.series),8)
            self.assertTrue(app.save(True,confirm=False)); self.assertEqual(sum(len(w.Tomostar.read(s.path).rows) for s in app.series),31)
        finally: app.shutdown()

if __name__=='__main__': unittest.main()
