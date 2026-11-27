"""C2 option A: the source-alignment tolerance admits the 14NE15* offset and nothing much larger."""
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from shade_watch.engine import spatial, v1


def _write(path, left, top):
    with rasterio.open(path, 'w', driver='GTiff', width=8, height=6, count=1, dtype='float32',
                       crs='EPSG:2326', nodata=-9999, transform=from_origin(left, top, .5, .5)) as ds:
        ds.write(np.ones((6, 8), np.float32), 1)


def test_tolerance_value():
    # 1e-6 pixel; the 14NE15* origins are 9.4e-8 m = 1.9e-7 pixel off the lattice (D-008).
    assert v1.ALIGNMENT_TOLERANCE_PX == 1e-6
    assert 9.4e-8 / .5 < v1.ALIGNMENT_TOLERANCE_PX


def test_frozen_spatial_index_stays_strict(tmp_path):
    # spatial.py is a horizon-cache-key file and is not changed; only v1.index_sources is tolerant.
    _write(tmp_path/'a.tif', 800000, 820003)
    _write(tmp_path/'b.tif', 800004 + 9.4e-8, 820003 + 1e-8)
    with pytest.raises(ValueError, match='alignment'):
        spatial.inventory(sorted(tmp_path.glob('*.tif')))
    assert len(v1.index_sources(tmp_path)) == 2


def test_sub_tolerance_contact_is_not_an_overlap(tmp_path):
    # The real offset pushes the tile 9.4e-8 m into its eastern neighbour.
    _write(tmp_path/'a.tif', 800000 + 9.4e-8, 820003 + 1e-8)
    _write(tmp_path/'b.tif', 800004, 820003)
    _write(tmp_path/'c.tif', 800000, 820006)
    assert len(v1.index_sources(tmp_path)) == 3
    _write(tmp_path/'d.tif', 800003.5, 820003)  # a real one-pixel overlap
    with pytest.raises(ValueError, match='overlapping'):
        v1.index_sources(tmp_path)


@pytest.mark.parametrize('offset_m, accepted', [
    (0.0, True), (9.4e-8, True), (4.9e-7, True), (5.1e-7, False), (1e-4, False), (.25, False)])
def test_offsets_inside_tolerance_are_indexed(tmp_path, offset_m, accepted):
    _write(tmp_path/'a.tif', 800000, 820003)
    _write(tmp_path/'b.tif', 800004 + offset_m, 820003 + offset_m)
    if accepted:
        assert len(v1.index_sources(tmp_path)) == 2
    else:
        with pytest.raises(ValueError, match='alignment|lattice'):
            v1.index_sources(tmp_path)
