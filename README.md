# 集团关账 · 多币种余额人民币净额区间试算

FastAPI + SQLite 服务：按月份、单号保存每个单位原币可兑目标币的**正数闭区间**报价；
提交某月一组正负余额后，用 **SciPy（HiGHS 线性规划）** 求出折算后人民币净额可达到的
**最小值 / 最大值**，并在两端各附一套可复算的汇率。

## 目录

```
app/
  main.py        FastAPI 路由、错误映射
  schemas.py     Pydantic 请求校验
  models.py      领域类型与格式校验
  db.py          SQLite（WAL、写事务串行化、历史表）
  repository.py  报价读写、更正、退回、历史
  solver.py      分组、可行性判定、LP、精确角点汇率重建
tests/           32 个 pytest（接口 / 求解器 / 并发 / 暂停工作量）
demo/            演示脚本与 curl 请求
Dockerfile / docker-compose.yml
```

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health          # {"status":"ok"}
```

SQLite 文件在 compose 卷 `fx-data` 的 `/data/fx.db`，可用环境变量 `FX_DB_PATH` 覆盖。
本地不带 Docker 运行时：

```bash
python -m pip install -r requirements-dev.txt
FX_DB_PATH=/tmp/fx.db uvicorn app.main:app --port 8000
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/quotes` | 新建报价；同月同单号已存在 → 409 `ticket_exists` |
| PUT | `/quotes/{month}/{ticket_no}` | 按月份+单号更正（全量替换该单的币种与区间）；不存在则创建；可带 `expected` 做乐观并发校验 |
| GET | `/quotes` | `?month=YYYY-MM` 列出该月报价 |
| GET | `/quotes/{month}/{ticket_no}` | 单张报价 |
| POST | `/quotes/{month}/{ticket_no}/revert` | 退回：撤销最近一次更正，恢复上一版 |
| GET | `/quotes/{month}/{ticket_no}/history` | 更正历史（只增不改审计轨迹） |
| POST | `/trials` | 试算某月一组余额，返回 min/max 与两端汇率；响应头报告本次实际 LP 调用数与重建汇率组数 |
| GET | `/health` | 健康检查 |

报价字段：`month`(YYYY-MM)、`ticket_no`、`base_ccy`、`quote_ccy`、`rate_min`、`rate_max`
（`1 base_ccy` 可兑 `[rate_min, rate_max]` 个 `quote_ccy`，端点均为正、包含端点）。

试算请求：

```json
{
  "month": "2026-06",
  "balances": [
    {"currency": "USD", "amount": "1000000"},
    {"currency": "EUR", "amount": "-400000"},
    {"currency": "CNY", "amount": "-1200000"}
  ]
}
```

成功响应（每个角点都带 `rates`、逐币 `contributions`、逐单 `quote_checks`，
另附精确分数 `exact` / `cny_net_exact`）：

```json
{
  "month": "2026-06",
  "groups": [{"id": "GBP+USD", "currencies": ["GBP", "USD"],
              "tickets": ["Q-GBP-001", "Q-USD-001"], "anchored_to_cny": true}],
  "minimum": {
    "cny_net": "4696250", "cny_net_exact": "4696250/1", "exact": true,
    "rates": [{"currency": "CNY", "cny_per_unit": "1", "exact": "1/1", "basis": {...}},
              {"currency": "GBP", "cny_per_unit": "8.625", "exact": "69/8", "basis": {...}}],
    "contributions": [...],
    "quote_checks": [{"ticket_no": "Q-GBP-001", "implied_rate": "0.8",
                      "rate_min": "0.75", "rate_max": "0.8", "satisfied": true}]
  },
  "maximum": {...},
  "quotes_read": 4
}
```

暂停试算（HTTP 409，`error.code = trial_blocked`），两类原因用不同 code 区分：

```json
{"error": {"code": "trial_blocked",
  "reasons": [
    {"code": "missing_conversion_chain", "group": "CHF+JPY",
     "currencies": ["CHF"], "tickets": ["Q-CHF-001"]},
    {"code": "contradictory_quotes", "group": "EUR",
     "currencies": ["EUR"], "tickets": ["Q-EUR-001", "Q-EUR-002"]}
  ],
  "solved_groups": [{"id": "USD", "currencies": ["USD"]}],
  "quotes_read": 5}}
```

只有**余额所涉**的组参与判定：未被余额触及的组即便报价自相矛盾也不影响出数
（`solved_groups` 仅作诊断，暂停时整体不返回净额）。

**暂停时省去的开销**：每个所涉且有人民币换算链的组只用**一次**线性规划（最小方向）
做可行性判定，不求解最大方向、也不重建任何可复算汇率；`solved_groups` 只列组 id 与
币种（与暂停前格式相同），不回传净额两端或逐单复算依据。无换算链的组连 LP 都不调用。

**出数时**：每个组再补一次最大方向 LP（合计每组 2 次）并重建两端精确汇率，净额两端、
逐币 `contributions`、逐单 `quote_checks` 与原格式一致。

### 本次实际工作量（响应头）

`POST /trials` 无论 200 还是 409 都带：

| 响应头 | 含义 |
|---|---|
| `X-LP-Calls` | 本次请求实际调用 `scipy.optimize.linprog` 的次数（暂停时每组 ≤1，出数时每组 ≤2） |
| `X-Rebuilt-Groups` | 本次实际重建了“净额两端 + 可复算汇率”的组数（暂停时恒为 0） |

```bash
curl -sS -D - -o /dev/null -X POST localhost:8000/trials -H 'Content-Type: application/json' \
  -d '{"month":"2026-07","balances":[{"currency":"USD","amount":"1"},{"currency":"EUR","amount":"1"}]}' \
  | grep -i '^x-'
