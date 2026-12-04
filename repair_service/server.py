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
import time
import urllib.error
import urllib.request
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


def opt_pos_int(v, name):
    n = opt_int(v, name)
    if n <= 0:
        raise ApiError(400, "bad_number", f"{name} 必须是正整数")
    return n


# ---------------------------------------------------------------------------
# 印务端 HTTP 客户端（馆务端的批次状态由印务端为准；不可达时显式标记）
# ---------------------------------------------------------------------------

class PrintUnreachable(Exception):
    """印务端网络不可达 / 超时；不代表印务端没有执行该请求。"""


class PrintClient:
    def __init__(self, base_url: str, timeout: float = 3.0):
        self.base_url = base_url.rstrip("/") if base_url else ""
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _call(self, method: str, path: str, body: dict | None = None):
        if not self.configured:
            raise PrintUnreachable("未配置印务端地址")
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data,
                                     method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = {"error": {"code": "print_bad_response",
                                     "message": str(exc)}}
            return exc.code, payload
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise PrintUnreachable(str(exc)) from exc

    def submit_batch(self, payload: dict) -> dict:
        status, out = self._call("POST", "/api/batches", payload)
        if status >= 400:
            err = out.get("error", {})
            raise ApiError(409 if status == 409 else 502,
                           err.get("code", "print_rejected"),
                           err.get("message", "印务端拒绝送印"),
                           details=err.get("details"))
        return out

    def start_batch(self, batch_no: str) -> dict:
        status, out = self._call("POST",
                                 f"/api/batches/{batch_no}/start", {})
        if status >= 400:
            err = out.get("error", {})
            raise ApiError(409 if status == 409 else 502,
                           err.get("code", "print_start_failed"),
                           err.get("message", "印务端拒绝开印"),
                           details=err.get("details"))
        return out

    def cancel_batch(self, batch_no: str, reason: str = "") -> dict:
        status, out = self._call("POST",
                                 f"/api/batches/{batch_no}/cancel",
                                 {"reason": reason})
        if status >= 400:
            err = out.get("error", {})
            raise ApiError(409 if status == 409 else 502,
                           err.get("code", "print_cancel_failed"),
                           err.get("message", "印务端拒绝停印"),
                           details=err.get("details"))
        return out

    def get_batch(self, batch_no: str) -> dict | None:
        status, out = self._call("GET", f"/api/batches/{batch_no}")
        if status == 404:
            return None
        if status >= 400:
            err = out.get("error", {})
            raise ApiError(502, err.get("code", "print_read_failed"),
                           err.get("message", "印务端查询失败"))
        return out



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
# 数字读本 / 联合勘误：纯逻辑辅助
#
# 读本每页的行带一个稳定的行键 key（起始为 l1,l2,...）。勘误位置一律表达为
# 「底稿页 + 页内行号（1 起）」，插入用行间位置(before/after + 行号)；
# 行键只在读本内部使用，用于跨版本判断“同一条原行”，因此其他改动造成
# 行号平移时旧签认仍然适用，而原行被改写/删除后即便补回相同文字也会失效。
# ---------------------------------------------------------------------------

def _side_body_lines(side: dict, text) -> list[str]:
    """把某面提交的转录拆成逐行文本；两面共用一个 lines 列表时按面边界切片。"""
    if isinstance(text, list):
        return [("" if t is None else str(t)) for t in text]
    if isinstance(text, str):
        return text.split("\n")
    return []


def render_entry_lines(entry: dict) -> list[dict]:
    """
    由已装记录（绑定时的页/行/换面/逐行转录）重建该条目的连续行序列。
    页序与换面次序取绑定记录里的 entry["pages"][].side（即按朝向排列的结果），
    照片依据取该条目绑定时所依据的批准版本条目证据。
    """
    out = []
    pages = entry.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ApiError(409, "entry_pages_missing",
                       f"条目 {entry.get('entry_id')} 缺少绑定页记录")
    for pg in pages:
        side = pg.get("side")
        if side not in SIDES:
            raise ApiError(409, "entry_side_bad",
                           f"条目 {entry.get('entry_id')} 的页 {pg.get('page_no')} 缺少有效 side")
        sec = str(pg.get("section", ""))
        ls, le = opt_int(pg.get("line_start"), "line_start"), \
            opt_int(pg.get("line_end"), "line_end")
        if le < ls:
            raise ApiError(409, "entry_range_bad",
                           f"条目 {entry.get('entry_id')} 的页行号范围颠倒")
        texts = _side_body_lines({"section": sec}, pg.get("lines"))
        # 有行号前缀（如 "12v 文字"）时按编号对齐，否则按提交顺序逐行对齐
        numbered = bool(texts) and re.match(r"^\s*\d+[rv]?\s", texts[0]) \
            and len(texts) == le - ls + 1
        if numbered:
            by_no = {}
            for t in texts:
                m = re.match(r"^\s*(\d+)([rv]?)\s*([\s\S]*)", t)
                if m:
                    rel = int(m.group(1)) - ls
                    if 0 <= rel <= le - ls:
                        by_no[str(ls + rel)] = m.group(3).strip()
            for no in range(ls, le + 1):
                out.append({"side": side, "section": sec, "line_no": no,
                            "text": by_no.get(str(no), "")})
        else:
            for i, t in enumerate(texts):
                if i >= le - ls + 1:
                    break
                out.append({"side": side, "section": sec, "line_no": ls + i,
                            "text": t.strip()})
            for no in range(ls + len(texts), le + 1):
                out.append({"side": side, "section": sec, "line_no": no,
                            "text": ""})
    return out


def build_page_model(reader_version: dict) -> dict[str, dict]:
    """底稿页模型：page -> {page_id, ordinal, lines[{key,text}], entry_id, ...}"""
    model = {}
    for pg in reader_version["pages"]:
        model[pg["page_id"]] = {"page_id": pg["page_id"],
                                "ordinal": pg["ordinal"],
                                "lines": pg["lines"]}
    return model


def resolve_insertion(model: dict, ins: dict) -> dict:
    """
    把行间位置解析为底稿页模型中的锚点：
      head   页首，右侧界限为当前首行键
      tail   页尾，左侧界限为当前末行键
      between 两行之间（left/right 均为底稿行键）
      empty  底稿空白页的唯一位置
    before_line=n 表示「第 n 行之前」；after_line=n 表示「第 n 行之后」。
    页首/页尾也要求内侧那一行仍然存在且仍在边界上，因此别处若在该点
    插入过新行，本插入点即被占用而失效。
    """
    page_id = ins.get("page")
    if page_id not in model:
        raise ApiError(409, "target_page_missing", f"底稿中不存在页 {page_id}")
    lines = model[page_id]["lines"]

    def key_at(n, field):
        no = opt_int(n, field)
        if no < 1 or no > len(lines):
            raise ApiError(409, "target_line_out_of_range",
                           f"页 {page_id} 只有 {len(lines)} 行，行间位置引用第 {no} 行")
        return lines[no - 1]["key"]

    if not lines:
        if ins.get("before_line") in (1, "1") or \
                ins.get("after_line") in (1, "1"):
            return {"kind": "empty", "page": page_id, "left": None, "right": None}
        raise ApiError(409, "target_page_empty",
                       f"页 {page_id} 为空白页，插入位置只能写作 before_line=1")
    if ins.get("before_line") is not None:
        k = key_at(ins["before_line"], "before_line")
        idx = next(i for i, x in enumerate(lines) if x["key"] == k)
        if idx == 0:
            return {"kind": "head", "page": page_id, "left": None, "right": k}
        return {"kind": "between", "page": page_id,
                "left": lines[idx - 1]["key"], "right": k}
    if ins.get("after_line") is not None:
        k = key_at(ins["after_line"], "after_line")
        idx = next(i for i, x in enumerate(lines) if x["key"] == k)
        if idx == len(lines) - 1:
            return {"kind": "tail", "page": page_id, "left": k, "right": None}
        return {"kind": "between", "page": page_id,
                "left": k, "right": lines[idx + 1]["key"]}
    raise ApiError(400, "bad_insert_position",
                   "插入位置需含 before_line 或 after_line（可为页首/页尾）")


def insert_slot_signature(anchor: dict) -> str:
    kind = anchor["kind"]
    if kind == "between":
        return f"{anchor['page']}|between|{anchor['left']}|{anchor['right']}"
    if kind == "head":
        return f"{anchor['page']}|head|{anchor['right']}"
    if kind == "tail":
        return f"{anchor['page']}|tail|{anchor['left']}"
    return f"{anchor['page']}|empty"


def target_range(model: dict, tgt: dict) -> list[str]:
    page_id = tgt.get("page")
    if "line_start" not in tgt or "line_end" not in tgt:
        raise ApiError(400, "bad_target",
                       "修改目标需含 page 与 line_start/line_end")
    ls, le = opt_int(tgt["line_start"], "line_start"), \
        opt_int(tgt["line_end"], "line_end")
    if ls > le:
        raise ApiError(400, "bad_range", "目标行号起点大于终点")
    if page_id not in model:
        raise ApiError(409, "target_page_missing", f"底稿中不存在页 {page_id}")
    lines = model[page_id]["lines"]
    if le > len(lines):
        raise ApiError(409, "target_line_out_of_range",
                       f"页 {page_id} 只有 {len(lines)} 行，目标越界")
    return [lines[i]["key"] for i in range(ls - 1, le)]


def resolve_operations(operations: list[dict], base_model: dict) -> list[dict]:
    """把「页 + 行号」操作固化为「行键 + 锚点」，供之后对照任意现行版落地。"""
    out = []
    for op in operations:
        if op["op"] in ("replace", "delete"):
            out.append({"op": op["op"], "op_id": op["op_id"],
                        "page": op["target"]["page"],
                        "keys": target_range(base_model, op["target"]),
                        "lines": list(op.get("lines", []))})
        else:
            anchor = resolve_insertion(base_model, op)
            out.append({"op": "insert", "op_id": op["op_id"],
                        "page": anchor["page"], "kind": anchor["kind"],
                        "left": anchor.get("left"), "right": anchor.get("right"),
                        "signature": insert_slot_signature(anchor),
                        "lines": list(op["lines"])})
    return out


# ---------------------------------------------------------------------------
# 勘误依赖 / 适用性判定
# ---------------------------------------------------------------------------

def erratum_dependencies(operations: list[dict], citations: list[dict],
                         base_model: dict) -> dict:
    """
    提炼一份勘误对底稿的全部依赖，提交时按底稿固化：
      targets   {page, keys}      被修改的行范围
      slots     {page, signature} 插入点
      cites     {page, keys}      校证引文范围
    """
    resolved = resolve_operations(operations, base_model)
    deps = {"targets": [], "slots": [], "cites": []}
    for ro in resolved:
        if ro["op"] in ("replace", "delete"):
            deps["targets"].append({"page": ro["page"], "keys": ro["keys"]})
        else:
            deps["slots"].append({"page": ro["page"], "kind": ro["kind"],
                                  "signature": ro["signature"],
                                  "left": ro["left"], "right": ro["right"]})
    for c in citations:
        deps["cites"].append({"page": c["page"],
                              "keys": target_range(base_model, c)})
    return deps


def apply_operations(base_model: dict, resolved_ops: list[dict],
                     id_prefix: str = "") -> dict[str, dict]:
    """
    把已固化的操作落到任意一份含有相应行键的页模型上（纯函数）。
    id_prefix 用于给新行键加勘误身份，避免不同勘误在同一页生成同键。
    """
    model = {pid: {"page_id": pid, "ordinal": pm["ordinal"],
                   "lines": [dict(x) for x in pm["lines"]]}
             for pid, pm in base_model.items()}
    by_page = {}
    for ro in resolved_ops:
        by_page.setdefault(ro["page"], []).append(ro)

    for page_id, ops in by_page.items():
        if page_id not in model:
            raise ApiError(409, "target_page_missing",
                           f"现行版中不存在页 {page_id}")
        lines = model[page_id]["lines"]
        idx_by_key = {ln["key"]: i for i, ln in enumerate(lines)}

        def pos_of(key):
            if key not in idx_by_key:
                raise ApiError(409, "erratum_target_lost",
                               "现行版中已找不到勘误依赖的原行")
            return idx_by_key[key]

        # 每个底稿行位置之前要插入的内容
        before = {}
        after_all = []
        replacements = {}
        deletions = set()
        for ro in ops:
            if ro["op"] == "insert":
                new_rows = [{"key": f"{page_id}.{id_prefix}{ro['op_id']}.i{j + 1}",
                             "text": str(t)}
                            for j, t in enumerate(ro["lines"])]
                if ro["kind"] == "empty":
                    if lines:
                        raise ApiError(409, "erratum_slot_occupied",
                                       f"页 {page_id} 已非空白页，插入点被占用")
                    before[0] = before.get(0, []) + new_rows
                elif ro["kind"] == "head":
                    i = pos_of(ro["right"])
                    before[i] = before.get(i, []) + new_rows
                elif ro["kind"] == "tail":
                    after_all.extend(new_rows)
                else:
                    i = pos_of(ro["right"])
                    before[i] = before.get(i, []) + new_rows
            elif ro["op"] == "replace":
                new_rows = [{"key": f"{page_id}.{id_prefix}{ro['op_id']}.r{j + 1}",
                             "text": str(t)}
                            for j, t in enumerate(ro["lines"])]
                first = pos_of(ro["keys"][0])
                last = pos_of(ro["keys"][-1])
                if last - first != len(ro["keys"]) - 1:
                    raise ApiError(409, "erratum_target_split",
                                   "被替换的原行在现行版中不再连续")
                replacements[first] = (last, new_rows)
            else:
                first = pos_of(ro["keys"][0])
                last = pos_of(ro["keys"][-1])
                if last - first != len(ro["keys"]) - 1:
                    raise ApiError(409, "erratum_target_split",
                                   "被删除的原行在现行版中不再连续")
                deletions.update(range(first, last + 1))

        # 同一点既有插入又有替换/删除时，插入内容放在被替换内容之前，语义明确
        new_lines, i = [], 0
        while i < len(lines):
            if i in before:
                new_lines.extend(before[i])
            if i in deletions:
                i += 1
                continue
            if i in replacements:
                last, rows = replacements[i]
                new_lines.extend(rows)
                i = last + 1
                continue
            new_lines.append(lines[i])
            i += 1
        if len(lines) in before:  # 空页定位
            new_lines.extend(before[len(lines)])
        new_lines.extend(after_all)
        model[page_id]["lines"] = new_lines
    return model


