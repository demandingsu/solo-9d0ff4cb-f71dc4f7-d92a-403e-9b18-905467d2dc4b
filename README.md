# 族谱入嗣与支祖推溯 API

族谱补改入嗣记载时，编修要找出哪些人的谱页得改挂到别支。本服务用
FastAPI + SQLite 实现入嗣记载的**录入、更正、撤销**以及**生父确认**，并在每次
成功写入后报告**支祖有变的人、变更前后的支祖、同一变化连续发生的年份段**。

## 核心规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 半开区间：起年算在内，止年不算 | 所有时段统一 `[start_year, end_year)`；Pydantic 校验 `start < end`（`app/schemas.py`），边界语义在 `app/lineage.py:father_at` 集中实现 |
| 同一人的入嗣时段不能重叠 | 写入前对该人全部既有时段做半开区间重叠判定（端点相接允许），冲突返回 409（`repository._check_no_overlap`） |
| 入嗣期间沿嗣父走，其余年份沿已确认生父 | `lineage.father_at`：命中入嗣时段取嗣父，否则取 `birth_father` 表确认的生父，都没有则无父 |
| 逐代上溯的最后一人即当年支祖 | `lineage.root_map` / `trace`：函数式父系图路径记忆化上溯，链尾无父者以本人为支祖，O(V+E) |
| 不逐年扫描 | 只在入嗣边界年（各 `start/end`）切段，N 条记载至多 `2N+1` 段，每段取段首代表年算一次；`segment_boundaries` 与年份跨度无关 |
| 每次写入后报告支祖变化与连续年份段 | 写入前后各取一个 `Snapshot`，按段比对支祖；`merge_changes` 把同人同变化的相邻段合并，响应 `changed_persons[].year_ranges` |
| 任一年形成父系环，整次退回，原记载和确认照旧 | 每个写事务提交前 `has_cycle` 按全部区间段复查；失败抛 409，`BEGIN IMMEDIATE` 事务回滚 |
| 新增生父确认按同规则校验 | 生父确认走同一个 `_validate_father_targets + _ensure_acyclic`；重复确认同一生父幂等，确认他人为更正 |
| 两类提交并发时也一样 | 进程内 `threading.RLock` + 跨进程 `fcntl.flock` + `BEGIN IMMEDIATE`，"校验→写入→成环复查"全程持锁；SQLite WAL |
| Docker Compose 启动、/docs 演示 | `docker compose up --build` 后访问 `http://localhost:8000/docs` |

## 目录结构

```
app/
  database.py    SQLite 连接、建表、写锁（RLock + flock）、WAL 事务
  schemas.py     Pydantic 请求/响应模型与半开区间校验
  lineage.py     纯函数核心：区间重叠、切段、支祖上溯、成环检测、快照比对合并
  repository.py  业务规则：重叠/性别/自身校验、成环复查、写入前后快照 diff
  main.py        FastAPI 路由与 404/409 错误映射
tests/
  test_lineage.py 纯逻辑单测（区间、切段、支祖、成环、合并，15 个）
  test_api.py    API 端到端与并发测试（19 个）
  smoke_http.py  对真实 uvicorn 进程的 HTTP 冒烟脚本
Dockerfile / docker-compose.yml / requirements.txt
```

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs （Swagger UI，可直接 Try it out）
# 数据持久化在命名卷 genealogy-data -> /data/genealogy.db
```

### 本地直接运行（无 Docker 环境）

```bash
pip install -r requirements.txt
export GENEALOGY_DB=./data/genealogy.db   # 默认 /data/genealogy.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/persons` | 建人物（name, gender=M/F；嗣父/生父均须男性） |
| GET | `/persons` | 人物列表 |
| POST | `/adoptions` | 补记入嗣记载（半开时段；重叠/成环返回 409 并回滚） |
| GET | `/adoptions` | 全部入嗣记载 |
| PATCH | `/adoptions/{id}` | 更正嗣父/起止年/备注，任一字段缺省沿用原值 |
| DELETE | `/adoptions/{id}` | 撤销入嗣记载，报告由此恢复的支祖变化 |
| POST | `/birth-fathers` | 新增/更正已确认生父（同值幂等；成环 409 回滚） |
| GET | `/birth-fathers` | 当前生父确认列表 |
| DELETE | `/birth-fathers/{person_id}` | 撤销生父确认 |
| GET | `/trace?person_id=&year=` | 单人某年支祖上溯，返回支祖、上溯链、是否成环 |
| GET | `/docs` `/health` `/openapi.json` | 文档与健康检查 |

