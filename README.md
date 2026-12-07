# 联运交接单整批入仓 API

承运人按班次报送联运交接单，**每批只能整批入仓**。基于 FastAPI + SQLite 实现，
覆盖暂存报送、最小批次组核对、整组入仓、幂等重传、写入失败回滚，以及
**按入仓号把已入仓整组原单撤回暂存、按来源批改派目标批号/班次恢复、换报重核再入仓**
的完整流程。

## 一、业务规则与实现对应

| 业务要求 | 实现方式 |
| --- | --- |
| 承运人按班次报送，每批整批入仓 | `PUT /staging/batches/{batch_no}` 整批写入暂存；入仓时整组一个事务提交 |
| 每张单有交接号、收发方向、件数 | `staging_docs(handover_no, direction, piece_count)`，方向枚举 `SEND/RECV`，件数须 > 0 |
| 同方向同号只收一张有效单 | 数据库 `UNIQUE(direction, handover_no)` + 应用层检查暂存/已入仓两处，冲突返回 409 |
| 数据员按暂存批查最小批次组 | `GET /staging/batches/{batch_no}/group`，沿“对侧配对 + 同批”两种边做 BFS 闭包 |
| 组内每张单须找到件数相同的对侧单 | 对侧缺单 `MISSING_OPPOSITE`、件数不符 `PIECE_COUNT_MISMATCH`，按交接号列出且继续暂存 |
| 暂存批可整份换报 | 同 `batch_no` 再报即整份替换，`version` 自增 |
| 确认时按核对过的批次版本整组入仓 | 核对单固化 `{批号: 版本}` 与交接号集合快照 |
| 组内有批次换报则提示重核 | 确认时比对快照版本，不一致返回 409 `RECHECK_REQUIRED` |
| 无关补报不影响确认 | 闭包之外的批次/单据不进入核对快照，版本比对不涉及它们 |
| 确认成功后重传同一请求返回原结果 | 幂等键 `idempotency_key` 唯一；重传返回原入仓结果并标记 `replayed=true` |
| 写入失败整组仍留在暂存 | 整组写入在单事务内，任何异常 ROLLBACK；`X-Simulate-Write-Failure: 1` 可模拟 |
| 下游按交接号查已入仓收发单及来源批次 | `GET /handovers/{handover_no}` 返回两侧单据、来源批号、入仓时间；**已撤回单据不返回** |
| 已入仓整组有误，按入仓号撤回退回暂存 | `POST /entries/{entry_no}/withdraw`，一个事务内撤回标记 + 按映射恢复暂存，失败全量回滚、原数据照常供数、暂存不增 |
| 为每个入仓来源批指定目标批号和班次 | 请求体 `mappings: [{source_batch_no, target_batch_no, shift_no}]`；目标可沿用空闲的原批号（入仓时原批已随组删除） |
| 映射缺漏/多余/目标批号重复/目标被占用整组拒绝 | 入仓来源批取自 `entry_docs.source_batch` 去重集合；校验失败分别返回 422 `WITHDRAW_MAPPING_MISMATCH`/`DUPLICATE_TARGET_BATCH_IN_PAYLOAD` 或 409 `TARGET_BATCH_OCCUPIED`，且不写任何数据 |
| 撤回的单据退出现行查询与同号检查 | 撤回后活跃 `entry_docs` 明细归档到 `withdrawals.result_json` 并移除；`GET /handovers` 与报送冲突检查只认 `withdrawn_at IS NULL` 的入仓 |
| 撤回前核对单不能确认恢复批 | 撤回时把所有快照覆盖该组来源批的核对单置为 `invalidated`；旧核对单确认返回 409 `CHECK_INVALIDATED`，**即使沿用原批号、版本重置为 1 也一样拦截**；撤回后新建核对单正常，无关核对单不受影响 |
| 原确认请求重传标明已撤回 | 用原 `idempotency_key` 重传 `/entries/confirm` 返回原 `entry_no`、原单据归档，并带 `withdrawn=true`、`withdraw_no` |
| 撤回请求按映射幂等 | 同入仓号按**原映射**重传返回首次退回结果（`replayed=true`、同一 `withdraw_no`）；换映射返回 409 `WITHDRAW_MAPPING_CONFLICT` |
| 沿用已有 SQLite 库 | 启动时自动增量迁移：`entries` 补 `entry_no/withdrawn_at/withdraw_id`、`checks` 补失效列、新建 `withdrawals` 表并回填历史入仓号，历史数据无需重报即可撤回 |
| 撤回期间其他入仓组照常服务 | 撤回事务仅持写锁极短时间；WAL 下其他请求可读已提交数据，别的入仓组查询/确认不受影响 |

