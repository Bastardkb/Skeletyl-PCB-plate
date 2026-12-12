"""Grid A* router for unconnected links found by a kicad-cli DRC report.
Reads a board (never modifies it), routes in memory, writes a scratch board + routes.json + preview PNGs.
Run with KiCad's bundled python (has pcbnew, numpy, PIL):
  "C:/Program Files/KiCad/10.0/bin/python.exe" router.py <in.kicad_pcb> <drc.json> <out.kicad_pcb> <routes.json> <pngdir>
Env:
  NETS       regex of net names to route (default: row\\d+|col\\d+)
  SKIP       links to leave alone, "net@x,y;net@x,y" (x,y = either DRC anchor of the link)
  CLUSTER    1 (default) = start/goal is the whole connected copper island; 0 = only the DRC anchor items
  RETRY      results json of an earlier pass: only re-route the links that failed there
  CLR, EDGE_HARD, HOLE_HARD, MARGINS   clearance knobs (see constants below)
See the repo CLAUDE.md for the full workflow.
"""
import sys, json, re, math, heapq, time, os
import numpy as np
from PIL import Image, ImageDraw
import pcbnew

IN, DRCJ, OUT, RJ, PNGDIR = sys.argv[1:6]
os.makedirs(PNGDIR, exist_ok=True)
NETS = re.compile(os.environ.get("NETS", r"row\d+|col\d+"))
SKIP = []  # [((x, y), net)]
for part in filter(None, os.environ.get("SKIP", "").split(";")):
    n, xy = part.split("@"); x, y = map(float, xy.split(","))
    SKIP.append(((x, y), n.strip()))

RES = 0.05
TW = 0.11                 # track width
CLR = float(os.environ.get("CLR", 0.16))   # target copper clearance (rule 0.127)
VIA_D, VIA_DR = 0.4, 0.3
EDGE_HARD, EDGE_SOFT = float(os.environ.get("EDGE_HARD", 0.6)), 1.6
HOLE_HARD, HOLE_SOFT = float(os.environ.get("HOLE_HARD", 0.35)), 1.1
MARGINS = [float(v) for v in os.environ.get("MARGINS", "4,8,14").split(",")]
VIA_COST = 80             # in cells (~4 mm)
SOFT_COST = 3.0
TURN_COST = 0.6

mm = pcbnew.ToMM
nm = lambda v: pcbnew.FromMM(float(v))
b = pcbnew.LoadBoard(IN)
F, B = pcbnew.F_Cu, pcbnew.B_Cu
LAYERS = [F, B]
LNAME = {F: "F_Cu", B: "B_Cu"}
MAXERR = nm(0.005)

def polys_of(ps):
    out = []
    for i in range(ps.OutlineCount()):
        ch = ps.Outline(i)
        out.append([(mm(ch.CPoint(j).x), mm(ch.CPoint(j).y)) for j in range(ch.PointCount())])
    return out

def item_poly(item, layer, clr):
    ps = pcbnew.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(ps, layer, nm(clr), MAXERR, pcbnew.ERROR_OUTSIDE)
    return polys_of(ps)

def bbox_mm(item):
    bb = item.GetBoundingBox()
    return mm(bb.GetLeft()), mm(bb.GetTop()), mm(bb.GetRight()), mm(bb.GetBottom())

# --- gather static data
pads = list(b.GetPads())
edges = [d for d in b.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts]
for fp in b.GetFootprints():
    edges += [g for g in fp.GraphicalItems() if g.GetLayer() == pcbnew.Edge_Cuts]
keepouts = [z for z in b.Zones() if z.GetIsRuleArea() and z.GetDoNotAllowVias()]

def holes():
    """(x, y, radius, netname, is_npth) for every drilled hole"""
    hs = []
    for p in pads:
        if p.GetDrillSizeX() > 0:
            r = mm(max(p.GetDrillSizeX(), p.GetDrillSizeY())) / 2
            hs.append((mm(p.GetPosition().x), mm(p.GetPosition().y), r, p.GetNetname(),
                       p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH))
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            hs.append((mm(t.GetPosition().x), mm(t.GetPosition().y), mm(t.GetDrillValue()) / 2, t.GetNetname(), False))
    return hs

