# 岩芯取样与箱位管理 API

按旧箱标签开岩芯取样单的后端服务：FastAPI 提供接口，SQLite（WAL 模式）
保存箱位与耗用记录。箱内位置统一使用**整数厘米的半开区间 `[start, end)`**。

## 一、领域模型与坐标约定

每一段完整在位的岩芯（`segments` 表）同时携带两套坐标，二者由朝向决定映射关系：

| 字段 | 含义 |
| --- | --- |
| `old_box_no / old_start_cm / old_end_cm` | 旧箱标签与旧箱坐标，**永久不变**，代表实物在原始标签上的顺序 |
| `box_no / cur_start_cm / cur_end_cm` | 当前所在现箱与箱内坐标 |
| `orientation` | `forward`（与旧箱同向）/ `reverse`（调头） |

- 同向映射：旧坐标 `x` → 现坐标 `x - old_start + cur_start`；
- 调头映射（镜像）：旧区间 `[a,b)` → 现区间
  `[cur_end-(b-old_start), cur_end-(a-old_start))`；
- **每次换箱若选择调头，朝向都翻转一次**（调头两次恢复同向）；不调头则沿用原朝向；
- 半开区间首尾相接（如 `[0,20)` 与 `[20,40)`）不算重叠。

表结构：

- `boxes`：现箱台账（箱号唯一，箱首即一个新箱的 `[0, length)`）；
- `segments`：完整在位段。换箱搬走时源段删除、插入新箱首段与 0~2 个原箱余段；
  耗用确认时同样删除被切段、插入余段，**余段现箱坐标保持不变**；
- `consumptions`：耗用流水，记录每一项的切取箱号、坐标、朝向与单号；
- `orders`：取样单台账，`order_no` 为主键，确认成功与整单退回均**恰好留一条**
  （退单含 `item_count` 项数与 `reason` 原因）；同号重提/并发的其他提交报 409；

## 二、业务规则

1. **登记整箱**（`POST /boxes/register`）：一整根按旧标签原样入库，
   现坐标 `[0, length)`，朝向前向。箱号 / 旧标签冲突返回 409。
2. **换箱搬段**（`POST /moves`）：只能搬走源箱中**同一完整在位段内**的连续区间
   （跨段或压住已耗用缺口返回 400）；搬到新编号箱首，可调头；
   原箱余段位置照旧（现坐标不变）。
3. **按旧箱查询**（`GET /query`）：按旧箱号 + 区间，依旧箱原顺序返回
   现箱号、现坐标、相对朝向；已耗用区段以 `kind=consumed` 标出并带单号。
4. **整单确认**（`POST /orders/confirm`）：
   - 任一项无法从**同一现箱的同一完整段连续切取**（跨箱、跨段、已耗用）→ 整单退回；
   - 任意两项所指实物有重叠 → 整单退回；
   - 单笔与批量共用 `services.submit_order` 唯一入口：办理前先开本单保存点；
     业务退单时**回滚本单全部箱位/耗用写入**，随后在**同一个 `BEGIN IMMEDIATE`
     写事务内**向 `orders` 插入一条 `rejected`（单号、`item_count` 项数、`reason`
     原因）并随事务提交，再按既有格式回报 `400 {order_no,status:"rejected",
     reason,conflict_item}`；
   - 成功则按项返回切取箱号、坐标、朝向，并写入耗用流水、拆分余段，
     `orders` 留一条 `confirmed`；
   - **单号唯一性**：`orders.order_no` 为主键，写事务经 `BEGIN IMMEDIATE` 串行化。
     同号重提或并发办理时，台账中已存在该单号的任一终局记录（confirmed/rejected），
     后来者一律收到 `409 {"detail": "取样单号 … 已办理（台账状态：…），单号冲突…"}`；
     台账对每个单号**恰好一条**确认或退单。
5. **同时提交**（`POST /batch`）：一个外层写事务内逐笔开 `SAVEPOINT`，
   成功笔依次 `RELEASE` 生效；某笔失败则回滚该笔保存点、停止后续执行，
   已成功笔保留——库内最终状态与把同样操作按顺序逐笔调用单端点**完全一致**。
   - 批内取样单按**前序操作全部办完后的箱位与耗用状态**判断本单
     （同一连接、同一事务，前序笔的拆分/耗用对后续笔立即可见）；
   - 批内某张取样单业务退单时：只保留它之前已办成的箱位变更与耗用，
     退单本身的写入回滚，退单台账（单号/项数/原因）随外层事务提交，
     该笔在 `results` 中以 `ok=false`、`error=原因` 回报，并附带
     `order_no/item_count/reason/conflict_item` 结构化字段，`failed_at` 指向该笔，
     其后操作不再执行；
   - 批内同号重号或与外部并发同号碰撞时，冲突笔按失败处理（`ok=false`，
     `error` 含“单号冲突”），同样停止后续，台账仍只有一条终局记录。