## 二、目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 应用、lifespan 建表/迁移、异常处理
│   ├── routers.py     # HTTP 路由（报送/闭包/核对/入仓/撤回/查询）
│   ├── services.py     # 业务逻辑（报送/闭包/核对/入仓/撤回/查询）
│   ├── database.py     # SQLite 连接、表结构与旧库增量迁移
│   ├── schemas.py     # Pydantic 模型（含撤回映射的多别名兼容）
│   ├── errors.py      # 统一业务错误
│   └── config.py      # DB_PATH 配置
├── tests/
│   ├── test_api.py        # 12 个基线端到端单元测试（httpx TestClient）
│   └── test_withdraw.py   # 14 个撤回/恢复/幂等/迁移端到端测试
├── examples/api_demo.sh  # 可运行 curl 样例（含失败/重传/重核/撤回全流程，25 节）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── requirements-dev.txt
```

## 三、快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up -d --build
curl http://127.0.0.1:8000/api/v1/health
# 交互文档
open http://127.0.0.1:8000/docs
```

SQLite 数据文件位于命名卷 `warehouse-data`（容器内 `/data/warehouse.db`），
容器重建数据不丢。停止并清理：`docker compose down`（加 `-v` 同时删数据卷）。

### 方式 B：本地 Python

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
# 数据文件默认 ./warehouse.db，可用环境变量 DB_PATH 覆盖
```

## 四、API 一览（前缀 /api/v1）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| PUT | `/staging/batches/{batch_no}` | 整批报送/整份换报（body 含 shift_no、documents） |
| GET | `/staging/batches` | 暂存批列表 |
| GET | `/staging/batches/{batch_no}` | 暂存批详情 |
| GET | `/staging/batches/{batch_no}/group` | 最小批次组 + 差异明细 |
| POST | `/checks` | 创建核对单（body: `{"root_batch_no": "..."}`） |
| GET | `/checks/{check_no}` | 核对单详情（含版本快照与 `invalidated` 失效标记） |
| POST | `/entries/confirm` | 整组入仓（body: check_no + idempotency_key） |
| GET | `/entries` | 入仓结果列表（含 `entry_no`、`withdrawn`） |
| GET | `/entries/{entry_no}` | 入仓单详情；已撤回时返回归档原单与撤回映射 |
| POST | `/entries/{entry_no}/withdraw` | **按入仓号整组撤回**（body: `mappings`，见下节） |
| POST | `/entries/withdraw` | 撤回的 body 形式入口（body 内带 `entry_no`/`entry_id` + `mappings`） |
| GET | `/handovers/{handover_no}` | 下游按交接号查询当前有效已入仓收发单 |

> 入仓号为确认时生成的业务号 `entry_no`（形如 `ENT-963812C2CD66`），
> 确认/重传响应同时返回数字 `entry_id`；撤回路径上两者均可作为 `{entry_no}` 使用
> （纯数字按 `entry_id` 解析）。撤回映射的字段名兼容 `source_batch/target_batch/shift`
> 等别名，也接受 `{"来源批": {"target_batch_no": ..., "shift_no": ...}}` 字典形式。

### 最小批次组（BFS 闭包）语义

从起始批的每张单出发：

1. 单据按 **同交接号 + 对侧方向 + 件数相同** 找配对单，配对单所在批次并入组内；
2. 一个批次一旦入组，该批**全部单据**都参与核对（因此闭包可跨多个批次传递）；
3. 对侧缺单或件数不符只记录差异、不阻断闭包，单据继续暂存；
4. 直到不再引入新批次为止，得到“必须一起入仓的最小批次组”。

### 典型调用顺序

```bash
# 1. 两个班次批分别报送发侧/收侧
curl -X PUT localhost:8000/api/v1/staging/batches/B1 -H 'Content-Type: application/json' -d '{
  "batch_no":"B1","shift_no":"S1",
  "documents":[{"handover_no":"H1","direction":"SEND","piece_count":10}]}'
curl -X PUT localhost:8000/api/v1/staging/batches/B2 -H 'Content-Type: application/json' -d '{
  "batch_no":"B2","shift_no":"S1",
  "documents":[{"handover_no":"H1","direction":"RECV","piece_count":10}]}'

# 2. 数据员核对最小批次组
curl localhost:8000/api/v1/staging/batches/B1/group

# 3. 创建核对单
CHK=$(curl -X POST localhost:8000/api/v1/checks -H 'Content-Type: application/json' \
  -d '{"root_batch_no":"B1"}' | jq -r .check_no)

