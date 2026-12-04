#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
散叶合订修复 —— 本地 Python JSON HTTP 服务（仅标准库）。

领域要点：
  * 实物叶片 leaf 有正(recto)/反(verso)两面，每面记录所属抄本区段 section
    与行号范围 line_start..line_end；照片证据可更新，历次照片均保留。
  * 合订提案 proposal 给出多叶的排列、朝向(orientation: normal/flipped)、
    页位(page_position)，以及显式缺叶位(gap)——gap 明确断开连续性。
  * 相邻页面仅在「同一抄本区段且行号恰好相接(prev_end+1 == next_start)」时连续。
  * 每张实物同时只能进入一份已批准送修清单；批准时锁定叶片并快照照片证据。
  * 失效叶或被另案锁定的叶只能被草案引用，不能进入批准单。
  * 馆方可纠正叶片的正反标记(flip)或两面行号；已批准未装订单须按新证据重判。
    倒向能恢复连续时仅提示「可修正」，须修复组显式确认后才能重新批准。
  * 已装订部分不随纠正逆转或重新调拨，保留当时证据；未装部分须仍能对接纠正后边界。
    已装部分之间出现新的内部矛盾时，清单只保留已装事实并关闭未装部分。
  * 交接按批准版本部分登记；已交未装叶只能继续装订或明确退回后才能被别案调走。
  * 全部变更以哈希链事件日志 append-only 保存，可校验、可重放。

启动：  python3 server.py --port 8000 --data ./data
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

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

SIDES = ("recto", "verso")
ORIENTATIONS = ("normal", "flipped")
# 清单状态：approved 正常在途；re_review 需重判（未装部分冻结）；
# conflicted 已装部分间出现新矛盾，只能关闭未装；closed 清单关闭。
LIST_STATES = ("approved", "re_review", "conflicted", "closed")
PROPOSAL_STATES = ("draft", "submitted", "approved", "superseded")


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


def req_actor(body: dict, qs: dict) -> dict:
    actor = body.get("actor") or (qs.get("actor", [""])[0] if qs else "")
    if not actor or not str(actor).strip():
        raise ApiError(400, "actor_required", "每次写操作必须提供 actor（操作人）")
    out = {"id": str(actor).strip()}
    library = body.get("library") or (qs.get("library", [""])[0] if qs else "")
    if library:
        out["library"] = str(library).strip()
    return out


def opt_int(v, name):
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(400, "bad_number", f"{name} 必须是整数")
    return v


# ---------------------------------------------------------------------------
# 连续性判定（领域核心）
# ---------------------------------------------------------------------------

def side_of(leaf: dict, side: str) -> dict:
    return leaf["sides"][side]


def entry_pages(leaf: dict, entry: dict) -> tuple[str, str]:
    """返回条目按朝向排列后的 (首页面, 末页面)。normal: recto 先；flipped: verso 先。"""
    if entry["orientation"] == "normal":
        return "recto", "verso"
    return "verso", "recto"


def gap_between(gaps, prev_pos, cur_pos) -> bool:
    """缺叶位是否落在 prev_pos 与 cur_pos 之间（含 cur 位），落在该区间即断开连续性。"""
    return any(prev_pos < g <= cur_pos for g in gaps)


def pages_adjacent(leaf_a: dict, side_a: str,
                   leaf_b: dict, side_b: str) -> tuple[bool, str | None]:
    """两面是否构成连续：同一抄本区段且行号恰好相接。"""
    a, b = side_of(leaf_a, side_a), side_of(leaf_b, side_b)
    if a["section"] != b["section"]:
        return False, f"区段不同: {a['section']} ≠ {b['section']}"
    if a["line_end"] + 1 != b["line_start"]:
        return False, (f"行号未相接: {a['section']} 止于 {a['line_end']}，"
                       f"下一面起于 {b['line_start']}（应起于 {a['line_end'] + 1}）")
    return True, None


def analyze_sequence(leaves_by_id: dict, entries: list[dict],
                     gaps: set[int]) -> dict:
    """
    对提案/版本的有序条目做连续性分析。
    gaps: 缺叶位所在的位置（position），其两侧强制不连续。
    返回:
      segments   连续段列表（每段为有序 entry_id 列表）
      breaks     所有断点 {position: 原因}，position 表示该位置与前一页之间断开
      all_continuous  除显式 gap 外是否全部连续
      correctable  是否仅靠倒向即可使全部非 gap 邻接连续
      suggestions  {entry_id: 建议朝向}（correctable=True 时给出）
    """
    segments: list[list[str]] = []
    breaks: dict[str, str] = {}
    cur: list[str] = []
    prev = None        # (leaf, side)
    prev_pos = None

    for e in entries:
        leaf = leaves_by_id.get(e["leaf_id"])
        if leaf is None:
            raise ApiError(409, "leaf_missing",
                           f"叶片 {e['leaf_id']} 不存在，无法分析")
        first_side, last_side = entry_pages(leaf, e)
        pos = e["position"]

        gap_before = prev_pos is not None and gap_between(gaps, prev_pos, pos)
        if prev is not None and not gap_before:
            ok, reason = pages_adjacent(prev[0], prev[1], leaf, first_side)
            if not ok:
                breaks[str(pos)] = reason
        if prev is None or gap_before or str(pos) in breaks:
            if cur:
                segments.append(cur)
            cur = []
        cur.append(e["entry_id"])
        prev = (leaf, last_side)
        prev_pos = pos

    if cur:
        segments.append(cur)
    return {
        "segments": segments,
        "breaks": breaks,
        "all_continuous": not breaks,
    }


