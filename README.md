# 丝印版退版耗液量

禾野丝网印刷共享工房的退版配液岗的纯后端工作流。每个回收网版的面积、残墨覆盖和烘干时间不同，直接按面积下料容易漏掉高残墨的非线性需求，退版台又需要同步估计耗液量的波动。交接退版耗液量、保守备液量和需要单独分槽处理的网版编码。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18283/healthz
curl --fail http://127.0.0.1:18283/api/workflow
```

直接访问 API 使用端口 19283，通过网关使用 18283，PostgreSQL 映射至 17783。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `screen-reclaim-mesh-12.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-screenprint-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/screen-reclaim-samples` 定位 `screen-reclaim-mesh-12.csv`。自有批次通过 `POST /api/screen-reclaim-samples` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 袋装样条回归 指标 `holdout_strip_mae`。门槛为 ≤ 24，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18283/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-screenprint-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/wash-fluid-plan` 发布丝印版退版耗液量的交接结果，主字段为 `predicted_strip_ml`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `bath_action` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。各组同时汇总 `predicted_strip_ml`。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 精量位补训（量液牌工作流）

退版房用有限的精量位为耗液模型补训：每个残墨档保留一个抽签位，其余位置给袋装成员预报分歧最大的版；量液牌接了就照做，封批后把牌上实耗交去补训。该子系统与既有观测批次、运行、复核和审计共用同一套 PostgreSQL/Redis 与角色体系，核心规则在 `backend/src/domain/metering.py`（纯函数、可复现），落库约束在 `backend/migrations/003_metering.sql`。

### 选版规则

- 残墨档按 `residue_pct` 等宽分档，默认宽度 `bucket_width=20`（5–100 的整数百分点）：`0–20、20–40、…、80–100`，`100%` 归入末档；档键形如 `residue_60_80`。
- 候选版默认为源观测批次中 `observed=0` 的待测网版（全部已有实耗的批次则回退为全量）。
- 每个出现的残墨档先占一个抽签位：用批种子（`seed`，缺省固定 `20261202`）在档内按网版编码排序后做确定性抽签，抽签明细（种子、候选清单）保存在牌的 `draw_detail`。
- 剩余精量位按袋装回归各成员对该版预测的标准差（`disagreement_score`）降序、编码升序补齐；抽签中选的版不再占用分歧位，同一批内版与位置均唯一。
- 容量小于档数时，未得位的档写入 `metering_deferred_tiers`（`capacity_shortage`）；新建下一批时，待处理顺延档按档键优先安排抽签，销项为 `allocated`。

### 接口（均在 `/api` 下，写操作需 analyst，读操作任意登录角色）

