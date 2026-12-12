#!/usr/bin/env python3
"""Builds DriveLine's map of a country from an OpenStreetMap extract (.osm.pbf).

The map is cut into tiles of 0.008 x 0.008 degrees (about 900 x 640 m in Romania), the same tiles
the app draws. Tiles are grouped into blocks of 32 x 32 tiles (about 28 x 20 km); each block is one
file the app downloads when you drive into it, and keeps for offline use.

Block file (.dlb):
  4 bytes  b"DLB1"
  4 bytes  index length (little-endian)
  index    JSON {"t": {"<ty>_<tx>": [offset, length], ...}}, offsets from the end of the index
  data     one gzip'd JSON document per tile

Tile JSON (compact; the app turns it back into its usual shape):
  {"v": 2, "w": [...ways], "a": [...areas], "n": [...nodes]}
  way:  {"i": id, "t": {tags}, "n": [node ids, delta-coded], "g": [lat, lon, dlat, dlon, ...] in 1e-6 deg}
  area: {"t": {tags}, "r": [[ring as in "g"], ...]}   (the first ring is outer; evenodd fill)
  node: {"i": id, "t": {tags}, "g": [lat, lon]}

Usage: build_pack.py <in.osm.pbf> <out dir> [south west north east]
"""
import gzip, json, math, os, re, sys, time
from collections import defaultdict

import osmium
from shapely.geometry import Polygon, LineString, box as sbox
from shapely.validation import make_valid

TS = 0.008                      # tile size in degrees (must match the app)
BLK = 32                        # tiles per block side
E6 = 1e6

DRIVE = re.compile(r'^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|service)(_link)?$')
ROAD_TAGS = {'highway', 'oneway', 'lanes', 'lanes:forward', 'lanes:backward', 'junction', 'bridge', 'tunnel', 'covered', 'layer',
             'maxspeed', 'maxspeed:forward', 'maxspeed:backward', 'name', 'ref', 'service', 'area', 'turn:lanes', 'turn:lanes:forward',
             'turn:lanes:backward', 'destination', 'destination:ref', 'lit', 'sidewalk', 'surface', 'toll', 'access', 'motor_vehicle'}
BLD_TAGS = {'building', 'height', 'building:levels', 'roof:shape', 'roof:colour', 'building:colour', 'min_height', 'building:min_level'}
LAND_KEYS = {'landuse', 'natural', 'leisure', 'amenity', 'waterway', 'parking'}
LAND_OK = {
    'landuse': {'forest', 'grass', 'meadow', 'recreation_ground', 'village_green', 'farmland', 'farmyard', 'orchard', 'vineyard', 'residential',
                'industrial', 'commercial', 'retail', 'railway', 'construction', 'brownfield', 'greenfield', 'quarry', 'cemetery', 'allotments',
                'reservoir', 'basin'},
    'natural': {'water', 'wood', 'scrub', 'grassland', 'heath', 'sand', 'beach', 'bare_rock', 'wetland'},
    'leisure': {'park', 'garden', 'pitch', 'golf_course', 'playground', 'sports_centre'},
    'amenity': {'parking'},
    'waterway': {'riverbank'},
}
NODE_HW = {'traffic_signals', 'stop', 'give_way', 'crossing', 'street_lamp', 'speed_camera', 'motorway_junction'}
NODE_TAGS = {'highway', 'crossing', 'direction', 'traffic_signals:direction', 'maxspeed', 'ref', 'name'}
# important places: drawn as a pin, and their building is tinted (the app has the same list in build.js)
POI_TAGS = {'amenity', 'shop', 'healthcare', 'railway', 'public_transport', 'name', 'brand'}


def poi_of(t):
    a, sh = t.get('amenity'), t.get('shop')
    if a in ('fuel', 'charging_station', 'hospital', 'police', 'fire_station', 'pharmacy', 'bus_station'):
        return True
    if t.get('healthcare') == 'hospital' or sh in ('supermarket', 'mall', 'department_store'):
        return True
    return t.get('railway') == 'station' and t.get('station') not in ('subway', 'light_rail', 'funicular')


LINE = {('waterway', 'river'), ('waterway', 'stream'), ('waterway', 'canal'), ('railway', 'rail'), ('railway', 'light_rail'),
        ('railway', 'tram'), ('barrier', 'guard_rail')}
LINE_TAGS = {'waterway', 'railway', 'barrier', 'bridge', 'tunnel', 'layer', 'name', 'usage', 'service'}


def tile_of(lat, lon):
    return math.floor(lat / TS), math.floor(lon / TS)


def pick(tags, keep):
    return {k: v for k, v in tags if k in keep}


def enc_coords(pts):
    out, plat, plon = [], 0, 0
    for k, (lat, lon) in enumerate(pts):
        a, b = round(lat * E6), round(lon * E6)
        out += [a - plat, b - plon] if k else [a, b]
        plat, plon = a, b
    return out


def enc_ids(ids):
    out, p = [], 0
    for k, i in enumerate(ids):
        out.append(i - p if k else i)
        p = i
    return out


