# 散叶合订修复服务（本地 Python JSON HTTP 服务）

仅依赖 Python 3.10+ 标准库，无需安装任何第三方包。两个馆的用户可同时对同一服务
登记、纠正、交接实物叶片并开立/批准送修清单，所有写操作在全局锁内串行化，
读取到的实物去向与可装判定始终一致。

服务由两端组成：

| 进程 | 文件 | 职责 |
|---|---|---|
| 馆务端 | `server.py` | 现有全部领域（叶片/提案/清单/读本/勘误）+ **复制许可、订单、送印登记、撤回** |
| 印务端 | `print_service.py` | 独立持久化的模拟印务：排队、整批开印、整批停印；不连接真实打印机，可单独重启 |

## 启动

```bash
# 1) 印务端（独立进程、独立数据目录，可单独重启）
python3 print_service.py --port 8001 --data ./print_data

# 2) 馆务端（用 --print-url 指向印务端；留空则印务不可达模式）
python3 server.py --port 8000 --data ./data --print-url http://127.0.0.1:8001

# 健康检查
curl -s http://127.0.0.1:8000/api/health
curl -s http://127.0.0.1:8001/api/health
# 历史哈希链校验（两端各自独立）
curl -s http://127.0.0.1:8000/api/verify
curl -s http://127.0.0.1:8001/api/verify
```

数据目录下：

| 文件 | 作用 |
|---|---|
| `events.log` | append-only 哈希链事件日志，每条事件含 `prev_hash`/`event_hash`（SHA-256，规范 JSON 序列化） |
| `state.json` | 加速启动的状态快照；日志存在时始终以日志重放为准 |

`GET /api/verify` 重算整条哈希链；篡改、删除、重排任意一条事件都会被发现。

## 领域规则与实现对应

| 规则 | 实现 |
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

### 数字读本
- `POST /api/readers` 建读本：清单号 + 选中的已装条目 + 每面逐行转录
  ```json
  {"actor":"editor","library":"library_A",
   "list_id":"list_xxx", "manifest":"MAN-1", "title":"X区段数字读本",
   "entry_ids":["entry_a","entry_b"],
   "pages":[
     {"entry_id":"entry_a","sides":{"recto":["X 1 起首行","X 2 次行"],
                                    "verso":["X 3 背首行","X 4 背次行"]}},
     {"entry_id":"entry_b","sides":{"recto":["X 5 起首行", ""],
                                    "verso":["X 7 背首行","X 8 背次行"]}}]}
  ```
  - `entry_ids` 省略时取该清单全部已装条目；顺序以装订记录为准。
  - `pages` 与选中条目一一对应（按条目顺序）。每项给 `sides`，或给一个
    顺序 `lines` 列表，由服务按装订记录的换面/行数切分；允许空白行、空白面。
  - 页序/翻面次序/行号范围取该条目实际装订记录与绑定时的批准版本叶修订；
    每页冻结 `origin_library` 与 `basis`（清单、批准版本号、装订 part、
    条目、叶修订、批准时锁定的照片快照）。之后实物更正、照片更新、清单
    关闭都不追改已开读本。
- `GET /api/readers` / `GET /api/readers/{id}`（含全部版本、勘误清单与当前版）
- `GET /api/readers/{id}/versions/{no}` 逐页查阅某一版：
  `pages[]`（`ordinal`、`page_label`、`entry_id`、`side`、`origin_library`、
  `basis`、`lines[{key,text}]`）与同版 `errata[]`（含操作、引文、签认）。

### 联合勘误
- `POST /api/errata` 提交勘误（底稿为某个已出版版）
  ```json
  {"actor":"editor","library":"library_A",
   "reader_id":"reader_xxx", "base_version":3,
   "operations":[
     {"op":"replace","target":{"page":"page_xxx","line_start":1,"line_end":1},
      "lines":["X 3 背首行（勘正）"]},
     {"op":"delete","target":{"page":"page_yyy","line_start":2,"line_end":2}},
     {"op":"insert","page":"page_yyy","before_line":2,"lines":["新行"]}],
   "citations":[{"page":"page_zzz","line_start":1,"line_end":2,"note":"校证"}]}
  ```
  - 位置一律用「底稿页 `page` + 页内行号（1 起）」；插入用行间位置
    `before_line`（该行之前）或 `after_line`（该行之后），页首/页尾即边界，
    空白页用 `before_line=1`。
  - 同一勘误内替换/删除范围重叠，或两次争用同一插入点，返回 409
    `erratum_conflict`。
  - 提交即固化：操作被解析成稳定行键 + 插入点签名，附 `content_hash`、
    受影响页及来源馆 `required_libraries`。
