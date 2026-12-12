import sys, json, pcbnew
from PIL import Image, ImageDraw
b = pcbnew.LoadBoard(sys.argv[1]); x0, y0, x1, y1 = map(float, sys.argv[2:6]); out = sys.argv[6]
hl = set(sys.argv[7].split(",")) if len(sys.argv) > 7 else set()
S = 20  # px per mm
mm = pcbnew.ToMM
im = Image.new("RGB", (int((x1 - x0) * S), int((y1 - y0) * S)), (20, 20, 20)); d = ImageDraw.Draw(im)
P = lambda x, y: ((x - x0) * S, (y - y0) * S)
def poly(item, layer, col):
    ps = pcbnew.SHAPE_POLY_SET(); item.TransformShapeToPolygon(ps, layer, 0, pcbnew.FromMM(0.005), pcbnew.ERROR_OUTSIDE)
    for i in range(ps.OutlineCount()):
        ch = ps.Outline(i); pts = [P(mm(ch.CPoint(j).x), mm(ch.CPoint(j).y)) for j in range(ch.PointCount())]
        if len(pts) > 2: d.polygon(pts, fill=col)
for z in b.Zones():
    if z.GetIsRuleArea():
        ch = z.Outline().Outline(0); d.polygon([P(mm(ch.CPoint(j).x), mm(ch.CPoint(j).y)) for j in range(ch.PointCount())], fill=(40, 40, 70))
for L, base, hi in ((pcbnew.B_Cu, (40, 70, 140), (80, 160, 255)), (pcbnew.F_Cu, (140, 50, 50), (255, 90, 90))):
    for t in b.GetTracks():
        if t.Type() != pcbnew.PCB_VIA_T and t.GetLayer() == L:
            poly(t, L, hi if t.GetNetname() in hl else base)
for p in b.GetPads():
    for L in (pcbnew.B_Cu, pcbnew.F_Cu):
        if p.IsOnLayer(L): poly(p, L, (200, 170, 60) if p.GetNetname() in hl else (110, 100, 60))
    if p.GetDrillSizeX() > 0:
        r = mm(p.GetDrillSizeX()) / 2; cx, cy = P(mm(p.GetPosition().x), mm(p.GetPosition().y)); d.ellipse([cx - r*S, cy - r*S, cx + r*S, cy + r*S], fill=(0, 0, 0))
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_VIA_T:
        cx, cy = P(mm(t.GetPosition().x), mm(t.GetPosition().y)); r = mm(t.GetWidth(pcbnew.F_Cu)) / 2
        d.ellipse([cx - r*S, cy - r*S, cx + r*S, cy + r*S], fill=(0, 255, 120) if t.GetNetname() in hl else (150, 150, 150))
edges = [e for e in b.GetDrawings() if e.GetLayer() == pcbnew.Edge_Cuts] + [g for f in b.GetFootprints() for g in f.GraphicalItems() if g.GetLayer() == pcbnew.Edge_Cuts]
for e in edges:
    ps = pcbnew.SHAPE_POLY_SET(); e.TransformShapeToPolygon(ps, pcbnew.Edge_Cuts, pcbnew.FromMM(0.05), pcbnew.FromMM(0.005), pcbnew.ERROR_OUTSIDE)
    for i in range(ps.OutlineCount()):
        ch = ps.Outline(i); d.polygon([P(mm(ch.CPoint(j).x), mm(ch.CPoint(j).y)) for j in range(ch.PointCount())], fill=(255, 255, 0))
for fp in b.GetFootprints():
    r = fp.GetReference()
    if r.startswith("J"):
        cx, cy = P(mm(fp.GetPosition().x), mm(fp.GetPosition().y)); d.text((cx + 25, cy), r, fill=(255, 255, 255))
for k in range(int(x0), int(x1) + 1, 5):
    d.text(P(k, y0 + 0.2), str(k), fill=(200, 200, 200))
for k in range(int(y0), int(y1) + 1, 5):
    d.text(P(x0 + 0.2, k), str(k), fill=(200, 200, 200))
im.save(out)