# 4. 整组确认入仓（重传同一 body 即幂等返回原结果）
curl -X POST localhost:8000/api/v1/entries/confirm -H 'Content-Type: application/json' \
  -d "{\"check_no\":\"$CHK\",\"idempotency_key\":\"key-001\"}"

# 5. 下游查询
curl localhost:8000/api/v1/handovers/H1
```

### 撤回与重报（按入仓号整组退回暂存）

发现一组已入仓交接单有误时，数据员按**入仓号**把整组原单退回暂存，承运人随后换报。
撤回请求必须为该入仓单的**每个入仓来源批**（入仓时 `entry_docs.source_batch` 的去重集合）
指定一个目标批号和一个班次：

```bash
# ENTRY_NO 来自确认响应的 entry_no（也可用数字 entry_id）
curl -X POST localhost:8000/api/v1/entries/$ENTRY_NO/withdraw \
  -H 'Content-Type: application/json' -d '{
    "mappings": [
      {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S9"},
      {"source_batch_no": "B2", "target_batch_no": "RB2", "shift_no": "S9"}
    ]
  }'
```

上例中 `B1` 沿用空闲的原批号（入仓确认时原暂存批已整组删除，故批号空闲），
`B2` 改派到新批号 `RB2`；两批统一改到班次 `S9`。响应返回 `withdraw_no`、
`restored_batches`（每批目标号/班次/单据数）、`invalidated_checks`（被失效的旧核对单）
以及按入仓来源分批的原单据 `documents`。

语义保证：

1. **整组校验、整组生效**：映射缺来源、多出来源、请求内目标批号重复、目标批号已在
   暂存占用，一律拒绝且不产生任何写入；通过后撤回标记、旧单归档、暂存批/单恢复在
   **同一个 SQLite 事务**提交。可用 `X-Simulate-Write-Failure: 1` 触发中途失败，
   验证 500 回滚后原交接号仍可查、暂存不增。
2. **撤回即退出供数**：撤回后 `GET /handovers/{no}` 对该组原单返回 404
   `HANDOVER_NOT_WAREHOUSED`；其他批次用同方向同号报送时不再命中 `WAREHOUSED`
   冲突，而会与恢复后的暂存批按既有 `UNIQUE(direction, handover_no)` 规则判定
   `STAGING` 冲突。
3. **旧核对单永不复用**：撤回会失效所有快照覆盖该组来源批的核对单（含当初未使用的
   旧核对单）。即便恢复时沿用原批号、`version` 重置为 1 且与旧快照版本号相同，
   用旧核对单确认仍返回 409 `CHECK_INVALIDATED`；必须对恢复批重新
   `GET .../group` → `POST /checks` → `POST /entries/confirm`。与该组无关的核对单
   （批次键不相交）保持有效，撤回期间其他入仓组的查询/确认照常。
4. **原确认请求可重传**：撤回后用原 `idempotency_key` 重传 `/entries/confirm`，
   仍返回**原入仓号 `entry_no` 与原单据**（取自撤回归档），并带
   `"withdrawn": true`、`"withdraw_no"`、`"replayed": true`。
5. **撤回请求自身幂等**：同一入仓号按**原映射**重传撤回，返回首次退回结果并标记
   `replayed=true`（同一 `withdraw_no`，不重复恢复）；请求映射与首次不一致时
   返回 409 `WITHDRAW_MAPPING_CONFLICT`，不会按新映射改动状态。
6. **历史库无感升级**：新代码首次启动即对既有 `warehouse.db` 做增量迁移并回填
   `entry_no`（历史行形如 `ENT-000000000001`），Docker 命名卷中的历史入仓数据
   无需重报即可撤回。

完整可运行样例（含缺单/件数不符、换报重核、写入失败回滚、幂等重传、
撤回映射校验/正式撤回/旧单拦截/重核再入仓/两类重传/撤回失败回滚）：

```bash
./examples/api_demo.sh
```

## 五、测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m unittest discover -s tests -v
# 或只跑撤回用例
python3 -m unittest tests.test_withdraw -v
```

共 26 个端到端用例：`tests/test_api.py` 的 12 个基线用例覆盖健康检查、双批/三批
传递闭包、缺单暂存、件数不符、同号冲突（暂存/已入仓两位置）、整份换报与重核、
无关补报不阻断、幂等重传、写入失败回滚、下游查询、请求校验；`tests/test_withdraw.py`
的 14 个用例覆盖沿用/改派批号撤回、映射缺漏/多余/重复/占用整组拒绝、失败原子回滚、
查询与同号检查退出、旧核对单失效与新核对单再入仓、无关核对单不受影响、原确认重传
带 `withdrawn` 标记、撤回同映射重传/换映射拒绝、数字 id 与别名入口、以及旧版 SQLite
库自动迁移后撤回历史入仓单。