6. **台账查询**（`GET /orders`）：列出 `orders` 台账全部记录
   （`order_no/status/item_count/reason/created_at`），便于核对
   “每单号恰一条确认或退单”。

## 三、并发与事务

- SQLite 开启 **WAL**，读不阻塞写、写不阻塞读；
- 所有写操作使用 `BEGIN IMMEDIATE` 立即取得保留锁，配合 `busy_timeout=10s`，
  写事务整体串行：并发取样同一实物时恰好一单成功，其余确定性退回，
  不会出现双重耗用或段表损坏；
- **同一单号**的并发办理同样被写锁串行化：首个办理者在同一事务内落定
  confirmed 或 rejected 台账（退单也在事务内登记，无“先回报后退台账”窗口），
  其余同号请求在台账检查处得到 409 单号冲突；`orders.order_no` 主键是最后兜底；
- 每请求独立连接（FastAPI 依赖注入），请求结束关闭；
- 批处理的外层事务保证整批按顺序排队取锁，批内无交错。

## 四、运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 演示
```

SQLite 数据文件位于容器内 `/data/core.db`，由命名卷 `core-data` 持久化。

### 本地直接运行（无 Docker 环境时）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 默认数据文件 data/core.db，可用环境变量 CORE_DB_PATH 覆盖
```

### 自测

```bash
pip install -r requirements.txt pytest httpx
pytest            # 功能 15 项 + 并发 3 项 + 退单登记回归 7 项，共 25 项；
                  # 并发用例会真实拉起 uvicorn
```

退单登记修复另有一个**对在跑服务**的端到端脚本（先按上面的 Docker Compose
或本地 uvicorn 启动服务）：

```bash
python scripts/selftest_rejection.py http://localhost:8000 --rounds 12
# 覆盖：/docs 可达、批量退单留痕与前序保留/后续停止、同号重提 409、
# 单笔退单旧回包格式、8 并发同号、多轮“批量退单 vs 单笔确认”同号碰撞；
# 全部断言通过时退出码为 0。
```

## 五、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/boxes/register` | 登记整箱岩芯 |
| POST | `/moves` | 完整段换箱（可调头），原箱余段位置照旧 |
| GET  | `/query?old_box_no=&start_cm=&end_cm=` | 旧箱区间查询，标注耗用 |
| POST | `/orders/confirm` | 整单确认 / 整单退回（退单同事务登记台账） |
| GET  | `/orders` | 取样单台账：每单号一条 confirmed/rejected，含项数与原因 |
| POST | `/batch` | 多笔操作逐笔办理（含换箱与确认同时提交） |
| GET  | `/boxes` | 箱位台账浏览 |
| GET  | `/healthz` | 健康检查 |

错误码：400 业务规则不满足（取样单退回为结构化 body，含 `order_no`、
`status="rejected"`、`reason` 与 `conflict_item`，格式与修复前完全一致）、
404 源箱不存在、409 编号冲突（箱号/旧标签冲突，**以及取样单号重复办理**：
同号重提或并发的其他提交均报“单号冲突”）、422 入参校验失败
（非整数厘米、反向区间等）。

## 六、实测结果摘要

测试环境：Python 3.11.2（venv）+ FastAPI 0.165.0 + Pydantic 2.14.4 +
SQLite（系统库，WAL）+ pytest 9.2.0 / httpx 0.29。

### 6.1 本次退单登记修复（2026-12-03）

**修复前缺陷复现（用 git HEAD 基线代码在临时目录独立运行）**：

- 批量中一笔跨箱取样单 `BUG1` 被退回（`failed_at=1`，结果 `ok=false`），
  但 `orders` 台账查询结果为 `[]`——批量路径从不写退单台账；
  随后用同一单号 `BUG1` 走 `POST /orders/confirm`（合法载荷）→ **HTTP 200
  确认成功**，台账最终只有 `('BUG1','confirmed')`，即任务描述的
  “批量里被退回、原单号却还能拿去确认”；
- 同号并发碰撞桩（12 轮“批量退单 vs 单笔合法确认”，Barrier 同时放行）：
  **4 轮出现同一单号一笔批量退单 + 另一笔单笔确认成功的双终局**
  （其余 8 轮单笔先拿锁、批量撞旧的“已存在”检查），证明竞态真实且不确定。

**修复后实测**：