### 写入响应要点（`MutationResult`）

- `action`：`adoption_create / adoption_update / adoption_revoke /
  birth_father_confirm / birth_father_revoke`；
- `affected_span`：本次比对覆盖的 `[起, 止)`，恒为全时间轴 `[null, null]`
  （`null` 端点表示向过去/未来无限；切段数只取决于入嗣边界数，与年份跨度无关）；
- `adoption` / `birth_father`：本次涉及的记载行；
- `changed_persons[]`：支祖发生变化的人，每项含
  `old_branch_ancestor_id`、`new_branch_ancestor_id` 与
  `year_ranges`（同一变化连续发生的半开年份段，相邻段已合并，有缺口则分列；
  无入嗣边界的尾段端点用 `null` 表示无限）。

## 算法说明

1. **切段而非逐年**：入嗣只在边界年改变父指针。收集写入前后两个快照的全部
   `start_year/end_year`（并裁剪到比对范围），相邻边界间父系图恒定，每段只算一次；
2. **支祖上溯**：对段首代表年跑一次路径记忆化遍历，三色状态区分"未访问/在栈上/
   已结算"，既能处理共享后代，也能准确标记环上节点与所有入环者；
3. **成环复查**：每个写事务在写入后、提交前对所有区间段重跑 `has_cycle`，
   任一段有环即抛错回滚——因此"只在入嗣那几年成环"的条件环同样被拦截；
4. **变化合并**：两个快照逐段比对支祖，先产出原始变化段，再把同一人、同一新旧
   支祖且相邻的段合并为连续区间；端点相接（如 `[100,110)` 与 `[110,130)`）合并，
   中间有缺口则保留为多段。

## 实测结果

环境：Python 3.11.2、FastAPI 0.165.0、Pydantic 2.14.4、SQLite（WAL）。

- `pytest tests/`：**34 passed**（纯逻辑 15 + API/并发 19）；
- 真实 uvicorn 进程 HTTP 冒烟（`tests/smoke_http.py`，全新库）：
  - 两支结构下补记入嗣 → 本人及未入嗣的儿子在 `[100,110)` 内支祖由 A 支改挂 C 支，
    半开边界 100 算入、110 不算；
  - 重叠时段 409、端点相接 201；更正扩段后新增 `[95,100)` 变化段；
  - 条件成环（嗣父关系仅在入嗣年内成环）409，入嗣表行数不变；
  - 撤销后 `/trace` 支祖恢复；`/docs` 200，`/openapi.json` 含全部 8 条业务路由；
- 并发实测：
  - 同进程 6 线程抢同一入嗣时段 → 恰好 1 成功、5 个 409；
  - **8 个独立解释器进程**打同一 SQLite 文件 → 恰好 1 成功、7 个 409，库内仅 1 行；
  - 入嗣/生父确认两类提交的跨进程成环竞速，**连续 12 轮**每轮都是一成一败，
    环从未落地；混合并发 20 次写入无 500、时段互不重叠。

> 注：本沙箱未安装 Docker，`docker compose` 未在本机实跑；compose YAML 已做
> 静态校验（服务、端口映射、命名卷字段齐全），依赖版本与实测环境一致。

## 余项 / 设计取舍

- 支祖定义为父系上溯链的最后一人；无任何父系记载的人以**本人**为支祖，因此撤销
  生父确认后，当事人会从"其父之支"回到以自己为支祖。
- 入嗣记载不支持软删除/历史留痕接口，撤销即物理删除（需求未要求审计留痕）；
  每次写入返回的变化报告可作为编修核对依据。
- 年份以整数公历纪年表示；比对覆盖全时间轴，没有入嗣边界的无限尾段在响应中以
  `null` 端点表示，接口传入任意整数年均可正确推溯。
- 鉴权/多租户未在需求范围内，当前为单库单谱部署；多 worker 部署依赖
  `fcntl.flock`，数据卷需为支持 POSIX 锁的文件系统。