## 六、错误码

| HTTP | code | 触发场景 |
| --- | --- | --- |
| 404 | `BATCH_NOT_FOUND` / `CHECK_NOT_FOUND` / `HANDOVER_NOT_WAREHOUSED` / `ENTRY_NOT_FOUND` | 资源不存在（撤回时入仓号不存在亦用 `ENTRY_NOT_FOUND`） |
| 409 | `DOC_CONFLICT` | 同方向同交接号已有有效单（details 标明 STAGING/WAREHOUSED；撤回恢复的防御性冲突同码） |
| 422 | `DUPLICATE_DOC_IN_PAYLOAD` / `BATCH_NO_MISMATCH` | 请求体内重复或路径不一致；字段级校验亦返回 422 |
| 409 | `CHECK_HAS_DISCREPANCIES` | 核对未通过即尝试确认 |
| 409 | `RECHECK_REQUIRED` | 核对快照后组内批次换报，需重新核对 |
| 409 | `CHECK_INVALIDATED` | 核对单所属入仓组已被撤回，快照失效，须对恢复批重新核对 |
| 409 | `IDEMPOTENCY_KEY_CONFLICT` | 幂等键被复用于其他核对单 |
| 422 | `WITHDRAW_MAPPING_REQUIRED` | 撤回请求未提供任何来源批映射 |
| 422 | `WITHDRAW_MAPPING_MISMATCH` | 映射来源批相对入仓来源集合缺漏/多余/重复，整组拒绝（details 逐条列出） |
| 422 | `DUPLICATE_TARGET_BATCH_IN_PAYLOAD` | 多个来源批映射到同一目标批号 |
| 409 | `TARGET_BATCH_OCCUPIED` | 目标批号已存在于暂存批，撤回整组拒绝 |
| 409 | `WITHDRAW_MAPPING_CONFLICT` | 入仓单已按原映射撤回，重传映射与首次不一致 |
| 422 | `ENTRY_REF_REQUIRED` | body 形式撤回 `/entries/withdraw` 未携带入仓号 |
| 500 | `DATABASE_WRITE_FAILED` | 写入失败，事务已回滚、原数据不受影响（撤回/入仓均适用） |

## 七、设计说明与边界

- 入仓成功后组内暂存单据与暂存批一并清除，有效单的唯一约束自然从暂存延续到已入仓。
- SQLite 开启 WAL + `busy_timeout`，写事务使用 `BEGIN IMMEDIATE`，报送/确认/撤回均串行化。
- 核对单是**版本快照**：它不随后续换报自动更新，这正是“换报需重核”的判定依据。
- `X-Simulate-Write-Failure` 仅用于演示/测试回滚语义，生产环境可在网关层屏蔽该头。
- 撤回采用“标记 + 归档 + 恢复”而非物理删除入仓事实：`entries` 保留并置 `withdrawn_at`，
  原始 `entry_docs` 完整快照存入 `withdrawals.result_json` 后移除活跃明细，因此下游现行查询
  与同号检查天然只看有效入仓，而原确认请求重传仍能取回原入仓号与原单据。
- 撤回与恢复在单事务内完成：映射校验、目标占用/冲突预检通过后才写入；任何异常 ROLLBACK，
  不会出现“已撤回但未恢复”或“恢复了一部分”。撤回幂等以 `entries` 为单位、以规范化映射
  签名为判据，不额外引入幂等键。
- 旧核对单失效通过 `checks.invalidated_at` 显式标记（按快照批次键与撤回来源批求交），
  不依赖版本号巧合：即使恢复批沿用原批号且 `version=1` 与旧快照一致，旧核对单仍被拦截；
  撤回之后新建的核对单不受影响，其他组的核对单因键不相交而保持有效。
- 数据库结构变更全部走 `init_db()` 的幂等增量迁移（加列、回填 `entry_no`、建新表/索引），
  挂载命名卷 `warehouse-data` 升级镜像后历史数据与历史入仓号均可直接撤回。
- 撤回映射的请求契约以标准 `mappings` 数组为准；路由同时接受数字 `entry_id`/业务
  `entry_no` 路径参数、`POST /entries/withdraw` body 入口，以及常见别名字段名，便于
  不同调用方接入。