def check_operations_conflict(resolved_or_raw: list[dict],
                              base_model: dict) -> list[dict]:
    """同一勘误内：替换/删除的底稿行范围不得重叠；插入点不得被占用两次。"""
    problems = []
    used_keys = {}
    slots = {}
    resolved = resolved_or_raw
    if resolved and "keys" not in resolved[0] and "signature" not in resolved[0]:
        resolved = resolve_operations(resolved_or_raw, base_model)
    for ro in resolved:
        if ro["op"] in ("replace", "delete"):
            for k in ro["keys"]:
                if k in used_keys:
                    problems.append({"reason": "overlapping_target",
                                     "op_id": ro["op_id"],
                                     "conflicts_with": used_keys[k],
                                     "line_key": k})
                used_keys[k] = ro["op_id"]
        else:
            sig = ro["signature"]
            if sig in slots:
                problems.append({"reason": "duplicate_insert_slot",
                                 "op_id": ro["op_id"],
                                 "conflicts_with": slots[sig],
                                 "slot": sig})
            slots[sig] = ro["op_id"]
    return problems


def check_live_targets(deps: dict, live_model: dict) -> list[dict]:
    """
    把勘误的固化依赖对照一份现行页模型：
      * 目标范围的原行仍须是原来的行（按行键核对）且连续；
      * 插入点两侧原来的行仍须相邻，页首/页尾的界限行仍在边界；
      * 引文范围的原行仍须是原来的行且连续。
    返回失效明细；空列表表示仍适用。
    """
    problems = []
    for t in deps["targets"]:
        lines = live_model.get(t["page"], {}).get("lines")
        if lines is None:
            problems.append({"kind": "target", "page": t["page"],
                             "reason": "page_missing", "keys": t["keys"]})
            continue
        pos = [next((i for i, ln in enumerate(lines) if ln["key"] == k), None)
               for k in t["keys"]]
        if any(p is None for p in pos):
            problems.append({"kind": "target", "page": t["page"],
                             "reason": "original_line_changed",
                             "missing_keys": [k for k, p in zip(t["keys"], pos)
                                              if p is None]})
        elif pos[-1] - pos[0] != len(pos) - 1:
            problems.append({"kind": "target", "page": t["page"],
                             "reason": "target_not_contiguous",
                             "keys": t["keys"]})
    for s in deps["slots"]:
        lines = live_model.get(s["page"], {}).get("lines")
        if lines is None:
            problems.append({"kind": "slot", "page": s["page"],
                             "reason": "page_missing"})
            continue
        if s["kind"] == "empty":
            if lines:
                problems.append({"kind": "slot", "page": s["page"],
                                 "reason": "insert_slot_occupied",
                                 "signature": s["signature"]})
            continue
        if s["kind"] == "head":
            ok = lines and lines[0]["key"] == s["right"]
        elif s["kind"] == "tail":
            ok = lines and lines[-1]["key"] == s["left"]
        else:
            li = next((i for i, ln in enumerate(lines) if ln["key"] == s["left"]), None)
            ri = next((i for i, ln in enumerate(lines) if ln["key"] == s["right"]), None)
            ok = li is not None and ri is not None and ri == li + 1
        if not ok:
            problems.append({"kind": "slot", "page": s["page"],
                             "reason": "insert_slot_occupied",
                             "signature": s["signature"]})
    for c in deps["cites"]:
        lines = live_model.get(c["page"], {}).get("lines")
        if lines is None:
            problems.append({"kind": "citation", "page": c["page"],
                             "reason": "page_missing", "keys": c["keys"]})
            continue
        pos = [next((i for i, ln in enumerate(lines) if ln["key"] == k), None)
               for k in c["keys"]]
        if any(p is None for p in pos):
            problems.append({"kind": "citation", "page": c["page"],
                             "reason": "cited_line_changed",
                             "missing_keys": [k for k, p in zip(c["keys"], pos)
                                              if p is None]})
        elif pos[-1] - pos[0] != len(pos) - 1:
            problems.append({"kind": "citation", "page": c["page"],
                             "reason": "citation_not_contiguous",
                             "keys": c["keys"]})
    return problems


def erratum_affected_pages(erratum: dict) -> list[str]:
    """被修改或被引用的页面（按底稿页序），每页由该页来源馆签认。"""
    pages = set()
    for op in erratum["operations"]:
        if op["op"] in ("replace", "delete"):
            pages.add(op["target"]["page"])
        else:
            pages.add(op["page"])
    for c in erratum.get("citations", []):
        pages.add(c["page"])
    return sorted(pages)


# ---------------------------------------------------------------------------
# 复制订单 / 许可配额：小规模二部图最大流（许可总量 -> 各页余量）
# ---------------------------------------------------------------------------

class _Dinic:
    def __init__(self):
        self.g = []          # 邻接表 [to, cap, rev]
        self.level = []
        self.it = []

    def add_node(self) -> int:
        self.g.append([])
        return len(self.g) - 1

    def add_edge(self, u: int, v: int, cap: int) -> None:
        self.g[u].append([v, cap, len(self.g[v])])
        self.g[v].append([u, 0, len(self.g[u]) - 1])

    def _bfs(self, s: int, t: int) -> bool:
        self.level = [-1] * len(self.g)
        self.level[s] = 0
        q = [s]
        for u in q:
            for v, cap, _rev in self.g[u]:
                if cap > 0 and self.level[v] < 0:
                    self.level[v] = self.level[u] + 1
                    q.append(v)
        return self.level[t] >= 0

    def _dfs(self, u: int, t: int, f: int) -> int:
        if u == t:
            return f
        while self.it[u] < len(self.g[u]):
            e = self.g[u][self.it[u]]
            v, cap, rev = e
            if cap > 0 and self.level[v] == self.level[u] + 1:
                d = self._dfs(v, t, min(f, cap))
                if d > 0:
                    e[1] -= d
                    self.g[v][rev][1] += d
                    return d
            self.it[u] += 1
        return 0

    def maxflow(self, s: int, t: int) -> int:
        flow = 0
        INF = 1 << 60
        while self._bfs(s, t):
            self.it = [0] * len(self.g)
            while True:
                f = self._dfs(s, t, INF)
                if f <= 0:
                    break
                flow += f
        return flow

    def edge_flow(self, u: int, idx: int) -> int:
        """某条正向边上的流量（反向边当前容量的镜像）。"""
        e = self.g[u][idx]
        return self.g[e[0]][e[2]][1]


def _try_flow(orders: list[dict], licenses: dict[str, dict]) -> tuple[dict, bool]:
    """对给定订单集合求可行配额分配；返回 (分配, 是否全部饱和)。"""
    pages = sorted({pg for o in orders for pg, _n in o["remainder"]})
    graph = _Dinic()
    S = graph.add_node()
    T = graph.add_node()
    lic_nodes = {}
    for lid, lic in licenses.items():
        if lic.get("withdrawn"):
            continue
        node = graph.add_node()
        lic_nodes[lid] = node
        free = lic["total_units"] - lic.get("used_units", 0) \
            - lic.get("held_units", 0)
        graph.add_edge(S, node, max(0, free))
    page_nodes = {pg: graph.add_node() for pg in pages}
    total_demand = 0
    for oi, o in enumerate(orders):
        for pg, n in o["remainder"]:
            dn = graph.add_node()
            graph.add_edge(page_nodes[pg], dn, n)
            graph.add_edge(dn, T, n)
            total_demand += n
    # 许可 -> 页（许可可跨页共用总页次，故容量只在许可->页之前受限）
    INF = 1 << 30
    lic_edges = {}
    for lid, lic in licenses.items():
        if lid not in lic_nodes:
            continue
        for pg in sorted(lic.get("pages", [])):
            if pg in page_nodes:
                idx = len(graph.g[lic_nodes[lid]])
                graph.add_edge(lic_nodes[lid], page_nodes[pg], INF)
                lic_edges[(lid, pg)] = idx
    flow = graph.maxflow(S, T)
    if flow != total_demand:
        return {}, False
    # 逐页确定性配对：先按许可编号分配流量，再按订单先后领取
    per_page_units: dict[str, list[list]] = {pg: [] for pg in pages}
    for (lid, pg), idx in lic_edges.items():
        amt = graph.edge_flow(lic_nodes[lid], idx)
        if amt > 0:
            per_page_units[pg].append([lid, amt])
    alloc: dict[str, list] = {o["id"]: [] for o in orders}
    for pg in pages:
        units = sorted(per_page_units[pg])
        need = [(o["id"], dict(o["remainder"]).get(pg, 0)) for o in orders]
        ui = 0
        for oid, want in need:
            got = 0
            while got < want and ui < len(units):
                lid, have = units[ui]
                take = min(have, want - got)
                alloc[oid].append({"page_id": pg, "license_id": lid,
                                   "copies": take})
                units[ui][1] -= take
                got += take
                if units[ui][1] == 0:
                    ui += 1
            if got < want:
                return {}, False
    return alloc, True