class Region:
    def __init__(s, x0, y0, x1, y1):
        s.x0, s.y0 = x0, y0
        s.W = int(math.ceil((x1 - x0) / RES)) + 1
        s.H = int(math.ceil((y1 - y0) / RES)) + 1
    def img(s):
        return Image.new("L", (s.W, s.H), 0)
    def px(s, x, y):
        return ((x - s.x0) / RES, (y - s.y0) / RES)
    def draw_polys(s, im, polys):
        d = ImageDraw.Draw(im)
        for pl in polys:
            if len(pl) >= 3:
                d.polygon([s.px(x, y) for x, y in pl], fill=1, outline=1)
    def draw_circle(s, im, x, y, r):
        d = ImageDraw.Draw(im)
        cx, cy = s.px(x, y); rr = r / RES
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=1, outline=1)
    def overlaps(s, bb, m=0):
        return not (bb[2] < s.x0 - m or bb[0] > s.x0 + s.W * RES + m or bb[3] < s.y0 - m or bb[1] > s.y0 + s.H * RES + m)
    def center(s, i, j):  # i=row(y), j=col(x)
        return s.x0 + j * RES, s.y0 + i * RES

def copper_items():
    for p in pads:
        yield p
    for t in b.GetTracks():
        yield t

def build_maps(R, net):
    m = 2.0
    trk = {L: R.img() for L in LAYERS}       # hard block for track centerline
    via = R.img()                            # hard block for via center
    soft = R.img()                           # soft cost
    for it in copper_items():
        bb = bbox_mm(it)
        if not R.overlaps(bb, m):
            continue
        if it.GetNetname() == net:
            # no via-in-pad: keep vias off SMD pads, even same-net ones (matches the existing board)
            if it.Type() == pcbnew.PCB_PAD_T and it.GetAttribute() == pcbnew.PAD_ATTRIB_SMD:
                for L in LAYERS:
                    if it.IsOnLayer(L):
                        R.draw_polys(via, item_poly(it, L, VIA_D / 2 + 0.05))
            continue
        for L in LAYERS:
            if it.IsOnLayer(L):
                R.draw_polys(trk[L], item_poly(it, L, CLR + TW / 2 + 0.035))
                R.draw_polys(via, item_poly(it, L, CLR + VIA_D / 2 + 0.035))
    for (x, y, r, hn, npth) in holes():
        if not R.overlaps((x - 3, y - 3, x + 3, y + 3)):
            continue
        R.draw_circle(via, x, y, r + 0.25 + VIA_DR / 2 + 0.3)  # hole-to-hole, any net
        if hn == net and not npth:
            continue
        for L in LAYERS:
            R.draw_circle(trk[L], x, y, r + HOLE_HARD)
        R.draw_circle(soft, x, y, r + HOLE_SOFT)
    for e in edges:
        if not R.overlaps(bbox_mm(e), 3):
            continue
        ps = pcbnew.SHAPE_POLY_SET()
        e.TransformShapeToPolygon(ps, pcbnew.Edge_Cuts, nm(EDGE_HARD), MAXERR, pcbnew.ERROR_OUTSIDE)
        for L in LAYERS:
            R.draw_polys(trk[L], polys_of(ps))
        ps2 = pcbnew.SHAPE_POLY_SET()
        e.TransformShapeToPolygon(ps2, pcbnew.Edge_Cuts, nm(EDGE_SOFT), MAXERR, pcbnew.ERROR_OUTSIDE)
        R.draw_polys(soft, polys_of(ps2))
        ps3 = pcbnew.SHAPE_POLY_SET()
        e.TransformShapeToPolygon(ps3, pcbnew.Edge_Cuts, nm(1.2), MAXERR, pcbnew.ERROR_OUTSIDE)
        R.draw_polys(via, polys_of(ps3))
    ko = R.img()
    for z in keepouts:
        ps = pcbnew.SHAPE_POLY_SET(z.Outline())
        ps.Inflate(nm(VIA_D / 2 + 0.15), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, MAXERR)
        R.draw_polys(via, polys_of(ps))
        R.draw_polys(ko, polys_of(pcbnew.SHAPE_POLY_SET(z.Outline())))
    A = lambda im: np.array(im, dtype=bool)
    return {L: A(trk[L]) for L in LAYERS}, A(via), A(soft), A(ko)