- `pytest` 全量 **25 项通过**：原功能 15 项 + 原并发 3 项全部保持通过，
  新增 `tests/test_rejection_registry.py` 7 项（批量退单留痕并锁号、
  单笔退单旧回包格式与留痕、批内按前序状态判断、批内同号冲突、
  8 并发同合法载荷、8 并发同必退载荷、批量 vs 单笔同号碰撞）；
- 对以 Dockerfile 同款命令启动的在跑服务执行
  `scripts/selftest_rejection.py`：**70 项断言全部通过，退出码 0**。
  关键结果：批量退单笔回报含 `order_no/item_count=2/reason/conflict_item=2`；
  `GET /orders` 恰一条 `rejected` 台账；前序换箱保留（B1 余段
  `[(0,30),(70,100)]`、B2 持有 `[0,40)`）、后续登记笔未执行；
  退单后同号单笔与批量重提均 409/冲突且台账不新增；
  8 并发同号合法载荷状态码恰为 `1×200 + 7×409`、实物仅耗用一次；
- 同号碰撞加强压测：与基线同一碰撞桩连跑 3 组各 20 轮（共 **60 轮**），
  两种锁序都被覆盖——批量先登记退单 30 轮（退单含项数/原因，并发单笔
  全部 409）、单笔先确认 30 轮（单笔 200、批量报“单号冲突”），
  **违规 0 次**，每单号台账恰一条终局；
- 直接查 SQLite 台账（演示库）：75 条记录（43 confirmed / 32 rejected），
  同号分组重复为 0，所有 rejected 行 `item_count≥1` 且 `reason` 非空；
  服务全程日志无 5xx / Traceback；`GET /docs` 返回 200 的 Swagger UI 页面
  （CDN 资源可达），`/openapi.json` 含 `/orders` 等全部路径与新字段。

### 6.2 既有领域行为（基线 18 项 + 新增回归，均持续通过）

- **调头**：一次调头后镜像坐标正确（旧 `[40,50)` → 现 `[0,10)`）；
  调头段中间耗用后余段朝向保持 reverse、坐标严丝合缝；二次调头恢复 forward；
- **跨箱退单**：制造跨箱区间后确认返回 400 且指明冲突项，
  同单中本可切取的第一项也未耗用，`segments/consumptions` 与办理前一致；
- **重叠退单**：重叠区间 400 退回，半开相接区间正常成功；
- **并发**：10 单并行抢同一实物恰 1 单成功；20 单同样恰 1 单成功、
  总实物长度守恒 100cm；换箱与取样并行后箱内坐标无重叠、旧坐标拼接无缝；
  两个批处理并行抢重叠区间恰一个成功；
- **批处理**：登记+调头换箱+确认混合提交全部生效；中途失败时前序笔保留、
  失败笔之后不执行，与逐笔办理结果一致。

## 七、余项与边界说明

1. **Docker Compose 未能在本沙箱实际启动**：环境内没有 `docker`/
   `docker compose`/容器守护进程，无 root/sudo，且内核禁止非特权用户
   命名空间（`unshare -Ur` 返回 Operation not permitted），rootless
   Docker 也无法运行。已完成的核对：`docker-compose.yml` 通过 YAML 解析且
   服务名/端口/环境变量/卷与 `Dockerfile` 的 `CORE_DB_PATH=/data/core.db`、
   `VOLUME /data`、启动 CMD 一致；`Dockerfile` 安装命令与 `requirements.txt`
   锁定版本一致。本次 `/docs` 演示改用**与 Dockerfile 完全相同的启动命令**
   （`uvicorn app.main:app --host 0.0.0.0 --port 8000`）+ 同一组锁定依赖
   在 Python 3.11 虚拟环境中运行，数据库以 `CORE_DB_PATH` 指向临时目录
   （等价于容器内 `/data/core.db` + 命名卷）。在具备 Docker 的机器上执行
   `docker compose up --build` 后访问 http://localhost:8000/docs 即可复现；
2. 未提供鉴权 / 多租户机制，默认作为库管内网服务使用；
3. 未做分页：`/boxes`、`/query`、`/orders` 面向台账规模设计，超大数据量需补分页；
4. 旧箱标签首次登记后即作为该实物的永久标识，不支持“旧标签重复登记”
   （返回 409），避免同一实物出现两套坐标来源；
5. 坐标严格限定非负整数厘米，小数 / 负数 / 反向区间由 Pydantic 在入口拒绝（422）；
6. 本次新增的 `GET /orders` 为只读台账端点；`BatchResultOut` 仅新增
   4 个可选字段（`order_no/item_count/reason/conflict_item`，默认 null），
   未改动任何既有字段与状态码语义；如对接方要求批量结果严格不含新键，
   可忽略这些字段或在序列化层裁剪。