- `GET /api/errata?reader=reader_xxx&state=pending` / `GET /api/errata/{id}`
  含 `applicable_now`、`invalid_ranges`（失效的页与行范围/插入点）、
  `relocation_hints`（按现行版行号给出的重提提示）、`missing_signatures`。
- `POST /api/errata/{id}/sign` 签认：`{"actor":"curator_a","library":"library_A"}`
  - 仅受影响页的来源馆可签；签认前检查现行适用性。
  - 签认记录操作人、所属馆、底稿 `base_version`/`base_doc_id` 与审阅页。
  - 其他改动只造成行号平移时，原签认继续可用；原行被改写/删除后补回相同
    文字、引文中段被插入、插入点被占用，则勘误失效，签认原样保留供回查。
- `POST /api/errata/publish` 按发布单号整批出版
  ```json
  {"actor":"editor","reader_id":"reader_xxx",
   "publication_no":"PUB-1","erratum_ids":["err_a","err_b"]}
  ```
  - 只收已签齐、尚未出版且当前仍适用的勘误；只要一份失效、未签齐，或
    一份会破坏同批另一份的修改位置/校证，整批 409 `publication_rejected`，
    不产生新版本。
  - 一起出版的勘误全部落入同一个新版本；返回 `version_no`（读本版本）
    与 `version_node`（出版前读本版本）。
  - 同单号同组重送返回原 `version_no`（`idempotent_replay: true`）；
    同单号换一组返回 409 `publication_no_reused`。

### 复制许可、订单与送印
- `POST /api/licenses` 来源馆登记复制许可
  ```json
  {"actor":"curator_a","library":"library_A",
   "license_id":"L-1","reader_id":"reader_xxx","version_no":1,
   "purpose":"馆际复制-研究用","total_units":4,
   "pages":["page_a","page_b"]}
  ```
  - 只能登记**本馆来源**的页面（`origin_library == library`），且须属于
    指定出版版；`total_units` 为总页次上限，**一页印三份消耗三个页次**；
    许可可跨页共用这一总量。
- `GET /api/licenses?reader=…&library=…` / `GET /api/licenses/{id}`
  含 `used_units`（已开印扣额）、`held_units`（在途占额）、
  `free_units`、`reserved_units`（为订单余量保留）、
  `uncommitted_units`、`withdrawal_state` 与用到它的 `batches[]`。
- `POST /api/licenses/{id}/withdraw` 来源馆撤回：`{"actor":"curator_a",
  "library":"library_A","reason":"…"}`，只有来源馆可撤。
  - 受理后立即停止用该许可登记**新批次**；相关已送出批次交印务端按
    「开印与停印谁先成立」定论：先开印的保留原扣额与逐页归属，先停印的整批
    不得开印、页次退回订单待印。
  - 印务端不可达时状态为 `processing`（仍占额），恢复后 `reconcile` 收敛。
- `POST /api/orders` 开订单：读本 + 版号 + 用途 + 各页正整数份数
  ```json
  {"actor":"curator_a","order_id":"O-1","reader_id":"reader_xxx",
   "version_no":1,"purpose":"馆际复制-研究用",
   "pages":[{"page_id":"page_a","copies":4},{"page_id":"page_b","copies":4}]}
  ```
  - 订单底本在建单时固定：之后读本出版新版本不改变既有订单的 `version_no`，
    新版本许可也不参与旧订单的配额。
- `GET /api/orders` / `GET /api/orders/{id}`：`page_state[]` 逐页给出
  `requested/printed/in_flight/pending`；`reservations[]` 为当前保留的逐页
  许可搭配；`waitlisted` 表示整笔余量候补；`batches[]` 含每批进度。
- `POST /api/orders/{id}/batches` 送印：`batch_no` 由调用者指定
  ```json
  {"actor":"curator_a","batch_no":"B-1",
   "items":[{"page_id":"page_a","license_id":"L-1","copies":2},
            {"page_id":"page_b","license_id":"L-2","copies":1}]}
  ```
  - 只能从该订单**已保留余量**中取页次，超出即 409
    `batch_exceeds_reservation`；许可须与订单的读本/版号/用途一致。
  - 同号同请求重送返回原批次及进度（`idempotent_replay`），不重复占额；
    同号改内容 409 `batch_no_reused`；已停印的编号重送恒为 `cancelled`。