def tiles_touched(pts):
    """tiles a polyline passes through (vertices plus points every ~half a tile)"""
    ks = set()
    for k, (lat, lon) in enumerate(pts):
        ks.add(tile_of(lat, lon))
        if k:
            plat, plon = pts[k - 1]
            n = int(max(abs(lat - plat), abs(lon - plon)) / (TS / 3))
            for j in range(1, n + 1):
                u = j / (n + 1)
                ks.add(tile_of(plat + (lat - plat) * u, plon + (lon - plon) * u))
    return ks


class Spool:
    """features grouped by block, spooled to disk so a whole country fits in memory"""

    def __init__(self, d):
        self.d = d
        os.makedirs(d, exist_ok=True)
        self.buf = defaultdict(list)
        self.n = 0

    def put(self, ty, tx, kind, obj):
        b = (ty // BLK, tx // BLK)
        self.buf[b].append(f'{ty}_{tx}\t{kind}\t{json.dumps(obj, separators=(",", ":"), ensure_ascii=False)}\n')
        self.n += 1
        if self.n >= 400000:
            self.flush()

    def flush(self):
        for (by, bx), lines in self.buf.items():
            with open(f'{self.d}/{by}_{bx}.txt', 'a', encoding='utf-8') as f:
                f.writelines(lines)
        self.buf.clear()
        self.n = 0


class Handler(osmium.SimpleHandler):
    def __init__(self, spool, bbox):
        super().__init__()
        self.sp = spool
        self.bbox = bbox
        self.count = defaultdict(int)

    def inside(self, lat, lon):
        s, w, n, e = self.bbox
        return s <= lat <= n and w <= lon <= e

    def node(self, n):
        hw = n.tags.get('highway')
        poi = hw not in NODE_HW and poi_of(n.tags)
        if (hw not in NODE_HW and not poi) or not n.location.valid():
            return
        lat, lon = n.location.lat, n.location.lon
        if not self.inside(lat, lon):
            return
        ty, tx = tile_of(lat, lon)
        self.sp.put(ty, tx, 'n', {'i': n.id, 't': pick(n.tags, POI_TAGS if poi else NODE_TAGS), 'g': [round(lat * E6), round(lon * E6)]})
        self.count['pois' if poi else 'nodes'] += 1

    def way(self, w):
        t = w.tags
        hw, bld = t.get('highway'), t.get('building')
        line = next(((k, t.get(k)) for k in ('waterway', 'railway', 'barrier') if (k, t.get(k)) in LINE), None)
        if not ((hw and DRIVE.match(hw) and t.get('area') != 'yes') or (bld and bld != 'no') or line):
            return
        try:
            pts = [(nd.lat, nd.lon) for nd in w.nodes]
            ids = [nd.ref for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        if len(pts) < 2 or not any(self.inside(*p) for p in pts):
            return
        if hw and DRIVE.match(hw) and t.get('area') != 'yes':
            o = {'i': w.id, 't': pick(t, ROAD_TAGS), 'n': enc_ids(ids), 'g': enc_coords(pts)}
            for ty, tx in tiles_touched(pts):
                self.sp.put(ty, tx, 'w', o)
            self.count['roads'] += 1
        elif bld and bld != 'no':
            if ids[0] != ids[-1] or len(pts) < 4 or 'building:part' in t:
                return
            la = sum(p[0] for p in pts[:-1]) / (len(pts) - 1)
            lo = sum(p[1] for p in pts[:-1]) / (len(pts) - 1)
            ty, tx = tile_of(la, lo)
            self.sp.put(ty, tx, 'w', {'i': w.id, 't': pick(t, BLD_TAGS | POI_TAGS if poi_of(t) else BLD_TAGS), 'n': [ids[0], 0], 'c': 1, 'g': enc_coords(pts)})
            self.count['buildings'] += 1
        else:
            o_tags = pick(t, LINE_TAGS)
            g = LineString([(p[1], p[0]) for p in pts])
            for ty, tx in tiles_touched(pts):
                m = 0.0004
                c = g.intersection(sbox(tx * TS - m, ty * TS - m, (tx + 1) * TS + m, (ty + 1) * TS + m))
                for part in getattr(c, 'geoms', [c]):
                    if part.is_empty or part.geom_type != 'LineString':
                        continue
                    self.sp.put(ty, tx, 'w', {'i': w.id, 't': o_tags, 'g': enc_coords([(y, x) for x, y in part.coords])})
            self.count['lines'] += 1

    def area(self, a):
        t = a.tags
        if 'building' in t:
            return
        if poi_of(t):
            self.poi_area(a)
        cls = None
        for k in ('landuse', 'natural', 'leisure', 'amenity', 'waterway'):
            v = t.get(k)
            if v and v in LAND_OK.get(k, ()):
                cls = k
                break
        if not cls:
            return
        tags = pick(t, LAND_KEYS)
        try:
            for outer in a.outer_rings():
                ring = [(nd.lon, nd.lat) for nd in outer]
                holes = [[(nd.lon, nd.lat) for nd in inner] for inner in a.inner_rings(outer)]
                if len(ring) < 4:
                    continue
                poly = Polygon(ring, [h for h in holes if len(h) >= 4])
                if not poly.is_valid:
                    poly = make_valid(poly)
                x0, y0, x1, y1 = poly.bounds
                s, w, n, e = self.bbox
                if y1 < s or y0 > n or x1 < w or x0 > e:
                    continue
                for ty in range(math.floor(y0 / TS), math.floor(y1 / TS) + 1):
                    for tx in range(math.floor(x0 / TS), math.floor(x1 / TS) + 1):
                        m = 0.0004
                        c = poly.intersection(sbox(tx * TS - m, ty * TS - m, (tx + 1) * TS + m, (ty + 1) * TS + m))
                        for part in getattr(c, 'geoms', [c]):
                            if part.is_empty or part.geom_type != 'Polygon':
                                continue
                            part = part.simplify(0.000004)
                            if part.is_empty or part.geom_type != 'Polygon':
                                continue
                            rings = [part.exterior] + list(part.interiors)
                            self.sp.put(ty, tx, 'a', {'t': tags, 'r': [enc_coords([(y, x) for x, y in r.coords]) for r in rings]})
                self.count['areas'] += 1
        except (osmium.InvalidLocationError, RuntimeError, ValueError):
            return


    def poi_area(self, a):
        """a place mapped as an area (a fuel station's forecourt, a hospital's grounds): one point inside it"""
        try:
            polys = []
            for outer in a.outer_rings():
                ring = [(nd.lon, nd.lat) for nd in outer]
                if len(ring) >= 4:
                    polys.append(Polygon(ring))
            if not polys:
                return
            big = max(polys, key=lambda p: p.area)
            if not big.is_valid:
                big = make_valid(big)
            pt = big.representative_point()
        except (osmium.InvalidLocationError, RuntimeError, ValueError):
            return
        lat, lon = pt.y, pt.x
        if not self.inside(lat, lon):
            return
        ty, tx = tile_of(lat, lon)
        # area ids are 2 * way id or 2 * relation id + 1; keep them apart from node ids
        self.sp.put(ty, tx, 'n', {'i': -1 - a.id, 't': pick(a.tags, POI_TAGS), 'g': [round(lat * E6), round(lon * E6)]})
        self.count['pois'] += 1


def write_blocks(spool_dir, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    blocks, total = [], 0
    for fn in sorted(os.listdir(spool_dir)):
        if not fn.endswith('.txt'):
            continue
        tiles = defaultdict(lambda: {'v': 2, 'w': [], 'a': [], 'n': []})
        seen = defaultdict(set)
        with open(f'{spool_dir}/{fn}', encoding='utf-8') as f:
            for line in f:
                key, kind, obj = line.rstrip('\n').split('\t', 2)
                d = json.loads(obj)
                if kind in ('w', 'n') and 'i' in d and kind == 'n':
                    if d['i'] in seen[key]:
                        continue
                    seen[key].add(d['i'])
                tiles[key][kind].append(d)
        index, chunks, off = {}, [], 0
        for key in sorted(tiles):
            t = tiles[key]
            for k in ('w', 'a', 'n'):
                if not t[k]:
                    del t[k]
            z = gzip.compress(json.dumps(t, separators=(',', ':'), ensure_ascii=False).encode('utf-8'), 9)
            index[key] = [off, len(z)]
            chunks.append(z)
            off += len(z)
        idx = json.dumps({'t': index}, separators=(',', ':')).encode('utf-8')
        name = 'b' + fn[:-4] + '.dlb'
        with open(f'{out_dir}/{name}', 'wb') as f:
            f.write(b'DLB1' + len(idx).to_bytes(4, 'little') + idx)
            for z in chunks:
                f.write(z)
        size = os.path.getsize(f'{out_dir}/{name}')
        total += size
        blocks.append({'b': fn[:-4], 'tiles': len(index), 'bytes': size})
    return blocks, total


def main():
    src, out = sys.argv[1], sys.argv[2]
    bbox = tuple(map(float, sys.argv[3:7])) if len(sys.argv) >= 7 else (-90, -180, 90, 180)
    spool = Spool(out + '.spool')
    for fn in os.listdir(spool.d):
        os.remove(f'{spool.d}/{fn}')
    t0 = time.time()
    h = Handler(spool, bbox)
    h.apply_file(src, locations=True, idx='flex_mem')
    spool.flush()
    print('read', dict(h.count), f'{time.time() - t0:.0f}s', flush=True)
    blocks, total = write_blocks(spool.d, out)
    manifest = {'version': time.strftime('%Y%m%d'), 'built': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'ts': TS, 'block': BLK,
                'bbox': list(bbox), 'source': 'OpenStreetMap contributors, ODbL 1.0', 'blocks': blocks}
    with open(f'{out}/manifest.json', 'w') as f:
        json.dump(manifest, f, separators=(',', ':'))
    print(f'blocks {len(blocks)}, {total / 1e6:.1f} MB, {time.time() - t0:.0f}s')


if __name__ == '__main__':
    main()