def solve_correctable(leaves_by_id: dict, entries: list[dict],
                      gaps: set[int]) -> dict:
    """
    重判用：在不改变排列与页位的前提下，判断仅靠各叶倒向
    （normal <-> flipped）能否让所有非 gap 邻接恢复连续。
    每个条目只有两种朝向，按 runs（被 gap 切断的条目串）做状态搜索，
    单 run 仅 2 种全局可能，复杂度 O(n)。
    """
    suggestions: dict[str, str] = {}
    runs: list[list[dict]] = []
    cur: list[dict] = []
    prev_pos = None
    for e in entries:
        if prev_pos is not None and gap_between(gaps, prev_pos, e["position"]):
            if cur:
                runs.append(cur)
                cur = []
        cur.append(e)
        prev_pos = e["position"]
    if cur:
        runs.append(cur)

    for run in runs:
        solved = False
        for first_ori in ORIENTATIONS:
            candidate = {}
            prev_leaf = prev_side = None
            ok = True
            for idx, e in enumerate(run):
                leaf = leaves_by_id.get(e["leaf_id"])
                if leaf is None:
                    ok = False
                    break
                ori = first_ori if idx == 0 else None
                if idx > 0:
                    # 选择使本叶首页接上上一叶末页的朝向
                    picks = []
                    for cand_ori in ORIENTATIONS:
                        fs, _ls = entry_pages(leaf, {"orientation": cand_ori})
                        good, _ = pages_adjacent(prev_leaf, prev_side, leaf, fs)
                        if good:
                            picks.append(cand_ori)
                    if not picks:
                        ok = False
                        break
                    ori = picks[0]
                candidate[e["entry_id"]] = ori
                _fs, last_side = entry_pages(leaf, {"orientation": ori})
                prev_leaf, prev_side = leaf, last_side
            if ok:
                suggestions.update(candidate)
                solved = True
                break
        if not solved:
            return {"correctable": False, "suggestions": {}}

    # 叶内两面（recto->verso 或翻后）也必须行号相接，否则倒向无法解决
    for e in entries:
        leaf = leaves_by_id.get(e["leaf_id"])
        if leaf is None:
            return {"correctable": False, "suggestions": {}}
        ori = suggestions.get(e["entry_id"], e["orientation"])
        first_side, last_side = entry_pages(leaf, {"orientation": ori})
        ok, _ = pages_adjacent(leaf, first_side, leaf, last_side)
        if not ok:
            return {"correctable": False, "suggestions": {}}

    return {"correctable": True, "suggestions": suggestions}


