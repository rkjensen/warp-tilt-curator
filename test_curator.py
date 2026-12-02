import tempfile
import time
import unittest
from pathlib import Path
import numpy as np
import mrcfile
from warp_tilt_curator import (Tomostar, ReviewError, match_rows, discover,
    atomic_edit, backup_paths, read_angles, pixels, archive_series, restore_deleted_series,
    ReviewStore, Preloader)

HEADER = 'data_\n\nloop_\n_wrpMovieName #1\n_wrpAngleTilt #2\n_wrpAxisAngle #3\n_wrpDose #4\n_wrpAverageIntensity #5\n_wrpMaskedFraction #6\n'


def fixture(root, angles=(0, 3.001, -3, 6), indices=None):
    stars = root / 'tomostar'; stars.mkdir()
    stacks = root / 'tiltstack' / 'TS_1'; stacks.mkdir(parents=True)
    star = stars / 'TS_1.tomostar'
    rows = [f'"../frames/tilt {i}.eer"   {a}  -93  {2.5 * (i+1)}  3.854  0.000\n' for i, a in enumerate(angles)]
    star.write_bytes((HEADER + ''.join(rows) + '# end\n').replace('\n', '\r\n').encode())
    if indices is None: indices = list(range(len(angles)))
    stack = stacks / 'TS_1.st'
    with mrcfile.new(str(stack), overwrite=True) as f:
        f.set_data(np.arange(len(indices) * 32 * 48, dtype=np.float32).reshape(len(indices),32,48))
        f.voxel_size = 8
    stack.with_suffix('.rawtlt').write_text(''.join(f'{angles[i]:.2f}\n' for i in indices))
    return star, stack, rows


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
    def tearDown(self):
        self.tmp.cleanup()
    def series(self, star, stack):
        s, = discover(star.parent, stack.parent.parent)
        s.load()
        return s
    def test_backup_exact_row_removal_and_reopen(self):
        star, stack, rows = fixture(self.root)
        original = star.read_bytes()
        origstack = stack.read_bytes()
        s = self.series(star, stack)
        self.assertEqual([r.angle for r in s.mapping], [0, 3.001, -3, 6])
        s.rejected.add(s.mapping[1].movie)
        backup = s.save()
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(star.read_bytes(), original.replace(rows[1].replace('\n','\r\n').encode(), b''))
        self.assertEqual(stack.read_bytes(), origstack)
        self.assertEqual(s.state(1), 'Removed')
        again = self.series(star, stack)
        self.assertTrue(again.from_backup)
        self.assertEqual(again.state(1), 'Removed')
        again.rejected.add(again.mapping[2].movie)
        again.save()
        self.assertEqual(len(backup_paths(star)), 2)
        self.assertEqual([r.dose for r in Tomostar.read(star).rows], [2.5, 10.])
        atomic_edit(star, star.read_bytes(), original)
        self.assertEqual(star.read_bytes(), original)
        self.assertEqual(len(backup_paths(star)), 3)
    def test_subset_leaves_unrepresented_tilts(self):
        star, stack, _ = fixture(self.root, indices=[0,2,3])
        s = self.series(star, stack)
        self.assertEqual([r.angle for r in s.mapping], [0,-3,6])
        s.rejected.add(s.mapping[1].movie)
        s.save()
        self.assertEqual([r.angle for r in Tomostar.read(star).rows], [0,3.001,6])
    def test_ambiguous_partial(self):
        star, stack, _ = fixture(self.root, angles=(0,0.001,3), indices=[0,2])
        with self.assertRaisesRegex(ReviewError, 'Ambiguous'):
            self.series(star,stack)
        self.assertFalse(backup_paths(star))
    def test_mismatch_and_count(self):
        star, stack, _ = fixture(self.root)
        angles = stack.with_suffix('.rawtlt')
        angles.write_text('0\n-3\n3\n6\n')
        self.assertEqual([r.angle for r in self.series(star,stack).mapping], [0,-3,3.001,6])
        angles.write_text('0\n-3\n3.1\n6\n')
        with self.assertRaisesRegex(ReviewError, 'No matching'):
            self.series(star,stack)
        angles.write_text('0\n3\n')
        with self.assertRaisesRegex(ReviewError, 'stack images'):
            self.series(star,stack)
    def test_concurrent_edit(self):
        star, stack, _ = fixture(self.root)
        s = self.series(star, stack)
        s.rejected.add(s.mapping[0].movie)
        star.write_bytes(star.read_bytes() + b'# changed\n')
        with self.assertRaisesRegex(ReviewError, 'changed'):
            s.save()
        self.assertFalse(backup_paths(star))
    def test_no_empty_series(self):
        star, stack, _ = fixture(self.root)
        s = self.series(star, stack)
        s.rejected.update(s.present)
        with self.assertRaisesRegex(ReviewError, 'every tilt'):
            s.save()
    def test_unsupported_syntax(self):
        star, stack, _ = fixture(self.root)
        star.write_bytes(star.read_bytes() + b'loop_\n_new #1\n1\n')
        with self.assertRaises(ReviewError):
            Tomostar.read(star)
    def test_delete_and_restore_series(self):
        star, stack, _ = fixture(self.root)
        original = star.read_bytes()
        stack_bytes = stack.read_bytes()
        archive = archive_series(star, original)
        self.assertFalse(star.exists())
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(stack.read_bytes(), stack_bytes)
        self.assertEqual(discover(star.parent, stack.parent.parent), [])
        self.assertEqual(restore_deleted_series(star.parent, archive), star)
        self.assertEqual(star.read_bytes(), original)
        self.assertEqual(archive.read_bytes(), original)
        with self.assertRaisesRegex(ReviewError, 'already exists'):
            restore_deleted_series(star.parent, archive)
        second = archive_series(star, original)
        self.assertNotEqual(second, archive)
        self.assertEqual(archive.read_bytes(), original)

    def test_delete_rejects_external_edit(self):
        star, _, _ = fixture(self.root)
        original = star.read_bytes()
        star.write_bytes(original + b'# changed\n')
        with self.assertRaisesRegex(ReviewError, 'changed'):
            archive_series(star, original)
        self.assertTrue(star.exists())
        self.assertFalse(list(star.parent.glob('tomostar_backups/*/*.deleted')))

    def test_persistent_review_and_invalidation(self):
        star, stack, _ = fixture(self.root)
        s = self.series(star, stack)
        store = ReviewStore(star.parent)
        self.assertFalse(store.reviewed(s))
        store.set(s, True)
        self.assertTrue(ReviewStore(star.parent).reviewed(s))
        original = star.read_bytes()
        star.write_bytes(original + b'# external change\n')
        self.assertFalse(ReviewStore(star.parent).reviewed(s))
        star.write_bytes(original)
        angles = stack.with_suffix('.rawtlt')
        angles.write_text(angles.read_text() + '# external change\n')
        self.assertFalse(ReviewStore(star.parent).reviewed(s))
        store.set(s, False)
        self.assertFalse(ReviewStore(star.parent).reviewed(s))

    def test_preload_bounded_and_exact(self):
        _, stack, _ = fixture(self.root)
        size = 32 * 48 * 4
        loader = Preloader(budget=2 * size)
        try:
            loader.request(stack, 2)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with loader.cv:
                    if loader.cache and len(loader.cache[2]) == 2:
                        break
                time.sleep(.01)
            cached = loader.take(stack)
            self.assertEqual(set(cached), {2, 3})
            with mrcfile.mmap(str(stack), mode='r') as f:
                np.testing.assert_array_equal(cached[2], f.data[2])
            self.assertLessEqual(sum(a.nbytes for a in cached.values()), 2 * size)
        finally:
            loader.close()
            loader.worker.join(5)

    def test_preload_discards_stale_stack(self):
        _, stack, _ = fixture(self.root)
        loader = Preloader()
        try:
            loader.request(stack)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with loader.cv:
                    if loader.cache and len(loader.cache[2]) == 4:
                        break
                time.sleep(.01)
            with stack.open('ab') as f:
                f.write(b'x')
            self.assertEqual(loader.take(stack), {})
        finally:
            loader.close()
            loader.worker.join(5)

    def test_display(self):
        image = np.arange(600, dtype=np.float32).reshape(20,30)
        p = pixels(image, 15, 10)
        self.assertEqual(len(p), len(b'P5\n15 10\n255\n') + 150)
        self.assertEqual(pixels(np.ones((10,10)), 3, 3)[-9:], bytes(9))

if __name__ == '__main__': unittest.main()