| 步骤 | 方法与路径 | 说明 |
|---|---|---|
| 建批选版 | `POST /api/metering-batches` | body：`dataset_id`、`capacity`（或别名 `slots`/`slot_count`）、可选 `seed`、`bucket_width`、`members`（或 `parameters.members`）、`name`、`shift`；返回含全部牌与档汇总的 `BatchDetail` |
| 批详情/列表 | `GET /api/metering-batches/{id}`、`GET /api/metering-batches?limit&offset` | 含 `tier_summary`、`cards`、`deferred`、`training` |
| 同批新档到档 | `POST /api/metering-batches/{id}/arrivals` | body `{"rows":[Observation...],"seed":?}`；新档优先占用一张**未接牌**的位（优先替换分歧分最低的分歧牌，旧牌置 `void` 并保留审计）；所有位均已领走时生成 `slots_full_claimed` 顺延档 |
| 并发领牌 | `POST /api/metering-cards/{card_id}/claim` | 可选 body `{"shift":...}` 与 `Idempotency-Key` 头；行锁 + 条件更新，`(batch_id,position)`、`(batch_id,sample_id)` 的部分唯一索引（仅有效牌）保证版和位置不重复占用；同一领取人/同一幂等键重试沿用原牌 |
| 录实耗 | `PUT /api/metering-cards/{card_id}/measurement` | body `{"actual_strip_ml":0–650,"note":?}`；须先 `claimed`；已录入且数值不同返回 `409 card_measured`，相同值重放幂等 |
| 封批交训 | `POST /api/metering-batches/{id}/seal` | 门槛：每张 `selection=lottery` 的有效牌均为 `measured` 且有实耗，否则 `409 seal_gate_unmet` 并在 `details.missing_lottery_cards` 列出缺牌。通过后把本批所有已测牌实耗回写源批次行（到档新版追加为新行），生成 `metering-<batch_code>` 观测批次（含 SHA-256）并以批参数提交一个 `/api/runs` 补训运行、唤醒 worker；重复封批幂等复用同一运行 |
| 按批回读 | `GET /api/metering-batches/{id}/training` | 逐张已测牌给出 `card_id/position/sample_id/tier_key/selection/actual_strip_ml`、`entered_training`、`value_matches`，以及补训数据集 SHA-256、运行 ID 与状态/指标——即“入训实耗凭哪张牌” |
| 牌详情/批内牌 | `GET /api/metering-cards/{id}`、`GET /api/metering-batches/{id}/cards` | 牌状态机 `offered → claimed → measured`，被新档替换的未接牌为 `void` |
| 顺延档 | `GET /api/metering-deferred-tiers?status=pending|allocated` | 下个班优先补测队列 |

同义前缀与动作别名同时挂载：批次 `/api/measurement-batches`、`/api/precision-metering-batches`；牌 `/api/measurement-cards`、`/api/measure-cards`；顺延 `/api/deferred-residue-tiers`。动作别名包括 `.../seal` 的 `close|finalize|complete`、`.../arrivals` 的 `tiers|candidates`、回读 `.../training-readback|lineage`、交训 `.../train|retrain|submit-training`，领牌 `.../accept|take`，录实耗 `POST .../measure|record-actual`。`GET /api/workflow` 的 `metering` 键给出完整规则、schema 与端点清单。

样例（登录后）：

```bash
TOKEN=$(curl -s http://127.0.0.1:18283/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-screenprint-2026!"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 1) 用演示批次开一个 10 位的精量批（4 个残墨档各留 1 个抽签位，余 6 位按分歧选版）
BID=$(curl -s http://127.0.0.1:18283/api/metering-batches -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"dataset_id":'"$(curl -s http://127.0.0.1:18283/api/screen-reclaim-samples -H "Authorization: Bearer $TOKEN" \
        | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')"',"capacity":10,"seed":42,"members":12}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

# 2) 并发领牌（每张牌一次），再逐张录入实耗
curl -s -X POST "http://127.0.0.1:18283/api/metering-cards/<card_id>/claim" \
  -H "Authorization: Bearer $TOKEN" -H 'Idempotency-Key: claim-<card_id>'
curl -s -X PUT "http://127.0.0.1:18283/api/metering-cards/<card_id>/measurement" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"actual_strip_ml":186.4}'

# 3) 各档抽签牌都有实耗后封批，自动交补训；按批回读牌级血缘
curl -s -X POST "http://127.0.0.1:18283/api/metering-batches/$BID/seal" -H "Authorization: Bearer $TOKEN"
curl -s "http://127.0.0.1:18283/api/metering-batches/$BID/training" -H "Authorization: Bearer $TOKEN"
```

领域规则的纯函数测试见 `backend/tests/test_metering_planner.py`（`pytest`）。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `mesh_area_cm2` | 50–9000 |
| `residue_pct` | 0–100 |
| `dry_minutes` | 0–180 |
| `strip_ml` | 0–650 |
| `observed` | 0–1 |

调优字段为 `members`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛、样本，以及精量位选版规则 `metering.py`（残墨分档、抽签、袋装分歧、位分配与顺延优先级）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询；`routes/metering.py` + `services/metering.py` + `models/metering.py` 实现量液牌工作流，迁移 `migrations/003_metering.sql` 建批/牌/顺延档表与并发唯一索引。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
