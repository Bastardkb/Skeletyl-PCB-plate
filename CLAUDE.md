# Skeletyl PCB plate — Claude notes

KiCad 10 project in `flex/` (`flex.kicad_pcb`): a 2-layer flex keyboard PCB. Each key sits on its own island, and narrow arms with slots (Edge.Cuts) join the islands. Space between the slots is very tight.

## Hard routing rules (always apply)

1. **Never put a via in a keepout zone.**
   - The board has 4 keepout rule areas, all set to no vias with tracks allowed. One covers both layers (x 107.5–134.85, y 94.25–105.85). Three cover B.Cu only (x 61.95–89.05, y 74–116.85; x 130.25–157.35, y 74–83.2; x 84.6–111.5, y 71.55–104.4).
   - A through via touches both layers, so it also breaks a B.Cu-only keepout.
   - Tracks may cross keepouts; only vias are forbidden.
   - **The workaround we found:** the MCP route planner (`route_plan_between_pads`) refuses on any board with zones, so it can't be used here. Don't delete or turn off the keepouts to get around that. Use `flex/.claude/routing/router.py`, which marks each keepout as "no via here", grown by the via radius plus 0.15 mm, while still letting tracks through.
   - After routing, check every new via against the keepout outlines grown by 0.2 mm (`SHAPE_POLY_SET.Contains`) before applying. Don't rely on DRC alone.
   - If a link can only be finished with a via in a keepout, leave it open and ask the user.
2. **Keep tracks as far from Edge.Cuts as possible**, including the board outline and every internal slot.
   - Treat the edge distance as something to maximise, not a minimum to just meet.
   - Route in passes, from a large edge margin down to a smaller one, and only retry links that failed at the larger margin: `EDGE_HARD=1.0`, then the default `0.6`, then `0.35` as a last resort.
   - The router also adds a cost penalty out to 1.6 mm from any edge, so it prefers paths further away.
   - Report the smallest edge gap of every new route. Flag any route under 0.6 mm; that only happens in the slot channels, where there's no other way through.
3. **Keep tracks away from drilled holes, plated and unplated.** Block anything within 0.35 mm of another net's hole (0.25 mm in the last-resort pass) and add a cost penalty out to 1.1 mm.
4. **Row/col and other signal tracks are 0.11 mm wide.** Vias are 0.4 mm with a 0.3 mm drill. No vias in SMD pads.

## "Route X": what to do

When asked to "route X" (a net name, a regex such as `col.*`, or "the rows"), follow this workflow without asking again. Only stop for the decisions listed under "Stop and ask".

1. **Check the live link.** Call `kicad_get_server_info` and look for `ipcAvailable: true`, `livePcbContext: true` and `ipcDocumentLoaded: true`.
   - The PCB must be open in the PCB Editor, with Preferences → Plugins → "Enable KiCad API" ticked.
   - The link drops out at times: a read falls back to "file-backed" or says "no PCB is open". If that happens, re-check before writing anything.
   - Without the live link, nearly every board-editing tool is blocked. Do not edit `.kicad_pcb` text yourself; the `pcb-design` skill forbids it.
2. **Back up and find the unconnected links.** Copy `flex.kicad_pcb` to the scratchpad. Then run DRC to JSON:
   `"C:/Program Files/KiCad/10.0/bin/kicad-cli.exe" pcb drc --format json --severity-all --units mm -o drc0.json flex/flex.kicad_pcb`
   The links are in `unconnected_items`, and the net name is in `[brackets]` in each item description.
3. **Route on a scratch copy** with `flex/.claude/routing/router.py`. Run it with KiCad's bundled Python, which has pcbnew, numpy and PIL; the system Python has neither.
   - Copy `flex/flex.kicad_pro` next to the output as `<out>.kicad_pro` so DRC uses the project rules.
   - Pass 0, wide edge margin: `NETS='<regex>' SKIP='<net>@x,y;...' EDGE_HARD=1.0 python router.py flex/flex.kicad_pcb drc0.json pass0.kicad_pcb routes0.json png0`
   - Pass A, default margins, only the links that failed: `NETS=... SKIP=... RETRY=routes0.json python router.py pass0.kicad_pcb drc0.json passA.kicad_pcb routesA.json pngA`
   - Pass B, tight last resort, only the links still failing: `NETS=... SKIP=... RETRY=routesA.json CLR=0.135 EDGE_HARD=0.35 HOLE_HARD=0.25 MARGINS=8,16,26 python router.py passA.kicad_pcb drc0.json passB.kicad_pcb routesB.json pngB`
   - The routes to apply are the `"status": "ok"` entries from all three routes files.
   - Each pass takes about 1 minute. Run long passes in the background.
