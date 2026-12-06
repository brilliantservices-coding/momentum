"""Document store. Firestore in GCP, JSON files locally. Same tiny interface for both.

Collections used:
  agents/{id}            control: enabled, last_run_*, counters
  runs/{run_id}          one per agent execution: agent, status, started, finished, summary, log
  control/global         kill switch: {killed: bool, reason, at}
  costs/{yyyy-mm}        month-to-date spend from budget notifications
  universe/{symbol}      NSE equity list
  fundamentals/{symbol}  normalised metrics from the latest export
  filings/{id}           corporate announcements
  candidates/{symbol}    Pass 1 screen result
  alerts/{id}            forensic red flags
  proposals/{id}         order tickets awaiting human approval (phase 2 agents write these)
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any, Iterable

from .config import settings


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LocalStore:
    _lock = threading.Lock()

    def __init__(self, root=None):
        self.root = (root or settings.data_dir) / "db"
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, coll: str):
        return self.root / f"{coll}.json"

    def _load(self, coll: str) -> dict:
        p = self._path(coll)
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    def _save(self, coll: str, data: dict) -> None:
        tmp = self._path(coll).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
        tmp.replace(self._path(coll))

    def get(self, coll: str, doc_id: str) -> dict | None:
        with self._lock:
            return self._load(coll).get(doc_id)

    def set(self, coll: str, doc_id: str, doc: dict, merge: bool = False) -> None:
        with self._lock:
            data = self._load(coll)
            data[doc_id] = {**data.get(doc_id, {}), **doc} if merge else doc
            self._save(coll, data)

    def set_many(self, coll: str, docs: dict[str, dict], merge: bool = False) -> None:
        with self._lock:
            data = self._load(coll)
            for k, v in docs.items():
                data[k] = {**data.get(k, {}), **v} if merge else v
            self._save(coll, data)

    def delete(self, coll: str, doc_id: str) -> None:
        with self._lock:
            data = self._load(coll)
            data.pop(doc_id, None)
            self._save(coll, data)

    def list(self, coll: str, where: Iterable[tuple[str, str, Any]] = (), order_by: str | None = None,
             desc: bool = True, limit: int | None = None, fields: Iterable[str] | None = None) -> list[dict]:
        """fields: return only these fields (plus id), like a Firestore projection, to keep big reads small."""
        with self._lock:
            items = [{"id": k, **v} for k, v in self._load(coll).items()]
        for field, op, value in where:
            items = [i for i in items if _match(i.get(field), op, value)]
        if order_by:
            present = [i for i in items if i.get(order_by) is not None]
            present.sort(key=lambda i: i[order_by], reverse=desc)
            items = present + [i for i in items if i.get(order_by) is None]
        items = items[:limit] if limit else items
        if fields is not None:
            keep = set(fields)
            items = [{k: v for k, v in i.items() if k == "id" or k in keep} for i in items]
        return items

    def get_many(self, coll: str, ids: Iterable[str]) -> dict[str, dict]:
        with self._lock:
            data = self._load(coll)
        return {i: {"id": i, **data[i]} for i in ids if i in data}

    def count(self, coll: str, where: Iterable[tuple[str, str, Any]] = ()) -> int:
        return len(self.list(coll, where=where, fields=()))


def _match(actual, op, value) -> bool:
    if op == "==":
        return actual == value
    if op == "!=":
        return actual != value
    if op == "in":
        return actual in value
    if actual is None:
        return False
    return {">": actual > value, ">=": actual >= value, "<": actual < value, "<=": actual <= value}[op]


class FirestoreStore:
    def __init__(self):
        from google.cloud import firestore  # imported lazily so local mode needs no GCP libs at runtime

        self._fs = firestore
        self.db = firestore.Client(project=settings.project or None)

    def get(self, coll, doc_id):
        snap = self.db.collection(coll).document(doc_id).get()
        return snap.to_dict() if snap.exists else None

    def set(self, coll, doc_id, doc, merge=False):
        self.db.collection(coll).document(doc_id).set(doc, merge=merge)

    def set_many(self, coll, docs, merge=False):
        items = list(docs.items())
        for i in range(0, len(items), 400):  # Firestore batch limit is 500 writes
            batch = self.db.batch()
            for k, v in items[i:i + 400]:
                batch.set(self.db.collection(coll).document(k), v, merge=merge)
            batch.commit()

    def delete(self, coll, doc_id):
        self.db.collection(coll).document(doc_id).delete()

    def get_many(self, coll, ids):
        """One batched round trip for many documents (missing ones are left out)."""
        refs = [self.db.collection(coll).document(i) for i in dict.fromkeys(ids)]
        out = {}
        for i in range(0, len(refs), 300):
            for snap in self.db.get_all(refs[i:i + 300]):
                if snap.exists:
                    out[snap.id] = {"id": snap.id, **snap.to_dict()}
        return out

    def count(self, coll, where=()):
        """Server-side count: no documents are downloaded."""
        q, local = self._query(coll, where)
        if local:
            return len(self.list(coll, where=where, fields=[w[0] for w in local]))
        try:
            res = q.count().get()
            return int(res[0][0].value)
        except Exception:  # older client libraries: fall back to a projected read
            return len(self.list(coll, where=where, fields=["__name__"]))

    def _query(self, coll, where):
        from google.cloud.firestore_v1.base_query import FieldFilter

        q = self.db.collection(coll)
        where = list(where)
        local = []
        if len({f for f, _, _ in where}) > 1 and any(op != "==" for _, op, _ in where):
            local = [w for w in where if w[1] != "=="]
        for field, op, value in where:
            if (field, op, value) not in local:
                q = q.where(filter=FieldFilter(field, op, value))
        return q, local

    def list(self, coll, where=(), order_by=None, desc=True, limit=None, fields=None):
        """Filtered queries sort client-side so no composite indexes are needed (collections stay small).
        fields: a projection, so only those fields are downloaded (plus the id)."""
        from google.cloud.firestore_v1.base_query import FieldFilter

        q = self.db.collection(coll)
        where = list(where)
        # Firestore needs a composite index for an equality filter combined with a range/!= filter on another
        # field. In that case only the equality filters go to Firestore; the rest are applied here.
        local = []
        if len({f for f, _, _ in where}) > 1 and any(op != "==" for _, op, _ in where):
            local = [w for w in where if w[1] != "=="]
        for field, op, value in where:
            if (field, op, value) not in local:
                q = q.where(filter=FieldFilter(field, op, value))
        if order_by and not where:
            q = q.order_by(order_by, direction=self._fs.Query.DESCENDING if desc else self._fs.Query.ASCENDING)
        if limit and not where:
            q = q.limit(limit)
        if fields is not None:
            need = set(fields) | {f for f, _, _ in local} | ({order_by} if order_by else set())
            q = q.select(sorted(need) or ["__name__"])
        items = [{"id": s.id, **(s.to_dict() or {})} for s in q.stream()]
        if local:
            items = [i for i in items if all(_match(i.get(f), op, v) for f, op, v in local)]
        if order_by and where:
            present = sorted((i for i in items if i.get(order_by) is not None), key=lambda i: i[order_by], reverse=desc)
            items = present + [i for i in items if i.get(order_by) is None]
        return items[:limit] if limit else items


_store = None


def get_store():
    global _store
    if _store is None:
        _store = FirestoreStore() if settings.backend == "gcp" else LocalStore()
    return _store
