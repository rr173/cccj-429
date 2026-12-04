# 散叶合订修复服务（本地 Python JSON HTTP 服务）

仅依赖 Python 3.10+ 标准库，无需安装任何第三方包。两个馆的用户可同时对同一服务
登记、纠正、交接实物叶片并开立/批准送修清单，所有写操作在全局锁内串行化，
读取到的实物去向与可装判定始终一致。

## 启动

```bash
python3 server.py --port 8000 --data ./data
# 健康检查
curl -s http://127.0.0.1:8000/api/health
# 历史哈希链校验
curl -s http://127.0.0.1:8000/api/verify
```

数据目录下：

| 文件 | 作用 |
|---|---|
| `events.log` | append-only 哈希链事件日志，每条事件含 `prev_hash`/`event_hash`（SHA-256，规范 JSON 序列化） |
| `state.json` | 加速启动的状态快照；日志存在时始终以日志重放为准 |

`GET /api/verify` 重算整条哈希链；篡改、删除、重排任意一条事件都会被发现。

## 领域规则与实现对应

| 题目规则 | 实现 |
|---|---|
| 叶片有正反面、各侧抄本区段与行号范围，照片可更新且留痕 | `leaf.sides.recto/verso`、`leaf.photos[]` 只追加，纠正历史在 `revision_history` |
| 提案指定排列、朝向、页位；缺叶位断开连续性 | `proposal.entries(position/orientation/page_position)`、`proposal.gaps`；连续性分析把落在两个条目页位之间的缺叶位视为段间断点 |
| 相邻页仅在同一区段且行号恰好相接（`end+1 = next start`）才连续 | `pages_adjacent()`；`analysis.breaks` 给出每个断点的人类可读原因 |
| 每张实物同时只能进入一份已批准清单 | 批准预检 `_validate_for_approval`：`locked_by_other_list` 直接 409 |
| 失效/被另案锁定的叶可被草案引用，不能进入批准单 | 草案不拦截；批准时按 `leaf_invalid` / `locked_by_other_list` 拒绝并返回明细，`GET /api/proposals/{id}` 的 `approval_precheck` 可预先查看 |
| 批准时同时锁住可调出实物与对应照片证据 | 批准生成版本快照 `version.evidence`：叶 revision + 当时全部照片深拷贝；事后更新照片不影响已锁证据 |
| 馆方纠正正反标记或两侧行号 | `POST /api/leaves/{id}/correct`，`flip=true` 交换正反，或提交 `sides` 重写 |
| 未装订单必须按新证据重新判定 | 纠正/失效自动触发 `_reevaluate_lists_after_leaf_change`，清单转 `re_review`，交接冻结 |
| 倒向能恢复连续时只提示可修正，须修复组确认后重新批准 | 求解器 `solve_correctable` 给出每条目的建议朝向；未带 `confirm=true` 的批准返回 409；`confirm-correction` 显式确认后生成新版本 |
| 已装部分不得逆转/重新调拨，保留当时证据 | 新版本中已装订条目的叶/页位/朝向任何变更或移除均 409；已装叶不可退回；关闭清单不释放已装叶 |
| 未装部分须能对接纠正后的边界 | 装订接口对当前证据做连续性校验，`binding_not_continuous` 时拒绝 |
| 已装部分之间出现新内部矛盾 | 清单转 `conflicted`：只能保留已装事实并 `close` 关闭未装部分，不能再批准/装订/重排 |
| 部分交接，剩余叶须新版批准后才能继续移交 | 版本门控 `last_handover_version`；已退回叶在新版本下可再次移交 |
| 已交未装叶只能继续装订或明确退回后才能被别案调走 | 退回 `return` 才解锁；关闭前若有未决已交叶返回 `unresolved_handed_leaves` |
| 可核对的历史依据 | 哈希链事件日志 + 每批准版本的证据快照 + 叶修订历史，全部可重放、可校验 |

## 端点一览

写操作请求体均需带 `actor`（操作人），可选 `library`。

### 实物叶片
- `POST /api/leaves` 登记
  ```json
  {"actor":"curator_a","library":"library_A","location":"A柜1",
   "sides":{"recto":{"section":"X","line_start":1,"line_end":2},
            "verso":{"section":"X","line_start":3,"line_end":4}},
   "photo":{"uri":"file://a1_v1.jpg"}}
  ```
- `GET /api/leaves` / `GET /api/leaves/{id}`（含全部提案/清单引用与当前去向）
- `POST /api/leaves/{id}/photos` 更新照片（只追加）
- `POST /api/leaves/{id}/correct` 纠正：`{"flip": true}` 或 `{"sides": {...}}`，响应含受影响清单的重判结果
- `POST /api/leaves/{id}/invalidate` 标记失效

### 提案
- `POST /api/proposals` 创建草案（`entries[]` + 可选 `gaps[]`）
- `GET /api/proposals/{id}` 含连续性分析 `analysis` 与批准预检 `approval_precheck`
- `POST /api/proposals/{id}/update` 修改草案
- `POST /api/proposals/{id}/approve` 批准；对 `re_review` 清单须 `"confirm": true`

### 送修清单
- `GET /api/lists` / `GET /api/lists/{id}`（含 `live_analysis` 与 `bindability`：已装/在途/待交/退回、已装间是否冲突）
- `POST /api/lists/{id}/revise` 改提案（已装条目强制原样保留），生成新草案
- `POST /api/lists/{id}/confirm-correction` 修复组确认「可修正」建议并重新批准
- `POST /api/lists/{id}/handover` 部分交接 `{"leaf_ids":[...]}`
- `POST /api/lists/{id}/bind` 装订一批已交接叶（按当前证据校验连续性）
- `POST /api/lists/{id}/return` 明确退回已交未装叶并解锁
- `POST /api/lists/{id}/close` 关闭；冲突清单只保留已装事实

### 历史
- `GET /api/events?type=leaf_corrected&target=leaf_xxx&slim=1`
- `GET /api/verify`

## 测试

```bash
python3 smoke_test.py
```

启动真实 HTTP 服务跑 15 组场景、52 项断言，覆盖：两馆登记、照片留痕、
缺叶位切段、批准锁叶与证据快照、另案锁定/失效拦截、部分交接版本门控、
退回解锁、纠正重判、倒向可修正确认流程、已装不可逆、已装间冲突关闭、
装订边界校验、哈希链篡改发现与重启重放、两馆并发竞争（同一叶恰好一单批准成功）。
