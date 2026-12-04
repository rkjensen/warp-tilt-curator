"""Optional per-tilt QC CPU benchmark, independent of Tk and disk cache.
Usage: python benchmark_v18.py /path/to/curator/version
For navigation and dataset XML benchmarks, use benchmark_v17.py.
"""
import json
import statistics
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(sys.argv[1]).resolve()))
import numpy as np
import warp_tilt_curator as w

rng=np.random.default_rng(42)
a=np.arange(-60,61,3,dtype=float)
order=sorted(range(len(a)),key=lambda i:(abs(a[i]),a[i]<0))
dose=np.empty(len(a)); dose[order]=np.arange(len(a))*3+3
images=rng.normal(size=(len(a),256,256)).astype('f4')
new=hasattr(w,'combined_flags')
metrics=[]; flags=[]
for _ in range(3):
    start=time.perf_counter()
    v=[w.quality_metrics(img,True) if new else w.quality_metrics(img) for img in images]
    metrics.append(1000*(time.perf_counter()-start))
    rows=[tuple(row[:4])+(4+.0005*x*x+.02*d,1+3*np.exp(-d/10),2+.01*x,.15)+tuple(row[4:]) for row,x,d in zip(v,a,dose)]
    start=time.perf_counter()
    if new: w.combined_flags(a,rows,dose)
    else: w.sustained_flags(a,rows,w.quality_flags(a,rows))
    flags.append(1000*(time.perf_counter()-start))
print(json.dumps(dict(version=w.APP,images=len(a),image_metrics_ms=round(statistics.median(metrics),2),flags_ms=round(statistics.median(flags),2))))
