# 合编族谱核谱 API

多份家谱合并时，同一个人可能被不同来源记了不同的父母。本服务用 FastAPI + SQLite
实现核谱：分开录入生父/生母候选（保留带来源编号的原始记载），求一张**保留来源
记录最多、不成环**的谱，分析并列最优；编辑确认的关系在重算时强制保留，冲突确认
整体退回。

## 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 分开录入生父、生母候选 | `role=father/mother` 两个独立槽位 `(person_id, role)`；性别校验：father 只收 M、mother 只收 F |
| 全谱最多 12 处，每处最多两人 | 槽位（distinct person+role）上限 12、每槽 distinct parent 上限 2，超限写入返回 409（`app/database.py` 常量 + `app/repository.py` 校验） |
| 来源编号保留 | `parent_record` 每行一条来源记载（`source_code`），同来源重复提交幂等 |
| 保留来源记录最多的一张谱 + 列出所用记录 | `GET /reconcile` 返回 `best_tree`（含每条边的 `record_ids/source_codes/score`）与汇总的 `used_record_ids` |
| 每处至多留一人 | 每个槽位在求解器中至多选择一个候选，也可留空（0 分） |
| 整张谱不能成环 | DFS 增量成环检查：加入边 child→parent 前检查 parent 能否沿已选边到达 child（含自身环） |
| 并列最优有分歧时列出可能人选、注明能否留空 | 求解器收集所有达到最优分的解在每个槽位的取值，`tie_slots[].options` 与 `can_leave_empty` |
| 编辑确认已有关系，重算必须保留 | `confirmation` 表 + 求解器把已确认槽位锁定为确认值（无留空项），`confirmed_edges` 单列展示 |
| 新确认与既有确认冲突则退回，原确认和结果照旧 | 确认接口在一个事务内校验"同槽位异值"与"成环"，失败抛 409 并回滚；幂等重复确认返回原值 |
| 并发提交也一样 | 进程内 `threading.RLock` + `fcntl.flock` 文件锁（跨进程/多 worker）+ `BEGIN IMMEDIATE` 事务，"校验→写入"原子化；SQLite WAL |
| Docker Compose 启动、/docs 演示 | `docker compose up --build` 后访问 `http://localhost:8000/docs` |

## 目录结构

```
app/
  database.py    SQLite 连接、建表、写锁（RLock + flock）、12/2 上限常量
  schemas.py     Pydantic 请求/响应模型
  solver.py      纯函数求解器：DFS 回溯 + 后缀上界剪枝 + 增量成环检查 + 并列分析
  repository.py  业务规则：录入校验、确认/回滚、装载槽位并求解
  main.py        FastAPI 路由与错误映射
tests/
  test_solver.py 求解器单测（10 个）
  test_api.py    API 端到端与并发测试（16 个）
  smoke_http.py  对真实 uvicorn 进程的 HTTP 冒烟脚本
Dockerfile / docker-compose.yml / requirements.txt
```

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs  （Swagger UI，可直接 Try it out）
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
| POST | `/persons` | 建人物（name, gender=M/F） |
| GET | `/persons` | 人物列表 |
| POST | `/parent-records` | 录入一条带来源编号的父母记载（person_id, parent_id, role, source_code） |
| GET | `/parent-records` | 全部来源记载 |
| POST | `/confirmations` | 确认某槽位的父/母（必须已有来源记载；冲突/成环返回 409 并回滚） |
| GET | `/confirmations` | 当前确认列表 |
| DELETE | `/confirmations/{person_id}/{role}` | 撤销确认 |
| GET | `/reconcile` | 核谱：最优谱、所用记录、并列分歧、已确认项 |
| GET | `/docs` `/health` `/openapi.json` | 文档与健康检查 |

### `/reconcile` 响应要点

- `best_tree`：一张最优谱，每条边给出槽位、入选 parent、支持它的**全部**
  `record_ids/source_codes`、得分、是否已确认；
- `used_record_ids`：该谱实际保留的全部来源记载 ID；
- `tie_slots`：仅列出并列最优解之间**存在分歧**的槽位，`options` 为可能的
  parent_id，`can_leave_empty=true` 表示存在该槽位留空的最优解；
- `confirmed_edges`：重算时被强制保留的确认项；
- `feasible=false` 仅在已确认边本身成环且无法解除时出现（确认接口已前置拦截，
  正常流程不会发生，求解器层保留该防御分支）。

## 算法说明

槽位按 `(person_id, role)` 固定排序、候选按 `(得分降序, parent_id 升序)` 排序、
留空项置末，DFS 回溯枚举：

1. **后缀上界剪枝**：当前分 + 剩余槽位满分之和 ≤ 已知最优分时剪枝；
2. **增量成环检查**：仅沿当前路径已选边做一次可达性判断；
3. **并列分析**：每遇到一个达到最优分的完整解，记录各槽位取值；
4. 已确认槽位只保留确认值一个选项，保证确认关系必入选。

规模上界 12 槽位 × 每槽 3 选项（2 候选 + 留空），最坏 3^12 ≈ 53 万组合，
剪枝后实测毫秒级；确定性排序保证每次返回同一张代表谱。

## 实测结果

环境：Python 3.11.2、FastAPI 0.165.0、Pydantic 2.14.4、SQLite（WAL）。

- `pytest tests/`：**26 passed**（求解器 10 + API/并发 16），连续重复 5 轮全绿；
- 真实 uvicorn 进程 HTTP 冒烟（`tests/smoke_http.py` 及补充脚本，全新库两轮）：
  - 5 条来源记载 → 核谱总分 3，生父位选双来源候选（记录 1、2），生母位
    1:1 并列、`options=[4,5]`、`can_leave_empty=false`；
  - 确认低分候选后重算，确认边入选、总分降为 2；撤销确认后恢复原最优（总分 2）；
  - 冲突确认返回 409，原确认与核谱结果不变；
  - 同槽位第 3 个候选返回 409；
  - 成环三角（甲→乙→丙→甲）：三角三槽位全部进入 `tie_slots`，
    `options` 各为唯一候选且 `can_leave_empty=true`，全库总分 = 其他槽位分 + 2；
  - 撤销不存在的确认返回 404，非法 role 路径参数返回 422；
  - `GET /docs` 返回 200，`/openapi.json` 包含全部 7 条路由；
- 并发实测（8 线程多连接打同一 SQLite 文件，重复多轮稳定）：
  - 4 槽位各 2 线程竞争确认 → 每槽恰好 1 成功、其余 409，库内确认无重复；
  - 6 线程同槽位并发插入候选 → 恰好 2 条成功、其余 409。

> 注：本沙箱未安装 Docker，`docker compose` 未在本机实跑；Dockerfile 与
> compose 文件已做 YAML/字段静态校验，依赖版本与实测环境一致。

## 余项 / 设计取舍

- 上限 12 处、每处 2 人为硬性业务约束，超限直接 409；如后续放宽，只需改
  `app/database.py` 的两个常量（求解器本身不依赖该上限）。
- 同 `(person, parent, role, source_code)` 的重复提交按幂等处理，不重复计分；
  不同来源支持同一条边时分数累加，这正是"保留来源记录最多"的计数口径。
- 未提供删除/修改来源记载的接口（需求未要求）；撤销确认可用
  `DELETE /confirmations/{person_id}/{role}`。
- 鉴权/多租户未在需求范围内，当前为单库单谱部署；多 worker 部署时文件锁
  （`fcntl.flock`）保证写串行，数据卷需为支持锁的文件系统。
