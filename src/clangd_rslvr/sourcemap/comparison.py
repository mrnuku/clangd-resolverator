"""Explainable recognition experiments on ordered groups of indexed decisions.

Only reviewed pairs of symbol records connect USRs between contexts. Proposals
and structural similarity never become evidence of implementation or behavior.
"""
from difflib import SequenceMatcher


WEIGHTS = dict(structure=25, callees=20, state=15, constants=10, types=10,
               callers=10, name=5, ownership=5)
_EDGES = {"callees", "callers", "state", "dependencies"}
_FIELDS = (*WEIGHTS, "guards", "dependencies")


def _scope(record, usr):
    return record["project"], record["revision"], record["context"], usr


def _trusted(block):
    return (block.get("fresh") is True and block.get("confirmed") is True
            and all(block.get(k) for k in ("project", "revision", "context"))
            and not any(b.get("provisional") for b in block.get("blocks", ())))


def _links(reviewed):
    # A many-to-many review relates individual endpoints. Never take the
    # transitive closure or propagate from previous recognition proposals.
    links = set()
    for left, right in reviewed:
        if _trusted(left) and _trusted(right) and left.get("usr") and right.get("usr"):
            a, b = _scope(left, left["usr"]), _scope(right, right["usr"])
            links.update(((a, b), (b, a)))
    return links


def _values(blocks, field):
    values = []
    for block in blocks:
        raw = block.get(field)
        if raw is None:
            return None
        for item in raw if isinstance(raw, (list, tuple)) else [raw]:
            if item != "":
                values.append(_scope(block, item) if field in _EDGES else item)
    return values


def _measure(field, left, right, links):
    if left is None or right is None:
        return None, "unknown"
    if not left and not right:
        return None, "empty"
    if field in _EDGES:
        # Keep call order. LCS permits insertions and many-to-many reviews
        # without awarding credit for unreviewed same-spelling foreign USRs.
        previous = [0] * (len(right)+1)
        for a in left:
            current = [0]
            for i, b in enumerate(right):
                if a == b or (a, b) in links:
                    current.append(previous[i]+1)
                else:
                    current.append(max(previous[i+1], current[-1]))
            previous = current
        matched = previous[-1]
        if matched == len(left) == len(right):
            return 1, "same"
        uncertain = any(not any(a == b or (a, b) in links or a[:3] == b[:3]
                                for b in other) for group, other in ((left, right), (right, left))
                        for a in group) if left and right else False
        return 2*matched / (len(left)+len(right)), "unmapped" if uncertain else "different"
    similarity = SequenceMatcher(None, left, right, autojunk=False).ratio()
    return similarity, "same" if left == right else "different"


def _evidence(source, target, links):
    evidence = {}
    for field in _FIELDS:
        a, b = _values(source, field), _values(target, field)
        similarity, status = _measure(field, a, b, links)
        weight = WEIGHTS.get(field, 0)
        evidence[field] = dict(source=a, target=b, status=status, weight=weight,
                               points=round(weight * (similarity or 0), 4))
    return evidence


def _ids(group):
    return [block["id"] for block in group]


def rank(source, candidates, *, reviewed=(), threshold=65):
    """Score ordered candidate groups. Missing evidence earns zero points."""
    if not 0 < threshold <= 100:
        raise ValueError("threshold must be in (0, 100]")
    links = _links(reviewed)
    rows = []
    for target in candidates:
        evidence = _evidence(source, target, links)
        score = round(sum(item["points"] for item in evidence.values()), 4)
        eligible = bool(source and target and all(_trusted(b) for b in (*source, *target)))
        rows.append(dict(ids=_ids(target), score=score, eligible=eligible, evidence=evidence))
    rows.sort(key=lambda r: (-r["score"], r["ids"]))
    reason = None
    if not rows or rows[0]["score"] < threshold:
        reason = "weak"
    elif not rows[0]["eligible"]:
        reason = "unverified"
    elif len(rows) > 1 and rows[0]["score"] == rows[1]["score"]:
        reason = "tie"
    return dict(source=_ids(source), candidates=rows, reason=reason,
                proposal=None if reason else rows[0]["ids"])


def _differences(source, target, links):
    evidence = _evidence(source, target, links)
    uncertain = [k for k, item in evidence.items() if item["status"] in {"unknown", "unmapped"}]
    if not all(_trusted(b) for b in (*source, *target)):
        uncertain.append("context")
    if not source or not target or not evidence["structure"]["source"] or not evidence["structure"]["target"]:
        uncertain.append("insufficient-structure")
    changes = []
    for field, item in evidence.items():
        if item["status"] != "different":
            continue
        if field in {"name", "ownership", "callers"}:
            continue  # Naming and caller reachability are independent of behavior.
        if field == "guards":
            a, b = item["source"], item["target"]
            if len(a) > len(b):
                changes.append("missing-branch")
            elif len(a) < len(b):
                changes.append("added-branch")
            else:
                changes.append("changed-guards")
        elif field in {"constants", "types"}:
            if "parameter-change" not in changes:
                changes.append("parameter-change")
        else:
            changes.append("changed-" + field)
    # A branch with a single statement can lack a separate guard descriptor.
    branches = {"If", "Else", "Switch", "Case"}
    structures = evidence["structure"]
    if structures["status"] == "different":
        a, b = [sum(kind in branches for kind in structures[side]) for side in ("source", "target")]
        if a != b:
            change = "missing-branch" if a > b else "added-branch"
            if change not in changes:
                changes.append(change)
    # Equal shapes and field references can still hide an operator change.
    # Preserve unaccounted body differences as uncertainty.
    def bodies(group):
        return [r["blocks"][0].get("fingerprint") for r in group if r.get("blocks")]
    if not changes and bodies(source) != bodies(target):
        uncertain.append("body")
    return dict(changes=changes, uncertainty=uncertain, evidence=evidence,
                sharedLogicCandidate=not (changes or uncertain))


def compare(source, target, *, upstream=None, reviewed=()):
    """Compare a reviewed mapping and optionally a separately pinned upstream fix."""
    links = _links(reviewed)
    result = dict(source=_ids(source), target=_ids(target), **_differences(source, target, links))
    if upstream is not None:
        before = _differences(source, upstream, links)
        after = _differences(upstream, target, links)
        result["upstream"] = dict(ids=_ids(upstream), fromSource=before, toTarget=after,
                                  correctionCandidate=bool(before["changes"] and not before["uncertainty"]
                                                           and after["sharedLogicCandidate"]))
    return result


def evaluate(examples, *, reviewed=(), threshold=65):
    """Evaluate held-out ordered IDs (or None for intended abstention).

    Remove every held-out endpoint from the seed graph before ranking. Compare
    thresholds on a calibration set separately from the final held-out set.
    """
    examples = list(examples)
    held = {_scope(b, b["usr"]) for e in examples for group in [e["source"], *e["candidates"]]
            for b in group if b.get("usr")}
    seeds = [(a, b) for a, b in reviewed if all(_scope(r, r["usr"]) not in held for r in (a, b))]
    rows = []
    for example in examples:
        report = rank(example["source"], example["candidates"], reviewed=seeds, threshold=threshold)
        expected = example["expected"]
        rows.append(dict(source=report["source"], expected=expected, proposal=report["proposal"],
                         reason=report["reason"], correct=report["proposal"] == expected))
    return dict(threshold=threshold, total=len(rows), correct=sum(row["correct"] for row in rows),
                abstained=sum(row["proposal"] is None for row in rows), rows=rows)
