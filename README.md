# 联运交接单整批入仓 API

承运人按班次报送联运交接单，**每批只能整批入仓**。基于 FastAPI + SQLite 实现，
覆盖暂存报送、最小批次组核对、整组入仓、幂等重传与写入失败回滚的完整流程。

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
| 下游按交接号查已入仓收发单及来源批次 | `GET /handovers/{handover_no}` 返回两侧单据、来源批号、入仓时间 |

## 二、目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 应用、lifespan 建表、异常处理
│   ├── routers.py     # HTTP 路由
│   ├── services.py    # 业务逻辑（报送/闭包/核对/入仓/查询）
│   ├── database.py    # SQLite 连接与表结构
│   ├── schemas.py     # Pydantic 模型
│   ├── errors.py      # 统一业务错误
│   └── config.py      # DB_PATH 配置
├── tests/test_api.py  # 12 个端到端单元测试（httpx TestClient）
├── examples/api_demo.sh  # 可运行 curl 样例（含失败/重传/重核场景）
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
| GET | `/checks/{check_no}` | 核对单详情（含版本快照） |
| POST | `/entries/confirm` | 整组入仓（body: check_no + idempotency_key） |
| GET | `/entries` | 入仓结果列表 |
| GET | `/handovers/{handover_no}` | 下游按交接号查询 |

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

完整可运行样例（含缺单/件数不符、换报重核、写入失败回滚、幂等重传）：

```bash
./examples/api_demo.sh
```

## 五、测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m unittest tests.test_api -v
```

12 个用例覆盖：健康检查、双批/三批传递闭包、缺单暂存、件数不符、同号冲突（暂存/
已入仓两位置）、整份换报与重核、无关补报不阻断、幂等重传、写入失败回滚、
下游查询、请求校验。

## 六、错误码

| HTTP | code | 触发场景 |
| --- | --- | --- |
| 404 | `BATCH_NOT_FOUND` / `CHECK_NOT_FOUND` / `HANDOVER_NOT_WAREHOUSED` | 资源不存在 |
| 409 | `DOC_CONFLICT` | 同方向同交接号已有有效单（details 标明 STAGING/WAREHOUSED） |
| 422 | `DUPLICATE_DOC_IN_PAYLOAD` / `BATCH_NO_MISMATCH` | 请求体内重复或路径不一致；字段级校验亦返回 422 |
| 409 | `CHECK_HAS_DISCREPANCIES` | 核对未通过即尝试确认 |
| 409 | `RECHECK_REQUIRED` | 核对快照后组内批次换报，需重新核对 |
| 409 | `IDEMPOTENCY_KEY_CONFLICT` | 幂等键被复用于其他核对单 |
| 500 | `DATABASE_WRITE_FAILED` | 写入失败，事务已回滚、整组仍在暂存 |

## 七、设计说明与边界

- 入仓成功后组内暂存单据与暂存批一并清除，有效单的唯一约束自然从暂存延续到已入仓。
- SQLite 开启 WAL + `busy_timeout`，写事务使用 `BEGIN IMMEDIATE`，报送/确认均串行化。
- 核对单是**版本快照**：它不随后续换报自动更新，这正是“换报需重核”的判定依据。
- `X-Simulate-Write-Failure` 仅用于演示/测试回滚语义，生产环境可在网关层屏蔽该头。