def find_item(net, pos, desc):
    pt = pcbnew.VECTOR2I(nm(pos[0]), nm(pos[1]))
    want_pad = "pad" in desc.lower()
    want_via = desc.startswith("Via")
    best = None
    for it in copper_items():
        if it.GetNetname() != net:
            continue
        isvia = it.Type() == pcbnew.PCB_VIA_T
        ispad = it.Type() == pcbnew.PCB_PAD_T
        if want_pad != ispad or (not want_pad and want_via != isvia):
            continue
        if it.HitTest(pt, nm(0.02)):
            if "on F.Cu" in desc and not it.IsOnLayer(F): continue
            if "on B.Cu" in desc and not it.IsOnLayer(B): continue
            best = it
            break
    return best

def erode(m):
    e = m.copy()
    e[1:, :] &= m[:-1, :]; e[:-1, :] &= m[1:, :]; e[:, 1:] &= m[:, :-1]; e[:, :-1] &= m[:, 1:]
    return e

def cluster(it):
    """the item plus every copper item already connected to it (unless CLUSTER=0), as concrete objects"""
    if os.environ.get("CLUSTER", "1") == "0":
        return [it]
    b.BuildConnectivity()
    byid = {x.m_Uuid.AsString(): x for x in copper_items()}
    ids = {x.m_Uuid.AsString() for x in b.GetConnectivity().GetConnectedItems(it)}
    return [it] + [byid[i] for i in ids if i in byid and i != it.m_Uuid.AsString()]

def cells_of(R, items):
    out = {}
    for it in items:
        if not R.overlaps(bbox_mm(it), 0.5):
            continue
        for L, m in item_cells(R, it).items():
            out[L] = out[L] | m if L in out else m
    return out

def item_cells(R, it):
    """cells whose centre is safely inside the item's copper (so a track ending there connects)"""
    out = {}
    for L in LAYERS:
        if it.IsOnLayer(L):
            im = R.img()
            if it.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
                dr = ImageDraw.Draw(im)
                dr.line([R.px(mm(it.GetStart().x), mm(it.GetStart().y)), R.px(mm(it.GetEnd().x), mm(it.GetEnd().y))], fill=1, width=1)
                out[L] = np.array(im, dtype=bool)
            else:
                R.draw_polys(im, item_poly(it, L, 0))
                out[L] = erode(erode(np.array(im, dtype=bool)))
    return out

DIRS = [(0, 1, 1.0), (1, 0, 1.0), (0, -1, 1.0), (-1, 0, 1.0), (1, 1, 1.4142), (1, -1, 1.4142), (-1, 1, 1.4142), (-1, -1, 1.4142)]

