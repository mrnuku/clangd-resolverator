"""Integrated, authenticated symbol and register service."""
from pathlib import Path
import threading
import time

from ..paths import state_root, workspace_id
from .workspace import Workspace
from .symbols import SymbolIndex
from . import comparison, jobs


class SymbolServer:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        self.state = state_root() / "registers" / workspace_id(self.root, "schema6")
        self.status = {"stage": "starting", "path": str(self.root)}
        self.store = None
        self.symbols = None
        self.loader = threading.Thread(target=self._open, daemon=True)
        self.loader.start()

    def _open(self):
        started = time.monotonic()
        def progress(done, total):
            self.status = dict(stage="loading", done=done, total=total, path=str(self.root))
        try:
            self.store = Workspace(self.root, self.state, progress)
            self.symbols = SymbolIndex(self.state)
            self.status = dict(stage="ready", seconds=time.monotonic()-started, path=str(self.root))
        except Exception as exc:
            self.status = dict(stage="failed", error=str(exc), path=str(self.root))

    def request(self, body):
        if self.status["stage"] != "ready":
            if body["operation"] == "status":
                return dict(revision=None, result=self.status)
            raise ValueError(f"Register unavailable: {self.status}")
        op = body["operation"]
        if op == "status":
            reply = self.store.request(body)
            reply["result"].update(self.status)
            return reply
        if op == "job-status":
            result = jobs.status(self.state / "workflows.sqlite", body["job"])
        elif op == "scan-job":
            # One index owns its overlay and connection. Independent workspace
            # services can also be supplied as Worker instances by the SDK.
            def scan(file, selection):
                current = self.symbols.request(dict(operation="context-select", context=selection))
                if current["file"] != file or not current["current"]:
                    raise ValueError(f"Stale job context for {file}")
                return self.symbols.request(dict(operation="symbol-scan", context=selection))

            worker = jobs.Worker("local", body["snapshot"], int(body["workerBytes"]), scan)
            result = jobs.run_job(self.state / "workflows.sqlite", body["job"], body["snapshot"],
                                  body["files"], [worker], memory_budget=int(body["memoryBytes"]))
        elif op.startswith(("context-", "symbol-")):
            result = self.symbols.request(body)
        elif op in ("compare", "rank"):
            def resolve(ids):
                group = []
                for identity in ids:
                    hits = self.symbols.request(dict(operation="symbol-query", id=identity))["symbols"]
                    if len(hits) != 1:
                        raise ValueError(f"Stale or unknown symbol {identity}")
                    group.append(hits[0])
                return group

            reviewed = [resolve(pair) for pair in body.get("reviewed", ())]
            source = resolve(body["source"])
            if op == "compare":
                upstream = resolve(body["upstream"]) if "upstream" in body else None
                result = comparison.compare(source, resolve(body["target"]), upstream=upstream, reviewed=reviewed)
            else:
                result = comparison.rank(source, [resolve(group) for group in body["candidates"]], reviewed=reviewed)
        else:
            return self.store.request(body)
        return dict(revision=self.store.revision, result=result)

    def close(self):
        self.loader.join()
        if self.symbols:
            self.symbols.close()
        if self.store:
            self.store.close()
