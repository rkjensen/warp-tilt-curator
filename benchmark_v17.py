"""Run against a chosen module directory, with locally stored synthetic stacks.
Usage: xvfb-run -a python benchmark_v17.py /path/to/curator/version
"""
import sys, os, time, tempfile, shutil, threading, statistics, json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import warp_tilt_curator as w
import numpy as np, mrcfile, tkinter as tk
from test_curator import fixture
from test_qc import xml

def measure(fn,n):
    out=[]
    for i in range(n):
        start=time.perf_counter();fn(i);out.append((time.perf_counter()-start)*1000)
    return round(statistics.median(out),3)

with tempfile.TemporaryDirectory() as d:
    p=Path(d); os.environ['WARP_CURATOR_CACHE']=str(p/'cache')
    star,stack,_=fixture(p,angles=tuple(range(-60,61,6)))
    rng=np.random.default_rng(42)
    with mrcfile.new(str(stack),overwrite=True) as f: f.set_data(rng.normal(size=(21,1024,1024)).astype('f4'))
    for i in range(2,357):
        name=f'TS_{i:04d}'; new=star.with_name(name+'.tomostar')
        new.write_bytes(star.read_bytes().replace(b'../frames/',f'../frames/{name}/'.encode()))
        os.link(stack,stack.with_name(name+'.st')); shutil.copyfile(stack.with_suffix('.rawtlt'),stack.with_name(name+'.rawtlt'))
    root=tk.Tk(); root.geometry('1250x820'); app=w.App(root); app.stars.set(str(star.parent)); app.stacks.set(str(stack.parent.parent)); app.preload_enabled.set(False); app.load_folders(); root.update()
    def render():
        if app.render_job is not None: root.after_cancel(app.render_job); app.render_job=None
        app.render(); root.update_idletasks()
    def tilt(i): app.show(i%21); render()
    render(); cold=measure(tilt,21); warm=measure(tilt,63)
    def series(i): app.go_series(i+1); render()
    sw=measure(series,40)
    app.shutdown()
    result={'version':w.APP,'cold_tilt_ms':cold,'revisited_tilt_ms':warm,'new_series_ms':sw}
    if hasattr(w,'scan_dataset'):
        paths=sorted(star.parent.glob('*.tomostar'))
        for path in paths:
            for r in w.Tomostar.read(path).rows:
                x=w.movie_xml_path(r.movie,path.parent); x.parent.mkdir(parents=True,exist_ok=True); x.write_text(xml(4+abs(r.angle)/30))
        for label in ('cold_xml_s','cached_xml_s'):
            start=time.perf_counter(); rows=w.scan_dataset(paths,'',threading.Event()); result[label]=round(time.perf_counter()-start,3); assert len(rows)==356
    print(json.dumps(result))
