# -*- coding: utf-8 -*-
import json

st = json.load(open(r"D:\hermes-archive\_plugins-archive-stats.json", encoding="utf-8"))
out = []
order = sorted(st["plugins"], key=lambda p: -st["plugins"][p]["total_lines"])
for p in order:
    e = st["plugins"][p]
    c = e["counts"]
    cnt = "/".join(str(c.get(k, 0)) for k in ["winpath", "userhome", "ip", "secret", "tg", "bearer", "domain"])
    tot = sum(c.values())
    out.append("| `%s` | %d | %d | %s | %d |" % (p, e["file_count"], e["total_lines"], cnt, tot))
out.append("")
out.append("TOTAL files=%d lines=%d" % (st["totals"]["files"], st["totals"]["lines"]))
out.append(json.dumps(st["totals"]["counts"]))
for p in ["resident-graph", "resident-profiles", "resident-research", "resident-browser-bridge",
          "hermes-openrouter-rotator", "homeassistant", "resident-capability"]:
    out.append("== " + p)
    for f, meta in sorted(st["plugins"][p]["files"].items(), key=lambda x: -x[1]["lines"])[:14]:
        out.append("   %d  %s" % (meta["lines"], f))
open(r"D:\hermes-archive\_stats-table.txt", "w", encoding="utf-8").write("\n".join(out))
print("done")