def astar(R, trk, viablock, softc, start, goal):
    H, W = R.H, R.W
    INF = float("inf")
    g = np.full((2, H, W), INF)
    par = {}
    pdir = np.full((2, H, W), -1, dtype=np.int8)
    gl = [np.argwhere(goal.get(L, np.zeros((H, W), bool))) for L in LAYERS]
    gpts = np.vstack([p for p in gl if len(p)]) if any(len(p) for p in gl) else None
    gc = gpts.mean(axis=0)
    def h(i, j):
        di, dj = abs(i - gc[0]), abs(j - gc[1])
        return (max(di, dj) + 0.4142 * min(di, dj)) * 0.9
    pq = []
    for li, L in enumerate(LAYERS):
        if L in start:
            for i, j in np.argwhere(start[L] & ~trk[L]):
                g[li, i, j] = 0
                heapq.heappush(pq, (h(i, j), 0.0, li, i, j))
            for i, j in np.argwhere(start[L] & trk[L]):   # cells of own copper under other-net halo: allowed as start
                if g[li, i, j] > 0:
                    g[li, i, j] = 0.5
                    heapq.heappush(pq, (h(i, j) + 0.5, 0.5, li, i, j))
    goalm = [goal.get(L, np.zeros((H, W), bool)) for L in LAYERS]
    startm = [start.get(L, np.zeros((H, W), bool)) for L in LAYERS]
    tb = [trk[L] for L in LAYERS]
    n = 0
    while pq:
        f, gc0, li, i, j = heapq.heappop(pq)
        if gc0 > g[li, i, j]:
            continue
        n += 1
        if goalm[li][i, j]:
            path = [(li, i, j)]
            while (li, i, j) in par:
                li, i, j = par[(li, i, j)]
                path.append((li, i, j))
            return path[::-1], n
        pd = pdir[li, i, j]
        for k, (di, dj, c) in enumerate(DIRS):
            ni, nj = i + di, j + dj
            if not (0 <= ni < H and 0 <= nj < W):
                continue
            blocked = tb[li][ni, nj] and not (goalm[li][ni, nj] or startm[li][ni, nj])
            if blocked:
                continue
            cost = gc0 + c + (SOFT_COST * c if softc[ni, nj] else 0) + (TURN_COST if pd >= 0 and pd != k else 0)
            if cost < g[li, ni, nj]:
                g[li, ni, nj] = cost
                par[(li, ni, nj)] = (li, i, j)
                pdir[li, ni, nj] = k
                heapq.heappush(pq, (cost + h(ni, nj), cost, li, ni, nj))
        if not viablock[i, j]:
            ol = 1 - li
            if not tb[ol][i, j]:
                cost = gc0 + VIA_COST
                if cost < g[ol, i, j]:
                    g[ol, i, j] = cost
                    par[(ol, i, j)] = (li, i, j)
                    pdir[ol, i, j] = -1
                    heapq.heappush(pq, (cost + h(i, j), cost, ol, i, j))
    return None, n

def path_to_geometry(R, path):
    segs, vias = [], []
    pts = [(path[0][0], path[0][1], path[0][2])]
    for a, c in zip(path, path[1:]):
        if a[0] != c[0]:
            vias.append(tuple(round(float(v), 4) for v in R.center(a[1], a[2])))
        pts.append(c)
    # split by layer, merge collinear
    runs, cur = [], [pts[0]]
    for p in pts[1:]:
        if p[0] != cur[-1][0]:
            runs.append(cur); cur = [p]
        else:
            cur.append(p)
    runs.append(cur)
    for run in runs:
        if len(run) < 2:
            continue
        L = LAYERS[run[0][0]]
        corners = [run[0]]
        for k in range(1, len(run) - 1):
            d1 = (run[k][1] - run[k-1][1], run[k][2] - run[k-1][2])
            d2 = (run[k+1][1] - run[k][1], run[k+1][2] - run[k][2])
            if d1 != d2:
                corners.append(run[k])
        corners.append(run[-1])
        for a, c in zip(corners, corners[1:]):
            x1, y1 = R.center(a[1], a[2]); x2, y2 = R.center(c[1], c[2])
            segs.append((LNAME[L], round(float(x1), 4), round(float(y1), 4), round(float(x2), 4), round(float(y2), 4)))
    return segs, vias

def add_to_board(net, segs, vias):
    ni = b.FindNet(net)
    for (ln, x1, y1, x2, y2) in segs:
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pcbnew.VECTOR2I(nm(x1), nm(y1))); t.SetEnd(pcbnew.VECTOR2I(nm(x2), nm(y2)))
        t.SetWidth(nm(TW)); t.SetLayer(F if ln == "F_Cu" else B); t.SetNet(ni)
        b.Add(t)
    for (x, y) in vias:
        v = pcbnew.PCB_VIA(b)
        v.SetPosition(pcbnew.VECTOR2I(nm(x), nm(y)))
        v.SetDrill(nm(VIA_DR)); v.SetWidth(nm(VIA_D)); v.SetNet(ni)
        v.SetLayerPair(F, B)
        b.Add(v)

