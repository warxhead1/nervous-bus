"""Per-project memory from cgroup v2 charges, so shared memory is counted once.

Summing per-process RSS counts a Postgres shared-buffer page once per backend that touched it. The kernel
charges every page to exactly one cgroup, so this module splits cgroup charges instead:

  own(node)  = node.memory.current - sum(children's memory.current), likewise swap and inactive_file.
               Leaves own everything; a parent owns what was charged to it directly or reparented to it
               when a child cgroup was removed (page cache of a finished build lands there).
  node with processes   own is split across the processes' projects by RSS (swap by VmSwap).
  node without processes  goes to the one project its subtree's processes belong to, else to
                          `unattributed`, itemised by top-level slice.

`mem` is memory.current minus inactive_file (what `docker stats` reports); `cache` is that inactive_file
(reclaimable page cache). mem + cache over every row plus unattributed equals the sum of the top-level
cgroups' memory.current by construction; ``residual`` measures what non-atomic reads leave over.
"""
from collections import defaultdict

UNATTRIBUTED = "unattributed"
KEYS = ("mem_current", "swap_current", "inactive_file")


def _parent(rel):
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def own_charges(tree):
    """{rel: (mem_current, swap_current, inactive_file) charged to that node itself}, clamped at 0."""
    kids = defaultdict(list)
    for rel in tree:
        par = _parent(rel)
        if par in tree:
            kids[par].append(rel)
    out = {}
    for rel, c in tree.items():
        out[rel] = tuple(max(0, (c.get(k) or 0) - sum(tree[ch].get(k) or 0 for ch in kids[rel])) for k in KEYS)
    return out


def _split(amount, weights):
    total = sum(weights.values())
    if total <= 0:
        n = len(weights)
        return {k: amount / n for k in weights}
    return {k: amount * w / total for k, w in weights.items()}


def attribute(tree, procs):
    """-> (rows, info). rows[project] = {"mem", "cache", "swap"} in bytes; info has the totals and residual.

    tree is ``hl_paging.read_cgroups(tree=True)``; procs is the attributed scan (``Proc.cgroup_path``)."""
    members = defaultdict(list)
    for p in procs.values():
        rel = (p.cgroup_path or "").strip("/")
        if rel in tree:
            members[rel].append(p)
    subtree_projects = defaultdict(set)
    for rel, ps in members.items():
        node = rel
        while node:
            if node in tree:
                subtree_projects[node].update(p.project for p in ps)
            node = _parent(node)
    rows = defaultdict(lambda: {"mem": 0.0, "cache": 0.0, "swap": 0.0})
    unattributed = defaultdict(lambda: {"mem": 0.0, "cache": 0.0, "swap": 0.0})
    for rel, (cur, swap, inactive) in own_charges(tree).items():
        if not (cur or swap):
            continue
        cache = min(inactive, cur)
        ps = members.get(rel)
        if ps:
            mem_w, swap_w = defaultdict(float), defaultdict(float)
            for p in ps:
                mem_w[p.project] += max(p.rss_bytes, 1)
                swap_w[p.project] += max(p.swap_bytes, 0)
            if sum(swap_w.values()) <= 0:
                swap_w = mem_w
            for proj, part in _split(cur - cache, mem_w).items():
                rows[proj]["mem"] += part
            for proj, part in _split(cache, mem_w).items():
                rows[proj]["cache"] += part
            for proj, part in _split(swap, swap_w).items():
                rows[proj]["swap"] += part
            continue
        owners = subtree_projects.get(rel, set())
        dest = rows[next(iter(owners))] if len(owners) == 1 else unattributed[rel.split("/", 1)[0]]
        dest["mem"] += cur - cache
        dest["cache"] += cache
        dest["swap"] += swap
    tops = [rel for rel in tree if _parent(rel) not in tree]
    total_mem = sum(tree[t].get("mem_current") or 0 for t in tops)
    total_swap = sum(tree[t].get("swap_current") or 0 for t in tops)
    rows = {k: _ints(v) for k, v in rows.items()}
    unatt = {k: _ints(v) for k, v in unattributed.items() if v["mem"] + v["cache"] + v["swap"] > 0}
    attributed_mem = sum(r["mem"] + r["cache"] for r in rows.values())
    unatt_mem = sum(r["mem"] + r["cache"] for r in unatt.values())
    unatt_swap = sum(r["swap"] for r in unatt.values())
    info = {"basis": "cgroup", "total_mem": total_mem, "total_swap": total_swap,
            "attributed_mem": attributed_mem, "attributed_swap": sum(r["swap"] for r in rows.values()),
            "unattributed_mem": unatt_mem, "unattributed_swap": unatt_swap,
            "residual_mem": total_mem - attributed_mem - unatt_mem,
            "residual_swap": total_swap - sum(r["swap"] for r in rows.values()) - unatt_swap,
            "unattributed_by_slice": unatt}
    return rows, info


def _ints(d):
    return {k: int(round(v)) for k, v in d.items()}


def top_cgroups(tree, n=15):
    """Leaf-ish cgroups by memory+swap, the shape host-memory-recorder used to log (it is folded in here)."""
    own = own_charges(tree)
    rows = sorted(((c[0] + c[1], c[0], c[1], rel) for rel, c in own.items() if c[0] + c[1]), reverse=True)[:n]
    return [{"cg": rel, "mem": m, "swap": s} for _, m, s, rel in rows]