- `GET /api/print/batches?order=…&state=…` / `GET /api/print/batches/{no}`
  馆务端批次台账：`state`（`pending` 未送达 / `queued` / `printed` /
  `cancelled` / `rejected`）、`licenses[]` 逐许可归属、`progress`。
- `POST /api/print/batches/{no}/stop` 馆员停印排队批次；开印后停印不生效。
- `POST /api/print/reconcile` 与印务端核对/补送所有未决批次（恢复通信后用）。
- `GET /api/copy-accounting` 同一时点读取订单余量、许可占额与已印扣额，
  `consistent` 表明各部分互相对得上。

印务端（独立 HTTP，调用方直接指定批次编号，无需 `actor`）：

| 端点 | 作用 |
|---|---|
| `POST /api/batches` | 排队；同号同内容幂等返回原批次，同号异内容 409 |
| `GET /api/batches` / `GET /api/batches/{no}` | 队列与单批进度 |
| `POST /api/batches/{no}/start` | 整批开印，永久扣额；已停印的批次 409 |
| `POST /api/batches/{no}/cancel` | 整批停印；已开印 409；**批次不存在时留下停印墓碑**，之后同号送印不会排队 |
| `GET /api/verify` / `GET /api/events` / `GET /api/health` | 历史校验与观测 |

### 历史
- `GET /api/events?type=errata_published&slim=1`
- `GET /api/verify`

## 数字读本与联合勘误：规则与实现对应

| 规则 | 实现 |
|---|---|
| 建读本用清单号、选中已装条目、每面逐行转录，可有空白面 | `POST /api/readers`；`create_reader` 校验条目确为该清单已装条目，空白行/空白面保留为空行 |
| 页序、翻面次序、照片依据取自实际装订记录与对应批准版本 | 条目装订时固化 `entry.pages`（side/区段/行号范围）；`_entry_page_basis` 取 `evidence_version_no` 对应批准版本的叶修订与 `photos_locked` |
| 读本页面保留来源馆与装订依据 | 每页 `origin_library` + `basis`（清单/批准版本/part/叶修订/照片快照） |
| 后来的实物更正、照片更新、清单关闭不追改已开读本 | 页面与依据在建读本时深拷贝进版本；读本只追加新版本 |
| 勘误以已出版版为底稿，可含一页或多页的替换/删除/插入与校证引文 | `submit_erratum` 的 `base_version` + `operations` + `citations` |
| 位置以底稿页与页内行号表达，插入用行间位置 | `target.page/line_start/line_end`；`before_line`/`after_line`；页首/页尾为界限 |
| 同勘误内重叠替换/争用同一插入点应拒绝 | `check_operations_conflict`（409 `erratum_conflict`） |
| 提交后勘误内容固定 | 提交即写入 `resolved_operations`、`deps`、`content_hash`，之后只读 |
| 由被修改/引用页的来源馆各自签认，可查操作人与当时底稿 | `required_libraries` 由受影响页来源馆求并；签认记录 actor/library/base_version/base_doc_id |
| 目标范围与引文原行须仍为原行且连续 | 稳定行键 `line.key`；`check_live_targets` 按行键核对存在性与相邻性 |
| 插入处两侧原来的行须仍相邻；页首/页尾作为界限 | 插入点签名 `between|left|right`、`head|right`、`tail|left`；任一相邻性破坏即失效 |
| 其他改动仅造成行号变化时仍可使用原签认 | 定位全部按行键而非行号，平移不改键 |
| 原行改写/删除后补回相同文字、引文中段插入、插入点被占用则失效 | 替换/删除生成新键，旧键消失；即使文字相同也不复用旧键 |
| 失效应指出范围并保留原签认供回查 | `applicable_now=false` + `invalid_ranges` + `relocation_hints`，`signatures` 不动 |
| 签认与出版都检查当前适用性 | `sign_erratum` 与 `publish_errata` 都调用 `_erratum_applicability` |
| 一批中一份失效或破坏另一份则整批不出版 | `publish_errata` 汇总 problems（含 `_batch_interference`），有任一问题 409 |
| 可一起出版的必须全部纳入同一新版本 | 逐份按提交先后落到现行版，生成单个 `reader.versions[]` 新版本 |
| 并发出版/签认有可解释先后顺序；阅读同版 | 全部写操作在 `Store.lock` 内串行；读某版返回该版正文/依据/勘误 |
| 重启后仍可查任一版本及其勘误签认 | 读本、勘误写入哈希链事件快照并重放 |
| 同单号同组重送返回原版号；换组拒绝 | `reader.publications[pub_no]` 记 `group_hash`/`version_no` |