def plan_allocations(orders: list[dict], licenses: dict[str, dict],
                     excluded: set[str]) -> tuple[dict, set[str]]:
    """
    按订单接收先后，为未送印余量保留许可配额。

    对每个订单依次试算：把它的余量加入前缀需求，若前缀全部需求都能在
    现有许可余量上配齐（二部图最大流饱和），则保留；配不齐则该单整笔余量
    候补（不加入需求），继续处理后面的订单。返工只调整搭配、不减少任何
    已保留订单的页次。
    返回 (各订单的 [(page_id, license_id, copies)], 候补订单集合)。
    """
    active = [o for o in orders
              if o["id"] not in excluded and o["remainder"]]
    if not active:
        return {}, set()
    included: list[dict] = []
    waitlisted: set[str] = set()
    for order in sorted(active, key=lambda o: o["seq"]):
        trial = included + [order]
        alloc, ok = _try_flow(trial, licenses)
        if ok:
            included = trial
        else:
            waitlisted.add(order["id"])
    alloc, _ok = _try_flow(included, licenses)
    return alloc, waitlisted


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
        self.readers: dict[str, dict] = {}
        self.errata: dict[str, dict] = {}
        self.licenses: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.batches: dict[str, dict] = {}   # 馆务端登记的送印批次
        # 数字展陈：分馆 -> 展位；展稿（有序的读本/出版版/页引用）；
        # 来源馆按「分馆+读本+版次+页+UTC 时间窗」登记的展示授权。
        self.branches: dict[str, dict] = {}
        self.exhibits: dict[str, dict] = {}
        self.display_grants: dict[str, dict] = {}
        self.print_client: PrintClient = PrintClient("")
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
                 "lists": self.lists, "readers": self.readers,
                 "errata": self.errata, "licenses": self.licenses,
                 "orders": self.orders, "batches": self.batches,
                 "branches": self.branches, "exhibits": self.exhibits,
                 "display_grants": self.display_grants,
                 "event_count": len(self.events)}
        tmp = self.snapshot_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.snapshot_path)

    def _replay(self):
        """启动时优先从事件日志重放；日志缺失时退回 state.json。"""
        if os.path.exists(self.log_path):
            self.leaves, self.proposals, self.lists = {}, {}, {}
            self.readers, self.errata = {}, {}
            self.licenses, self.orders, self.batches = {}, {}, {}
            self.branches, self.exhibits, self.display_grants = {}, {}, {}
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
            self.readers = state.get("readers", {})
            self.errata = state.get("errata", {})
            self.licenses = state.get("licenses", {})
            self.orders = state.get("orders", {})
            self.batches = state.get("batches", {})
            self.branches = state.get("branches", {})
            self.exhibits = state.get("exhibits", {})
            self.display_grants = state.get("display_grants", {})

    def _apply_snapshot(self, snaps: dict):
        """snapshots 按实体类型存放：单个实体或实体列表（同一事件变更多份时）。"""
        for t, coll, key in (("leaf", self.leaves, "id"),
                             ("proposal", self.proposals, "id"),
                             ("list", self.lists, "id"),
                             ("reader", self.readers, "id"),
                             ("erratum", self.errata, "id"),
                             ("license", self.licenses, "id"),
                             ("order", self.orders, "id"),
                             ("print_batch", self.batches, "batch_no"),
                             ("branch", self.branches, "branch_id"),
                             ("exhibit", self.exhibits, "id"),
                             ("display_grant", self.display_grants, "id")):
            got = snaps.get(t)
            if not got:
                continue
            for ent in (got if isinstance(got, list) else [got]):
                if ent and key in ent:
                    # 重放后的实体与事件快照必须是独立副本，后续变更不得
                    # 反向污染内存中的历史事件（否则哈希链会自行断裂）。
                    coll[ent[key]] = copy.deepcopy(ent)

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
                            "leaf": [copy.deepcopy(self.leaves[e["leaf_id"]])
                                     for e in prop["entries"]]})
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
                            "leaf": [copy.deepcopy(self.leaves[x])
                                     for x in received]})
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
        # 实际装订记录：按本版朝向与叶修订记下翻面次序、区段、行号范围，
        # 读本据此展开页序，不依赖日后可能被更正的实物记录。
        ev_by_entry = {ev["entry_id"]: ev for ev in ver.get("evidence", [])}
        for pe in part["entries"]:
            leaf = self.leaves[pe["leaf_id"]]
            rev = ev_by_entry.get(pe["entry_id"], {}).get("leaf_revision")
            pe["pages"] = self._entry_src_pages(leaf, pe, {"leaf_revision": rev})
            pe["bound_leaf_revision"] = rev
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
                            "leaf": [copy.deepcopy(self.leaves[x]) for x in ids]})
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
                            "leaf": [copy.deepcopy(self.leaves[x])
                                     for x in returned_now]})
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
                            "leaf": [copy.deepcopy(self.leaves[x])
                                     for x in released]})
        return lst

    # ---- 数字读本 -------------------------------------------------------

    def get_reader(self, rid: str) -> dict:
        if rid not in self.readers:
            raise ApiError(404, "reader_not_found", f"读本 {rid} 不存在")
        return self.readers[rid]

    def get_erratum(self, eid: str) -> dict:
        if eid not in self.errata:
            raise ApiError(404, "erratum_not_found", f"勘误 {eid} 不存在")
        return self.errata[eid]

    def _reader_version(self, reader: dict, version_no: int) -> dict:
        for v in reader["versions"]:
            if v["version_no"] == version_no:
                return v
        raise ApiError(404, "reader_version_not_found",
                       f"读本 {reader['id']} 没有版本 {version_no}")

    def _reader_live_version(self, reader: dict) -> dict:
        return reader["versions"][-1]

    def _sides_at_revision(self, leaf: dict, revision) -> dict:
        """取叶在某个修订号时的两面记录（绑定/批准依据对应当时的行号与区段）。"""
        cur = leaf.get("revision")
        if revision is None or revision == cur:
            return copy.deepcopy(leaf["sides"])
        for h in reversed(leaf.get("revision_history", [])):
            if h.get("revision") == revision:
                return copy.deepcopy(h["sides"])
        return copy.deepcopy(leaf["sides"])

    def _entry_src_pages(self, leaf: dict, entry: dict, basis: dict) -> list[dict]:
        """按朝向与绑定时的叶修订重建条目两面页序（翻面次序即朝向）。"""
        sides = self._sides_at_revision(leaf, basis.get("leaf_revision"))
        first_side, last_side = entry_pages(leaf, {"orientation": entry["orientation"]})
        out = []
        for s in (first_side, last_side):
            sd = sides[s]
            out.append({"side": s, "section": sd["section"],
                        "line_start": sd["line_start"], "line_end": sd["line_end"]})
        return out

    def _refresh_binding_record(self, entry: dict, leaf: dict, basis: dict):
        """
        条目未自带装订页记录时，按批准依据生成一份并缓存回条目
        （尚未建读本的清单也会出现在事件快照里，便于回查装订时的依据）。
        """
        if entry.get("pages"):
            return
        entry["pages"] = self._entry_src_pages(leaf, entry, basis)

    def _collected_bound_entries(self, lst: dict) -> list[dict]:
        out = []
        for part in lst["bound_parts"]:
            for e in sorted(part["entries"], key=lambda x: x["position"]):
                out.append({"entry": e, "part": part})
        out.sort(key=lambda x: x["entry"]["position"])
        return out

    def _entry_page_basis(self, lst: dict, part: dict, entry: dict) -> dict:
        """该装订依据对应的批准版本条目证据（照片锁定快照、叶修订）。"""
        try:
            ver = next(v for v in lst["versions"]
                       if v["version_no"] == part.get("evidence_version_no"))
        except StopIteration:
            ver = lst["versions"][-1]
        ev = next((x for x in ver.get("evidence", [])
                   if x["entry_id"] == entry["entry_id"]), {})
        leaf_rev = ev.get("leaf_revision")
        photos = ev.get("photos_locked")
        leaf = self.leaves.get(entry["leaf_id"])
        if leaf_rev is None and leaf is not None:
            # 证据缺失时退回装订当时可追溯的记录：叶修订历史中不晚于装订时刻的一版
            hist = [h for h in leaf.get("revision_history", [])
                    if h.get("changed_at", "") <= part.get("bound_at", "")]
            leaf_rev = hist[-1]["revision"] if hist else leaf.get("revision")
        if photos is None and leaf is not None:
            photos = [p for p in leaf.get("photos", [])
                      if p.get("ts", "") <= part.get("bound_at", "")]
            photos = copy.deepcopy(photos) if photos else []
        return {"list_id": lst["id"],
                "version_no": part.get("evidence_version_no", ver["version_no"]),
                "part_id": part["part_id"],
                "entry_id": entry["entry_id"],
                "leaf_id": entry["leaf_id"],
                "orientation": entry["orientation"],
                "position": entry["position"],
                "page_position": entry.get("page_position"),
                "leaf_revision": leaf_rev,
                "bound_at": part.get("bound_at"),
                "photos_locked": copy.deepcopy(photos or [])}

    def create_reader(self, body: dict, actor: dict) -> dict:
        """
        建读本：清单号 + 选中的已装条目 + 每面逐行转录的文字（可空白）。
        页序、翻面次序、照片依据全部取自各条目实际装订时的记录与对应批准版本；
        建立后的页面与依据立即冻结，实物更正/照片更新/清单关闭都不追改。
        """
        list_id = body.get("list_id") or body.get("release_id")
        if not list_id:
            raise ApiError(400, "list_id_required", "需提供 list_id（清单号）")
        lst = self.get_list(list_id)
        bound = self._collected_bound_entries(lst)
        if not bound:
            raise ApiError(409, "no_bound_entries", "该清单尚无已装订条目")
        by_entry = {b["entry"]["entry_id"]: b for b in bound}

        entry_ids = body.get("entry_ids") or body.get("selected_entries")
        if entry_ids is None:
            chosen = bound
        else:
            if not isinstance(entry_ids, list) or not entry_ids:
                raise ApiError(400, "entry_ids_required",
                               "entry_ids 必须是非空列表")
            unknown = [e for e in entry_ids if e not in by_entry]
            if unknown:
                raise ApiError(409, "entry_not_bound",
                               "选中的条目并非该清单已装条目",
                               details={"entry_ids": unknown})
            chosen = [by_entry[e] for e in entry_ids]
            order = {b["entry"]["entry_id"]: i for i, b in enumerate(bound)}
            chosen.sort(key=lambda b: order[b["entry"]["entry_id"]])
        if not chosen:
            raise ApiError(400, "entry_ids_required", "未选择任何已装条目")

        submissions = body.get("pages")
        if not isinstance(submissions, list) or len(submissions) != len(chosen):
            raise ApiError(400, "pages_required",
                           "pages 须为每条选中条目一页，数量与选中条目一致",
                           details={"expected": len(chosen)})
        for i, (sub, b) in enumerate(zip(submissions, chosen)):
            if not isinstance(sub, dict):
                raise ApiError(400, "bad_page", f"页提交 {i} 必须是对象")
            if sub.get("entry_id") not in (None, b["entry"]["entry_id"]):
                raise ApiError(400, "page_entry_mismatch",
                               f"页提交 {i} 的条目与选择顺序不一致")

        pages = []
        ordinal = 0
        for sub, b in zip(submissions, chosen):
            entry, part = b["entry"], b["part"]
            leaf = self.leaves.get(entry["leaf_id"])
            if leaf is None:
                raise ApiError(409, "leaf_missing",
                               f"条目 {entry['entry_id']} 的叶片不存在")
            basis = self._entry_page_basis(lst, part, entry)
            # 实际装订记录的页、换面次序与行号（取绑定所依据的批准版本叶修订）
            self._refresh_binding_record(entry, leaf, basis)
            src_pages = entry.get("pages") or \
                self._entry_src_pages(leaf, entry, basis)
            if "sides" in sub:
                side_text = sub["sides"]
                if not isinstance(side_text, dict) or \
                        not all(s in side_text for s in SIDES):
                    raise ApiError(400, "sides_required",
                                   "sides 提交须同时含 recto 与 verso")
            else:
                whole = sub.get("lines", [])
                if not isinstance(whole, list):
                    raise ApiError(400, "bad_lines", "lines 必须是字符串列表")
                whole = ["" if t is None else str(t) for t in whole]
                # 按装订记录里的换面/行数切片，每面各取一段
                side_text, at = {}, 0
                for sp in src_pages:
                    n = sp["line_end"] - sp["line_start"] + 1
                    side_text[sp["side"]] = whole[at:at + n]
                    at += n
                if at < len(whole):
                    side_text.setdefault(src_pages[0]["side"],
                                         []) .extend(whole[at:])
            for sp in src_pages:
                text = side_text.get(sp["side"], [])
                if not isinstance(text, list):
                    raise ApiError(400, "bad_lines", "每面 lines 必须是字符串列表")
                task = {"side": sp["side"], "section": str(sp.get("section", "")),
                        "line_start": sp["line_start"], "line_end": sp["line_end"],
                        "lines": ["" if t is None else str(t) for t in text]}
                lines = render_entry_lines({"entry_id": entry["entry_id"],
                                            "pages": [task]})
                ordinal += 1
                pages.append({
                    "page_id": new_id("page"),
                    "ordinal": ordinal,
                    "page_label": sub.get("label") or f"{entry.get('page_position')}/{sp['side']}",
                    "entry_id": entry["entry_id"],
                    "side": sp["side"],
                    "section": str(sp.get("section", "")),
                    "origin_library": leaf.get("library", ""),
                    "basis": copy.deepcopy(basis),
                    "lines": [{"key": f"v1.{ordinal}.{j + 1}", "text": ln["text"]}
                              for j, ln in enumerate(lines)],
                })

        rid = new_id("reader")
        doc_id = new_id("doc")
        version = {"version_no": 1, "doc_id": doc_id,
                   "pages": pages, "errata": [],
                   "base_version_node": None,
                   "created_at": now_iso(), "created_by": actor["id"]}
        reader = {"id": rid, "manifest": str(body.get("manifest", "")),
                  "title": str(body.get("title", "")),
                  "list_id": lst["id"],
                  "state": "open", "versions": [version],
                  "publications": {}, "next_erratum_seq": 1,
                  "created_at": now_iso(), "updated_at": now_iso()}
        self.readers[rid] = reader
        self._append_event("reader_created", "reader", rid, actor,
                           {"reader_id": rid, "list_id": lst["id"],
                            "doc_id": doc_id, "pages": len(pages),
                            "entry_ids": [b["entry"]["entry_id"] for b in chosen]},
                           {"reader": reader, "list": lst})
        return reader

    def _errata_of_reader(self, reader: dict) -> list[dict]:
        return sorted([e for e in self.errata.values()
                       if e["reader_id"] == reader["id"]],
                      key=lambda e: e["seq"])

    def _erratum_applicability(self, erratum: dict, reader: dict):
        """返回 (失效明细, 建议重提时的页内行号位置)。"""
        live = self._reader_live_version(reader)
        model = build_page_model(live)
        problems = check_live_targets(erratum["deps"], model)
        suggestions = []
        for p in problems:
            pg = model.get(p.get("page")) or {}
            lines = pg.get("lines", [])
            idx = {}
            for i, ln in enumerate(lines):
                idx[ln["key"]] = i
            if p.get("kind") == "slot":
                anchor = next((s for s in erratum["deps"]["slots"]
                               if s["page"] == p["page"]
                               and s["signature"] == p.get("signature")), None)
                if not anchor:
                    continue
                if anchor["kind"] == "between":
                    left = idx.get(anchor["left"])
                    right = idx.get(anchor["right"])
                    can = left is not None and right is not None and right == left + 1
                    suggestions.append({
                        "page": p["page"], "kind": "insert",
                        "can_relocate": can,
                        "before_line": (right + 1) if can else None,
                        "numbering": "按现行版页内行号；若两侧原行已不相邻则须另择位置"})
                elif anchor["kind"] == "head":
                    suggestions.append({"page": p["page"], "kind": "insert",
                                        "can_relocate": True, "before_line": 1})
                elif anchor["kind"] == "tail":
                    suggestions.append({"page": p["page"], "kind": "insert",
                                        "can_relocate": True,
                                        "after_line": len(lines)})
                else:
                    suggestions.append({"page": p["page"], "kind": "insert",
                                        "can_relocate": True,
                                        "before_line": 1 if not lines else None,
                                        "note": "该页已非空白，可改选其他空白页"})
            else:
                missing = p.get("missing_keys") or p.get("keys") or []
                found = [idx[k] + 1 for k in missing if k in idx]
                suggestions.append({
                    "page": p["page"], "kind": p.get("kind"),
                    "still_present_lines": found,
                    "numbering": "按现行版页内行号；缺失的行已无法按原样引用"})
        return problems, suggestions

    def erratum_view(self, eid: str, include_deps: bool = True) -> dict:
        erratum = self.get_erratum(eid)
        reader = self.get_reader(erratum["reader_id"])
        out = copy.deepcopy(erratum)
        problems, relocate = self._erratum_applicability(erratum, reader)
        out["applicable_now"] = not problems
        out["applicability_problems"] = problems
        out["invalid_ranges"] = self._invalid_ranges(problems)
        if relocate:
            out["relocation_hints"] = relocate
        signed = {s["library"] for s in erratum.get("signatures", [])}
        out["missing_signatures"] = sorted(
            set(erratum["required_libraries"]) - signed)
        if erratum.get("publication_no"):
            out["state"] = "published"
        elif problems:
            out["state"] = "invalid"
        elif not out["missing_signatures"]:
            out["state"] = "signed"
        else:
            out["state"] = "pending"
        if not include_deps:
            out.pop("deps", None)
        return out

    @staticmethod
    def _invalid_ranges(problems: list[dict]) -> list[dict]:
        """把失效明细整理成「页 + 行范围」便于人工回查。"""
        out = []
        for p in problems:
            if p.get("kind") == "slot":
                out.append({"page": p["page"], "kind": "insert_slot",
                            "reason": p["reason"]})
            else:
                out.append({"page": p["page"], "kind": p.get("kind"),
                            "reason": p["reason"],
                            "missing_keys": p.get("missing_keys"),
                            "keys": p.get("keys")})
        return out

    def submit_erratum(self, body: dict, actor: dict) -> dict:
        """
        提交勘误：以某个已出版版为底稿，包含一页或多页的整行替换/删除/插入，
        可附校证引文。位置以底稿页与页内行号表达，插入用行间位置。
        同一勘误内重叠替换或争用同一插入点即拒绝；提交后内容固定。
        """
        rid = body.get("reader_id")
        if not rid:
            raise ApiError(400, "reader_id_required", "需提供 reader_id")
        reader = self.get_reader(rid)
        base_no = body.get("base_version")
        if base_no is None:
            base_no = reader["versions"][-1]["version_no"]
        base_no = opt_int(base_no, "base_version")
        base = self._reader_version(reader, base_no)
        base_model = build_page_model(base)

        operations_in = body.get("operations")
        if not isinstance(operations_in, list) or not operations_in:
            raise ApiError(400, "operations_required",
                           "勘误需含非空 operations")
        operations = []
        for i, op in enumerate(operations_in):
            if not isinstance(op, dict):
                raise ApiError(400, "bad_operation", f"操作 {i} 必须是对象")
            kind = op.get("op") or op.get("kind")
            if kind not in ("replace", "delete", "insert"):
                raise ApiError(400, "bad_op_kind",
                               f"操作 {i} 只能是 replace/delete/insert")
            norm = {"op_id": f"op{i + 1}", "op": kind}
            if kind in ("replace", "delete"):
                tgt = op.get("target")
                if not isinstance(tgt, dict):
                    raise ApiError(400, "bad_target", f"操作 {i} 缺 target")
                if "page" not in tgt or "line_start" not in tgt \
                        or "line_end" not in tgt:
                    raise ApiError(400, "bad_target",
                                   "target 需含 page/line_start/line_end")
                norm["target"] = {"page": str(tgt["page"]),
                                  "line_start": opt_int(tgt["line_start"], "line_start"),
                                  "line_end": opt_int(tgt["line_end"], "line_end")}
                if norm["target"]["line_start"] > norm["target"]["line_end"]:
                    raise ApiError(400, "bad_range", "目标行号起点大于终点")
                target_range(base_model, norm["target"])  # 存在性校验
                if kind == "replace":
                    rows = op.get("lines")
                    if not isinstance(rows, list) or not rows:
                        raise ApiError(400, "replace_lines_required",
                                       f"操作 {i} 替换需提供非空 lines")
                    norm["lines"] = ["" if t is None else str(t) for t in rows]
                else:
                    norm["lines"] = []
            else:
                norm["page"] = str(op.get("page") or
                                   (op.get("target") or {}).get("page") or "")
                if not norm["page"]:
                    raise ApiError(400, "bad_target", f"操作 {i} 插入需提供 page")
                norm["before_line"] = op.get("before_line")
                norm["after_line"] = op.get("after_line")
                if norm["before_line"] is None and norm["after_line"] is None:
                    raise ApiError(400, "bad_insert_position",
                                   f"操作 {i} 插入需含 before_line 或 after_line")
                rows = op.get("lines")
                if not isinstance(rows, list) or not rows:
                    raise ApiError(400, "insert_lines_required",
                                   f"操作 {i} 插入需提供非空 lines")
                norm["lines"] = ["" if t is None else str(t) for t in rows]
                resolve_insertion(base_model, norm)  # 锚点存在性校验
            operations.append(norm)

        # 先把操作解析为行键（含插入锚点），再检查同勘误内重叠/争用
        resolved = resolve_operations(operations, base_model)
        conflicts = check_operations_conflict(resolved, base_model)
        if conflicts:
            raise ApiError(409, "erratum_conflict",
                           "同一勘误内的修改重叠或争用同一插入点",
                           details={"conflicts": conflicts})

        citations = []
        for i, c in enumerate(body.get("citations") or []):
            if not isinstance(c, dict) or not all(
                    k in c for k in ("page", "line_start", "line_end")):
                raise ApiError(400, "bad_citation",
                               f"引文 {i} 需含 page/line_start/line_end")
            ci = {"page": str(c["page"]),
                  "line_start": opt_int(c["line_start"], "line_start"),
                  "line_end": opt_int(c["line_end"], "line_end")}
            if ci["line_start"] > ci["line_end"]:
                raise ApiError(400, "bad_range", "引文行号起点大于终点")
            target_range(base_model, ci)
            ci["note"] = str(c.get("note", ""))
            citations.append(ci)

        deps = erratum_dependencies(operations, citations, base_model)
        affected = erratum_affected_pages({"operations": operations,
                                           "citations": citations})
        origins = {}
        for pid in affected:
            if pid not in base_model:
                raise ApiError(409, "target_page_missing",
                               f"底稿中不存在页 {pid}")
            page = next(p for p in base["pages"] if p["page_id"] == pid)
            origins[pid] = page["origin_library"]

        eid = new_id("err")
        erratum = {"id": eid,
                   "reader_id": rid,
                   "seq": reader["next_erratum_seq"],
                   "base_version": base_no,
                   "base_doc_id": base["doc_id"],
                   "operations": operations,
                   "resolved_operations": resolved,
                   "citations": citations,
                   "deps": deps,
                   "affected_pages": affected,
                   "required_libraries": sorted({o for o in origins.values() if o}),
                   "signatures": [],
                   "publication_no": None,
                   "published_version": None,
                   "content_hash": sha256({"reader": rid, "base_version": base_no,
                                           "operations": operations,
                                           "citations": citations}),
                   "created_by": actor["id"], "created_at": now_iso(),
                   "updated_at": now_iso()}
        reader["next_erratum_seq"] += 1
        reader["updated_at"] = now_iso()
        self.errata[eid] = erratum
        self._append_event("erratum_submitted", "erratum", eid, actor,
                           {"erratum_id": eid, "reader_id": rid,
                            "base_version": base_no,
                            "affected_pages": affected,
                            "required_libraries": erratum["required_libraries"]},
                           {"erratum": erratum, "reader": reader})
        return self.erratum_view(eid)

    def sign_erratum(self, eid: str, body: dict, actor: dict) -> dict:
        """
        由被修改/被引用页的来源馆分别签认。签认前检查当前适用性；
        记录操作人、签认所属馆、以及当时审阅的底稿（版本与文档号）。
        """
        erratum = self.get_erratum(eid)
        reader = self.get_reader(erratum["reader_id"])
        if erratum.get("publication_no"):
            raise ApiError(409, "erratum_published", "勘误已出版，不能再签认")
        library = str(body.get("library") or actor.get("library") or "").strip()
        if not library:
            raise ApiError(400, "library_required",
                           "签认必须指明所属馆 library")
        if library not in erratum["required_libraries"]:
            raise ApiError(403, "library_not_required",
                           "该馆不在本勘误受影响的页面来源馆之列",
                           details={"required": erratum["required_libraries"]})
        if any(s["library"] == library for s in erratum["signatures"]):
            raise ApiError(409, "already_signed", f"馆 {library} 已签认本勘误")
        problems, _relocate = self._erratum_applicability(erratum, reader)
        if problems:
            raise ApiError(409, "erratum_no_longer_applicable",
                           "勘误依赖的行已被现行版改动，签认无效",
                           details={"invalid_ranges": self._invalid_ranges(problems)})
        sig = {"library": library, "actor": actor["id"],
               "signed_at": now_iso(),
               "base_version": erratum["base_version"],
               "base_doc_id": erratum["base_doc_id"],
               "reviewed_pages": erratum["affected_pages"],
               "signed_against_reader_version": reader["versions"][-1]["version_no"]}
        erratum["signatures"].append(sig)
        erratum["updated_at"] = now_iso()
        reader["updated_at"] = now_iso()
        self._append_event("erratum_signed", "erratum", eid, actor,
                           {"erratum_id": eid, "library": library,
                            "base_version": erratum["base_version"],
                            "base_doc_id": erratum["base_doc_id"]},
                           {"erratum": erratum})
        out = self.erratum_view(eid)
        return out

    def _batch_interference(self, batch: list[dict]) -> list[dict]:
        """同批中一份修改不得破坏另一份的修改位置或校证范围。"""
        problems = []
        for e in batch:
            # 以 e 的底稿为基，按同批其他勘误的提交先后叠加，再检查 e 是否仍适用
            model = build_page_model(
                self._reader_version(self.get_reader(e["reader_id"]),
                                     e["base_version"]))
            for other in sorted(batch, key=lambda x: x["seq"]):
                if other["id"] == e["id"]:
                    continue
                if check_live_targets(other["deps"], model):
                    continue  # 该份在本路径上已失效，由它自己的检查报告
                try:
                    model = apply_operations(model, other["resolved_operations"],
                                             id_prefix=f"{other['seq']}.")
                except ApiError:
                    problems.append({"erratum_id": e["id"],
                                     "conflicts_with": other["id"],
                                     "reason": "interference"})
                    break
            else:
                p = check_live_targets(e["deps"], model)
                if p:
                    problems.append({"erratum_id": e["id"],
                                     "conflicts_with": [o["id"] for o in batch
                                                        if o["id"] != e["id"]],
                                     "reason": "target_broken_by_batch",
                                     "invalid_ranges": self._invalid_ranges(p)})
        return problems

    def publish_errata(self, body: dict, actor: dict) -> dict:
        """
        按发布单号选定一批已签齐、尚未出版的勘误，全部纳入同一个新版本。
        只要有一份失效，或一份会破坏同批另一份的位置/校证，整批拒绝。
        同一单号重送同一组勘误返回原版号；换一组则拒绝。
        """
        rid = body.get("reader_id")
        if not rid:
            raise ApiError(400, "reader_id_required", "需提供 reader_id")
        reader = self.get_reader(rid)
        pub_no = body.get("publication_no") or body.get("release_no")
        if not pub_no or not str(pub_no).strip():
            raise ApiError(400, "publication_no_required", "需提供发布单号")
        pub_no = str(pub_no).strip()
        ids = body.get("erratum_ids")
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "erratum_ids_required",
                           "需提供 erratum_ids")
        ids = [str(x) for x in ids]
        if len(set(ids)) != len(ids):
            raise ApiError(400, "duplicate_erratum_id", "同一勘误被重复列入")

        group_hash = sha256({"reader": rid, "erratum_ids": sorted(set(ids))})
        prev = reader["publications"].get(pub_no)
        if prev:
            if prev["group_hash"] == group_hash:
                # 幂等：同一单号同一组勘误 -> 原版号
                return {"publication_no": pub_no,
                        "version_no": prev["version_no"],
                        "errata": prev["erratum_ids"],
                        "idempotent_replay": True,
                        "reader": self.reader_view(rid)}
            raise ApiError(409, "publication_no_reused",
                           "该发布单号已用于另一组勘误",
                           details={"publication_no": pub_no,
                                    "published_errata": prev["erratum_ids"]})

        batch = []
        for eid in ids:
            err = self.get_erratum(eid)
            if err["reader_id"] != rid:
                raise ApiError(409, "erratum_other_reader",
                               f"勘误 {eid} 不属于该读本")
            batch.append(err)

        problems = []
        for err in batch:
            if err.get("publication_no"):
                if err["publication_no"] != pub_no:
                    problems.append({"erratum_id": err["id"],
                                     "reason": "already_published",
                                     "publication_no": err["publication_no"]})
                continue  # 已随本单号出版、且仍在本组中的勘误不重复落版
            app, _relocate = self._erratum_applicability(err, reader)
            if app:
                problems.append({"erratum_id": err["id"],
                                 "reason": "no_longer_applicable",
                                 "invalid_ranges": self._invalid_ranges(app)})
            missing = sorted(set(err["required_libraries"]) -
                             {s["library"] for s in err["signatures"]})
            if missing:
                problems.append({"erratum_id": err["id"],
                                 "reason": "not_fully_signed",
                                 "missing_libraries": missing})
        # 只有真正要纳入本版的勘误才参与相互影响检查
        pending = [e for e in batch if not e.get("publication_no")]
        if len(pending) > 1:
            problems.extend(self._batch_interference(pending))
        if problems:
            raise ApiError(409, "publication_rejected",
                           "整批不能出版：存在失效、未签齐或相互破坏的勘误",
                           details={"problems": problems})

        # 逐份按提交先后落到现行版页面上
        live = self._reader_live_version(reader)
        model = build_page_model(live)
        applied = []
        for err in sorted(pending, key=lambda e: e["seq"]):
            try:
                model = apply_operations(model, err["resolved_operations"],
                                         id_prefix=f"{err['seq']}.")
            except ApiError as exc:
                problems.append({"erratum_id": err["id"],
                                 "reason": "apply_failed",
                                 "detail": exc.message})
                continue
            applied.append(err)
        if problems:
            raise ApiError(409, "publication_rejected",
                           "整批不能出版：存在失效、未签齐或相互破坏的勘误",
                           details={"problems": problems})
        new_version_no = len(reader["versions"]) + 1
        pages = []
        for pg in live["pages"]:
            pages.append(dict(copy.deepcopy(pg),
                              lines=model[pg["page_id"]]["lines"]))
        published_ids = sorted({e["id"] for e in batch} |
                               {x for x in live["errata"]})
        # 按勘误提交次序记录，读者可回查到本版纳入的每一份勘误
        all_errata = [e["id"] for e in self._errata_of_reader(reader)
                      if e["id"] in published_ids]
        version = {"version_no": new_version_no,
                   "doc_id": new_id("doc"),
                   "pages": pages,
                   "errata": all_errata,
                   "base_version_node": live["version_no"],
                   "publication_no": pub_no,
                   "created_at": now_iso(), "created_by": actor["id"]}
        reader["versions"].append(version)
        for err in pending:
            err["publication_no"] = pub_no
            err["published_version"] = new_version_no
            err["published_doc_id"] = version["doc_id"]
            err["updated_at"] = now_iso()
        reader["publications"][pub_no] = {
            "publication_no": pub_no, "version_no": new_version_no,
            "doc_id": version["doc_id"],
            "erratum_ids": sorted({e["id"] for e in batch}),
            "group_hash": group_hash,
            "published_at": now_iso(), "published_by": actor["id"]}
        reader["updated_at"] = now_iso()
        self._append_event("errata_published", "reader", rid, actor,
                           {"reader_id": rid, "publication_no": pub_no,
                            "version_no": new_version_no,
                            "version_node": live["version_no"],
                            "errata": sorted({e["id"] for e in batch})},
                           {"reader": reader,
                            "erratum": [copy.deepcopy(e) for e in batch]})
        return {"publication_no": pub_no,
                "version_no": new_version_no,
                "version_node": live["version_no"],
                "errata": sorted({e["id"] for e in batch}),
                "doc_id": version["doc_id"],
                "idempotent_replay": False,
                "reader": self.reader_view(rid)}

    # ---- 复制许可 -------------------------------------------------------

    def get_license(self, lid: str) -> dict:
        if lid not in self.licenses:
            raise ApiError(404, "license_not_found", f"许可 {lid} 不存在")
        return self.licenses[lid]

    def get_order(self, oid: str) -> dict:
        if oid not in self.orders:
            raise ApiError(404, "order_not_found", f"订单 {oid} 不存在")
        return self.orders[oid]

    def _version_pages(self, reader_id: str, version_no) -> tuple[dict, dict, dict]:
        reader = self.get_reader(reader_id)
        no = opt_int(version_no, "version_no")
        ver = self._reader_version(reader, no)
        return reader, ver, {p["page_id"]: p for p in ver["pages"]}

    @staticmethod
    def _order_seq_key(order: dict):
        return (order["seq"], order["id"])

    def create_license(self, body: dict, actor: dict) -> dict:
        """来源馆为某读本指定出版版的若干自有页面登记复制许可。"""
        reader_id = body.get("reader_id")
        if not reader_id:
            raise ApiError(400, "reader_id_required", "需提供 reader_id")
        library = str(body.get("library") or actor.get("library") or "").strip()
        if not library:
            raise ApiError(400, "library_required", "许可须由来源馆登记")
        purpose = str(body.get("purpose") or "").strip()
        if not purpose:
            raise ApiError(400, "purpose_required", "许需注明用途")
        total = opt_pos_int(body.get("total_units"), "total_units")
        raw_pages = body.get("pages") or body.get("page_ids")
        if not isinstance(raw_pages, list) or not raw_pages:
            raise ApiError(400, "pages_required", "需给出该馆许可覆盖的页面")
        page_ids = []
        for raw in raw_pages:
            pid = raw.get("page_id") if isinstance(raw, dict) else raw
            if not pid:
                raise ApiError(400, "page_id_required", "pages 项需 page_id")
            page_ids.append(str(pid))
        if len(set(page_ids)) != len(page_ids):
            raise ApiError(400, "duplicate_page", "同一页在许可中被重复列出")
        _reader, _ver, pages = self._version_pages(
            reader_id, body.get("version_no"))
        missing = [p for p in page_ids if p not in pages]
        if missing:
            raise ApiError(409, "page_not_in_edition",
                           "许可所列页面不在该出版版中",
                           details={"page_ids": missing})
        foreign = [p for p in page_ids
                   if pages[p]["origin_library"] != library]
        if foreign:
            raise ApiError(409, "page_other_library",
                           "许可只能登记本馆来源的页面",
                           details={"page_ids": foreign,
                                    "origin_libraries": {
                                        p: pages[p]["origin_library"]
                                        for p in foreign}})
        lid = body.get("license_id") or new_id("lic")
        if lid in self.licenses:
            raise ApiError(409, "license_exists", f"许可编号 {lid} 已存在")
        lic = {"id": lid, "library": library, "reader_id": reader_id,
               "version_no": _ver["version_no"], "purpose": purpose,
               "pages": sorted(page_ids), "total_units": total,
               "withdrawal": {"state": "none", "requested_at": None,
                              "requested_by": None, "effective_at": None},
               "created_at": now_iso(), "created_by": actor["id"]}
        self.licenses[lid] = lic
        self._append_event("copy_license_registered", "license", lid, actor,
                           {"license_id": lid, "reader_id": reader_id,
                            "version_no": lic["version_no"],
                            "library": library, "purpose": purpose,
                            "pages": lic["pages"],
                            "total_units": total},
                           {"license": lic})
        return self.license_view(lid)

    def _license_batches(self, lid: str, unresolved_only=False) -> list[dict]:
        out = []
        for b in self.batches.values():
            if any(it["license_id"] == lid for it in b["items"]):
                if unresolved_only and b["state"] in ("printed", "cancelled"):
                    continue
                out.append(b)
        return sorted(out, key=lambda b: (b["created_at"], b["batch_no"]))

    def _license_usage(self, lic: dict) -> dict:
        """已印扣额与在途占额都由批次逐页归属推导，查询时始终可对账。"""
        used = held = 0
        for b in self._license_batches(lic["id"]):
            copies = sum(it["copies"] for it in b["items"]
                         if it["license_id"] == lic["id"])
            if b["state"] == "printed":
                used += copies
            elif b["state"] in ("pending", "queued"):
                held += copies
        free = lic["total_units"] - used - held
        return {"used_units": used, "held_units": held, "free_units": free}

    def _planning_licenses(self) -> dict[str, dict]:
        out = {}
        for lid, lic in self.licenses.items():
            if lic["withdrawal"]["state"] in ("processing", "effective"):
                continue    # 撤回受理后不再参与新配额
            use = self._license_usage(lic)
            out[lid] = {"id": lid, "reader_id": lic["reader_id"],
                        "version_no": lic["version_no"],
                        "purpose": lic["purpose"], "pages": lic["pages"],
                        "total_units": lic["total_units"],
                        "used_units": use["used_units"],
                        "held_units": use["held_units"],
                        "withdrawn": False}
        return out

    def _order_batches(self, order_id: str) -> list[dict]:
        return sorted([b for b in self.batches.values()
                       if b["order_id"] == order_id],
                      key=lambda b: (b["created_at"], b["batch_no"]))

    @staticmethod
    def _item_totals(batch: dict, state_filter: set[str] | None = None) -> dict:
        out = {}
        if state_filter is not None and batch["state"] not in state_filter:
            return out
        for it in batch["items"]:
            out[it["page_id"]] = out.get(it["page_id"], 0) + it["copies"]
        return out

    def _order_state(self, order: dict) -> dict:
        printed = {}
        in_flight = {}
        for b in self._order_batches(order["id"]):
            if b["state"] == "printed":
                for pg, n in self._item_totals(b).items():
                    printed[pg] = printed.get(pg, 0) + n
            elif b["state"] in ("pending", "queued"):
                for pg, n in self._item_totals(b).items():
                    in_flight[pg] = in_flight.get(pg, 0) + n
        pending, rows = {}, []
        for pg, want in sorted(order["requested"].items()):
            p, f = printed.get(pg, 0), in_flight.get(pg, 0)
            left = want - p - f
            pending[pg] = left
            rows.append({"page_id": pg, "requested": want, "printed": p,
                         "in_flight": f, "pending": left})
        return {"pages": rows, "pending": dict(pending),
                "printed": printed, "in_flight": in_flight}

    def _plan_now(self) -> tuple[dict, set[str]]:
        orders = []
        for o in self.orders.values():
            st = self._order_state(o)
            rem = [(pg, n) for pg, n in st["pending"].items() if n > 0]
            orders.append({"id": o["id"], "seq": o["seq"],
                           "reader_id": o["reader_id"],
                           "version_no": o["version_no"],
                           "purpose": o["purpose"], "remainder": rem})
        return plan_allocations(orders, self._planning_licenses(), set())

    def order_view(self, oid: str) -> dict:
        order = copy.deepcopy(self.get_order(oid))
        st = self._order_state(self.get_order(oid))
        alloc, waitlisted = self._plan_now()
        order["page_state"] = st["pages"]
        order["pending_copies"] = sum(st["pending"].values())
        order["in_flight_copies"] = sum(st["in_flight"].values())
        order["printed_copies"] = sum(st["printed"].values())
        order["requested_copies"] = sum(order["requested"].values())
        order["waitlisted"] = oid in waitlisted
        order["reservations"] = alloc.get(oid, [])
        order["batches"] = [self._batch_view(b) for b in
                            self._order_batches(oid)]
        order["accounting"] = {
            "requested": order["requested_copies"],
            "printed": order["printed_copies"],
            "in_flight": order["in_flight_copies"],
            "pending": order["pending_copies"],
            "balanced": order["requested_copies"] ==
            order["printed_copies"] + order["in_flight_copies"]
            + order["pending_copies"]}
        return order

    def license_view(self, lid: str) -> dict:
        lic = copy.deepcopy(self.get_license(lid))
        use = self._license_usage(self.get_license(lid))
        alloc, _wl = self._plan_now()
        reserved = sum(a["copies"] for rows in alloc.values() for a in rows
                       if a["license_id"] == lid)
        lic["used_units"] = use["used_units"]
        lic["held_units"] = use["held_units"]
        lic["free_units"] = use["free_units"]
        lic["reserved_units"] = reserved
        lic["uncommitted_units"] = use["free_units"] - reserved
        lic["withdrawal_state"] = lic["withdrawal"]["state"]
        lic["batches"] = [self._batch_view(b) for b in
                          self._license_batches(lid)]
        return lic

    def create_order(self, body: dict, actor: dict) -> dict:
        """选定读本、版号、用途与各页正整数份数；按接收先后编入配额竞争。"""
        reader_id = body.get("reader_id")
        if not reader_id:
            raise ApiError(400, "reader_id_required", "需提供 reader_id")
        purpose = str(body.get("purpose") or "").strip()
        if not purpose:
            raise ApiError(400, "purpose_required", "需注明用途")
        raw_pages = body.get("pages")
        if not isinstance(raw_pages, list) or not raw_pages:
            raise ApiError(400, "pages_required",
                           "需给出每页份数（正整数）")
        _reader, _ver, pages = self._version_pages(
            reader_id, body.get("version_no"))
        requested = {}
        for raw in raw_pages:
            if not isinstance(raw, dict) or not raw.get("page_id"):
                raise ApiError(400, "bad_page", "pages 项需 page_id")
            pg = str(raw["page_id"])
            n = opt_pos_int(raw.get("copies"), "copies")
            if pg in requested:
                raise ApiError(400, "duplicate_page", "同一页被重复列出")
            if pg not in pages:
                raise ApiError(409, "page_not_in_edition",
                               f"页面 {pg} 不在该出版版中")
            requested[pg] = n
        oid = body.get("order_id") or new_id("order")
        if oid in self.orders:
            raise ApiError(409, "order_exists", f"订单编号 {oid} 已存在")
        seq = max((o["seq"] for o in self.orders.values()), default=0) + 1
        order = {"id": oid, "seq": seq, "reader_id": reader_id,
                 "version_no": _ver["version_no"], "purpose": purpose,
                 "requested": requested,
                 "created_at": now_iso(), "created_by": actor["id"]}
        self.orders[oid] = order
        self._append_event("copy_order_created", "order", oid, actor,
                           {"order_id": oid, "seq": seq, "reader_id": reader_id,
                            "version_no": order["version_no"],
                            "purpose": purpose,
                            "pages": [{"page_id": p, "copies": n}
                                      for p, n in sorted(requested.items())]},
                           {"order": order})
        return self.order_view(oid)

    # ---- 送印批次 -------------------------------------------------------

    def _batch_content(self, body: dict, order: dict) -> dict:
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "items_required", "items 必须是非空列表")
        items = []
        for it in raw_items:
            if not isinstance(it, dict):
                raise ApiError(400, "bad_item", "items 项必须是对象")
            pg = str(it.get("page_id") or "")
            lid = str(it.get("license_id") or "")
            copies = opt_pos_int(it.get("copies"), "copies")
            if not pg or not lid:
                raise ApiError(400, "item_incomplete",
                               "items 项需 page_id 与 license_id")
            items.append({"page_id": pg, "license_id": lid, "copies": copies})
        items.sort(key=lambda x: (x["page_id"], x["license_id"]))
        content = {"order_id": order["id"],
                   "reader_id": order["reader_id"],
                   "version_no": order["version_no"],
                   "purpose": order["purpose"], "items": items}
        return {"content": content, "hash": sha256(content)}

    def _check_batch_reservation(self, order: dict, items: list[dict]):
        alloc, _wl = self._plan_now()
        reserved = {}
        for a in alloc.get(order["id"], []):
            key = (a["page_id"], a["license_id"])
            reserved[key] = reserved.get(key, 0) + a["copies"]
        seen = {}
        for it in items:
            key = (it["page_id"], it["license_id"])
            seen[key] = seen.get(key, 0) + it["copies"]
            lic = self.licenses.get(it["license_id"])
            if lic is None:
                raise ApiError(409, "license_not_found",
                               f"许可 {it['license_id']} 不存在")
            if lic["reader_id"] != order["reader_id"] or \
                    lic["version_no"] != order["version_no"] or \
                    lic["purpose"] != order["purpose"]:
                raise ApiError(409, "license_not_for_order",
                               "许可与订单的读本/版号/用途不一致")
            if it["page_id"] not in lic["pages"]:
                raise ApiError(409, "page_not_licensed",
                               "该页不在许可覆盖范围内")
            if lic["withdrawal"]["state"] in ("processing", "effective"):
                raise ApiError(409, "license_withdrawing",
                               "该许可撤回受理后不得再登记新批次")
        over = [{"page_id": p, "license_id": l, "requested": n,
                 "reserved": reserved.get((p, l), 0)}
                for (p, l), n in sorted(seen.items())
                if n > reserved.get((p, l), 0)]
        if over:
            raise ApiError(409, "batch_exceeds_reservation",
                           "送印页次超出该订单已保留的许可配额",
                           details={"items": over})

    def _print_payload(self, batch: dict) -> dict:
        return {"batch_no": batch["batch_no"],
                "order_id": batch["order_id"],
                "reader_id": batch["reader_id"],
                "version_no": batch["version_no"],
                "purpose": batch["purpose"],
                "items": [{"page_id": it["page_id"],
                           "copies": it["copies"]}
                          for it in batch["items"]]}

    def _apply_print_state(self, batch: dict, pstate: str, actor: dict,
                          pview: dict | None = None) -> bool:
        """把印务端给出的状态落到馆务端；返回是否有变化。"""
        pview = pview or {}
        target = {"queued": "queued", "printed": "printed",
                  "cancelled": "cancelled"}.get(pstate)
        if target is None:
            return False
        if batch["state"] == target:
            batch["print_last_checked"] = now_iso()
            if target == "printed" and not batch.get("started_at"):
                batch["started_at"] = pview.get("started_at")
            return False
        if batch["state"] in ("printed", "cancelled"):
            # 已确认的历史不因重送/重查改变
            return False
        batch["state"] = target
        batch["print_state"] = pstate
        batch["print_last_checked"] = now_iso()
        if target == "printed":
            batch["started_at"] = pview.get("started_at") or now_iso()
        if target == "cancelled":
            batch["cancelled_at"] = pview.get("cancelled_at") or now_iso()
        self._append_event(
            {"queued": "print_batch_queued_acked",
             "printed": "print_batch_printed_confirmed",
             "cancelled": "print_batch_cancelled_confirmed"}[target],
            "print_batch", batch["batch_no"], actor,
            {"batch_no": batch["batch_no"], "state": target,
             "items": batch["items"]},
            {"print_batch": batch})
        return True

    def register_print_batch(self, body: dict, actor: dict) -> dict:
        """
        馆员自订单已保留配额中选择页次送印。编号幂等：同号同请求返回原批次
        及进度；改动请求内容拒绝；停印后重送不会重新排队。
        """
        batch_no = str(body.get("batch_no") or "").strip()
        if not batch_no:
            raise ApiError(400, "batch_no_required", "需提供批次编号")
        oid = body.get("order_id")
        if not oid:
            raise ApiError(400, "order_id_required", "需提供 order_id")
        order = self.get_order(oid)
        built = self._batch_content(body, order)
        content, chash = built["content"], built["hash"]
        existing = self.batches.get(batch_no)
        if existing:
            # 停印先到（墓碑）或已停印：绝不重新排队，重送只得到原结果。
            if existing.get("tombstone") or existing["state"] == "cancelled":
                out = self._batch_view(existing)
                if existing["content_hash"] == chash:
                    out["idempotent_replay"] = True
                out["note"] = "该编号已停印（停印先于送印或已确认），不会重新排队"
                return out
            if existing["content_hash"] != chash:
                raise ApiError(409, "batch_no_reused",
                               "该批次编号已登记另一份请求，内容不得改动",
                               details={"batch_no": batch_no,
                                        "state": existing["state"]})
            self._reconcile_one(existing, actor)
            out = self._batch_view(existing)
            out["idempotent_replay"] = True
            return out
        # 许可与配额校验必须在登记占额之前完成
        self._check_batch_reservation(order, content["items"])
        batch = {
            "batch_no": batch_no, "content_hash": chash,
            "order_id": order["id"], "reader_id": order["reader_id"],
            "version_no": order["version_no"], "purpose": order["purpose"],
            "items": content["items"], "state": "pending",
            "print_state": None, "cancel_requested": False,
            "created_at": now_iso(), "print_last_checked": None,
            "started_at": None, "cancelled_at": None,
            "created_by": actor["id"],
        }
        self.batches[batch_no] = batch
        self._append_event("print_batch_registered", "print_batch", batch_no,
                           actor, {"batch_no": batch_no,
                                   "order_id": order["id"],
                                   "items": batch["items"],
                                   "version_no": batch["version_no"]},
                           {"print_batch": batch})
        try:
            pview = self.print_client.submit_batch(self._print_payload(batch))
        except PrintUnreachable:
            out = self._batch_view(batch)
            out["print_reachable"] = False
            out["note"] = "印务端不可达；页次保持占额，恢复后 reconcile 可查实结果"
            return out
        except ApiError:
            batch["state"] = "rejected"
            self._append_event("print_batch_rejected", "print_batch", batch_no,
                               actor, {"batch_no": batch_no},
                               {"print_batch": batch})
            raise
        self._apply_print_state(batch, pview.get("state", "queued"),
                                actor, pview)
        out = self._batch_view(batch)
        out["print_reachable"] = True
        return out

    def _reconcile_one(self, batch: dict, actor: dict, errors=None) -> bool:
        """查询/补送单个批次；返回是否与印务端恢复通信。"""
        errors = errors if errors is not None else []
        try:
            if batch["cancel_requested"]:
                pview = self.print_client.cancel_batch(
                    batch["batch_no"], "license_or_request_cancelled")
                self._apply_print_state(batch, pview.get("state", "cancelled"),
                                        actor, pview)
                return True
            if batch["state"] == "pending":
                pview = self.print_client.submit_batch(
                    self._print_payload(batch))
                self._apply_print_state(batch, pview.get("state", "queued"),
                                        actor, pview)
                return True
            pview = self.print_client.get_batch(batch["batch_no"])
            if pview is None:
                # 印务端从未收到：补送（同号同内容幂等，不会重复占额）
                pview = self.print_client.submit_batch(
                    self._print_payload(batch))
            self._apply_print_state(batch, pview.get("state", "queued"),
                                    actor, pview)
            return True
        except PrintUnreachable as exc:
            errors.append({"batch_no": batch["batch_no"],
                           "reason": "print_unreachable", "detail": str(exc)})
            return False
        except ApiError as exc:
            if exc.code == "batch_already_printed":
                # 印务端已开印：停印晚到，以开印为准
                try:
                    pview = self.print_client.get_batch(batch["batch_no"])
                    if pview:
                        self._apply_print_state(batch, pview["state"],
                                                actor, pview)
                        return True
                except (PrintUnreachable, ApiError):
                    pass
            errors.append({"batch_no": batch["batch_no"],
                           "reason": exc.code, "detail": exc.message})
            return True

    def reconcile_print_batches(self, body: dict, actor: dict,
                                batch_no: str | None = None) -> dict:
        targets = [self.batches[batch_no]] if batch_no else \
            [b for b in self.batches.values()
             if b["state"] in ("pending", "queued") and not b["cancel_requested"]]
        if batch_no and self.batches[batch_no]["cancel_requested"]:
            targets = [self.batches[batch_no]]
        # 撤回处理中涉及的全部批次也要重查
        if not batch_no:
            targets = [b for b in self.batches.values()
                       if b["state"] in ("pending", "queued")]
        targets.sort(key=lambda b: b["batch_no"])
        errors, checked = [], []
        for b in targets:
            before_state = b["state"]
            ok = self._reconcile_one(b, actor, errors)
            checked.append({"batch_no": b["batch_no"], "before": before_state,
                            "after": b["state"],
                            "print_reachable": ok})
        finalized = self._finalize_withdrawals(actor)
        return {"checked": checked, "count": len(checked),
                "print_reachable": all(c["print_reachable"] for c in checked)
                if checked else True,
                "errors": errors,
                "licenses_finalized": finalized,
                "batches": [self._batch_view(b) for b in targets],
                "withdrawals": [self.license_view(lid)
                                for lid in self.licenses
                                if self.licenses[lid]["withdrawal"]["state"]
                                == "processing"]}

    def _batch_view(self, batch: dict) -> dict:
        per_license = {}
        for it in batch["items"]:
            ent = per_license.setdefault(it["license_id"], {
                "license_id": it["license_id"], "copies": 0, "pages": []})
            ent["copies"] += it["copies"]
            ent["pages"].append({"page_id": it["page_id"],
                                 "copies": it["copies"]})
        out = {k: batch.get(k) for k in
               ("batch_no", "order_id", "reader_id", "version_no", "purpose",
                "state", "print_state", "cancel_requested", "created_at",
                "started_at", "cancelled_at", "print_last_checked")}
        out["items"] = copy.deepcopy(batch["items"])
        out["licenses"] = sorted(per_license.values(),
                                 key=lambda x: x["license_id"])
        out["progress"] = {"state": batch["state"],
                           "started": batch["state"] == "printed",
                           "cancelled": batch["state"] == "cancelled",
                           "resolved": batch["state"] in ("printed",
                                                          "cancelled")}
        out["copies"] = sum(it["copies"] for it in batch["items"])
        return out

    def batch_view(self, batch_no: str) -> dict:
        if batch_no not in self.batches:
            raise ApiError(404, "print_batch_not_found",
                           f"批次 {batch_no} 不存在")
        return self._batch_view(self.batches[batch_no])

    def stop_print_batch(self, batch_no: str, body: dict, actor: dict) -> dict:
        """馆员停印排队批次：以印务端先成立的操作为准，恢复通信后可查实。"""
        batch = self.batches.get(batch_no)
        if batch is None:
            raise ApiError(404, "print_batch_not_found",
                           f"批次 {batch_no} 不存在")
        if batch["state"] in ("printed", "cancelled"):
            return self._batch_view(batch)
        batch["cancel_requested"] = True
        errors = []
        reachable = self._reconcile_one(batch, actor, errors)
        out = self._batch_view(batch)
        out["print_reachable"] = reachable
        if errors:
            out["errors"] = errors
        self._finalize_withdrawals(actor)
        return out

    # ---- 撤回 -----------------------------------------------------------

    def withdraw_license(self, lid: str, body: dict, actor: dict) -> dict:
        """
        来源馆撤回许可：受理后立即停止新批次。已送出的相关批次在印务端
        以开印/停印谁先成立为准；不可达时保持「处理中」，恢复后收敛。
        """
        lic = self.get_license(lid)
        library = str(body.get("library") or actor.get("library") or "").strip()
        if not library or library != lic["library"]:
            raise ApiError(403, "not_license_owner",
                           "只有该许可的来源馆可以撤回")
        wd = lic["withdrawal"]
        if wd["state"] == "processing":
            self._resolve_withdrawal_batches(lic, actor)
            self._finalize_withdrawal(lic, actor)
            return self.license_view(lid)
        if wd["state"] == "effective":
            return self.license_view(lid)
        wd.update({"state": "processing", "requested_at": now_iso(),
                   "requested_by": actor["id"], "reason":
                   str(body.get("reason", ""))})
        related = self._license_batches(lid, unresolved_only=True)
        for b in related:
            b["cancel_requested"] = True
        self._append_event("license_withdrawal_requested", "license", lid,
                           actor, {"license_id": lid,
                                   "batches": [b["batch_no"] for b in related]},
                           {"license": lic,
                            "print_batch": [copy.deepcopy(b) for b in related]})
        self._resolve_withdrawal_batches(lic, actor)
        self._finalize_withdrawal(lic, actor)
        return self.license_view(lid)

    def _resolve_withdrawal_batches(self, lic: dict, actor: dict,
                                    errors: list | None = None) -> bool:
        reachable = True
        for b in self._license_batches(lic["id"], unresolved_only=True):
            b["cancel_requested"] = True
            if not self._reconcile_one(b, actor, errors):
                reachable = False
        return reachable

    def _finalize_withdrawal(self, lic: dict, actor: dict) -> bool:
        if lic["withdrawal"]["state"] != "processing":
            return False
        if self._license_batches(lic["id"], unresolved_only=True):
            return False
        lic["withdrawal"]["state"] = "effective"
        lic["withdrawal"]["effective_at"] = now_iso()
        self._append_event("license_withdrawal_effective", "license",
                           lic["id"], actor,
                           {"license_id": lic["id"],
                            "used_units": self._license_usage(lic)["used_units"]},
                           {"license": lic})
        return True

    def _finalize_withdrawals(self, actor: dict) -> list[str]:
        done = []
        for lid, lic in self.licenses.items():
            if lic["withdrawal"]["state"] == "processing" and \
                    self._finalize_withdrawal(lic, actor):
                done.append(lid)
        return done

    def copy_accounting_view(self) -> dict:
        """同一时点读取：订单余量、许可占额、已印扣额全部由批次推导并对账。"""
        alloc, waitlisted = self._plan_now()
        licenses = []
        for lid in sorted(self.licenses):
            lv = self.license_view(lid)
            licenses.append({
                "license_id": lid, "library": lv["library"],
                "reader_id": lv["reader_id"],
                "version_no": lv["version_no"], "purpose": lv["purpose"],
                "total_units": lv["total_units"],
                "used_units": lv["used_units"],
                "held_units": lv["held_units"],
                "reserved_units": lv["reserved_units"],
                "free_units": lv["free_units"],
                "uncommitted_units": lv["uncommitted_units"],
                "withdrawal_state": lv["withdrawal_state"]})
        orders = []
        for oid in sorted(self.orders, key=lambda x: self.orders[x]["seq"]):
            ov = self.order_view(oid)
            orders.append({
                "order_id": oid, "seq": ov["seq"],
                "reader_id": ov["reader_id"],
                "version_no": ov["version_no"], "purpose": ov["purpose"],
                "requested": ov["requested_copies"],
                "printed": ov["printed_copies"],
                "in_flight": ov["in_flight_copies"],
                "pending": ov["pending_copies"],
                "waitlisted": ov["waitlisted"],
                "reserved": sum(a["copies"] for a in ov["reservations"]),
                "balanced": ov["accounting"]["balanced"]})
        held_by_batch = sum(sum(it["copies"] for it in b["items"])
                            for b in self.batches.values()
                            if b["state"] in ("pending", "queued"))
        used_by_batch = sum(sum(it["copies"] for it in b["items"])
                            for b in self.batches.values()
                            if b["state"] == "printed")
        problems = []
        for row in licenses:
            if row["used_units"] + row["held_units"] + row["reserved_units"] \
                    + row["uncommitted_units"] != row["total_units"]:
                problems.append({"license_id": row["license_id"],
                                 "reason": "license_units_unbalanced"})
            if row["uncommitted_units"] < 0:
                problems.append({"license_id": row["license_id"],
                                 "reason": "license_over_reserved"})
        for row in orders:
            if not row["balanced"]:
                problems.append({"order_id": row["order_id"],
                                 "reason": "order_units_unbalanced"})
        if sum(r["held_units"] for r in licenses) < held_by_batch:
            problems.append({"reason": "held_not_attributed"})
        if sum(r["used_units"] for r in licenses) < used_by_batch:
            problems.append({"reason": "printed_not_attributed"})
        return {"licenses": licenses, "orders": orders,
                "batches_held_copies": held_by_batch,
                "batches_printed_copies": used_by_batch,
                "waitlisted_order_ids": sorted(waitlisted),
                "consistent": not problems,
                "problems": problems,
                "ts": now_iso()}

    # ---- 读模型 ---------------------------------------------------------

    def reader_view(self, rid: str) -> dict:
        reader = self.get_reader(rid)
        out = copy.deepcopy(reader)
        out["errata_items"] = [self.erratum_view(e["id"])
                               for e in self._errata_of_reader(reader)]
        out["current_version"] = reader["versions"][-1]["version_no"]
        return out

    def reader_version_view(self, rid: str, version_no: int) -> dict:
        """读者一次读到：同版的正文、页依据（来源馆/装订依据）与所纳入勘误。"""
        reader = self.get_reader(rid)
        ver = self._reader_version(reader, version_no)
        errata = []
        for eid in ver.get("errata", []):
            err = self.errata.get(eid)
            if err:
                errata.append({"id": eid, "seq": err["seq"],
                               "base_version": err["base_version"],
                               "publication_no": err.get("publication_no"),
                               "operations": copy.deepcopy(err["operations"]),
                               "citations": copy.deepcopy(err["citations"]),
                               "signatures": copy.deepcopy(err["signatures"])})
        return {"reader_id": reader["id"], "manifest": reader["manifest"],
                "version_no": ver["version_no"], "doc_id": ver["doc_id"],
                "pages": copy.deepcopy(ver["pages"]),
                "errata": errata,
                "publication_no": ver.get("publication_no"),
                "created_at": ver["created_at"]}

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

    # ---- 数字展陈：分馆 / 展位 / 展稿 / 分时展示授权 ----------------------
    #
    # 展稿(exhibit)把某分馆某展位的一次展示固化为一组有序引用
    #   item = (reader_id, version_no, page_id)
    # 引用的是建稿时的出版版页面（版本正文在建读本/勘误出版时已冻结），
    # 之后该读本再出勘误新版本也不改变已发布展稿的底本。
    #
    # 展示授权(display_grant)由页面来源馆登记，五重限定：
    #   分馆 branch_id / 读本 reader_id / 版次 version_no / 页 page_id /
    #   UTC 时间窗 [valid_from, valid_to)（含起点、不含终点），可提前撤回；
    # 同一页可有多条相互覆盖的有效授权。
    #
    # 馆务供给两条互相独立的同步通道：
    #   GET /api/exhibit-sync/state          发布+授权+撤展位状态快照(单调 seq)
    #   GET /api/exhibit-sync/content/<e>/<p> 单页正文（可分次下载/失败重送）

    def exhibit_state_seq(self) -> int:
        """展陈域状态的单调版本号：每条展陈域事件恰好推进 1。"""
        return sum(1 for e in self.events
                   if e["type"] in EXHIBIT_EVENT_TYPES)

    def get_branch(self, branch_id: str) -> dict:
        if branch_id not in self.branches:
            raise ApiError(404, "branch_not_found",
                           f"分馆 {branch_id} 未登记")
        return self.branches[branch_id]

    def get_exhibit(self, eid: str) -> dict:
        if eid not in self.exhibits:
            raise ApiError(404, "exhibit_not_found", f"展稿 {eid} 不存在")
        return self.exhibits[eid]

    def get_display_grant(self, gid: str) -> dict:
        if gid not in self.display_grants:
            raise ApiError(404, "display_grant_not_found",
                           f"展示授权 {gid} 不存在")
        return self.display_grants[gid]

    def register_branch(self, body: dict, actor: dict) -> dict:
        bid = str(body.get("branch_id") or "").strip()
        if not bid:
            raise ApiError(400, "branch_id_required", "需提供 branch_id（分馆编号）")
        existing = self.branches.get(bid)
        if existing is not None:
            if body.get("name"):
                existing["name"] = str(body["name"])
            self._append_event("branch_registered", "branch", bid, actor,
                               {"branch_id": bid, "idempotent": True},
                               {"branch": existing})
            return existing
        branch = {"branch_id": bid, "name": str(body.get("name") or bid),
                  "created_at": now_iso(), "updated_at": now_iso(),
                  "booths": {}}
        self.branches[bid] = branch
        self._append_event("branch_registered", "branch", bid, actor,
                           {"branch_id": bid, "name": branch["name"]},
                           {"branch": branch})
        return branch

    def _ensure_branch_booth(self, branch_id: str, branch_name,
                              booth_id: str, booth_name) -> tuple[dict, dict]:
        branch = self.branches.get(branch_id)
        if branch is None:
            branch = {"branch_id": branch_id,
                      "name": str(branch_name or branch_id),
                      "created_at": now_iso(), "updated_at": now_iso(),
                      "booths": {}}
            self.branches[branch_id] = branch
        if branch_name:
            branch["name"] = str(branch_name)
        booth = branch["booths"].get(booth_id)
        if booth is None:
            booth = {"booth_id": booth_id, "name": str(booth_name or booth_id),
                    "status": "active", "created_at": now_iso(),
                    "updated_at": now_iso(),
                    "takedown_seq": 0, "last_takedown_at": None,
                    "last_takedown_reason": "", "last_takedown_by": None,
                    "last_exhibit_id": None}
            branch["booths"][booth_id] = booth
        if booth_name:
            booth["name"] = str(booth_name)
        return branch, booth

    def publish_exhibit(self, body: dict, actor: dict) -> dict:
        """
        馆务为某分馆某展位发布新展稿：标题 + 按展示顺序排列的
        (读本, 出版版, 页) 引用组。建稿时逐页冻结版次引用与正文指纹；
        之后读本勘误出新版不影响本稿底本。
        """
        bid = str(body.get("branch_id") or "").strip()
        booth_id = str(body.get("booth_id") or "").strip()
        if not bid:
            raise ApiError(400, "branch_id_required", "需提供 branch_id（分馆编号）")
        if not booth_id:
            raise ApiError(400, "booth_id_required", "需提供 booth_id（展位编号）")
        title = str(body.get("title") or "").strip()
        if not title:
            raise ApiError(400, "title_required", "展稿需指定标题 title")
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "items_required",
                           "展稿需含按展示顺序排列的非空 items")
        eid = str(body.get("exhibit_id") or "").strip() or new_id("exh")
        if eid in self.exhibits:
            raise ApiError(409, "exhibit_exists", f"展稿编号 {eid} 已存在")
        items, seen_refs = [], set()
        for i, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise ApiError(400, "bad_item", f"items[{i}] 必须是对象")
            rid = str(raw.get("reader_id") or "")
            pid = str(raw.get("page_id") or "")
            if not rid or not pid:
                raise ApiError(400, "item_incomplete",
                               f"items[{i}] 需含 reader_id 与 page_id")
            _reader, ver, pages = self._version_pages(rid, raw.get("version_no"))
            if pid not in pages:
                raise ApiError(409, "page_not_in_edition",
                               f"items[{i}] 的页 {pid} 不在读本 {rid} 的指定出版版中",
                               details={"index": i, "reader_id": rid,
                                        "version_no": ver["version_no"],
                                        "page_id": pid})
            pg = pages[pid]
            ref_key = (rid, ver["version_no"], pid)
            if ref_key in seen_refs:
                raise ApiError(400, "duplicate_exhibit_page",
                               "同一展稿中同一(读本,版次,页)不得重复出现")
            seen_refs.add(ref_key)
            items.append({"ordinal": i + 1, "reader_id": rid,
                          "reader_title": _reader.get("title", ""),
                          "version_no": ver["version_no"],
                          "doc_id": ver["doc_id"],
                          "publication_no": ver.get("publication_no"),
                          "page_id": pid,
                          "page_label": pg.get("page_label", ""),
                          "origin_library": pg.get("origin_library", ""),
                          "page_hash": exhibit_page_hash(pg)})
        branch, booth = self._ensure_branch_booth(
            bid, body.get("branch_name"), booth_id, body.get("booth_name"))
        seq = self.exhibit_state_seq() + 1
        exhibit = {"id": eid, "seq": seq, "branch_id": bid,
                   "booth_id": booth_id, "title": title, "items": items,
                   "state": "published", "published_at": now_iso(),
                   "published_by": actor["id"], "created_at": now_iso()}
        self.exhibits[eid] = exhibit
        # 新稿发布使展位回到开放状态；撤下屏障 takedown_seq 原样保留：
        # 只有发布序号 seq 大于最近一次撤下序号的展稿才有启用资格。
        booth["status"] = "active"
        booth["last_exhibit_id"] = eid
        booth["updated_at"] = now_iso()
        branch["updated_at"] = now_iso()
        self._append_event("exhibit_published", "exhibit", eid, actor,
                            {"exhibit_id": eid, "seq": seq, "branch_id": bid,
                             "booth_id": booth_id, "title": title,
                             "pages": len(items),
                             "refs": [{"reader_id": x["reader_id"],
                                       "version_no": x["version_no"],
                                       "page_id": x["page_id"]}
                                      for x in items]},
                            {"exhibit": exhibit, "branch": branch})
        return self.exhibit_view(eid)

    def take_down_booth(self, branch_id: str, booth_id: str,
                        body: dict, actor: dict) -> dict:
        """
        撤下展位：推进该展位的撤下屏障序号，同时结束此前所有展稿的展示资格。
        之后重新发布的展稿只有 seq 大于本次撤下序号的才能被分馆启用。
        """
        branch = self.branches.get(branch_id)
        if branch is None or booth_id not in branch["booths"]:
            raise ApiError(404, "booth_not_found",
                           f"分馆 {branch_id} 没有展位 {booth_id}")
        booth = branch["booths"][booth_id]
        seq = self.exhibit_state_seq() + 1
        before = booth.get("status")
        booth["status"] = "taken_down"
        booth["takedown_seq"] = seq
        booth["last_takedown_at"] = now_iso()
        booth["last_takedown_reason"] = str(body.get("reason", ""))
        booth["last_takedown_by"] = actor["id"]
        booth["updated_at"] = now_iso()
        branch["updated_at"] = now_iso()
        ended = sorted(e["id"] for e in self.exhibits.values()
                        if e["branch_id"] == branch_id
                        and e["booth_id"] == booth_id and e["seq"] <= seq)
        self._append_event("booth_taken_down", "booth",
                           f"{branch_id}/{booth_id}", actor,
                           {"branch_id": branch_id, "booth_id": booth_id,
                            "seq": seq, "before": before,
                            "ended_exhibits": ended,
                            "reason": booth["last_takedown_reason"]},
                           {"branch": branch})
        return {"branch": self.branch_view(branch_id),
                "takedown_seq": seq, "ended_exhibit_ids": ended}

    def create_display_grant(self, body: dict, actor: dict) -> dict:
        """
        来源馆为「本馆提供的页」登记分时展示授权。授权五重限定：
        分馆、读本、版次、页、UTC 时间窗 [valid_from, valid_to)。
        只能授权 origin_library 等于本馆的页；时间窗含起点不含终点。
        """
        library = str(body.get("library") or actor.get("library") or "").strip()
        if not library:
            raise ApiError(400, "library_required",
                           "展示授权须由页面来源馆登记并指明 library")
        gid = str(body.get("grant_id") or "").strip() or new_id("grt")
        if gid in self.display_grants:
            raise ApiError(409, "grant_exists", f"展示授权编号 {gid} 已存在")
        bid = str(body.get("branch_id") or "").strip()
        rid = str(body.get("reader_id") or "").strip()
        pid = str(body.get("page_id") or "").strip()
        if not bid:
            raise ApiError(400, "branch_id_required", "授权需限定 branch_id（分馆）")
        if not rid or not pid:
            raise ApiError(400, "item_incomplete",
                           "授权需含 reader_id 与 page_id")
        version_no = opt_int(body.get("version_no"), "version_no")
        _reader, ver, pages = self._version_pages(rid, version_no)
        if pid not in pages:
            raise ApiError(409, "page_not_in_edition",
                           f"授权页 {pid} 不在读本 {rid} 的版次 {version_no} 中",
                           details={"page_id": pid, "reader_id": rid,
                                    "version_no": ver["version_no"]})
        pg = pages[pid]
        if pg.get("origin_library") != library:
            raise ApiError(409, "page_other_library",
                           "每家来源馆只能给自己提供的页授权",
                           details={"page_id": pid,
                                    "origin_library": pg.get("origin_library"),
                                    "requesting_library": library})
        start = parse_utc(body.get("valid_from"))
        end = parse_utc(body.get("valid_to"))
        if end <= start:
            raise ApiError(400, "bad_time_window",
                           "授权时间窗须满足 valid_from < valid_to（含起点、不含终点）")
        grant = {"id": gid, "library": library, "branch_id": bid,
                 "reader_id": rid, "version_no": ver["version_no"],
                 "page_id": pid, "valid_from": iso_utc(start),
                 "valid_to": iso_utc(end), "withdrawn": False,
                 "withdrawn_at": None, "withdrawn_by": None,
                 "withdraw_reason": "", "reason": str(body.get("reason", "")),
                 "created_at": now_iso(), "created_by": actor["id"]}
        self.display_grants[gid] = grant
        self._append_event("display_grant_registered", "display_grant", gid,
                           actor, {"grant_id": gid, "library": library,
                                   "branch_id": bid, "reader_id": rid,
                                   "version_no": ver["version_no"],
                                   "page_id": pid,
                                   "valid_from": grant["valid_from"],
                                   "valid_to": grant["valid_to"]},
                           {"display_grant": grant})
        return self.grant_view(gid)

    def withdraw_display_grant(self, gid: str, body: dict, actor: dict) -> dict:
        """来源馆可提前撤回授权；受理即固化，分馆下次状态同步立即生效。"""
        grant = self.get_display_grant(gid)
        library = str(body.get("library") or actor.get("library") or "").strip()
        if not library or library != grant["library"]:
            raise ApiError(403, "not_grant_owner",
                           "只有该授权页面的来源馆可以撤回展示授权")
        if grant["withdrawn"]:
            out = self.grant_view(gid)
            out["idempotent_replay"] = True
            return out
        grant["withdrawn"] = True
        grant["withdrawn_at"] = now_iso()
        grant["withdrawn_by"] = actor["id"]
        grant["withdraw_reason"] = str(body.get("reason", ""))
        self._append_event("display_grant_withdrawn", "display_grant", gid,
                           actor, {"grant_id": gid, "library": library,
                                   "withdrawn_at": grant["withdrawn_at"]},
                           {"display_grant": grant})
        return self.grant_view(gid)

    def grant_view(self, gid: str) -> dict:
        g = copy.deepcopy(self.get_display_grant(gid))
        g["currently_valid"] = grant_is_valid(g)
        return g

    def exhibit_view(self, eid: str) -> dict:
        ex = copy.deepcopy(self.get_exhibit(eid))
        ex["authorization"] = exhibit_grant_status(ex, self.display_grants)
        return ex

    def branch_view(self, branch_id: str) -> dict:
        branch = copy.deepcopy(self.get_branch(branch_id))
        for booth in branch.get("booths", {}).values():
            same = [e for e in self.exhibits.values()
                    if e["branch_id"] == branch_id
                    and e["booth_id"] == booth["booth_id"]]
            latest = max(same, key=lambda e: e["seq"], default=None)
            booth["latest_exhibit_id"] = latest["id"] if latest else None
            booth["latest_exhibit_seq"] = latest["seq"] if latest else 0
            booth["post_takedown_exhibit_ids"] = sorted(
                e["id"] for e in same
                if e["seq"] > booth.get("takedown_seq", 0))
        return branch

    def exhibit_sync_state(self, branch_filter: str | None) -> dict:
        """
        状态同步通道：返回馆务展陈域的完整当前快照与单调 state_seq。
        分馆以 state_seq 判定新旧，并行/乱序返回的快照只有不旧于本地的才生效。
        """
        branches = []
        for bid in sorted(self.branches):
            if branch_filter and bid != branch_filter:
                continue
            bv = self.branch_view(bid)
            branches.append({"branch_id": bv["branch_id"], "name": bv["name"],
                             "created_at": bv.get("created_at"),
                             "updated_at": bv.get("updated_at"),
                             "booths": [bv["booths"][k]
                                        for k in sorted(bv["booths"])]})
        exhibits = [copy.deepcopy(e) for e in
                    sorted(self.exhibits.values(), key=lambda e: e["seq"])
                    if not branch_filter or e["branch_id"] == branch_filter]
        grants = [copy.deepcopy(g) for g in
                  sorted(self.display_grants.values(),
                         key=lambda g: (g["created_at"], g["id"]))
                  if not branch_filter or g["branch_id"] == branch_filter]
        return {"service": "museum-exhibit-sync",
                "state_seq": self.exhibit_state_seq(),
                "generated_at": now_iso(),
                "branch_filter": branch_filter or None,
                "branches": branches, "exhibits": exhibits, "grants": grants}

    def exhibit_content(self, eid: str, pid: str) -> dict:
        """正文下载通道：按展稿+页返回冻结版次的完整页文与版次信息。"""
        ex = self.get_exhibit(eid)
        item = next((it for it in ex["items"] if it["page_id"] == pid), None)
        if item is None:
            raise ApiError(404, "page_not_in_exhibit",
                           f"展稿 {eid} 不含页 {pid}")
        reader = self.get_reader(item["reader_id"])
        ver = self._reader_version(reader, item["version_no"])
        pg = next((p for p in ver["pages"] if p["page_id"] == pid), None)
        if pg is None:
            raise ApiError(409, "page_version_missing",
                           f"展稿引用的版次页 {pid} 已不可用")
        return {"service": "museum-exhibit-content",
                "exhibit_id": eid, "page_id": pid,
                "ordinal": pg["ordinal"],
                "page_label": pg.get("page_label", ""),
                "reader_id": reader["id"],
                "reader_title": reader.get("title", ""),
                "version_no": ver["version_no"], "doc_id": ver["doc_id"],
                "publication_no": ver.get("publication_no"),
                "origin_library": pg.get("origin_library", ""),
                "lines": copy.deepcopy(pg["lines"]),
                "page_hash": exhibit_page_hash(pg)}