def render(R, trk, via, soft, ko, path, fn):
    rgb = np.full((R.H, R.W, 3), 255, np.uint8)
    rgb[soft] = (255, 235, 200)
    rgb[ko] = (220, 220, 255)
    rgb[trk[F]] = (200, 120, 120)
    rgb[trk[B]] = (120, 120, 200)
    rgb[trk[F] & trk[B]] = (120, 90, 120)
    for (li, i, j) in path or []:
        rgb[i, j] = (255, 0, 0) if li == 0 else (0, 90, 255)
    im = Image.fromarray(rgb)
    s = max(1, int(800 / max(R.W, R.H)))
    im.resize((R.W * s, R.H * s), Image.NEAREST).save(fn)

# --- links from DRC report
d = json.load(open(DRCJ))
links = []
for u in d["unconnected_items"]:
    items = u["items"]
    m = re.search(r"\[([^\]]+)\]", items[0]["description"])
    if not m or not NETS.fullmatch(m.group(1)):
        continue
    net = m.group(1)
    p0 = (items[0]["pos"]["x"], items[0]["pos"]["y"]); p1 = (items[1]["pos"]["x"], items[1]["pos"]["y"])
    if any(net == sn and min(math.dist(sp, p0), math.dist(sp, p1)) < 0.1 for sp, sn in SKIP):
        continue
    links.append((net, p0, items[0]["description"], p1, items[1]["description"]))
links.sort(key=lambda l: math.dist(l[1], l[3]))
if os.environ.get("RETRY"):  # retry pass: only links that failed in an earlier results file
    failed = [(r["net"], tuple(r["from"])) for r in json.load(open(os.environ["RETRY"])) if r["status"] != "ok"]
    links = [l for l in links if any(l[0] == n and math.dist(l[1], p) < 0.01 for n, p in failed)]
    print("retrying", [(l[0], l[1], l[3]) for l in links])

results = []
T0 = time.time()
for k, (net, p0, d0, p1, d1) in enumerate(links):
    t0 = time.time()
    a, c = find_item(net, p0, d0), find_item(net, p1, d1)
    rec = {"net": net, "from": p0, "to": p1, "from_desc": d0, "to_desc": d1}
    if a is None or c is None:
        rec["status"] = "item-not-found"; results.append(rec); print(k, net, "ITEM NOT FOUND", d0, d1); continue
    path = None
    for margin in MARGINS:
        bx0, by0 = min(p0[0], p1[0]) - margin, min(p0[1], p1[1]) - margin
        bx1, by1 = max(p0[0], p1[0]) + margin, max(p0[1], p1[1]) + margin
        R = Region(bx0, by0, bx1, by1)
        trk, via, soft, ko = build_maps(R, net)
        st, go = cells_of(R, cluster(a)), cells_of(R, cluster(c))
        path, nexp = astar(R, trk, via, soft, st, go)
        if path:
            break
    dt = time.time() - t0
    if not path:
        rec["status"] = "no-path"; results.append(rec); print(k, net, "NO PATH", round(dt, 1), "s"); continue
    segs, vias = path_to_geometry(R, path)
    add_to_board(net, segs, vias)
    render(R, trk, via, soft, ko, path, os.path.join(PNGDIR, f"{k:02d}_{net}.png"))
    rec.update(status="ok", segs=segs, vias=vias, margin=margin, secs=round(dt, 1),
               length=round(sum(math.dist(s[1:3], s[3:5]) for s in segs), 2))
    results.append(rec)
    print(k, net, "ok", len(segs), "segs", len(vias), "vias", rec["length"], "mm", round(dt, 1), "s", flush=True)

json.dump(results, open(RJ, "w"), indent=1)
pcbnew.SaveBoard(OUT, b)
print("total", round(time.time() - T0, 1), "s")