4. **Verify the scratch copy before touching the live board.**
   - Run DRC on it, then `python flex/.claude/routing/cmp.py drc0.json drcB.json`. Require `new violations: 0`.
   - The scratch copy can't see the project's footprint libraries, so it reports `lib_footprint_issues`. `cmp.py` ignores those.
   - Check every new via against the keepout outlines, inflated by 0.2 mm (the via radius), with `SHAPE_POLY_SET.Contains`. Also check that no new via lands in an SMD pad (`pad.HitTest`). Don't rely on DRC alone for these.
   - To look at a region: `python flex/.claude/routing/view.py <board> x0 y0 x1 y1 out.png net1,net2`. Front layer is red, back layer blue, edges yellow, keepouts dark blue.
5. **Apply to the live board.** Add the segments with `pcb_add_tracks_bulk` (layer `F_Cu` or `B_Cu`, width 0.11, net). Add each via with `pcb_add_via` (`diameter_mm` 0.4, `drill_mm` 0.3, `net_name`). Then call `pcb_save`.
6. **Re-run DRC on the saved file** and compare it with `drc0.json`. Report: links routed, links still open and why, new violations (must be 0), via count, and the smallest gaps to edges and holes.

## Other board facts

- The Power class (Vcc) is 0.2 mm wide. Default-class nets (row/col and the rest) are 0.11 mm.
- No vias in SMD pads: none of the existing vias are in pads. The stacked reversible diode pairs (D9/D10, D19/D30 and so on) get a short stub to a via beside the pad.
- Clearance: the board minimum is 0.127 mm. The router aims for 0.16 mm, or 0.135 mm in the last-resort pass.
- Corners: routes use only horizontal, vertical and 45° segments on a 0.05 mm grid.

## Stop and ask

Ask the user before doing any of these:
- deleting or moving existing tracks or vias;
- fixing a short that was already in the layout;
- putting a via in a keepout or in a pad;
- going below the 0.11 mm width or below the clearances above.

## Known board state (2026-12-12, commit "AI routing")

- **Routed:** 13 of the 16 row/col links (65 segments, 9 vias, 0 new DRC violations).
- **Open, blocked:** row5 (J1 pin 3 → J4 pin 6) and col2 (J1 pin 4 → the col2 track in the left arm near (95.7, 101.26)).
  - The only way off J1's island is near D45, around x 102–106, y 93–96. It's full on both layers and is a no-via zone, so no legal path exists even with tight clearances.
  - Fixing it needs either rerouting part of that bundle or reassigning J1 pins. Ask the user.
- **Short that was already in the layout, left alone:** a row3 B.Cu track ends on SW7 pad 2 (net D15-A), at (62.7, 106.28), and a D15-A F.Cu track touches SW7's row3 pad. When routing row3, use `SKIP='row3@62.7,106.28'` until the user fixes it.
- The col5 trunk in the slot channel (y = 101.25) is boxed in by other nets inside the bundle. Anything joining col5 to the J1 island has to go round through the channel, about 50 mm.

## Gotchas

- `route_plan_between_pads` (the MCP route planner) refuses to plan on any board with zones, and this board has keepouts. Use `router.py` instead.
- DRC anchor points can land on a tiny segment where tracks meet. Find-by-point may return the wrong segment, which is why the router uses the whole connected copper island by default (`CLUSTER=1`).
- Many unconnected links are front-layer tracks ending on back-layer pads (or the reverse). They need a via, not just a track.
- `pcbnew.FromMM` rejects numpy floats, so wrap values in `float()`.
