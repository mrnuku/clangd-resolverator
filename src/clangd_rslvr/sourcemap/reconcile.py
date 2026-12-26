"""Resolve project-supplied block endpoints and track changes to decision reachability."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..blocks import resolve


def _batches(keys, tasks, query):
    results = {}
    for i in range(0, len(keys), 16):
        group = keys[i:i+16]
        results.update(zip(group, query([tasks[k] for k in group]), strict=True))
    for key in keys:
        task = tasks[key]
        if task["operation"] == "block-at" and results[key] == []:
            # The declaration may have moved horizontally since review.
            results[key], = query([dict(operation="block-list", file=task["file"], line=task["line"])])
    return results


def _dispatch(keys, tasks, workers):
    if len(workers) == 1:
        return _batches(keys, tasks, workers[0])
    # Each worker owns a separate service. Keep a file's overlay and
    # fallback requests on that service, regardless of completion order.
    files = {}
    for key in keys:
        files.setdefault(tasks[key]["file"], []).append(key)
    queues = [[] for _ in workers]
    for group in sorted(files.values(), key=len, reverse=True):
        min(queues, key=len).extend(group)
    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        futures = [pool.submit(_batches, queue, tasks, worker)
                   for queue, worker in zip(queues, workers) if queue]
        return {key: value for future in futures for key, value in future.result().items()}


def inspect_targets(endpoints, index, query, *, root=None, additional_workers=()):
    endpoints = list(endpoints)
    root = Path.cwd() if root is None else Path(root)
    tasks = {}
    anchors = {}
    for _, target in endpoints:
        old = target["descriptor"]
        name, _, ordinal = target["symbol"].partition("@")
        matches = index.get(name, [])
        if ordinal.isdigit() and 0 < int(ordinal) <= len(matches):
            # Same one-based ordering as sourcemap.resolve. The live USR still
            # has to match, even if edits have reordered the overloads.
            file, line, _ = matches[int(ordinal) - 1]
        elif not ordinal and len(matches) == 1:
            file, line, _ = matches[0]
        else:
            file, line = old["file"], None
        key = (target["symbol"], old.get("width"))
        # A whole function needs one dependency walk. Enumerating every nested
        # branch of a large function can exceed the service timeout.
        # Collect every branch sharing a query, even when a whole-body
        # request appears first. Search both the old lines and moved bodies.
        anchor = {k: old[k] for k in ("kind", "line", "fingerprint")}
        if anchor not in anchors.setdefault(key, []):
            anchors[key].append(anchor)
        if line and old["kind"] in {"Function", "CXXMethod", "CXXDestructor"} and not old["context"]:
            # A nested target can promote this query to block-list in either
            # order. A moved and edited definition no longer matches either
            # old anchor. Keep the indexed candidate for resolve() to verify.
            if line != old["line"]:
                current = dict(kind=old["kind"], line=line)
                if current not in anchors[key]:
                    anchors[key].append(current)
            tasks.setdefault(key, dict(operation="block-at", file=file, line=line, column=old["column"]))
        else:
            tasks[key] = dict(operation="block-list", file=file, line=line, width=old.get("width"))
    for key, task in tasks.items():
        if task["operation"] == "block-list" and task["line"]:
            task["anchors"] = anchors[key]
    keys = sorted(tasks, key=lambda key: tasks[key]["file"])
    results = _dispatch(keys, tasks, (query, *additional_workers))
    report = {}
    for identity, target in endpoints:
        choices = results[target["symbol"], target["descriptor"].get("width")]
        if not isinstance(choices, list) and not (root / target["descriptor"]["file"]).is_file():
            choices = []
        result = resolve(target["descriptor"], choices) if isinstance(choices, list) else choices
        report.setdefault(identity, []).append(result)
    return report


def reverse(groups):
    groups = list(groups)
    by_file, by_usr, callers = {}, {}, {}
    for identity, targets in groups:
        for endpoint in targets:
            d = endpoint["descriptor"]
            by_file.setdefault(d["file"], []).append([d["line"], d["endLine"], identity])
            by_usr.setdefault(d["usr"], set()).add(identity)
    for identity, targets in groups:
        for endpoint in targets:
            for dep in endpoint["descriptor"]["dependencies"]:
                for source in by_usr.get(dep["usr"], ()):
                    if source != identity:
                        callers.setdefault(source, set()).add(identity)
    return dict(files=by_file, callers={k: sorted(v) for k, v in sorted(callers.items())})


AXES = ("structure", "callTree", "behavior")
OK = {"unchanged", "relocated"}


def invalidated(result):
    if result["status"] in OK:
        return set()
    changed = set(result.get("changed", ()))
    if result["status"] != "modified" or changed - {"dependencies", "fingerprint", "guards"}:
        return set(AXES)
    return {"callTree", "behavior"} if "dependencies" in changed else {"behavior"}


def sharing_impacts(groups, results, dispatch_names):
    """Review reachability at the changed endpoint and its direct dispatch edges.

    The reverse graph in impacts() answers a different question. A caller can
    observe a changed result without changing which variants execute it.
    """
    affected = set()
    callees = set()
    endpoints = []
    for key, targets in groups:
        for i, target in enumerate(targets, 1):
            old = target["descriptor"]
            endpoints.append((key, i, old["usr"]))
            if key not in results:
                continue
            result = results[key][i - 1]
            if result["status"] in OK:
                continue
            current = result.get("current", {})
            changes = set(result.get("changed", ()))
            before, after = [
                {dep["usr"] for dep in desc.get("dependencies", ()) if dep.get("usr")}
                for desc in (old, current)
            ]
            # A new or removed call affects the destination even if its own
            # body is unchanged. Never join unrelated locals on an empty USR.
            edges = before ^ after
            # Negating a mode check can leave both the statement shape and
            # the set of references intact, including in whole functions.
            dispatch = any(dep.get("name") in dispatch_names for dep in old.get("dependencies", ()))
            gate = (result["status"] != "modified" or not changes or not current
                    or bool(changes - {"fingerprint", "dependencies"})
                    or ("fingerprint" in changes and dispatch))
            if gate or edges:
                affected.add((key, i))
                callees.update(before | after if gate else edges)
    affected.update((key, i) for key, i, usr in endpoints if usr in callees)
    return affected

def impacts(groups, results):
    """Propagate each change to callers within the same participating variant."""
    from collections import deque

    lookup = {identity: (parent, tuple(variants), targets)
              for identity, parent, variants, targets in groups}
    graph = reverse((key, group[2]) for key, group in lookup.items())["callers"]
    changes = []
    for identity, entries in results.items():
        axes = set().union(*(invalidated(entry) for entry in entries))
        if not axes:
            continue
        for variant in lookup[identity][1]:
            queue = deque([[identity]])
            seen = set()
            while queue:
                chain = queue.popleft()
                current = chain[-1]
                parent, variants, _ = lookup[current]
                if current in seen or variant not in variants:
                    continue
                seen.add(current)
                active = axes if len(chain) == 1 else axes - {"structure"}
                changes.append(dict(id=parent, variant=variant, chain=chain,
                                    axes=sorted(active), runtime="behavior" in active))
                queue.extend(chain + [child] for child in graph.get(current, ()))
    return changes