# ---------------------------------------------------------------------------
# 存储：内存状态 + append-only 哈希链事件日志（可重放、可校验）
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.log_path = os.path.join(data_dir, "events.log")
        self.snapshot_path = os.path.join(data_dir, "state.json")
        self.lock = threading.RLock()
        self.leaves: dict[str, dict] = {}
        self.proposals: dict[str, dict] = {}
        self.lists: dict[str, dict] = {}
        self.events: list[dict] = []
        self._replay()

    # ---- 日志 -----------------------------------------------------------

    def _append_event(self, etype: str, target_type: str, target_id: str,
                      actor: dict, payload: dict, snapshots: dict):
        prev_hash = self.events[-1]["event_hash"] if self.events else \
            hashlib.sha256(b"genesis").hexdigest()
        body = {
            "event_id": new_id("evt"),
            "type": etype,
            "ts": now_iso(),
            "actor": actor,
            "target_type": target_type,
            "target_id": target_id,
            "payload": payload,
            "snapshots": snapshots,  # 变更后实体完整快照，供重放
            "prev_hash": prev_hash,
        }
        body["event_hash"] = sha256({k: v for k, v in body.items()
                                     if k != "event_hash"})
        line = json.dumps(body, ensure_ascii=False)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        # 内存中保留序列化后的独立副本，杜绝后续实体变更回溯污染历史快照
        self.events.append(json.loads(line))
        self._save_snapshot()
        return body

    def _save_snapshot(self):
        state = {"leaves": self.leaves, "proposals": self.proposals,
                 "lists": self.lists, "event_count": len(self.events)}
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)

    def _replay(self):
        """启动时优先从事件日志重放；日志缺失时退回 state.json。"""
        if os.path.exists(self.log_path):
            self.leaves, self.proposals, self.lists = {}, {}, {}
            self.events = []
            with open(self.log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    evt = json.loads(line)
                    self.events.append(evt)
                    self._apply_snapshot(evt["snapshots"])
            if self.events:
                self._save_snapshot()
        elif os.path.exists(self.snapshot_path):
            with open(self.snapshot_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.leaves = state.get("leaves", {})
            self.proposals = state.get("proposals", {})
            self.lists = state.get("lists", {})

    def _apply_snapshot(self, snaps: dict):
        for t, coll in (("leaf", self.leaves),
                        ("proposal", self.proposals),
                        ("list", self.lists)):
            if t in snaps and snaps[t]:
                coll[snaps[t]["id"]] = snaps[t]

    def verify_chain(self) -> dict:
        """逐条重算哈希链，给出可核对的历史依据校验结果。"""
        prev = hashlib.sha256(b"genesis").hexdigest()
        for i, evt in enumerate(self.events):
            if evt["prev_hash"] != prev:
                return {"ok": False, "broken_at": evt["event_id"],
                        "index": i, "reason": "prev_hash 不匹配"}
            expect = sha256({k: v for k, v in evt.items()
                             if k != "event_hash"})
            if expect != evt["event_hash"]:
                return {"ok": False, "broken_at": evt["event_id"],
                        "index": i, "reason": "event_hash 不匹配"}
            prev = evt["event_hash"]
        return {"ok": True, "events": len(self.events),
                "log_path": os.path.abspath(self.log_path)}

    # ---- 通用查询 -------------------------------------------------------

    def get_leaf(self, leaf_id: str) -> dict:
        if leaf_id not in self.leaves:
            raise ApiError(404, "leaf_not_found", f"叶片 {leaf_id} 不存在")
        return self.leaves[leaf_id]

    def get_proposal(self, pid: str) -> dict:
        if pid not in self.proposals:
            raise ApiError(404, "proposal_not_found", f"提案 {pid} 不存在")
        return self.proposals[pid]

    def get_list(self, lid: str) -> dict:
        if lid not in self.lists:
            raise ApiError(404, "list_not_found", f"清单 {lid} 不存在")
        return self.lists[lid]

    def list_locking_leaf(self, leaf_id: str, exclude_list: str | None = None):
        """返回当前把该叶锁在已批准/在途清单中的 (list, version_no)，没有则 None。"""
        for lst in self.lists.values():
            if exclude_list and lst["id"] == exclude_list:
                continue
            if lst["state"] == "closed":
                continue
            ver = lst["versions"][-1]
            if any(e["leaf_id"] == leaf_id for e in ver["entries"]):
                return lst, ver["version_no"]
        return None

    # ---- 叶片登记 / 照片 / 纠正 / 失效 ----------------------------------

    def register_leaf(self, body: dict, actor: dict) -> dict:
        leaf_id = body.get("leaf_id") or new_id("leaf")
        if leaf_id in self.leaves:
            raise ApiError(409, "leaf_exists", f"叶片编号 {leaf_id} 已存在")
        sides_in = body.get("sides")
        if not isinstance(sides_in, dict) or not all(s in sides_in for s in SIDES):
            raise ApiError(400, "sides_required",
                           "sides 必须同时包含 recto 与 verso 两面")
        sides = {}
        for s in SIDES:
            sd = sides_in[s]
            if not isinstance(sd, dict) or "section" not in sd \
                    or "line_start" not in sd or "line_end" not in sd:
                raise ApiError(400, "side_incomplete",
                               f"{s} 面需含 section/line_start/line_end")
            ls, le = opt_int(sd["line_start"], "line_start"), \
                opt_int(sd["line_end"], "line_end")
            if ls > le:
                raise ApiError(400, "bad_range", f"{s} 面行号起点大于终点")
            sides[s] = {"section": str(sd["section"]),
                        "line_start": ls, "line_end": le}
        leaf = {
            "id": leaf_id,
            "library": body.get("library", actor.get("library", "")),
            "sides": sides,
            "photos": [],
            "status": "available",   # available/invalid/locked/handed_over/bound
            "revision": 1,
            "locked_by_list": None,
            "location": body.get("location", ""),
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        photo = body.get("photo")
        if photo:
            leaf["photos"].append(self._photo(photo, actor))
        self.leaves[leaf_id] = leaf
        self._append_event("leaf_registered", "leaf", leaf_id, actor,
                           {"leaf_id": leaf_id}, {"leaf": leaf})
        return leaf

    @staticmethod
    def _photo(photo: dict, actor: dict) -> dict:
        if not isinstance(photo, dict) or not photo.get("uri"):
            raise ApiError(400, "photo_uri_required", "照片需含 uri")
        return {"photo_id": new_id("photo"), "uri": str(photo["uri"]),
                "note": photo.get("note", ""), "actor": actor["id"],
                "ts": now_iso()}

    def add_photo(self, leaf_id: str, body: dict, actor: dict) -> dict:
        leaf = self.get_leaf(leaf_id)
        leaf["photos"].append(self._photo(body, actor))
        leaf["updated_at"] = now_iso()
        self._append_event("photo_added", "leaf", leaf_id, actor,
                           {"leaf_id": leaf_id,
                            "photo_id": leaf["photos"][-1]["photo_id"]},
                           {"leaf": leaf})
        return leaf

    def correct_leaf(self, leaf_id: str, body: dict, actor: dict) -> dict:
        """
        馆方纠正：flip=true 交换正反标记；或提供 sides 重写两面行号/区段。
        纠正生成新 revision，旧值进入 revision_history；随后对所有引用该叶的
        已批准未装订清单做新证据重判。
        """
        leaf = self.get_leaf(leaf_id)
        flip = bool(body.get("flip", False))
        sides_in = body.get("sides")
        if not flip and not sides_in:
            raise ApiError(400, "correction_required",
                           "纠正需提供 flip=true 或 sides")
        old = copy.deepcopy({"sides": leaf["sides"], "revision": leaf["revision"]})
        if flip:
            leaf["sides"] = {"recto": leaf["sides"]["verso"],
                             "verso": leaf["sides"]["recto"]}
        if sides_in:
            if not isinstance(sides_in, dict) or not all(s in sides_in for s in SIDES):
                raise ApiError(400, "sides_required",
                               "sides 必须同时包含 recto 与 verso")
            new_sides = {}
            for s in SIDES:
                sd = sides_in[s]
                ls, le = opt_int(sd["line_start"], "line_start"), \
                    opt_int(sd["line_end"], "line_end")
                if ls > le:
                    raise ApiError(400, "bad_range", f"{s} 面行号起点大于终点")
                new_sides[s] = {"section": str(sd["section"]),
                                "line_start": ls, "line_end": le}
            leaf["sides"] = new_sides
        leaf["revision"] += 1
        leaf["updated_at"] = now_iso()
        leaf.setdefault("revision_history", []).append(
            {"revision": old["revision"], "sides": old["sides"],
             "changed_at": now_iso(), "actor": actor["id"]})
        self._append_event("leaf_corrected", "leaf", leaf_id, actor,
                           {"leaf_id": leaf_id, "flip": flip,
                            "new_revision": leaf["revision"]},
                           {"leaf": leaf})
        # 对引用该叶的在途清单重判
        impacts = self._reevaluate_lists_after_leaf_change(leaf_id, actor)
        leaf["_last_correction_impacts"] = impacts
        return leaf

    def invalidate_leaf(self, leaf_id: str, body: dict, actor: dict) -> dict:
        leaf = self.get_leaf(leaf_id)
        leaf["status"] = "invalid"
        leaf["updated_at"] = now_iso()
        self._append_event("leaf_invalidated", "leaf", leaf_id, actor,
                           {"leaf_id": leaf_id, "reason": body.get("reason", "")},
                           {"leaf": leaf})
        impacts = self._reevaluate_lists_after_leaf_change(leaf_id, actor)
        leaf["_last_correction_impacts"] = impacts
        return leaf

    def _reevaluate_lists_after_leaf_change(self, leaf_id: str, actor: dict) -> list:
        """纠正/失效后，对引用该叶的在途清单按新证据重新判定。"""
        impacts = []
        for lst in list(self.lists.values()):
            if lst["state"] == "closed":
                continue
            ver = lst["versions"][-1]
            if not any(e["leaf_id"] == leaf_id for e in ver["entries"]):
                continue
            before = lst["state"]
            bound_ids = {e["entry_id"] for p in lst["bound_parts"]
                         for e in p["entries"]}

            # 1) 已装部分之间的新内部矛盾：相邻的两个已装 part 对不上即冲突，
            #    冲突清单只能保留已装事实并关闭未装部分。
            if self._bound_parts_conflicted(lst):
                lst["state"] = "conflicted"
                lst["re_review"] = {"reason": "bound_parts_conflict",
                                    "detail": "已装部分之间按当前证据不再相接",
                                    "leaf_id": leaf_id}
            else:
                # 2) 未装部分按当前证据重判连续性
                gaps = {g["position"] for g in ver.get("gaps", [])}
                analysis = analyze_sequence(self.leaves, ver["entries"], gaps)
                if analysis["all_continuous"]:
                    # 已恢复连续：仍须修复组确认后重新批准，不自动回到 approved
                    sol = {"correctable": True,
                           "suggestions": {e["entry_id"]: e["orientation"]
                                           for e in ver["entries"]}}
                    lst["state"] = "re_review"
                    lst["re_review"] = {"reason": "leaf_corrected",
                                        "leaf_id": leaf_id,
                                        "correctable": True,
                                        "suggestions": sol["suggestions"],
                                        "detail": "新证据下连续已成立，待修复组确认重新批准"}
                else:
                    # 基于完整当前序列（含已装边界）判断倒向能否恢复；
                    # 已装条目的朝向不可改，求解时自然只能维持原朝向。
                    sol = solve_correctable(self.leaves, ver["entries"], gaps)
                    lst["state"] = "re_review"
                    lst["re_review"] = {
                        "reason": "leaf_corrected", "leaf_id": leaf_id,
                        "correctable": sol["correctable"],
                        "suggestions": sol["suggestions"],
                        "breaks": analysis["breaks"],
                        "detail": ("仅倒向可恢复连续，待修复组确认"
                                   if sol["correctable"]
                                   else "倒向无法恢复，须改提案后重新批准")}
            lst["updated_at"] = now_iso()
            self._append_event("list_re_evaluated", "list", lst["id"], actor,
                               {"list_id": lst["id"], "leaf_id": leaf_id,
                                "state_before": before,
                                "state_after": lst["state"],
                                "re_review": lst["re_review"]},
                               {"list": lst})
            impacts.append({"list_id": lst["id"], "state": lst["state"],
                            "re_review": lst["re_review"]})
        return impacts

    def _bound_parts_conflicted(self, lst: dict) -> bool:
        """
        已装 part 按 position 排序；仅当两个已装 part 在排列中直接相邻
        （中间没有未装条目/缺叶位）时，才要求其边界按当前证据仍相接。
        一旦对不上即构成不可重排掩盖的内部矛盾。
        """
        parts = sorted(lst["bound_parts"],
                       key=lambda p: min(e["position"] for e in p["entries"]))
        ver = lst["versions"][-1]
        all_positions = sorted(e["position"] for e in ver["entries"])
        gap_positions = {g["position"] for g in ver.get("gaps", [])}
        pos_map = {e["position"]: e for e in ver["entries"]}
        for a, b in zip(parts, parts[1:]):
            max_a = max(e["position"] for e in a["entries"])
            min_b = min(e["position"] for e in b["entries"])
            between = [p for p in all_positions if max_a < p < min_b]
            if between or gap_between(gap_positions, max_a, min_b):
                continue  # 中间隔着未装叶或缺叶位，不构成已装间直接矛盾
            ea, eb = pos_map[max_a], pos_map[min_b]
            la, lb = self.leaves.get(ea["leaf_id"]), self.leaves.get(eb["leaf_id"])
            if not la or not lb:
                return True
            _, last_side = entry_pages(la, ea)
            first_side, _ = entry_pages(lb, eb)
            ok, _ = pages_adjacent(la, last_side, lb, first_side)
            if not ok:
                return True
        return False

    # ---- 提案 -----------------------------------------------------------

    def _normalize_entry(self, e: dict, seen_positions: set,
                         seen_pages: set, index: int) -> dict:
        if not isinstance(e, dict) or "leaf_id" not in e:
            raise ApiError(400, "entry_incomplete",
                           f"条目 {index} 需含 leaf_id")
        leaf_id = str(e["leaf_id"])
        # 草案允许引用任何已知叶片（含失效/被锁叶），批准时才拦截
        if leaf_id not in self.leaves:
            raise ApiError(404, "leaf_not_found",
                           f"条目 {index} 引用的叶片 {leaf_id} 不存在")
        ori = e.get("orientation", "normal")
        if ori not in ORIENTATIONS:
            raise ApiError(400, "bad_orientation",
                           f"orientation 仅支持 {ORIENTATIONS}")
        pos = e.get("position")
        if not isinstance(pos, int) or isinstance(pos, bool):
            raise ApiError(400, "position_required",
                           f"条目 {index} 的 position 必须是整数")
        if pos in seen_positions:
            raise ApiError(400, "duplicate_position", f"页位 {pos} 重复")
        seen_positions.add(pos)
        page_pos = e.get("page_position")
        if page_pos is not None:
            page_pos = str(page_pos)
            if page_pos in seen_pages:
                raise ApiError(400, "duplicate_page_position",
                               f"页位标记 {page_pos} 重复")
            seen_pages.add(page_pos)
        return {"entry_id": new_id("entry"), "leaf_id": leaf_id,
                "orientation": ori, "position": pos,
                "page_position": page_pos or str(pos)}

    def _normalize_gaps(self, gaps_in, seen_positions: set) -> list[dict]:
        out = []
        for g in gaps_in or []:
            if not isinstance(g, dict) or "position" not in g:
                raise ApiError(400, "gap_incomplete",
                               "缺叶位需含 position（位于该 position 之前的断点）")
            pos = g["position"]
            if not isinstance(pos, int) or isinstance(pos, bool):
                raise ApiError(400, "bad_position", "gap.position 必须是整数")
            if pos in seen_positions:
                raise ApiError(400, "gap_on_entry",
                               f"缺叶位 {pos} 与实物条目页位冲突")
            seen_positions.add(pos)
            out.append({"position": pos, "note": g.get("note", "明确缺叶")})
        return out

    def create_proposal(self, body: dict, actor: dict) -> dict:
        entries_in = body.get("entries")
        if not isinstance(entries_in, list) or not entries_in:
            raise ApiError(400, "entries_required", "提案需含非空 entries")
        seen_pos, seen_pages = set(), set()
        entries = [self._normalize_entry(e, seen_pos, seen_pages, i)
                   for i, e in enumerate(entries_in)]
        gaps = self._normalize_gaps(body.get("gaps"), set(seen_pos))
        entries.sort(key=lambda e: e["position"])
        pid = new_id("prop")
        proposal = {
            "id": pid,
            "title": body.get("title", ""),
            "entries": entries,
            "gaps": sorted(gaps, key=lambda g: g["position"]),
            "status": "draft",
            "linked_list_id": None,
            "created_by": actor["id"],
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        self.proposals[pid] = proposal
        self._append_event("proposal_created", "proposal", pid, actor,
                           {"proposal_id": pid}, {"proposal": proposal})
        return proposal

    def update_proposal(self, pid: str, body: dict, actor: dict) -> dict:
        prop = self.get_proposal(pid)
        if prop["status"] == "approved":
            raise ApiError(409, "proposal_locked",
                           "已批准提案不可修改；请基于清单改提案生成新版本")
        if "entries" in body:
            if not isinstance(body["entries"], list) or not body["entries"]:
                raise ApiError(400, "entries_required", "entries 必须非空")
            seen_pos, seen_pages = set(), set()
            prop["entries"] = [self._normalize_entry(e, seen_pos, seen_pages, i)
                               for i, e in enumerate(body["entries"])]
            prop["entries"].sort(key=lambda e: e["position"])
        if "gaps" in body:
            prop["gaps"] = sorted(
                self._normalize_gaps(body["gaps"],
                                     {e["position"] for e in prop["entries"]}),
                key=lambda g: g["position"])
        if "title" in body:
            prop["title"] = str(body["title"])
        prop["updated_at"] = now_iso()
        self._append_event("proposal_updated", "proposal", pid, actor,
                           {"proposal_id": pid}, {"proposal": prop})
        return prop

    # ---- 批准：生成清单新版本，锁叶 + 照片证据快照 ----------------------

    def _validate_for_approval(self, entries: list[dict], list_id: str | None) -> list:
        """批准校验：失效叶/被另案锁定叶不得进入批准单。返回拒绝明细。"""
        problems = []
        seen_leaves = set()
        for e in entries:
            leaf = self.leaves.get(e["leaf_id"])
            if leaf is None:
                problems.append({"entry_id": e["entry_id"],
                                 "leaf_id": e["leaf_id"],
                                 "reason": "leaf_missing"})
                continue
            if e["leaf_id"] in seen_leaves:
                problems.append({"entry_id": e["entry_id"],
                                 "leaf_id": e["leaf_id"],
                                 "reason": "duplicate_leaf_in_proposal"})
            seen_leaves.add(e["leaf_id"])
            if leaf["status"] == "invalid":
                problems.append({"entry_id": e["entry_id"],
                                 "leaf_id": e["leaf_id"],
                                 "reason": "leaf_invalid"})
            lock = self.list_locking_leaf(e["leaf_id"], exclude_list=list_id)
            if lock:
                problems.append({"entry_id": e["entry_id"],
                                 "leaf_id": e["leaf_id"],
                                 "reason": "locked_by_other_list",
                                 "locked_by": lock[0]["id"],
                                 "version": lock[1]})
        return problems

    def approve_proposal(self, pid: str, body: dict, actor: dict) -> dict:
        prop = self.get_proposal(pid)
        list_id = prop.get("linked_list_id")

        # 重判中的清单重新批准，必须带修复组显式确认
        lst = self.get_list(list_id) if list_id else None
        if lst and lst["state"] == "re_review" and not body.get("confirm"):
            raise ApiError(409, "confirmation_required",
                           "该清单处于需重判状态，须修复组 confirm=true 显式确认后重新批准",
                           details={"re_review": lst.get("re_review")})
        if lst and lst["state"] in ("conflicted", "closed"):
            raise ApiError(409, "list_not_approvable",
                           f"清单处于 {lst['state']} 状态，不能重新批准")

        problems = self._validate_for_approval(prop["entries"], list_id)
        if problems:
            raise ApiError(409, "approval_rejected",
                           "存在失效或被另案锁定的实物，不能进入批准单",
                           details={"problems": problems})

        gaps = {g["position"] for g in prop["gaps"]}
        analysis = analyze_sequence(self.leaves, prop["entries"], gaps)

        if list_id is None:
            # 首版：建立清单
            list_id = new_id("list")
            lst = {"id": list_id, "state": "approved",
                   "title": prop["title"], "proposal_id": pid,
                   "versions": [], "bound_parts": [],
                   "handed_over": [], "returned": [],
                   "last_handover_version": 0,
                   "re_review": None, "created_at": now_iso(),
                   "updated_at": now_iso()}
            self.lists[list_id] = lst
            prop["linked_list_id"] = list_id
        else:
            # 新版本：已装订条目不允许被改动/移除（已装不可逆转、不可重排）
            old_ver = lst["versions"][-1]
            bound_leaf_entries = {e["entry_id"]: e for p in lst["bound_parts"]
                                  for e in p["entries"]}
            new_by_id = {e["entry_id"]: e for e in prop["entries"]}
            for eid, old_e in bound_leaf_entries.items():
                new_e = new_by_id.get(eid)
                if new_e is None:
                    raise ApiError(409, "bound_entry_removed",
                                   f"已装订条目 {eid} 不得从新版本移除")
                if (new_e["leaf_id"] != old_e["leaf_id"]
                        or new_e["position"] != old_e["position"]
                        or new_e["orientation"] != old_e["orientation"]):
                    raise ApiError(409, "bound_entry_changed",
                                   f"已装订条目 {eid} 的排列/朝向/页位不得变更")

        version_no = len(lst["versions"]) + 1
        evidence = []
        for e in prop["entries"]:
            leaf = self.leaves[e["leaf_id"]]
            evidence.append({
                "entry_id": e["entry_id"], "leaf_id": e["leaf_id"],
                "leaf_revision": leaf["revision"],
                # 批准时锁定照片证据：快照当时全部照片，事后照片更新不影响本版
                "photos_locked": copy.deepcopy(leaf["photos"]),
            })
            if leaf["status"] == "available":
                leaf["status"] = "locked"
            leaf["locked_by_list"] = list_id
            leaf["updated_at"] = now_iso()

        version = {"version_no": version_no,
                   "proposal_id": pid,
                   "entries": copy.deepcopy(prop["entries"]),
                   "gaps": copy.deepcopy(prop["gaps"]),
                   "analysis": analysis,
                   "evidence": evidence,
                   "approved_by": actor["id"],
                   "approved_at": now_iso()}
        lst["versions"].append(version)
        lst["state"] = "approved"
        lst["re_review"] = None
        lst["updated_at"] = now_iso()
        prop["status"] = "approved"
        prop["updated_at"] = now_iso()

        self._append_event("list_approved", "list", list_id, actor,
                           {"list_id": list_id, "version_no": version_no,
                            "proposal_id": pid,
                            "all_continuous": analysis["all_continuous"]},
                           {"list": lst, "proposal": prop,
                            **{f"leaf:{e['leaf_id']}": self.leaves[e["leaf_id"]]
                               for e in prop["entries"]}})
        return lst

    def revise_list_proposal(self, list_id: str, body: dict, actor: dict) -> dict:
        """
        需重判清单改提案：保留已装条目原样，允许调整未装条目的排列/朝向/页位，
        生成一份新草案，批准后成为清单新版本。
        """
        lst = self.get_list(list_id)
        if lst["state"] not in ("re_review", "approved"):
            raise ApiError(409, "list_not_revisable",
                           f"清单状态 {lst['state']} 不允许改提案")
        ver = lst["versions"][-1]
        bound_ids = {e["entry_id"] for p in lst["bound_parts"]
                     for e in p["entries"]}
        if "entries" not in body or not isinstance(body["entries"], list):
            raise ApiError(400, "entries_required", "需提供 entries")
        seen_pos, seen_pages = set(), set()
        new_entries = [self._normalize_entry(e, seen_pos, seen_pages, i)
                       for i, e in enumerate(body["entries"])]
        # 已装条目必须原样保留（entry_id/leaf/position/orientation 不变）
        old_by_id = {e["entry_id"]: e for e in ver["entries"]}
        new_ids = {e["entry_id"] for e in new_entries}
        for eid in bound_ids:
            if eid not in new_ids:
                raise ApiError(409, "bound_entry_removed",
                               f"已装订条目 {eid} 必须保留")
            old_e, new_e = old_by_id[eid], next(e for e in new_entries
                                                if e["entry_id"] == eid)
            if (new_e["leaf_id"] != old_e["leaf_id"]
                    or new_e["position"] != old_e["position"]
                    or new_e["orientation"] != old_e["orientation"]):
                raise ApiError(409, "bound_entry_changed",
                               f"已装订条目 {eid} 不得变更")
        gaps = self._normalize_gaps(body.get("gaps"),
                                    {e["position"] for e in new_entries})
        new_entries.sort(key=lambda e: e["position"])
        nid = new_id("prop")
        prop = {"id": nid, "title": body.get("title", lst["title"]),
                "entries": new_entries,
                "gaps": sorted(gaps, key=lambda g: g["position"]),
                "status": "draft", "linked_list_id": list_id,
                "created_by": actor["id"], "created_at": now_iso(),
                "updated_at": now_iso()}
        self.proposals[nid] = prop
        self._append_event("proposal_created", "proposal", nid, actor,
                           {"proposal_id": nid, "list_id": list_id,
                            "mode": "revision"},
                           {"proposal": prop, "list": lst})
        return prop

    def confirm_correction(self, list_id: str, body: dict, actor: dict) -> dict:
        """
        修复组对「可修正」清单显式确认：按重判建议自动倒向相关条目，
        然后以 confirm 重新批准生成新版本。倒向不能恢复的清单拒绝本操作。
        """
        lst = self.get_list(list_id)
        if lst["state"] != "re_review":
            raise ApiError(409, "not_in_re_review", "清单当前不处于需重判状态")
        rr = lst.get("re_review") or {}
        if not rr.get("correctable"):
            raise ApiError(409, "not_correctable_by_flip",
                           "倒向无法恢复连续，请改用改提案（revise）后重新批准",
                           details=rr)
        suggestions = rr.get("suggestions", {})
        ver = lst["versions"][-1]
        bound_ids = {e["entry_id"] for p in lst["bound_parts"]
                     for e in p["entries"]}
        entries = copy.deepcopy(ver["entries"])
        for e in entries:
            if e["entry_id"] in suggestions and e["entry_id"] not in bound_ids:
                e["orientation"] = suggestions[e["entry_id"]]
        # 以临时提案承载确认后的版本
        pid = new_id("prop")
        prop = {"id": pid, "title": lst["title"], "entries": entries,
                "gaps": copy.deepcopy(ver["gaps"]), "status": "draft",
                "linked_list_id": list_id, "created_by": actor["id"],
                "created_at": now_iso(), "updated_at": now_iso()}
        self.proposals[pid] = prop
        body2 = dict(body)
        body2["confirm"] = True
        return self.approve_proposal(pid, body2, actor)

    # ---- 交接 / 装订 / 退回 / 关闭 --------------------------------------

    def register_handover(self, list_id: str, body: dict, actor: dict) -> dict:
        lst = self.get_list(list_id)
        if lst["state"] != "approved":
            raise ApiError(409, "handover_blocked",
                           f"清单处于 {lst['state']}，须先重新批准为有效版本才能交接")
        ver = lst["versions"][-1]
        if ver["version_no"] <= lst["last_handover_version"]:
            raise ApiError(409, "handover_version_required",
                           "剩余叶须在新版批准后才能继续移交：当前版本已交接过")
        ids = body.get("leaf_ids")
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "leaf_ids_required", "需提供 leaf_ids")
        available = {e["leaf_id"]: e for e in ver["entries"]}
        handed_pending = {h["leaf_id"] for h in lst["handed_over"]} - \
            {r["leaf_id"] for r in lst["returned"]}
        bound = {e["leaf_id"] for p in lst["bound_parts"] for e in p["entries"]}
        received, skipped = [], []
        for lid in ids:
            if lid not in available:
                skipped.append({"leaf_id": lid, "reason": "not_in_current_version"})
                continue
            if lid in handed_pending or lid in bound:
                skipped.append({"leaf_id": lid, "reason": "already_handled"})
                continue
            leaf = self.get_leaf(lid)
            if leaf["status"] == "invalid":
                skipped.append({"leaf_id": lid, "reason": "leaf_invalid"})
                continue
            leaf["status"] = "handed_over"
            leaf["locked_by_list"] = list_id
            leaf["updated_at"] = now_iso()
            lst["handed_over"].append({"leaf_id": lid, "version_no": ver["version_no"],
                                       "handed_at": now_iso(),
                                       "actor": actor["id"]})
            received.append(lid)
        lst["last_handover_version"] = ver["version_no"]
        lst["updated_at"] = now_iso()
        self._append_event("handover_registered", "list", list_id, actor,
                           {"list_id": list_id, "received": received,
                            "skipped": skipped,
                            "version_no": ver["version_no"]},
                           {"list": lst,
                            **{f"leaf:{x}": self.leaves[x] for x in received}})
        return {"list": lst, "received": received, "skipped": skipped}

    def register_binding(self, list_id: str, body: dict, actor: dict) -> dict:
        lst = self.get_list(list_id)
        if lst["state"] in ("closed",):
            raise ApiError(409, "list_closed", "清单已关闭，不能再装订")
        if lst["state"] == "conflicted":
            raise ApiError(409, "list_conflicted",
                           "已装部分存在内部矛盾，只能关闭未装部分，不能继续装订")
        ver = lst["versions"][-1]
        ids = body.get("leaf_ids")
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "leaf_ids_required", "需提供 leaf_ids")
        entry_by_leaf = {e["leaf_id"]: e for e in ver["entries"]}
        handed = {h["leaf_id"] for h in lst["handed_over"]}
        bound = {e["leaf_id"] for p in lst["bound_parts"] for e in p["entries"]}
        part_entries = []
        for lid in ids:
            e = entry_by_leaf.get(lid)
            if e is None:
                raise ApiError(409, "not_in_list", f"叶片 {lid} 不在当前批准版本中")
            if lid in bound:
                raise ApiError(409, "already_bound", f"叶片 {lid} 已装订")
            if lid not in handed:
                raise ApiError(409, "not_handed_over",
                               f"叶片 {lid} 尚未交接，不能装订")
            leaf = self.get_leaf(lid)
            if leaf["status"] == "invalid":
                raise ApiError(409, "leaf_invalid", f"叶片 {lid} 已失效，不能装订")
            part_entries.append(e)

        # 装订连续性：按当前证据（含纠正后边界）核对。
        # 仅核对完整排列中真正相邻、且两侧均已装订（含本次）的邻接对，
        # 中间隔着未装叶或缺叶位的不提前下结论。
        gaps = {g["position"] for g in ver.get("gaps", [])}
        bound_set = bound | set(ids)
        breaks = {}
        prev_e = None
        for e in sorted(ver["entries"], key=lambda x: x["position"]):
            leaf = self.leaves[e["leaf_id"]]
            if prev_e is not None \
                    and not gap_between(gaps, prev_e["position"], e["position"]) \
                    and prev_e["leaf_id"] in bound_set \
                    and e["leaf_id"] in bound_set:
                prev_leaf = self.leaves[prev_e["leaf_id"]]
                _, last_side = entry_pages(prev_leaf, prev_e)
                first_side, _ = entry_pages(leaf, e)
                ok, reason = pages_adjacent(prev_leaf, last_side, leaf, first_side)
                if not ok:
                    breaks[str(e["position"])] = reason
            prev_e = e
        if breaks:
            raise ApiError(409, "binding_not_continuous",
                           "装订部分按当前证据不连续，未装部分须能对接纠正后的边界",
                           details={"breaks": breaks})

        part = {"part_id": new_id("part"),
                "entries": sorted(part_entries, key=lambda e: e["position"]),
                "bound_at": now_iso(), "actor": actor["id"],
                "evidence_version_no": ver["version_no"]}
        lst["bound_parts"].append(part)
        for lid in ids:
            leaf = self.get_leaf(lid)
            leaf["status"] = "bound"
            leaf["updated_at"] = now_iso()
        if bound_set == {e["leaf_id"] for e in ver["entries"]}:
            lst["state"] = "approved"  # 全部装订完成，保持 approved 直至关闭
            lst["all_bound_at"] = now_iso()
        lst["updated_at"] = now_iso()
        self._append_event("binding_registered", "list", list_id, actor,
                           {"list_id": list_id, "part_id": part["part_id"],
                            "leaf_ids": ids},
                           {"list": lst,
                            **{f"leaf:{x}": self.leaves[x] for x in ids}})
        return lst

    def return_leaf(self, list_id: str, body: dict, actor: dict) -> dict:
        """明确退回已交接但未装订的实物；退回后解除锁定，可被别案调走。"""
        lst = self.get_list(list_id)
        ids = body.get("leaf_ids")
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "leaf_ids_required", "需提供 leaf_ids")
        bound = {e["leaf_id"] for p in lst["bound_parts"] for e in p["entries"]}
        handed = {h["leaf_id"]: h for h in lst["handed_over"]}
        returned_now = []
        for lid in ids:
            if lid not in handed:
                raise ApiError(409, "not_handed_over",
                               f"叶片 {lid} 未交接，无需退回")
            if lid in bound:
                raise ApiError(409, "already_bound",
                               f"叶片 {lid} 已装订，不可退回（已装不可逆转）")
            leaf = self.get_leaf(lid)
            leaf["status"] = "available"
            leaf["locked_by_list"] = None
            leaf["updated_at"] = now_iso()
            lst["returned"].append({"leaf_id": lid, "returned_at": now_iso(),
                                    "actor": actor["id"]})
            returned_now.append(lid)
        lst["updated_at"] = now_iso()
        self._append_event("leaf_returned", "list", list_id, actor,
                           {"list_id": list_id, "leaf_ids": returned_now},
                           {"list": lst,
                            **{f"leaf:{x}": self.leaves[x] for x in returned_now}})
        return lst

    def close_list(self, list_id: str, body: dict, actor: dict) -> dict:
        """
        关闭清单：保留全部已装事实与当时证据；未装且未交接的叶释放锁定，
        已交接未装的叶必须先装订或明确退回，否则拒绝关闭。
        冲突清单只允许本操作处理未装部分。
        """
        lst = self.get_list(list_id)
        if lst["state"] == "closed":
            raise ApiError(409, "already_closed", "清单已关闭")
        ver = lst["versions"][-1]
        bound = {e["leaf_id"] for p in lst["bound_parts"] for e in p["entries"]}
        handed = {h["leaf_id"] for h in lst["handed_over"]}
        returned = {r["leaf_id"] for r in lst["returned"]}
        unresolved = sorted((handed - bound) - returned)
        if unresolved:
            raise ApiError(409, "unresolved_handed_leaves",
                           "已交接未装订的实物须先继续装订或明确退回，才能关闭",
                           details={"leaf_ids": unresolved})
        released = []
        for e in ver["entries"]:
            lid = e["leaf_id"]
            if lid in bound:
                continue  # 已装叶保留在本清单，不释放
            leaf = self.leaves.get(lid)
            if leaf and leaf["locked_by_list"] == list_id:
                leaf["status"] = "available" if leaf["status"] != "invalid" else "invalid"
                leaf["locked_by_list"] = None
                leaf["updated_at"] = now_iso()
                released.append(lid)
        lst["state"] = "closed"
        lst["closed_at"] = now_iso()
        lst["updated_at"] = now_iso()
        self._append_event("list_closed", "list", list_id, actor,
                           {"list_id": list_id, "released": released,
                            "reason": body.get("reason", "")},
                           {"list": lst,
                            **{f"leaf:{x}": self.leaves[x] for x in released}})
        return lst

    # ---- 读模型 ---------------------------------------------------------

    def leaf_view(self, leaf_id: str) -> dict:
        leaf = self.get_leaf(leaf_id)
        out = copy.deepcopy(leaf)
        out.pop("_last_correction_impacts", None)
        refs = []
        for prop in self.proposals.values():
            for e in prop["entries"]:
                if e["leaf_id"] == leaf_id:
                    refs.append({"kind": "proposal", "id": prop["id"],
                                 "status": prop["status"]})
        for lst in self.lists.values():
            ver = lst["versions"][-1]
            for e in ver["entries"]:
                if e["leaf_id"] == leaf_id:
                    refs.append({"kind": "list", "id": lst["id"],
                                 "state": lst["state"],
                                 "version": ver["version_no"]})
        out["references"] = refs
        return out

    def list_view(self, list_id: str) -> dict:
        lst = self.get_list(list_id)
        out = copy.deepcopy(lst)
        ver = lst["versions"][-1]
        gaps = {g["position"] for g in ver.get("gaps", [])}
        bound = {e["leaf_id"] for p in lst["bound_parts"]
                 for e in p["entries"]}
        handed = {h["leaf_id"] for h in lst["handed_over"]}
        returned = {r["leaf_id"] for r in lst["returned"]}
        live = analyze_sequence(self.leaves, ver["entries"], gaps)
        out["live_analysis"] = live
        out["bindability"] = {
            "all_continuous_except_gaps": live["all_continuous"],
            "bound_leaf_ids": sorted(bound),
            "handed_over_not_bound": sorted((handed - bound) - returned),
            "awaiting_handover": sorted(
                {e["leaf_id"] for e in ver["entries"]} - handed - bound),
            "returned": sorted(returned),
            "bound_parts_conflicted": self._bound_parts_conflicted(lst),
        }
        return out


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

ROUTES = [
    ("POST", r"^/api/leaves$", "register_leaf"),
    ("GET", r"^/api/leaves$", "list_leaves"),
    ("GET", r"^/api/leaves/(?P<id>[^/]+)$", "get_leaf"),
    ("POST", r"^/api/leaves/(?P<id>[^/]+)/photos$", "add_photo"),
    ("POST", r"^/api/leaves/(?P<id>[^/]+)/correct$", "correct_leaf"),
    ("POST", r"^/api/leaves/(?P<id>[^/]+)/invalidate$", "invalidate_leaf"),
    ("POST", r"^/api/proposals$", "create_proposal"),
    ("GET", r"^/api/proposals$", "list_proposals"),
    ("GET", r"^/api/proposals/(?P<id>[^/]+)$", "get_proposal"),
    ("POST", r"^/api/proposals/(?P<id>[^/]+)/update$", "update_proposal"),
    ("POST", r"^/api/proposals/(?P<id>[^/]+)/approve$", "approve_proposal"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/revise$", "revise_list_proposal"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/confirm-correction$", "confirm_correction"),
    ("GET", r"^/api/lists$", "list_lists"),
    ("GET", r"^/api/lists/(?P<id>[^/]+)$", "get_list"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/handover$", "register_handover"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/bind$", "register_binding"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/return$", "return_leaf"),
    ("POST", r"^/api/lists/(?P<id>[^/]+)/close$", "close_list"),
    ("GET", r"^/api/events$", "list_events"),
    ("GET", r"^/api/verify$", "verify"),
    ("GET", r"^/api/health$", "health"),
]
COMPILED = [(m, re.compile(p), h) for m, p, h in ROUTES]


class Handler(BaseHTTPRequestHandler):
    store: Store = None  # 由 main 注入

    def log_message(self, fmt, *args):  # 简洁日志
        pass

    def _send(self, status: int, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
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
                with self.store.lock:
                    body = self._read_body() if self.command == "POST" else {}
                    result = getattr(self, handler_name)(m.groupdict(), body, qs)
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

    def health(self, params, body, qs):
        return {"ok": True, "ts": now_iso(),
                "leaves": len(self.store.leaves),
                "proposals": len(self.store.proposals),
                "lists": len(self.store.lists),
                "events": len(self.store.events)}

    def register_leaf(self, p, body, qs):
        return self.store.register_leaf(body, req_actor(body, qs))

    def list_leaves(self, p, body, qs):
        items = [self.store.leaf_view(k) for k in sorted(self.store.leaves)]
        return {"items": items, "count": len(items)}

    def get_leaf(self, p, body, qs):
        return self.store.leaf_view(p["id"])

    def add_photo(self, p, body, qs):
        return self.store.add_photo(p["id"], body, req_actor(body, qs))

    def correct_leaf(self, p, body, qs):
        leaf = self.store.correct_leaf(p["id"], body, req_actor(body, qs))
        impacts = leaf.pop("_last_correction_impacts", [])
        return {"leaf": self.store.leaf_view(p["id"]),
                "list_impacts": impacts}

    def invalidate_leaf(self, p, body, qs):
        leaf = self.store.invalidate_leaf(p["id"], body, req_actor(body, qs))
        impacts = leaf.pop("_last_correction_impacts", [])
        return {"leaf": self.store.leaf_view(p["id"]),
                "list_impacts": impacts}

    def create_proposal(self, p, body, qs):
        return self.store.create_proposal(body, req_actor(body, qs))

    def list_proposals(self, p, body, qs):
        return {"items": [self.store.proposals[k]
                          for k in sorted(self.store.proposals)]}

    def get_proposal(self, p, body, qs):
        prop = self.store.get_proposal(p["id"])
        gaps = {g["position"] for g in prop["gaps"]}
        out = copy.deepcopy(prop)
        out["analysis"] = analyze_sequence(self.store.leaves,
                                           prop["entries"], gaps)
        out["approval_precheck"] = self.store._validate_for_approval(
            prop["entries"], prop.get("linked_list_id"))
        return out

    def update_proposal(self, p, body, qs):
        return self.store.update_proposal(p["id"], body, req_actor(body, qs))

    def approve_proposal(self, p, body, qs):
        return self.store.approve_proposal(p["id"], body, req_actor(body, qs))

    def revise_list_proposal(self, p, body, qs):
        return self.store.revise_list_proposal(p["id"], body, req_actor(body, qs))

    def confirm_correction(self, p, body, qs):
        return self.store.confirm_correction(p["id"], body, req_actor(body, qs))

    def list_lists(self, p, body, qs):
        return {"items": [self.store.list_view(k)
                          for k in sorted(self.store.lists)]}

    def get_list(self, p, body, qs):
        return self.store.list_view(p["id"])

    def register_handover(self, p, body, qs):
        return self.store.register_handover(p["id"], body, req_actor(body, qs))

    def register_binding(self, p, body, qs):
        return self.store.register_binding(p["id"], body, req_actor(body, qs))

    def return_leaf(self, p, body, qs):
        return self.store.return_leaf(p["id"], body, req_actor(body, qs))

    def close_list(self, p, body, qs):
        return self.store.close_list(p["id"], body, req_actor(body, qs))

    def list_events(self, p, body, qs):
        events = self.store.events
        if "type" in qs:
            wanted = set(qs["type"])
            events = [e for e in events if e["type"] in wanted]
        if "target" in qs:
            wanted = set(qs["target"])
            events = [e for e in events if e["target_id"] in wanted]
        slim = qs.get("slim", ["0"])[0] in ("1", "true")
        if slim:
            events = [{k: e[k] for k in
                       ("event_id", "type", "ts", "actor", "target_type",
                        "target_id", "payload", "prev_hash", "event_hash")}
                      for e in events]
        return {"items": events, "count": len(events)}

    def verify(self, p, body, qs):
        return self.store.verify_chain()


def main():
    ap = argparse.ArgumentParser(description="散叶合订修复 JSON HTTP 服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data", default="./data", help="数据目录（事件日志与快照）")
    args = ap.parse_args()

    store = Store(os.path.abspath(args.data))
    Handler.store = store
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"修复服务已启动: http://{args.host}:{args.port}")
    print(f"数据目录: {os.path.abspath(args.data)}")
    print("健康检查: GET /api/health | 历史校验: GET /api/verify")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
        httpd.server_close()


if __name__ == "__main__":
    main()
