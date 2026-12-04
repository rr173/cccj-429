#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
独立本地印务服务（仅标准库）。

职责：
  * 接收馆务端送来的复制批次并排队（不连接任何真实打印机）；
  * 整批开印：排队批次原子地转为 printed，代表实物已出、永久扣额；
  * 整批停印：排队批次原子地转为 cancelled；开印与停印谁先在本服务成立，
    谁就是最终结果，之后相反的操作一律不生效；
  * 先于送印请求到达的停印会留下「已停印」墓碑（tombstone），此后同一批次
    编号的送印请求迟到或重送都只得到 cancelled，绝不会重新排队；
  * 本服务单独持久化、可单独重启：append-only 哈希链事件日志 + 快照。

启动： python3 print_service.py --port 8001 --data ./print_data
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def sha256(obj) -> str:
    return hashlib.sha256(canon(obj)).hexdigest()


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code = status, code
        self.message, self.details = message, details


def _batch_content(body: dict) -> dict:
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise ApiError(400, "items_required", "items 必须是非空列表")
    norm = []
    for it in items:
        if not isinstance(it, dict):
            raise ApiError(400, "bad_item", "每个 items 项必须是对象")
        pid = it.get("page_id")
        copies = it.get("copies")
        if not pid:
            raise ApiError(400, "page_id_required", "items 项需 page_id")
        if isinstance(copies, bool) or not isinstance(copies, int) or copies <= 0:
            raise ApiError(400, "bad_copies", "copies 必须是正整数")
        norm.append({"page_id": str(pid), "copies": copies})
    norm.sort(key=lambda x: x["page_id"])
    return {"items": norm,
            "order_id": str(body.get("order_id", "")),
            "license_id": str(body.get("license_id", "")),
            "reader_id": str(body.get("reader_id", ""))}


