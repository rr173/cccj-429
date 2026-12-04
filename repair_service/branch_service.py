#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
分馆数字展陈服务（独立本地进程，仅依赖 Python 3.10+ 标准库）。

定位：
  * 每个分馆一个进程，启动时用 --branch-id 绑定本分馆；
  * 通过两条互相独立的通道从馆务端（server.py）获取数据：
      - 状态通道 GET /api/exhibit-sync/state：展稿发布、展示授权（含撤回）、
        展位撤下的完整快照，带单调 state_seq；
      - 正文通道 GET /api/exhibit-sync/content/<展稿>/<页>：逐页下载页文，
        可分次、可失败重试、可重送，按 (展稿, 页) 隔离并校验指纹；
  * 访客只读一个展位：GET /api/booths/<booth_id> 一次拿到当前已启用展稿的
    全部页文与版次；不可展示时返回 displayable=false 与原因；
  * 断网时完全依据「最近一次成功同步的馆务状态 + 当前 UTC 时间」判定：
    授权到期即隐藏；撤回/续发/撤展位在状态同步成功后立即生效，与正文
    传输是否中断无关；
  * 最新发布稿必须正文齐全且每页有有效授权，才作为整体原子替换本地已启用
    稿；等待期旧稿仍有资格则继续展示，否则隐藏；授权恢复且展位未撤可恢复；
    新稿一旦启用，之后失去授权也不回退旧稿；只有已同步的最新发布稿可新启用；
  * 全部本地变更写入 append-only 哈希链事件日志 + state.json 快照，
    重启后继续遵守已收到的变更与已启用展稿；乱序/迟到的旧快照按 state_seq
    拒绝，迟到正文按展稿隔离，不会恢复已撤展项或拼出混版正文。