```

一次试算只读一次该月已提交报价（单条 SELECT 快照）；更正/退回提交后只对**下一次**
试算生效，同一份快照重复试算得到相同结果。

## 模型与算法

* 记 `v[c]` 为 1 单位 `c` 的人民币价值，`v[CNY]=1`。报价 `b→q` 即
  `v[b]/v[q] ∈ [min, max]`，展开为两条 **线性** 不等式；目标 `Σ amount[c]·v[c]`
  也是线性的，所以 min/max 是线性规划，用 `scipy.optimize.linprog(method="highs")` 求解。
* **分组**：删除人民币节点后取报价图的连通分量；含人民币报价的分量才可能被“锚定”。
  因此 USD–CNY 与 EUR–CNY 只通过人民币相连，分属两组、各自独立求解、互不牵连。
* **可行性**：先检查该组是否有任何通往人民币的报价，没有 → `missing_conversion_chain`
  （缺链优先：连兑换都无从谈起）；有锚定则求一次最小方向 LP，HiGHS 报不可行
  → `contradictory_quotes`。两者 code、`group`、`tickets` 均不同，可区分原因。
* **可行性与求解分步**：先对每个所涉且有人民币链的组只求最小方向 LP（同时作为可行性
  判定）；只要任何组缺链或不可行，整份试算暂停，可用组不再求最大方向、也不重建汇率。
  仅当全部所涉组都可行时，才逐组补求最大方向并重建两端精确汇率。
* **两端汇率可复算**：从 LP 顶点识别紧约束端点，用 `Fraction` 精确传播；目标未触及的
  零余额币种用区间端点补齐并逐单校验。最终汇率集必须同时通过
  * 该组每条报价的区间校验，且
  * 与 LP 最优净额一致（相对误差 1e-7）。
  任一不通过则退回数值顶点并在 `exact=false` 标记；正常情形两端均为精确有理数。
  响应中的 `basis` 说明每个汇率来自哪张单、哪个端点、由谁推导，可直接手算复核。

## 更正语义

* 每次试算对该月报价**只做一次 SELECT**，因此同一次试算内所有组共用一套已入库快照；
  更正/退回提交后才对下一次试算可见（WAL 下读事务不会被半写状态打断）。
* 更正是单行 `BEGIN IMMEDIATE` 事务，行级 `revision` 条件更新，全部成功或全部回滚。
* 带 `expected` 的更正若已被他人先改 → 409 `concurrent_correction`，不落库，旧值继续生效。
* `revert` 撤销最近一次更正并恢复上一版；再次 revert 继续向前回溯（不会来回跳），
  历史只增不改，可审计。
* 格式合规但业务上矛盾的报价照常收录（只在涉及余额的试算中判定矛盾）。

## 自测

```bash
python -m pytest tests -q          # 32 passed
python -m pytest tests -q -p no:cacheprovider
```

覆盖：单报价端点、反向报价（CNY→外币）、多跳链、仅经人民币相连的分组隔离、
缺链 vs 矛盾分类、无关组矛盾不阻断、闭区间端点、相关汇率联合取值、精确分数复算、
零余额免链、更正生效/乐观并发/退回回溯/快照一致性、并发试算与并发更正。
`tests/test_paused_work.py` 直接计数 `linprog`/精确重建调用：暂停时每组 ≤1 次 LP、
重建 0 组；出数时每组 ≤2 次 LP 且两端依据齐全；响应头数值与真实调用次数一致；
同一快照重复试算结果不变、更正只影响下一次试算。
`tests/test_concurrency.py` 起多线程反复试算同时更正，断言每次净额 min≤max、
`quotes_read` 稳定、无 5xx。

## 已知限制 / 未完成

* 未内置鉴权、限流、审计导出与 OpenAPI 之外的前端；按题目范围只做接口。
* 报价默认“每单一条区间”，同一币种对允许存在多张不同单号（这正是矛盾判定所需）；
  未做单号自动生成或软删除。
* 精确角点回填在极端退化 LP 上可能失败，此时 `exact=false` 且汇率为数值解，
  净额仍以分数形式给出（分数来自数值顶点，未做区间证明）；已在 190 个随机实例上与
  独立 LP 交叉核对，无偏差，但这不等于对所有输入的形式化保证。
* 本沙箱没有 Docker 可执行文件，`docker compose up --build` **未**在此环境实际构建；
  启动与演示命令见下文，已以干净环境按 `requirements.txt`（pinned）装包、导入应用、
  跑完整测试并用 uvicorn 起服务实跑两组演示请求，
  Dockerfile 使用官方 `python:3.11-slim` 并带 healthcheck。

## 演示暂停与出数

服务起来后（`docker compose up --build -d`）：

```bash
BASE=http://127.0.0.1:8000 sh demo/pause_and_output.sh   # 出数 -> 两类暂停 -> 更正后出数 -> 退回后暂停
BASE=http://127.0.0.1:8000 sh demo/requests.sh           # 报价/更正/退回全流程
```

`pause_and_output.sh` 每一步都打印 `HTTP` 状态、实际工作量响应头，以及暂停原因、
可用组或净额两端。
* `tests/test_concurrency.py` 用的是进程内线程 + 单进程 SQLite 的并发；多进程/多副本
  部署时需改外部数据库（SQLite 单文件不适合横向扩展）。