class PrintStore:
    """印务端状态：批次队列与不可逆终态，全部写入哈希链事件日志。"""

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.log_path = os.path.join(data_dir, "events.log")
        self.snapshot_path = os.path.join(data_dir, "state.json")
        self.lock = threading.RLock()
        self.batches: dict[str, dict] = {}
        self.events: list[dict] = []
        self._replay()

    # ---- 持久化 ---------------------------------------------------------

    def _append_event(self, etype: str, batch_no: str, payload: dict, snaps):
        prev = self.events[-1]["event_hash"] if self.events else \
            hashlib.sha256(b"genesis").hexdigest()
        evt = {"event_id": new_id("pevt"), "type": etype, "ts": now_iso(),
               "target_type": "print_batch", "target_id": batch_no,
               "payload": payload, "snapshots": snaps, "prev_hash": prev}
        evt["event_hash"] = sha256({k: v for k, v in evt.items()
                                    if k != "event_hash"})
        line = json.dumps(evt, ensure_ascii=False)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.events.append(json.loads(line))
        self._save_snapshot()

    def _save_snapshot(self):
        state = {"batches": self.batches, "event_count": len(self.events)}
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)

    def _replay(self):
        if os.path.exists(self.log_path):
            self.batches, self.events = {}, []
            with open(self.log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    evt = json.loads(line)
                    self.events.append(evt)
                    snaps = evt.get("snapshots") or {}
                    got = snaps.get("print_batch")
                    for ent in (got if isinstance(got, list)
                                else [got] if got else []):
                        if ent and ent.get("batch_no"):
                            self.batches[ent["batch_no"]] = copy.deepcopy(ent)
            if self.events:
                self._save_snapshot()
        elif os.path.exists(self.snapshot_path):
            with open(self.snapshot_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.batches = state.get("batches", {})

    def verify_chain(self) -> dict:
        prev = hashlib.sha256(b"genesis").hexdigest()
        for i, evt in enumerate(self.events):
            if evt["prev_hash"] != prev:
                return {"ok": False, "index": i, "broken_at": evt["event_id"],
                        "reason": "prev_hash 不匹配"}
            if sha256({k: v for k, v in evt.items() if k != "event_hash"}) \
                    != evt["event_hash"]:
                return {"ok": False, "index": i, "broken_at": evt["event_id"],
                        "reason": "event_hash 不匹配"}
            prev = evt["event_hash"]
        return {"ok": True, "events": len(self.events),
                "log_path": os.path.abspath(self.log_path)}

    # ---- 队列 -----------------------------------------------------------

    def _get(self, batch_no: str) -> dict:
        if batch_no not in self.batches:
            raise ApiError(404, "print_batch_not_found",
                           f"印务端没有批次 {batch_no}")
        return self.batches[batch_no]

    def submit(self, body: dict, actor: dict | None = None) -> dict:
        """登记送印。编号幂等：同号同内容返回原批次；同号异内容拒绝。

        停印先到的批次留有墓碑，迟到/重送的送印请求返回 cancelled（并附
        最终结果），不排队、不占额。
        """
        batch_no = str(body.get("batch_no") or "").strip()
        if not batch_no:
            raise ApiError(400, "batch_no_required", "需提供调用方批次编号")
        content = _batch_content(body)
        content_hash = sha256(content)
        existing = self.batches.get(batch_no)
        if existing:
            if existing.get("tombstone"):
                # 停印先到：绝不重新排队；迟到的送印以停印结果为最终状态。
                return self._view(existing, replay=True)
            if existing["content_hash"] != content_hash:
                raise ApiError(409, "batch_no_reused",
                               "该批次编号已登记另一份内容",
                               details={"batch_no": batch_no,
                                        "state": existing["state"]})
            return self._view(existing, replay=True)

        batch = {
            "batch_no": batch_no,
            "content_hash": content_hash,
            "items": content["items"],
            "order_id": content["order_id"],
            "license_id": content["license_id"],
            "reader_id": content["reader_id"],
            "purpose": str(body.get("purpose", "")),
            "version_no": body.get("version_no"),
            "state": "queued",            # queued / printed / cancelled
            "tombstone": False,
            "created_at": now_iso(), "updated_at": now_iso(),
            "started_at": None, "cancelled_at": None,
            "created_by": (actor or {}).get("id", ""),
        }
        self.batches[batch_no] = batch
        self._append_event("print_batch_queued", batch_no,
                           {"batch_no": batch_no, "items": batch["items"],
                            "order_id": batch["order_id"],
                            "license_id": batch["license_id"]},
                           {"print_batch": batch})
        out = self._view(batch)
        out["idempotent_replay"] = False
        return out

    def start(self, batch_no: str) -> dict:
        """整批开印：排队 -> printed（原子）。已停印的批次不得开印。"""
        batch = self._get(batch_no)
        if batch["state"] == "cancelled":
            raise ApiError(409, "batch_cancelled",
                           "该批次已停印，不能开印",
                           details={"batch_no": batch_no, "state": "cancelled"})
        if batch["state"] == "printed":
            out = self._view(batch, replay=True)
            out["started"] = True
            return out
        batch["state"] = "printed"
        batch["started_at"] = now_iso()
        batch["updated_at"] = now_iso()
        self._append_event("print_batch_started", batch_no,
                           {"batch_no": batch_no, "items": batch["items"]},
                           {"print_batch": batch})
        out = self._view(batch)
        out["started"] = True
        return out

    def cancel(self, batch_no: str, reason: str = "") -> dict:
        """整批停印。先到者成立；已开印的批次不可停印。"""
        batch = self.batches.get(batch_no)
        if batch is None:
            # 停印先于送印到达：留下墓碑，之后任何送印/重送都不会排队。
            batch = {
                "batch_no": batch_no, "content_hash": None, "items": [],
                "order_id": "", "license_id": "", "reader_id": "",
                "purpose": "", "version_no": None,
                "state": "cancelled", "tombstone": True,
                "created_at": now_iso(), "updated_at": now_iso(),
                "started_at": None, "cancelled_at": now_iso(),
                "cancel_reason": reason,
            }
            self.batches[batch_no] = batch
            self._append_event("print_batch_cancelled", batch_no,
                               {"batch_no": batch_no, "tombstone": True,
                                "reason": reason},
                               {"print_batch": batch})
            out = self._view(batch)
            out["cancelled"] = True
            return out
        if batch["state"] == "printed":
            raise ApiError(409, "batch_already_printed",
                           "该批次已开印，实物已出，不能停印",
                           details={"batch_no": batch_no, "state": "printed"})
        if batch["state"] == "cancelled":
            out = self._view(batch, replay=True)
            out["cancelled"] = True
            return out
        batch["state"] = "cancelled"
        batch["cancelled_at"] = now_iso()
        batch["updated_at"] = now_iso()
        if reason:
            batch["cancel_reason"] = reason
        self._append_event("print_batch_cancelled", batch_no,
                           {"batch_no": batch_no,
                            "items": batch.get("items", []), "reason": reason},
                           {"print_batch": batch})
        out = self._view(batch)
        out["cancelled"] = True
        return out

    # ---- 读模型 ---------------------------------------------------------

    @staticmethod
    def _view(batch: dict, replay: bool = False) -> dict:
        out = {k: batch.get(k) for k in
               ("batch_no", "state", "items", "order_id", "license_id",
                "reader_id", "purpose", "version_no", "tombstone",
                "created_at", "updated_at", "started_at", "cancelled_at",
                "cancel_reason")}
        out["progress"] = {"state": batch["state"],
                           "queued": batch["created_at"] is not None,
                           "started": batch.get("started_at") is not None,
                           "cancelled": batch.get("cancelled_at") is not None}
        if replay:
            out["idempotent_replay"] = True
        return out

    def view(self, batch_no: str) -> dict:
        return self._view(self._get(batch_no))

    def list_batches(self) -> list[dict]:
        return [self._view(self.batches[k]) for k in sorted(self.batches)]


ROUTES = [
    ("POST", r"^/api/batches$", "submit"),
    ("GET", r"^/api/batches$", "list_batches"),
    ("GET", r"^/api/batches/(?P<no>[^/]+)$", "get_batch"),
    ("POST", r"^/api/batches/(?P<no>[^/]+)/start$", "start"),
    ("POST", r"^/api/batches/(?P<no>[^/]+)/cancel$", "cancel"),
    ("GET", r"^/api/health$", "health"),
    ("GET", r"^/api/events$", "events"),
    ("GET", r"^/api/verify$", "verify"),
]
COMPILED = [(m, re.compile(p), h) for m, p, h in ROUTES]


class Handler(BaseHTTPRequestHandler):
    store: PrintStore = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ApiError(400, "bad_json", f"请求体不是合法 JSON: {exc}")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_body", "请求体必须是 JSON 对象")
        return body

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        try:
            for method, rx, name in COMPILED:
                if method != self.command:
                    continue
                m = rx.match(parsed.path)
                if not m:
                    continue
                with self.store.lock:
                    body = self._body() if self.command == "POST" else {}
                    result = getattr(self, name)(m.groupdict(), body, qs)
                self._send(200, result)
                return
            self._send(404, {"error": {"code": "not_found",
                                       "message": parsed.path}})
        except ApiError as exc:
            err = {"error": {"code": exc.code, "message": exc.message}}
            if exc.details is not None:
                err["error"]["details"] = exc.details
            self._send(exc.status, err)
        except Exception as exc:
            self._send(500, {"error": {"code": "internal_error",
                                       "message": str(exc)}})

    # ---- 端点 -----------------------------------------------------------

    def submit(self, p, body, qs):
        return self.store.submit(body, {"id": body.get("actor", "")})

    def list_batches(self, p, body, qs):
        items = self.store.list_batches()
        if "state" in qs:
            items = [x for x in items if x["state"] in qs["state"]]
        return {"items": items, "count": len(items)}

    def get_batch(self, p, body, qs):
        return self.store.view(p["no"])

    def start(self, p, body, qs):
        return self.store.start(p["no"])

    def cancel(self, p, body, qs):
        return self.store.cancel(p["no"], str(body.get("reason", "")))

    def health(self, p, body, qs):
        return {"ok": True, "service": "print", "ts": now_iso(),
                "batches": len(self.store.batches),
                "queued": sum(1 for b in self.store.batches.values()
                              if b["state"] == "queued"),
                "printed": sum(1 for b in self.store.batches.values()
                               if b["state"] == "printed"),
                "cancelled": sum(1 for b in self.store.batches.values()
                                 if b["state"] == "cancelled"),
                "events": len(self.store.events)}

    def events(self, p, body, qs):
        evts = self.store.events
        if "type" in qs:
            evts = [e for e in evts if e["type"] in set(qs["type"])]
        return {"items": evts, "count": len(evts)}

    def verify(self, p, body, qs):
        return self.store.verify_chain()


def main():
    ap = argparse.ArgumentParser(description="本地印务服务（队列与整批开印）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--data", default="./print_data")
    args = ap.parse_args()
    store = PrintStore(os.path.abspath(args.data))
    Handler.store = store
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"印务服务已启动: http://{args.host}:{args.port}")
    print(f"数据目录: {os.path.abspath(args.data)}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
        httpd.server_close()


if __name__ == "__main__":
    main()
