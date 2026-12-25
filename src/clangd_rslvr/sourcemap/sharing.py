"""Group identical live descriptors while retaining independent decision evidence."""
from collections import defaultdict

from .reconcile import OK


def inventory(groups, results, scope):
    """Group live identical ranges for discovery only. Keep each decision's own evidence."""
    locations = defaultdict(list)
    for key, subsystem, label, variants, targets in groups:
        for n, (target, result) in enumerate(zip(targets, results[key], strict=True), 1):
            d = target["descriptor"]
            identity = (d["file"], d["usr"], d["line"], d["column"], d["endLine"],
                        d["endColumn"], d["kind"], d["fingerprint"])
            if result["status"] not in OK or d["provisional"]:
                identity = (key, n)
            review = target["sharing"]
            locations[identity].append(dict(subsystem=subsystem, block=key, target=n,
                                            label=label, symbol=target["symbol"],
                                            mapped=sorted(variants), review=review,
                                            scope="pending" if review == "pending" else scope(review["variants"]),
                                            resolution=result["status"]))
    for identity, entries in locations.items():
        valid = len(identity) > 2
        variants = sorted({v for entry in entries for v in entry["mapped"]}) if valid else []
        yield dict(file=identity[0] if valid else None, line=identity[2] if valid else None,
                   candidate=variants, decisions=entries)
