"""Compare reviewed variant scopes with the source tree without modifying evidence."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def physical(path, root, scopes):
    if not path.startswith(root):
        return "external"
    folder = path[len(root):].partition("/")[0]
    return folder if folder in scopes else "common"


def classify(owner, decisions):
    if owner == "external":
        return "external", None
    if any(d["unresolved"] or d["scope"] == "pending" for d in decisions):
        return "incomplete", None
    active = {tuple(sorted(d["variants"])) for d in decisions if d["variants"]}
    if not active:
        return "inactive", None
    if len(active) > 1:
        return "mixed", None
    scope = next(d["scope"] for d in decisions if d["variants"])
    if scope == "other":
        return "irregular", None
    return ("aligned" if owner == scope else "candidate"), scope


def inventory(rows, root, scopes):
    root = root.rstrip("/") + "/"
    if "common" not in scopes or len(set(scopes)) != len(scopes) or set(scopes) & {"external", "other", "inactive", "pending"}:
        raise ValueError("Expected distinct scope directories including common")
    files = defaultdict(list)
    matrix = defaultdict(Counter)
    for row in rows:
        path = row["file"]
        if not path:
            # Unresolved targets are singletons. Retain the registered path to
            # prevent the rest of that file from appearing uniformly reviewed.
            path = row["decisions"][0]["symbol"].partition(":")[0]
        decisions = []
        for entry in row["decisions"]:
            scope = entry["scope"]
            if scope not in (*scopes, "other", "pending", "inactive"):
                raise ValueError(f"Unknown scope {scope}")
            matrix[physical(path, root, scopes)][scope] += 1
            variants = [] if scope == "pending" else entry["review"]["variants"]
            decisions.append(dict(block=entry["block"], target=entry["target"], subsystem=entry["subsystem"],
                                  symbol=entry["symbol"], scope=scope, variants=variants,
                                  resolution=entry["resolution"], unresolved=not row["file"]))
        status, observed = classify(physical(path, root, scopes), decisions)
        files[path].append(dict(line=row["line"], status=status, observed=observed, decisions=decisions))

    entries = []
    for path, ranges in sorted(files.items()):
        owner = physical(path, root, scopes)
        status, observed = classify(owner, [d for r in ranges for d in r["decisions"]])
        entries.append(dict(file=path, physical=owner, status=status, observed=observed, ranges=ranges))
    return dict(root=root, scopes=list(scopes), matrix=dict(matrix), files=entries,
                targets=sum(c.total() for c in matrix.values()),
                unresolved=sum(r["line"] is None for ranges in files.values() for r in ranges),
                resolvedRanges=sum(r["line"] is not None for ranges in files.values() for r in ranges),
                fileCounts=dict(Counter(f["status"] for f in entries)))


def markdown(report):
    scopes = report["scopes"]
    columns = (*scopes, "other", "inactive", "pending")
    lines = ["# Physical and observed ownership", ""]
    if "snapshot" in report:
        lines += ["**Offline snapshot** from `sharing.json`. The current checkout was not checked.",
                  "", f"Input SHA-256 `{report['snapshot']}`", ""]
    lines += [
             f"{report['targets']:,} mapped targets across {report['resolvedRanges']:,} resolved ranges "
             f"with {report['unresolved']:,} unresolved targets.", "",
             "Rows show physical folders. Columns count target reviews including repeated mappings. "
             "Common includes unprefixed code. External paths stay outside the migration.", "",
             "| Folder | " + " | ".join(columns) + " | Total |",
             "|---|" + "---:|" * (len(columns) + 1)]
    for owner in (*scopes, "external", "Total"):
        counts = (sum(report["matrix"].values(), Counter()) if owner == "Total"
                  else report["matrix"].get(owner, {}))
        lines.append(f"| {owner} | " + " | ".join(str(counts.get(c, 0)) for c in columns)
                     + f" | {sum(counts.values())} |")
    lines += ["", "## File review", "",
              "Uniform active mappings suggest a candidate. Check callers, dispatch and unmapped code "
              "before moving anything. See ownership.json for exact participants and block targets.", ""]
    for status, count in sorted(report["fileCounts"].items()):
        lines.append(f"- {status} ({count})")
    lines += ["", "| File | Physical | Observed | Review | Candidate ranges |", "|---|---|---|---|---:|"]
    for entry in report["files"]:
        if entry["status"] in ("external", "aligned", "inactive"):
            continue
        candidates = sum(r["status"] == "candidate" for r in entry["ranges"])
        lines.append(f"| `{entry['file']}` | {entry['physical']} | {entry['observed'] or '—'} "
                     f"| {entry['status']} | {candidates} |")
    return "\n".join(lines) + "\n"


def snapshot(out, root, scopes):
    source = out / "sharing.json"
    if not source.is_file():
        raise ValueError("Missing sharing.json in the output directory.")
    data = source.read_bytes()
    write(json.loads(data), out, root, scopes, digest=hashlib.sha256(data).hexdigest())


def write(rows, out, root, scopes, *, digest=None):
    report = inventory(rows, root, scopes)
    stem = "ownership"
    if digest:
        stem += "-snapshot"
        report["snapshot"] = digest
    out.mkdir(parents=True, exist_ok=True)
    (out / (stem + ".json")).write_text(json.dumps(report, sort_keys=True), encoding="utf8")
    path = out / (stem + ".md")
    path.write_text(markdown(report), encoding="utf8", newline="\n")
    print(path, report["fileCounts"])
    if report["unresolved"]:
        print(report["unresolved"], "unresolved targets excluded from placement suggestions")
    if any(d["resolution"] == "unavailable" for f in report["files"] for r in f["ranges"]
           for d in r["decisions"]):
        raise ValueError("Resolver unavailable. Check the block results before reviewing placement.")

def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="Workspace-relative source folder")
    parser.add_argument("--scopes", nargs="+", required=True, help="Ownership directories including common")
    parser.add_argument("--output", type=Path, required=True, help="Directory containing sharing.json")
    args = parser.parse_args()
    snapshot(args.output, args.root, args.scopes)


if __name__ == "__main__":
    main()