## 复制订单与送印：规则与实现对应

| 规则 | 实现 |
|---|---|
| 许可由页面来源馆登记，限定读本出版版、该馆若干页、用途与总页次 | `create_license` 校验 `origin_library`、版内页、`total_units` 正整数 |
| 同页印三份消耗三个页次；许可可跨页共用总量 | 配额按「许可总量→页」二部图分配，`copies` 直接计页次 |
| 订单选定读本、版号、用途与各页正整数份数 | `create_order`；`seq` 记接收先后 |
| 多份许可可覆盖同一页，订单可合用不同许可 | 流网络允许多许可汇入同一页；批次逐页记 `license_id` |
| 按接收先后判定：能配齐才为订单保留配额，配不齐整笔余量候补 | `plan_allocations` 逐单将前缀需求入流，最大流饱和才保留 |
| 确定一单能否配齐时允许调整较早订单未送印的许可搭配 | 每轮对已保留前缀整体重算流，搭配可变但保留页次不减 |
| 新许可、撤回、停印返还都重新判定候补 | 所有视图即时调用 `_plan_now()`，无缓存配额 |
| 新出版版本不改既有订单底本，也不继承旧版许可 | 订单存 `version_no`；`_planning_licenses` 按版号/用途过滤 |
| 馆员从已保留余量分批送印，编号由调用者指定 | `register_print_batch`；`_check_batch_reservation` 超额即拒 |
| 已登记的页次、版号、许可归属固定 | 批次存 `content_hash`、`items`、`version_no`；重送校验 |
| 同号同请求返回原批次及进度，改动拒绝，不重复占额 | 编号幂等 + `batch_no_reused` 409 |
| 独立持久化、可单独重启的本地印务服务 | `print_service.py`，自有 `events.log` + `state.json` |
| 排队批次可停印；开印视为实物已出、永久扣额 | 印务端 `cancel`/`start`；馆务端按 `printed`/`cancelled` 记扣额 |
| 已送印页次在开印/停印确认前占额，结果不明也不得挪用 | `_order_state` 把 `pending/queued` 记为 `in_flight` |
| 恢复通信后必须能查实开印或停印结果 | `POST /api/print/reconcile` 查询/补送并按印务端状态归档 |
| 撤回受理后停止用该许可登记新批次 | `license_withdrawing` 409；撤回许可不入 `_planning_licenses` |
| 已送出批次以印务端开印/停印谁先成立为准 | 印务端终态不可逆；馆务端 `_apply_print_state` 不覆盖已确认历史 |
| 先停印的整批不得开印，页次退回待印，有效配额可重分配 | 印务端停印后 `start` 409；订单 `pending` 回升，`_plan_now` 重判 |
| 停印先到、原送印请求晚到或重送也不能重新排队 | 印务端墓碑批次：同号 `submit` 恒返回 `cancelled` |
| 印务不可达时可显示撤回处理中，恢复后收敛 | `withdrawal.state=processing`；`_finalize_withdrawal` 待无未决批次才生效 |
| 同一时点查询订单余量/占额/已印必须对得上 | `GET /api/copy-accounting` 全部由批次推导并给出 `consistent` |
| 两端分别重启或重送不改变已确认历史 | 两端各自哈希链重放；`printed/cancelled` 为终态 |

## 测试

```bash
python3 smoke_test.py         # 原有合订修复：15 组场景、52 项断言
python3 errata_test.py        # 数字读本 + 联合勘误出版：13 组场景、53 项断言
python3 copy_orders_test.py   # 复制订单 + 送印/撤回/开印交错：11 组场景、57 项断言
```

`copy_orders_test.py` 起**两端真实进程**，覆盖：许可登记与来源馆限制、
先到先得保留与整笔候补、新许可到达后调整较早订单搭配、从保留余量送印与
幂等重送/改单拒绝/超额拒绝、印务端开印后永久扣额与晚到停印无效、
撤回即时停印并退回页次、撤回后不得再用该许可、开印先于撤回保留逐页归属、
印务不可达时占额与撤回处理中、恢复后收敛、停印迁移先到与迟到送印不重排队、
两端分别重启后已确认历史不变、新出版版本不改订单底本且不继承旧版许可。