# ---------------------------------------------------------------------------
# 数字展陈：时间窗 / 页指纹纯函数（馆务端与分馆端口径一致）
# ---------------------------------------------------------------------------

EXHIBIT_EVENT_TYPES = {
    "branch_registered", "exhibit_published", "booth_taken_down",
    "display_grant_registered", "display_grant_withdrawn",
}


def parse_utc(value) -> datetime:
    """解析 ISO 8601 时间；朴素时间按 UTC 处理，结果统一为 aware UTC。"""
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


def exhibit_page_hash(page: dict) -> str:
    """展稿页正文指纹：分馆下载后按同一口径重算校验，防止错页/混版。"""
    return sha256({"page_id": page["page_id"], "ordinal": page["ordinal"],
                   "page_label": page.get("page_label", ""),
                   "lines": page.get("lines", [])})


def grant_is_valid(grant: dict, now: datetime | None = None) -> bool:
    """授权在 now 是否有效：未撤回且 valid_from <= now < valid_to。"""
    if grant.get("withdrawn"):
        return False
    now = now or datetime.now(timezone.utc)
    return parse_utc(grant["valid_from"]) <= now < parse_utc(grant["valid_to"])


def exhibit_grant_status(exhibit: dict, grants: dict[str, dict],
                         now: datetime | None = None) -> dict:
    """逐页核对展稿每一页是否至少有一条当前有效授权（多授权取并集）。"""
    now = now or datetime.now(timezone.utc)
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
    ("POST", r"^/api/readers$", "create_reader"),
    ("GET", r"^/api/readers$", "list_readers"),
    ("GET", r"^/api/readers/(?P<id>[^/]+)$", "get_reader"),
    ("GET", r"^/api/readers/(?P<id>[^/]+)/versions/(?P<no>[^/]+)$",
     "get_reader_version"),
    ("POST", r"^/api/errata$", "submit_erratum"),
    ("GET", r"^/api/errata$", "list_errata"),
    ("GET", r"^/api/errata/(?P<id>[^/]+)$", "get_erratum"),
    ("POST", r"^/api/errata/(?P<id>[^/]+)/sign$", "sign_erratum"),
    ("POST", r"^/api/errata/publish$", "publish_errata"),
    ("POST", r"^/api/licenses$", "create_license"),
    ("GET", r"^/api/licenses$", "list_licenses"),
    ("GET", r"^/api/licenses/(?P<id>[^/]+)$", "get_license"),
    ("POST", r"^/api/licenses/(?P<id>[^/]+)/withdraw$", "withdraw_license"),
    ("POST", r"^/api/orders$", "create_order"),
    ("GET", r"^/api/orders$", "list_orders"),
    ("GET", r"^/api/orders/(?P<id>[^/]+)$", "get_order"),
    ("POST", r"^/api/orders/(?P<id>[^/]+)/batches$", "register_print_batch"),
    ("GET", r"^/api/print/batches$", "list_print_batches"),
    ("GET", r"^/api/print/batches/(?P<no>[^/]+)$", "get_print_batch"),
    ("POST", r"^/api/print/batches/(?P<no>[^/]+)/stop$", "stop_print_batch"),
    ("POST", r"^/api/print/reconcile$", "reconcile_print"),
    ("GET", r"^/api/copy-accounting$", "copy_accounting"),
    # ---- 数字展陈：分馆/展位/展稿/展示授权/同步通道 ----
    ("POST", r"^/api/branches$", "register_branch"),
    ("GET", r"^/api/branches$", "list_branches"),
    ("GET", r"^/api/branches/(?P<branch>[^/]+)$", "get_branch"),
    ("POST", r"^/api/branches/(?P<branch>[^/]+)/booths/(?P<booth>[^/]+)/takedown$",
     "takedown_booth"),
    ("POST", r"^/api/exhibits$", "publish_exhibit"),
    ("GET", r"^/api/exhibits$", "list_exhibits"),
    ("GET", r"^/api/exhibits/(?P<id>[^/]+)$", "get_exhibit"),
    ("POST", r"^/api/display-grants$", "create_display_grant"),
    ("GET", r"^/api/display-grants$", "list_display_grants"),
    ("GET", r"^/api/display-grants/(?P<id>[^/]+)$", "get_display_grant"),
    ("POST", r"^/api/display-grants/(?P<id>[^/]+)/withdraw$",
     "withdraw_display_grant"),
    ("GET", r"^/api/exhibit-sync/state$", "exhibit_sync_state"),
    ("GET", r"^/api/exhibit-sync/content/(?P<exhibit>[^/]+)/(?P<page>[^/]+)$",
     "exhibit_content"),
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
                "readers": len(self.store.readers),
                "errata": len(self.store.errata),
                "licenses": len(self.store.licenses),
                "orders": len(self.store.orders),
                "print_batches": len(self.store.batches),
                "branches": len(self.store.branches),
                "exhibits": len(self.store.exhibits),
                "display_grants": len(self.store.display_grants),
                "exhibit_state_seq": self.store.exhibit_state_seq(),
                "print_url": self.store.print_client.base_url,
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

    def create_reader(self, p, body, qs):
        return self.store.reader_view(
            self.store.create_reader(body, req_actor(body, qs))["id"])

    def list_readers(self, p, body, qs):
        return {"items": [self.store.reader_view(k)
                          for k in sorted(self.store.readers)],
                "count": len(self.store.readers)}

    def get_reader(self, p, body, qs):
        return self.store.reader_view(p["id"])

    def get_reader_version(self, p, body, qs):
        try:
            no = int(p["no"])
        except ValueError:
            raise ApiError(400, "bad_version", "版本号必须是整数")
        return self.store.reader_version_view(p["id"], no)

    def submit_erratum(self, p, body, qs):
        return self.store.submit_erratum(body, req_actor(body, qs))

    def list_errata(self, p, body, qs):
        items = []
        for eid in sorted(self.store.errata):
            err = self.store.errata[eid]
            if "reader" in qs and err["reader_id"] not in qs["reader"]:
                continue
            if "state" in qs and self.store.erratum_view(eid)["state"] not in qs["state"]:
                continue
            items.append(self.store.erratum_view(eid))
        return {"items": items, "count": len(items)}

    def get_erratum(self, p, body, qs):
        return self.store.erratum_view(p["id"])

    def sign_erratum(self, p, body, qs):
        return self.store.sign_erratum(p["id"], body, req_actor(body, qs))

    def publish_errata(self, p, body, qs):
        return self.store.publish_errata(body, req_actor(body, qs))

    def create_license(self, p, body, qs):
        return self.store.create_license(body, req_actor(body, qs))

    def list_licenses(self, p, body, qs):
        items = []
        for lid in sorted(self.store.licenses):
            lic = self.store.licenses[lid]
            if "reader" in qs and lic["reader_id"] not in qs["reader"]:
                continue
            if "library" in qs and lic["library"] not in qs["library"]:
                continue
            items.append(self.store.license_view(lid))
        return {"items": items, "count": len(items)}

    def get_license(self, p, body, qs):
        return self.store.license_view(p["id"])

    def withdraw_license(self, p, body, qs):
        return self.store.withdraw_license(p["id"], body, req_actor(body, qs))

    def create_order(self, p, body, qs):
        return self.store.create_order(body, req_actor(body, qs))

    def list_orders(self, p, body, qs):
        items = []
        for oid in sorted(self.store.orders,
                          key=lambda x: self.store.orders[x]["seq"]):
            order = self.store.orders[oid]
            if "reader" in qs and order["reader_id"] not in qs["reader"]:
                continue
            items.append(self.store.order_view(oid))
        return {"items": items, "count": len(items)}

    def get_order(self, p, body, qs):
        return self.store.order_view(p["id"])

    def register_print_batch(self, p, body, qs):
        body = dict(body, order_id=p["id"])
        return self.store.register_print_batch(body, req_actor(body, qs))

    def list_print_batches(self, p, body, qs):
        items = []
        for no in sorted(self.store.batches):
            b = self.store.batches[no]
            if "order" in qs and b["order_id"] not in qs["order"]:
                continue
            if "state" in qs and b["state"] not in qs["state"]:
                continue
            items.append(self.store._batch_view(b))
        return {"items": items, "count": len(items)}

    def get_print_batch(self, p, body, qs):
        return self.store.batch_view(p["no"])

    def stop_print_batch(self, p, body, qs):
        return self.store.stop_print_batch(p["no"], body, req_actor(body, qs))

    def reconcile_print(self, p, body, qs):
        return self.store.reconcile_print_batches(body, req_actor(body, qs))

    def copy_accounting(self, p, body, qs):
        return self.store.copy_accounting_view()

    # ---- 数字展陈端点 ----------------------------------------------------

    def register_branch(self, p, body, qs):
        return self.store.register_branch(body, req_actor(body, qs))

    def list_branches(self, p, body, qs):
        items = [self.store.branch_view(bid) for bid in sorted(self.store.branches)]
        return {"items": items, "count": len(items)}

    def get_branch(self, p, body, qs):
        return self.store.branch_view(p["branch"])

    def takedown_booth(self, p, body, qs):
        return self.store.take_down_booth(p["branch"], p["booth"], body,
                                           req_actor(body, qs))

    def publish_exhibit(self, p, body, qs):
        return self.store.publish_exhibit(body, req_actor(body, qs))

    def list_exhibits(self, p, body, qs):
        items = []
        for eid in sorted(self.store.exhibits,
                          key=lambda x: self.store.exhibits[x]["seq"]):
            ex = self.store.exhibit_view(eid)
            if "branch" in qs and ex["branch_id"] not in qs["branch"]:
                continue
            if "booth" in qs and ex["booth_id"] not in qs["booth"]:
                continue
            items.append(ex)
        return {"items": items, "count": len(items)}

    def get_exhibit(self, p, body, qs):
        return self.store.exhibit_view(p["id"])

    def create_display_grant(self, p, body, qs):
        return self.store.create_display_grant(body, req_actor(body, qs))

    def list_display_grants(self, p, body, qs):
        items = []
        for gid in sorted(self.store.display_grants):
            g = self.store.grant_view(gid)
            if "branch" in qs and g["branch_id"] not in qs["branch"]:
                continue
            if "library" in qs and g["library"] not in qs["library"]:
                continue
            if "reader" in qs and g["reader_id"] not in qs["reader"]:
                continue
            if "withdrawn" in qs and \
                    str(g["withdrawn"]).lower() not in qs["withdrawn"]:
                continue
            items.append(g)
        return {"items": items, "count": len(items)}

    def get_display_grant(self, p, body, qs):
        return self.store.grant_view(p["id"])

    def withdraw_display_grant(self, p, body, qs):
        return self.store.withdraw_display_grant(p["id"], body,
                                                 req_actor(body, qs))

    def exhibit_sync_state(self, p, body, qs):
        branch = qs.get("branch", [None])[0]
        return self.store.exhibit_sync_state(branch)

    def exhibit_content(self, p, body, qs):
        return self.store.exhibit_content(p["exhibit"], p["page"])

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
    ap.add_argument("--print-url", default="",
                    help="印务端基地址，如 http://127.0.0.1:8001；留空表示未配置")
    ap.add_argument("--print-timeout", type=float, default=3.0)
    args = ap.parse_args()

    store = Store(os.path.abspath(args.data))
    store.print_client = PrintClient(args.print_url, args.print_timeout)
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
