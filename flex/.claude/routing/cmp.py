import json, sys, collections, re
a = json.load(open(sys.argv[1])); b = json.load(open(sys.argv[2]))
IGN = {"lib_footprint_issues", "lib_footprint_mismatch"}  # scratch copy can't see the project's libraries
key = lambda v: (v['type'], tuple(sorted(i['description'] for i in v['items'])))
ka = collections.Counter(key(v) for v in a['violations'] if v['type'] not in IGN)
vb = [v for v in b['violations'] if v['type'] not in IGN]
print("violations (excl. library noise) before", sum(ka.values()), "after", len(vb))
new = 0
for v in vb:
    k = key(v)
    if ka[k] > 0:
        ka[k] -= 1; continue
    new += 1
    print("NEW", v['type'], v['description'][:90], [(i['description'][:60], round(i['pos']['x'], 2), round(i['pos']['y'], 2)) for i in v['items']])
for k, c in ka.items():
    if c > 0: print("FIXED", k[0], k[1][:2])
print("new violations:", new)
def nets(d):
    out = []
    for u in d['unconnected_items']:
        m = re.search(r'\[([^\]]+)\]', u['items'][0]['description'])
        out.append((m.group(1) if m else "?", [(round(i['pos']['x'], 2), round(i['pos']['y'], 2)) for i in u['items']]))
    return out
ua, ub = nets(a), nets(b)
rc = lambda l: [x for x in l if re.fullmatch(r'(row|col)\d', x[0])]
print("unconnected total before", len(ua), "after", len(ub), "| row/col before", len(rc(ua)), "after", len(rc(ub)))
for n, p in rc(ub):
    print("  still open", n, p)
