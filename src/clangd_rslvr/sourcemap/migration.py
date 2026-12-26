"""One-shot bootstrap for an empty local checkout. No Git or network mutations."""
from contextlib import closing
from pathlib import Path
import time

from . import checkpoints as cp
from .database import migrate


def convert(source: Path, destination: Path, *, split=(), progress=None):
    source, destination = source.resolve(strict=True), destination.resolve()
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("Source and destination must be disjoint")
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise FileExistsError("Use an empty staging directory")
    started = time.monotonic()
    with closing(migrate(source, split, progress)) as db:
        imported = time.monotonic()
        count = cp.export(db, destination)
        sizes = [f.stat().st_size for f in destination.iterdir()]
        return dict(partitions=count, bytes=sum(sizes), largest=max(sizes),
                    rows={table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                          for table in cp.TABLES},
                    importSeconds=imported-started, exportSeconds=time.monotonic()-imported)