启动：
  python3 branch_service.py --port 8002 --data ./branch_data \
      --branch-id branch_west --museum-url http://127.0.0.1:8000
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
from urllib.parse import urlparse, parse_qs, quote
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# 小工具（与 server.py 同口径，保持本服务可独立运行）
# ---------------------------------------------------------------------------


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
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def parse_utc(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ApiError(400, "bad_iso_time",
                           f"时间必须是 ISO 8601 UTC 字符串: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def page_key(exhibit_id: str, page_id: str) -> str:
    """正文存储键：严格绑定展稿，迟到的旧展稿正文不可能混入新稿。"""
    return f"{exhibit_id}\x1f{page_id}"


def hash_page_payload(payload: dict) -> str:
    """与馆务端 exhibit_page_hash 完全一致的页指纹口径。"""
    return sha256({"page_id": payload["page_id"],
                   "ordinal": payload["ordinal"],
                   "page_label": payload.get("page_label", ""),
                   "lines": payload.get("lines", [])})


def grant_is_valid(grant: dict, now: datetime) -> bool:
    """未撤回且 valid_from <= now < valid_to（含起点、不含终点）。"""
    if grant.get("withdrawn"):
        return False
    return parse_utc(grant["valid_from"]) <= now < parse_utc(grant["valid_to"])


def exhibit_grant_status(exhibit: dict, grants: dict[str, dict],
                         now: datetime) -> dict:
    """逐页核对：每页至少一条当前有效授权；多条授权取并集。"""
    rows, all_ok = [], True
    for it in exhibit["items"]:
        covering = [g for g in grants.values()
                    if g["branch_id"] == exhibit["branch_id"]
                    and g["reader_id"] == it["reader_id"]
                    and g["version_no"] == it["version_no"]
                    and g["page_id"] == it["page_id"]]
        valid, withdrawn, expired, future = [], [], [], []
        for g in covering:
            if g.get("withdrawn"):
                withdrawn.append(g["id"])
            elif grant_is_valid(g, now):
                valid.append(g["id"])
            elif parse_utc(g["valid_from"]) > now:
                future.append(g["id"])
            else:
                expired.append(g["id"])
        authorized = bool(valid)
        all_ok = all_ok and authorized
        rows.append({"page_id": it["page_id"], "ordinal": it["ordinal"],
                     "authorized": authorized,
                     "valid_grant_ids": sorted(valid),
                     "withdrawn_grant_ids": sorted(withdrawn),
                     "expired_grant_ids": sorted(expired),
                     "future_grant_ids": sorted(future)})
    return {"all_authorized": all_ok, "pages": rows}


def auth_reason(auth: dict) -> str | None:
    """把逐页授权状态归约为展位不可展示的首要原因。"""
    for row in auth["pages"]:
        if row["authorized"]:
            continue
        if row["withdrawn_grant_ids"]:
            return "authorization_withdrawn"
        if row["expired_grant_ids"]:
            return "authorization_expired"
        if row["future_grant_ids"]:
            return "authorization_not_yet_valid"
        return "authorization_missing"
    return None


# ---------------------------------------------------------------------------
# 馆务端 HTTP 客户端（状态通道 + 正文通道；不可达显式上报，不臆测结果）
# ---------------------------------------------------------------------------

class MuseumUnreachable(Exception):
    """馆务端网络不可达 / 超时。"""


class MuseumClient:
    def __init__(self, base_url: str, timeout: float = 8.0):
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _get(self, path: str):
        if not self.configured:
            raise MuseumUnreachable("未配置馆务端地址 --museum-url")
        req = urllib.request.Request(self.base_url + path, method="GET",
                                     headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = {"error": {"code": "museum_bad_response",
                                     "message": str(exc)}}
            return exc.code, payload
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise MuseumUnreachable(str(exc)) from exc

    def sync_state(self, branch_id: str) -> dict:
        path = "/api/exhibit-sync/state?branch=" + quote(branch_id, safe="")
        status, obj = self._get(path)
        if status >= 400:
            err = obj.get("error", {}) if isinstance(obj, dict) else {}
            raise ApiError(502, err.get("code", "museum_state_failed"),
                           err.get("message", "馆务状态同步失败"),
                           details={"status": status})
        return obj

    def get_page(self, exhibit_id: str, page_id: str) -> dict:
        path = ("/api/exhibit-sync/content/"
                + quote(exhibit_id, safe="") + "/" + quote(page_id, safe=""))
        status, obj = self._get(path)
        if status == 404:
            err = obj.get("error", {}) if isinstance(obj, dict) else {}
            raise ApiError(404, err.get("code", "content_page_not_found"),
                           err.get("message", "馆务端没有该展稿页正文"))
        if status >= 400:
            err = obj.get("error", {}) if isinstance(obj, dict) else {}
            raise ApiError(502, err.get("code", "museum_content_failed"),
                           err.get("message", "正文下载失败"),
                           details={"status": status})
        return obj


# ---------------------------------------------------------------------------
# 分馆本地持久化状态（哈希链事件日志 + 快照，重启可重放）
# ---------------------------------------------------------------------------

class BranchStore:
    def __init__(self, data_dir: str, branch_id: str):
        self.data_dir = data_dir
        self.branch_id = branch_id
        os.makedirs(data_dir, exist_ok=True)
        self.log_path = os.path.join(data_dir, "events.log")
        self.snapshot_path = os.path.join(data_dir, "state.json")
        self.lock = threading.RLock()
        # 测试可替换为固定时钟；生产使用真实 UTC 时钟。
        self.clock = lambda: datetime.now(timezone.utc)
        self.events: list[dict] = []
        self.state = {
            "state_seq": 0,
            "state_applied_at": None,
            "exhibits": {},    # exhibit_id -> 馆务展稿快照（含有序 items/哈希）
            "grants": {},      # grant_id -> 授权快照（含撤回标记/时间窗）
            "booths": {},      # booth_id -> 中央展位字段 + 本地启用运行时
            "pages": {},       # "exhibit_id\x1fpage_id" -> 单页正文载荷
        }
        self._replay()

    # ---- 持久化 ---------------------------------------------------------

    def _append_event(self, etype: str, target_id: str, payload: dict,
                      snapshots: dict):
        prev = self.events[-1]["event_hash"] if self.events else \
            hashlib.sha256(b"branch-genesis").hexdigest()
        evt = {"event_id": new_id("bevt"), "type": etype, "ts": now_iso(),
               "actor": {"id": "branch_service", "branch_id": self.branch_id},
               "target_type": etype.replace("branch_", ""),
               "target_id": target_id, "payload": payload,
               "snapshots": snapshots, "prev_hash": prev}
        evt["event_hash"] = sha256({k: v for k, v in evt.items()
                                    if k != "event_hash"})
        line = json.dumps(evt, ensure_ascii=False)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.events.append(json.loads(line))
        self._save_snapshot()
        return evt

    def _save_snapshot(self):
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"branch_id": self.branch_id, "state": self.state,
                       "event_count": len(self.events)}, f,
                      ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)

    def _replay(self):
        if os.path.exists(self.log_path):
            self.events = []
            with open(self.log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    evt = json.loads(line)
                    self.events.append(evt)
                    self._replay_event(evt)
            if self.events:
                self._save_snapshot()
        elif os.path.exists(self.snapshot_path):
            with open(self.snapshot_path, "r", encoding="utf-8") as f:
                blob = json.load(f)
            st = blob.get("state", {})
            for k, v in st.items():
                if k in self.state:
                    self.state[k] = v

    def _replay_event(self, evt: dict):
        """按事件类型把本地变更重放回内存（不再追加事件）。"""
        etype = evt["type"]
        snaps = evt.get("snapshots") or {}
        if etype == "branch_state_synced":
            bundle = (evt.get("payload") or {}).get("bundle") or snaps.get("bundle")
            if bundle:
                self._merge_bundle(bundle)
            self.state["state_seq"] = max(
                self.state["state_seq"], int((evt.get("payload") or {})
                                             .get("state_seq", 0)))
            self.state["state_applied_at"] = evt.get("ts")
        elif etype == "branch_page_stored":
            page = snaps.get("page")
            if page and page.get("exhibit_id") and page.get("page_id"):
                self.state["pages"][page_key(page["exhibit_id"],
                                             page["page_id"])] = \
                    copy.deepcopy(page)
        elif etype == "branch_exhibit_activated":
            booth = snaps.get("booth")
            if booth and booth.get("booth_id"):
                self.state["booths"][booth["booth_id"]] = copy.deepcopy(booth)

    def verify_chain(self) -> dict:
        prev = hashlib.sha256(b"branch-genesis").hexdigest()
        for i, evt in enumerate(self.events):
            if evt["prev_hash"] != prev:
                return {"ok": False, "index": i,
                        "broken_at": evt["event_id"], "reason": "prev_hash 不匹配"}
            if sha256({k: v for k, v in evt.items() if k != "event_hash"}) \
                    != evt["event_hash"]:
                return {"ok": False, "index": i,
                        "broken_at": evt["event_id"],
                        "reason": "event_hash 不匹配"}
            prev = evt["event_hash"]
        return {"ok": True, "events": len(self.events),
                "branch_id": self.branch_id,
                "log_path": os.path.abspath(self.log_path)}

    # ---- 状态快照应用（seq 防乱序/并行/迟到覆盖） ------------------------

    def _merge_bundle(self, bundle: dict):
        """把馆务完整状态快照合并进本地；展位启用运行时按 booth 保留。"""
        self.state["exhibits"] = {e["id"]: copy.deepcopy(e)
                                  for e in bundle.get("exhibits", [])}
        self.state["grants"] = {g["id"]: copy.deepcopy(g)
                                for g in bundle.get("grants", [])}
        merged_booths: dict[str, dict] = {}
        for br in bundle.get("branches", []):
            for b in br.get("booths", []):
                bid = str(b.get("booth_id") or "")
                if not bid:
                    continue
                old = self.state["booths"].get(bid, {})
                rt = {k: copy.deepcopy(b.get(k)) for k in (
                    "booth_id", "name", "status", "created_at", "updated_at",
                    "takedown_seq", "last_takedown_at",
                    "last_takedown_reason", "last_takedown_by",
                    "last_exhibit_id")}
                rt["branch_id"] = br.get("branch_id", self.branch_id)
                # 本地启用指针与激活历史是分馆运行时事实，状态同步不得清空/回退
                rt["active_exhibit_id"] = old.get("active_exhibit_id")
                rt["activated_at"] = old.get("activated_at")
                rt["activation_history"] = old.get("activation_history", [])
                merged_booths[bid] = rt
        # 保留快照未覆盖到的本地展位（例如手工/跨过滤条件测试），正常同步
        # （按 --branch-id 过滤的完整分馆快照）不会走到这里。
        for bid, old in self.state["booths"].items():
            merged_booths.setdefault(bid, old)
        self.state["booths"] = merged_booths

    def apply_bundle(self, bundle: dict) -> dict:
        with self.lock:
            seq = int(bundle.get("state_seq") or 0)
            if seq < self.state["state_seq"]:
                # 乱序/迟到的旧快照：拒绝覆盖，已启用展稿与新状态不受影响。
                return {"applied": False, "stale": True,
                        "bundle_seq": seq, "state_seq": self.state["state_seq"]}
            self._merge_bundle(bundle)
            self.state["state_seq"] = seq
            self.state["state_applied_at"] = now_iso()
            self._append_event(
                "branch_state_synced", f"state-{seq}",
                {"state_seq": seq,
                 "exhibits": len(self.state["exhibits"]),
                 "grants": len(self.state["grants"]),
                 "booths": len(self.state["booths"]),
                 "branch_filter": bundle.get("branch_filter")},
                {"bundle": copy.deepcopy(bundle)})
            activations = self._reevaluate_all_locked(self.clock())
            return {"applied": True, "stale": False,
                    "state_seq": seq,
                    "booths": [self.booth_status_locked(bid)
                               for bid in sorted(self.state["booths"])],
                    "activations": activations}

    # ---- 正文入库（指纹校验 + 严格展稿键隔离） ---------------------------

    def ingest_page(self, payload: dict) -> dict:
        with self.lock:
            eid = str(payload.get("exhibit_id") or "")
            pid = str(payload.get("page_id") or "")
            if not eid or not pid:
                raise ApiError(400, "bad_page_payload",
                               "正文载荷需含 exhibit_id 与 page_id")
            ex = self.state["exhibits"].get(eid)
            if ex is None:
                raise ApiError(409, "exhibit_not_synced",
                               f"展稿 {eid} 的状态尚未同步，拒绝其正文入库")
            item = next((it for it in ex["items"] if it["page_id"] == pid), None)
            if item is None:
                raise ApiError(404, "page_not_in_exhibit",
                               f"展稿 {eid} 不包含页 {pid}，拒绝混版正文")
            if "ordinal" not in payload or "lines" not in payload:
                raise ApiError(400, "bad_page_payload",
                               "正文载荷需含 ordinal 与 lines")
            actual_hash = hash_page_payload(payload)
            expected_hash = item.get("page_hash")
            if expected_hash and actual_hash != expected_hash:
                raise ApiError(409, "page_hash_mismatch",
                               "下载正文的指纹与展稿引用不一致，拒绝入库",
                               details={"exhibit_id": eid, "page_id": pid,
                                        "expected": expected_hash,
                                        "actual": actual_hash})
            if payload.get("page_hash") and payload["page_hash"] != expected_hash:
                raise ApiError(409, "page_hash_mismatch",
                               "馆务返回的 page_hash 与展稿引用不一致",
                               details={"exhibit_id": eid, "page_id": pid})
            key = page_key(eid, pid)
            replayed = key in self.state["pages"]
            self.state["pages"][key] = copy.deepcopy(payload)
            self._append_event(
                "branch_page_stored", key,
                {"exhibit_id": eid, "page_id": pid, "page_hash": actual_hash,
                 "replayed": replayed},
                {"page": copy.deepcopy(payload)})
            activations = self._reevaluate_all_locked(self.clock())
            return {"ok": True, "exhibit_id": eid, "page_id": pid,
                    "page_hash": actual_hash, "replayed": replayed,
                    "activations": activations}

    # ---- 下载计划 -------------------------------------------------------

    def plan_content(self, body: dict) -> list[dict]:
        """
        计算待下载页：默认覆盖每个展位「最新发布稿 + 已启用稿」中尚未
        完整入库（或指纹不符）的页；可按 exhibit_id / booth_id 收窄。
        """
        with self.lock:
            wanted: list[tuple[str, str, str]] = []  # (booth, exhibit, page)
            if body.get("exhibit_id"):
                eid = str(body["exhibit_id"])
                ex = self.state["exhibits"].get(eid)
                if ex is None:
                    raise ApiError(409, "exhibit_not_synced",
                                   f"展稿 {eid} 状态尚未同步")
                for it in ex["items"]:
                    if not self._page_verified_locked(ex, it):
                        wanted.append((ex["booth_id"], eid, it["page_id"]))
                return [{"booth_id": b, "exhibit_id": e, "page_id": p}
                        for b, e, p in wanted]
            booth_filter = str(body.get("booth_id") or "").strip() or None
            for bid, booth in sorted(self.state["booths"].items()):
                if booth_filter and bid != booth_filter:
                    continue
                target_ids = []
                latest = self._latest_exhibit_id_locked(bid)
                if latest:
                    target_ids.append(latest)
                active = booth.get("active_exhibit_id")
                if active and active not in target_ids:
                    target_ids.append(active)
                for eid in target_ids:
                    ex = self.state["exhibits"].get(eid)
                    if ex is None:
                        continue
                    for it in ex["items"]:
                        if not self._page_verified_locked(ex, it):
                            wanted.append((bid, eid, it["page_id"]))
            if booth_filter and booth_filter not in self.state["booths"]:
                raise ApiError(404, "booth_not_synced",
                               f"分馆尚未同步到展位 {booth_filter}")
            return [{"booth_id": b, "exhibit_id": e, "page_id": p}
                    for b, e, p in wanted]

    def _page_verified_locked(self, ex: dict, item: dict) -> bool:
        p = self.state["pages"].get(page_key(ex["id"], item["page_id"]))
        if p is None:
            return False
        if item.get("page_hash") and hash_page_payload(p) != item["page_hash"]:
            return False
        return True

    # ---- 展位状态机：最新稿整体启用 / 资格动态判定 ----------------------

    def _latest_exhibit_id_locked(self, booth_id: str) -> str | None:
        cands = [e for e in self.state["exhibits"].values()
                 if e["booth_id"] == booth_id]
        if not cands:
            return None
        return max(cands, key=lambda e: (e["seq"], e["id"]))["id"]

    def _exhibit_readiness_locked(self, ex: dict, now: datetime) -> dict:
        missing, hash_bad = [], []
        for it in ex["items"]:
            p = self.state["pages"].get(page_key(ex["id"], it["page_id"]))
            if p is None:
                missing.append(it["page_id"])
            elif not self._page_verified_locked(ex, it):
                hash_bad.append(it["page_id"])
        auth = exhibit_grant_status(ex, self.state["grants"], now)
        ready = not missing and not hash_bad and auth["all_authorized"]
        return {"ready": ready, "missing_pages": missing,
                "hash_bad_pages": hash_bad, "authorization": auth}

    def _reevaluate_all_locked(self, now: datetime) -> list[dict]:
        acts = []
        for bid in sorted(self.state["booths"]):
            rec = self._reevaluate_booth_locked(bid,
                                                self.state["booths"][bid], now)
            if rec:
                acts.append(rec)
        return acts

    def _reevaluate_booth_locked(self, booth_id: str, booth: dict,
                                 now: datetime) -> dict | None:
        """
        每个展位独立的启用状态机：
          * 只有已同步的最新发布稿可新启用；
          * 最新稿正文齐全且每页当前有有效授权、且未被撤下屏障拦住时，
            才整体取代当前启用稿（原子切换，旧稿随即永久退役）；
          * 已启用稿的展示资格由读取侧按当前时间动态判定，本方法只负责
            「候选稿能否升格」，绝不回退到被替换的旧稿。
        """
        latest_id = self._latest_exhibit_id_locked(booth_id)
        booth["latest_exhibit_id"] = latest_id
        active_id = booth.get("active_exhibit_id")
        if not latest_id or active_id == latest_id:
            return None
        latest = self.state["exhibits"].get(latest_id)
        if latest is None:
            return None
        takedown_seq = int(booth.get("takedown_seq") or 0)
        if int(latest["seq"]) <= takedown_seq:
            # 最新稿发布于最近一次撤下之前：撤下结束此前所有展稿资格，
            # 撤下后尚未发布新稿，不能启用任何旧稿。
            return None
        readiness = self._exhibit_readiness_locked(latest, now)
        if not readiness["ready"]:
            return None
        replaced = active_id
        booth["active_exhibit_id"] = latest_id
        booth["activated_at"] = iso_utc(now)
        booth.setdefault("activation_history", []).append(
            {"exhibit_id": latest_id, "seq": latest["seq"],
             "replaced_exhibit_id": replaced, "at": booth["activated_at"]})
        rec = {"booth_id": booth_id, "exhibit_id": latest_id,
               "seq": latest["seq"], "replaced_exhibit_id": replaced,
               "at": booth["activated_at"]}
        self._append_event("branch_exhibit_activated", booth_id, rec,
                           {"booth": copy.deepcopy(booth),
                            "activation": copy.deepcopy(rec)})
        return rec

    # ---- 读模型 ---------------------------------------------------------

    def _booth_candidate_summary_locked(self, booth: dict, now: datetime):
        latest_id = booth.get("latest_exhibit_id") or \
            self._latest_exhibit_id_locked(booth["booth_id"])
        if not latest_id:
            return None
        ex = self.state["exhibits"].get(latest_id)
        if ex is None:
            return None
        readiness = self._exhibit_readiness_locked(ex, now)
        present = sum(1 for it in ex["items"]
                      if self._page_verified_locked(ex, it))
        return {"exhibit_id": latest_id, "title": ex["title"],
                "seq": ex["seq"], "published_at": ex.get("published_at"),
                "total_pages": len(ex["items"]),
                "pages_present": present,
                "pages_missing": readiness["missing_pages"],
                "hash_bad_pages": readiness["hash_bad_pages"],
                "authorization_all": readiness["authorization"]["all_authorized"],
                "authorization": readiness["authorization"],
                "barred_by_takedown": int(ex["seq"]) <=
                    int(booth.get("takedown_seq") or 0)}

    def booth_status_locked(self, booth_id: str) -> dict:
        now = self.clock()
        booth = self.state["booths"].get(booth_id)
        if booth is None:
            raise ApiError(404, "booth_not_synced",
                           f"分馆尚未同步到展位 {booth_id}")
        # 读路径也做一次懒升格：时钟跨过授权起点等情况无需等待专门同步。
        self._reevaluate_booth_locked(booth_id, booth, now)
        active_id = booth.get("active_exhibit_id")
        displayable, reason = False, None
        active_summary = None
        if active_id:
            ex = self.state["exhibits"].get(active_id)
            if ex is None:
                reason = "active_exhibit_missing"
            else:
                # 只要启用稿仍在，就回报其摘要与逐页授权（即使当前不可展示），
                # 便于访客端/运维区分「撤下」「失权」「缺正文」。
                active_summary = {
                    "exhibit_id": active_id, "title": ex["title"],
                    "seq": ex["seq"], "published_at": ex.get("published_at"),
                    "total_pages": len(ex["items"]),
                    "authorization": None}
                if int(ex["seq"]) <= int(booth.get("takedown_seq") or 0):
                    reason = "booth_taken_down"
                else:
                    readiness = self._exhibit_readiness_locked(ex, now)
                    active_summary["authorization"] = readiness["authorization"]
                    if not readiness["authorization"]["all_authorized"]:
                        reason = auth_reason(readiness["authorization"])
                    elif readiness["missing_pages"] or readiness["hash_bad_pages"]:
                        reason = "content_incomplete"
                    else:
                        displayable = True
        else:
            cand = self._booth_candidate_summary_locked(booth, now)
            if cand and cand["barred_by_takedown"]:
                reason = "booth_taken_down"
            elif cand and not cand["authorization_all"]:
                reason = auth_reason(cand["authorization"])
            elif cand and (cand["pages_missing"] or cand["hash_bad_pages"]):
                reason = "waiting_content"
            else:
                reason = "no_enabled_exhibit"
        return {"branch_id": booth.get("branch_id", self.branch_id),
                "booth_id": booth_id, "booth_name": booth.get("name", booth_id),
                "central_status": booth.get("status"),
                "takedown_seq": booth.get("takedown_seq", 0),
                "displayable": displayable, "reason": reason,
                "evaluated_at": iso_utc(now),
                "state_seq": self.state["state_seq"],
                "active": active_summary,
                "activation_history": copy.deepcopy(
                    booth.get("activation_history", [])),
                "candidate": self._booth_candidate_summary_locked(booth, now)}

    def booth_status(self, booth_id: str) -> dict:
        with self.lock:
            return self.booth_status_locked(booth_id)

    def booth_view(self, booth_id: str) -> dict:
        """访客一次读取一个展位：可展示则给同一展稿全部页文与版次。"""
        with self.lock:
            status = self.booth_status_locked(booth_id)
            if not status["displayable"]:
                return status
            booth = self.state["booths"][booth_id]
            ex = self.state["exhibits"][booth["active_exhibit_id"]]
            pages_out = []
            for it in ex["items"]:
                p = self.state["pages"][page_key(ex["id"], it["page_id"])]
                pages_out.append({
                    "ordinal": it["ordinal"],
                    "page_id": it["page_id"],
                    "page_label": p.get("page_label", it.get("page_label", "")),
                    "reader_id": it["reader_id"],
                    "reader_title": it.get("reader_title") or p.get("reader_title", ""),
                    "version_no": it["version_no"],
                    "doc_id": it.get("doc_id") or p.get("doc_id"),
                    "publication_no": it.get("publication_no")
                                      or p.get("publication_no"),
                    "origin_library": it.get("origin_library")
                                      or p.get("origin_library", ""),
                    "lines": copy.deepcopy(p["lines"]),
                    "page_hash": p.get("page_hash") or it.get("page_hash")})
            status["exhibit"] = {
                "exhibit_id": ex["id"], "title": ex["title"],
                "seq": ex["seq"], "published_at": ex.get("published_at"),
                "published_by": ex.get("published_by"),
                "branch_id": ex["branch_id"], "booth_id": ex["booth_id"],
                "pages": pages_out}
            return status

    def list_booth_status(self) -> dict:
        with self.lock:
            return {"branch_id": self.branch_id,
                    "state_seq": self.state["state_seq"],
                    "items": [self.booth_status_locked(bid)
                              for bid in sorted(self.state["booths"])]}

    def local_state(self) -> dict:
        with self.lock:
            pages = [{"key": k, "exhibit_id": p.get("exhibit_id"),
                      "page_id": p.get("page_id"),
                      "page_hash": p.get("page_hash") or hash_page_payload(p),
                      "line_count": len(p.get("lines", []))}
                     for k, p in sorted(self.state["pages"].items())]
            return {"branch_id": self.branch_id,
                    "clock": iso_utc(self.clock()),
                    "state_seq": self.state["state_seq"],
                    "state_applied_at": self.state["state_applied_at"],
                    "counts": {"exhibits": len(self.state["exhibits"]),
                               "grants": len(self.state["grants"]),
                               "booths": len(self.state["booths"]),
                               "pages": len(self.state["pages"]),
                               "events": len(self.events)},
                    "booths": [self.booth_status_locked(bid)
                               for bid in sorted(self.state["booths"])],
                    "pages": pages}


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

ROUTES = [
    ("GET", r"^/$", "index"),
    ("GET", r"^/api/health$", "health"),
    ("GET", r"^/api/booths$", "list_booths"),
    ("GET", r"^/api/booths/(?P<booth>[^/]+)/status$", "booth_status"),
    ("GET", r"^/api/booths/(?P<booth>[^/]+)$", "booth_view"),
    ("POST", r"^/api/sync/state$", "sync_state"),
    ("POST", r"^/api/sync/page$", "sync_page"),
    ("POST", r"^/api/sync/content$", "sync_content"),
    ("POST", r"^/api/sync/run$", "sync_run"),
    ("GET", r"^/api/local/state$", "local_state"),
    ("GET", r"^/api/verify$", "verify"),
    ("GET", r"^/api/events$", "events"),
]
COMPILED = [(m, re.compile(p), h) for m, p, h in ROUTES]

INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>分馆数字展陈 · {branch}</title>
<style>
body{{font-family:serif;max-width:860px;margin:24px auto;padding:0 16px;color:#222}}
h1{{font-size:22px}} .booth{{border:1px solid #ccc;border-radius:8px;padding:12px 16px;margin:12px 0}}
.ok{{color:#0a7a34}} .bad{{color:#b3261e}} .page{{white-space:pre-wrap;margin:8px 0;padding:8px;background:#f7f3e8;border-radius:6px}}
.ed{{color:#666;font-size:12px}} button{{margin:4px 8px 4px 0;padding:4px 12px}}
</style></head><body>
<h1>分馆数字展陈（离线可读） · {branch}</h1>
<p class="ed">本页面由本地分馆服务提供；数据来自最近一次馆务同步与本地授权判定。</p>
<div id="booths">加载中…</div>
<script>
async function load(){{
  const r = await fetch('/api/booths'); const d = await r.json();
  const box = document.getElementById('booths'); box.innerHTML='';
  for (const b of d.items){{
    const div = document.createElement('div'); div.className='booth';
    const head = document.createElement('h2');
    head.textContent = b.booth_name + ' (' + b.booth_id + ') ';
    const tag = document.createElement('span');
    tag.className = b.displayable ? 'ok' : 'bad';
    tag.textContent = b.displayable ? '可展示' : ('不可展示：' + b.reason);
    head.appendChild(tag); div.appendChild(head);
    const btn = document.createElement('button'); btn.textContent='读取展位全文';
    btn.onclick = async () => {{
      const v = await (await fetch('/api/booths/' + encodeURIComponent(b.booth_id))).json();
      let html = '';
      if (v.displayable) {{
        html = '<h3>' + v.exhibit.title + '</h3>';
        for (const p of v.exhibit.pages) {{
          html += '<div class="page"><div class="ed">' + p.reader_title +
            ' · 版次 v' + p.version_no + (p.publication_no ? ' / ' + p.publication_no : '') +
            ' · 页 ' + p.ordinal + '（' + p.page_id.slice(0,10) + '…）</div>' +
            p.lines.map(l => l.text).join('\\n') + '</div>';
        }}
      }} else {{ html = '<p class="bad">当前不可展示：' + v.reason + '</p>'; }}
      out.innerHTML = html;
    }};
    div.appendChild(btn);
    const out = document.createElement('div'); div.appendChild(out);
    box.appendChild(div);
  }}
}}
load();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    store: BranchStore = None
    museum: MuseumClient = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, status: int, html: str):
        data = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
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
            for method, rx, handler_name in COMPILED:
                if method != self.command:
                    continue
                m = rx.match(parsed.path)
                if not m:
                    continue
                body = self._read_body() if self.command == "POST" else {}
                result = getattr(self, handler_name)(m.groupdict(), body, qs)
                if handler_name == "index":
                    self._send_html(200, result)
                else:
                    self._send(200, result)
                return
            self._send(404, {"error": {"code": "not_found",
                                       "message": parsed.path}})
        except ApiError as exc:
            err = {"error": {"code": exc.code, "message": exc.message}}
            if exc.details is not None:
                err["error"]["details"] = exc.details
            self._send(exc.status, err)
        except Exception as exc:  # 兜底，避免线程静默崩溃
            self._send(500, {"error": {"code": "internal_error",
                                       "message": str(exc)}})

    # ---- 端点实现 -------------------------------------------------------

    def index(self, p, body, qs):
        return INDEX_HTML.format(branch=self.store.branch_id)

    def health(self, p, body, qs):
        with self.store.lock:
            return {"ok": True, "service": "branch-exhibit",
                    "branch_id": self.store.branch_id,
                    "ts": now_iso(), "clock": iso_utc(self.store.clock()),
                    "museum_url": self.museum.base_url,
                    "state_seq": self.store.state["state_seq"],
                    "exhibits": len(self.store.state["exhibits"]),
                    "grants": len(self.store.state["grants"]),
                    "booths": len(self.store.state["booths"]),
                    "pages": len(self.store.state["pages"]),
                    "events": len(self.store.events)}

    def list_booths(self, p, body, qs):
        return self.store.list_booth_status()

    def booth_status(self, p, body, qs):
        return self.store.booth_status(p["booth"])

    def booth_view(self, p, body, qs):
        return self.store.booth_view(p["booth"])

    def sync_state(self, p, body, qs):
        try:
            bundle = self.museum.sync_state(self.store.branch_id)
        except MuseumUnreachable as exc:
            raise ApiError(502, "museum_unreachable",
                           f"馆务状态通道不可达，保留最近确认状态: {exc}")
        report = self.store.apply_bundle(bundle)
        return {"channel": "state", "synced": True, **report}

    def sync_page(self, p, body, qs):
        eid = str(body.get("exhibit_id") or "").strip()
        pid = str(body.get("page_id") or "").strip()
        if not eid or not pid:
            raise ApiError(400, "page_ref_required",
                           "需提供 exhibit_id 与 page_id")
        try:
            payload = self.museum.get_page(eid, pid)
        except MuseumUnreachable as exc:
            raise ApiError(502, "museum_unreachable",
                           f"正文通道不可达，页未入库: {exc}")
        ingested = self.store.ingest_page(payload)
        return {"channel": "content_page", "downloaded": True, **ingested}

    def sync_content(self, p, body, qs):
        plan = self.store.plan_content(body or {})
        results, activations = [], []
        for ref in plan:
            try:
                payload = self.museum.get_page(ref["exhibit_id"], ref["page_id"])
                ing = self.store.ingest_page(payload)
                results.append({"ok": True, **ref,
                                "replayed": ing["replayed"],
                                "page_hash": ing["page_hash"]})
                for act in ing.get("activations", []):
                    if act not in activations:
                        activations.append(act)
            except MuseumUnreachable as exc:
                results.append({"ok": False, **ref,
                                "error": "museum_unreachable",
                                "message": str(exc)})
            except ApiError as exc:
                results.append({"ok": False, **ref, "error": exc.code,
                                "message": exc.message,
                                "details": exc.details})
        failed = [r for r in results if not r["ok"]]
        return {"channel": "content", "requested": len(plan),
                "succeeded": len(results) - len(failed),
                "failed": len(failed), "results": results,
                "activations": activations,
                "booths": self.store.list_booth_status()["items"]}

    def sync_run(self, p, body, qs):
        """便捷组合：先同步状态，再下载缺失正文（两通道在内部仍独立进行）。"""
        state = self.sync_state(p, body, qs)
        content = self.sync_content(p, body, qs)
        return {"state": state, "content": content}

    def local_state(self, p, body, qs):
        return self.store.local_state()

    def verify(self, p, body, qs):
        return self.store.verify_chain()

    def events(self, p, body, qs):
        return {"items": self.store.events, "count": len(self.store.events)}


def main():
    ap = argparse.ArgumentParser(description="分馆数字展陈本地 HTTP 服务（离线可读）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8002)
    ap.add_argument("--data", default="./branch_data", help="本地数据目录")
    ap.add_argument("--branch-id", required=True, help="本分馆编号，如 branch_west")
    ap.add_argument("--museum-url", default="http://127.0.0.1:8000",
                    help="馆务端基地址，如 http://127.0.0.1:8000")
    ap.add_argument("--sync-timeout", type=float, default=8.0)
    args = ap.parse_args()

    store = BranchStore(os.path.abspath(args.data), args.branch_id)
    museum = MuseumClient(args.museum_url, args.sync_timeout)
    Handler.store = store
    Handler.museum = museum
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"分馆展陈服务已启动: http://{args.host}:{args.port} "
          f"(分馆 {args.branch_id})")
    print(f"本地数据目录: {os.path.abspath(args.data)}")
    print(f"馆务端地址: {museum.base_url}")
    print("访客读取: GET /api/booths/<booth_id> | 状态同步: POST /api/sync/state"
          " | 正文下载: POST /api/sync/content")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
        httpd.server_close()


if __name__ == "__main__":
    main()
