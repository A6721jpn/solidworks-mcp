"""Raster section comparison in millimetres. Requires cadquery-ocp, numpy, scipy, Pillow."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np
from scipy import ndimage

PITCH = .05


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mesh(path):
    from OCP.STEPControl import STEPControl_Reader
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRep import BRep_Tool
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopoDS import TopoDS
    from OCP.BRepCheck import BRepCheck_Analyzer

    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != 1 or not reader.TransferRoots():
        raise ValueError(f"STEP read failed: {path}")
    shape = reader.OneShape()
    solids = TopExp_Explorer(shape, TopAbs_SOLID)
    if not solids.More() or not BRepCheck_Analyzer(shape).IsValid():
        raise ValueError(f"Invalid solid: {path}")
    solids.Next()
    if solids.More():
        raise ValueError("Expected one solid")
    BRepMesh_IncrementalMesh(shape, .002, False, .065, True)
    faces = TopExp_Explorer(shape, TopAbs_FACE)
    chunks = []
    while faces.More():
        location = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(TopoDS.Face(faces.Current()), location)
        transform = location.Transformation()
        points = np.array([tri.Node(i+1).Transformed(transform).Coord()
                           for i in range(tri.NbNodes())])
        chunks.append(points[np.array([tri.Triangle(i+1).Get()
                                       for i in range(tri.NbTriangles())])-1])
        faces.Next()
    return np.concatenate(chunks) / PITCH - [.3471, .4713, .6137]


def slices(triangles, origin, size):
    # Half-open scanlines count shared vertices exactly once.
    t = triangles - origin
    low, high = t[:, :, 2].min(1), t[:, :, 2].max(1)
    nx, ny, nz = size
    packed = np.empty((nz, ny, (nx+7)//8), np.uint8)
    for z in range(nz):
        a = t[(low <= z) & (high > z)]
        b = np.roll(a, 1, axis=1)
        cross = (a[:,:,2] <= z) != (b[:,:,2] <= z)
        p, q = a[cross], b[cross]
        pts = p + (q-p)*((z-p[:,2])/(q[:,2]-p[:,2]))[:,None]
        u, v = pts[::2], pts[1::2]
        start = np.ceil(np.minimum(u[:,1], v[:,1])).astype(int)
        count = np.ceil(np.maximum(u[:,1], v[:,1])).astype(int) - start
        seg = np.repeat(np.arange(len(u)), count)
        y = np.arange(len(seg)) + (start-count.cumsum()+count)[seg]
        x = u[seg,0]+(y-u[seg,1])*(v[seg,0]-u[seg,0])/(v[seg,1]-u[seg,1])
        edges = np.zeros((ny, nx), np.uint8)
        np.bitwise_xor.at(edges, (y, np.ceil(x).astype(int)), 1)
        np.bitwise_xor.accumulate(edges, axis=1, out=edges)
        if edges[:,-1].any():
            raise ValueError(f"Open section at layer {z}")
        packed[z] = np.packbits(edges, axis=1)
    if not packed.any():
        raise ValueError("No sampled material")
    return packed


def raster(path, cache=None):
    if cache and cache.exists():
        with np.load(cache) as data:
            return data['origin'], data['grid']
    t = mesh(path)
    origin = np.floor(t.min((0,1))).astype(int)-2
    size = np.ceil(t.max((0,1))).astype(int)-origin+3
    if np.prod(size.astype(float)) > 2e9:
        raise ValueError("Grid too large")
    grid = slices(t, origin, size)
    if cache:
        np.savez(cache, origin=origin, grid=grid)
    return origin, grid


def layer(model, origin, size, z):
    base, grid = model
    x, y, k = base-origin
    out = np.zeros((size[1], size[0]), bool)
    if 0 <= z-k < len(grid):
        data = np.unpackbits(grid[z-k], axis=1)
        out[y:y+len(data), x:x+data.shape[1]] = data
    return out


def compare(models, changes, png):
    origin = np.minimum(models[0][0], models[1][0])
    size = np.maximum(*[o+np.array(g.shape[::-1])*[8,1,1] for o,g in models])-origin
    if np.prod(size.astype(float)) > 2e9:
        raise ValueError("Combined grid too large")
    offset = origin + [.3471, .4713, .6137]
    rules = []
    for change in changes:
        box = np.asarray(change['box'], float).reshape(2,3)
        limit = float(change.get('max_xy_mm', 0))
        if (not np.isfinite(box).all() or not (box[0]<box[1]).all()
                or not 0 <= limit <= 10 or not change['approval'].strip()
                or not change['name'].strip()):
            raise ValueError("Invalid change")
        rules.append((change['name'], box, int(limit/PITCH+1e-8)))
    image = np.zeros((size[1],size[0]), np.uint8)
    counts = [0]*len(rules)
    violations = {}
    for z in range(size[2]):
        a,b = [layer(m, origin, size, z) for m in models]
        if png:
            image[a|b] = np.maximum(image[a|b], 1)
        y,x = np.nonzero(a^b)
        if not len(x):
            continue
        xyz = (np.column_stack((x,y,np.full_like(x,z)))+offset)*PITCH
        # Suppress one-cell mesh jitter only if the opposite material is adjacent.
        def near(radius):
            adjacent = np.zeros(len(x), bool)
            for axis in (0,1):
                for sign in (-1,1):
                    xx = np.clip(x+sign*radius*axis,0,size[0]-1)
                    yy = np.clip(y+sign*radius*(1-axis),0,size[1]-1)
                    adjacent |= np.where(a[y,x], b[yy,xx], a[yy,xx])
            return adjacent
        remain = ~near(1)
        if png:
            image[y[remain],x[remain]] = np.maximum(image[y[remain],x[remain]], 2)
        for i,(_,box,radius) in enumerate(rules):
            take = remain & ((xyz>=box[0]) & (xyz<=box[1])).all(1)
            if radius:
                close = np.zeros(len(x), bool)
                for r in range(1,radius+1):
                    close |= near(r)
                take &= close
            counts[i] += int(take.sum())
            remain &= ~take
        if remain.any():
            image[y[remain],x[remain]] = 3
            for removed in (True, False):
                mask = remain & (a[y,x] == removed)
                if mask.any():
                    key = ('removed' if removed else 'added', int(np.floor(xyz[0,2])))
                    violations.setdefault(key, []).append(
                        np.column_stack((x[mask],y[mask],np.full(mask.sum(),z))))
    if png:
        from PIL import Image
        Image.fromarray(np.array([[255]*3,[200]*3,[40,140,220],[235,40,30]],np.uint8)[image[::-1]]).save(png)
    regions = []
    for (kind,_), chunks in violations.items():
        points = np.concatenate(chunks)
        projection = np.zeros_like(image)
        projection[points[:,1],points[:,0]] = 1
        labels,_ = ndimage.label(projection, np.ones((3,3)))
        ids = labels[points[:,1],points[:,0]]
        for group in np.split(points[ids.argsort()], np.cumsum(np.bincount(ids))[1:-1]):
            bounds = (np.array([group.min(0),group.max(0)])+offset)*PITCH
            regions.append(dict(kind=kind,box=bounds.round(4).tolist(), mm3=round(len(group)*PITCH**3,6)))
    return dict(approved=[(r[0],n) for r,n in zip(rules,counts)],
                outside=sorted(regions,key=lambda r:-r['mm3']))


def main():
    start = time.perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline',type=Path)
    parser.add_argument('candidate',type=Path)
    parser.add_argument('--changes',type=Path,required=True)
    parser.add_argument('--png',type=Path)
    args = parser.parse_args()
    manifest = args.changes.resolve()
    receipt = manifest.with_suffix('.pass.json')
    try:
        receipt.unlink(missing_ok=True)
        spec = json.loads(manifest.read_text(encoding='utf-8-sig'))
        paths = [manifest, args.baseline.resolve(), args.candidate.resolve()]
        if paths[1:] != [(manifest.parent/spec[k]).resolve() for k in ('baseline','candidate')]:
            raise ValueError("Declaration path mismatch")
        hashes = list(map(digest,paths))
        cache = manifest.parent/f'{hashes[1]}-{PITCH}-v1.npz'
        result = compare([raster(paths[1],cache),raster(paths[2])],spec['changes'],args.png)
        if hashes != list(map(digest,paths)):
            raise ValueError("Inputs changed during comparison")
        if not result['outside']:
            receipt.write_text(json.dumps(dict(hashes=hashes, time=time.time())),encoding='utf-8')
        print(json.dumps(dict(seconds=round(time.perf_counter()-start,2),**result)))
        return int(bool(result['outside']))
    except Exception as exc:
        print(str(exc),file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
