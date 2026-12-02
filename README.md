# 续绣 API

绣线断了，工人要知道该从哪一针接着绣。本服务用 FastAPI + SQLite 管理绣框的
色段、针位与领针批次，支持断线作废、核针与续绣。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 交互演示领针与断线续绣
```

本地开发（不用 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
# 测试：pip install -r requirements-dev.txt && pytest
```

数据保存在 SQLite（容器内 `/data/embroidery.db`，Compose 卷 `emb-data`），
重启后针位、批次、作废标记与待核范围均不丢失。

## 概念与针号约定

- 每个**绣框**按缝制顺序录入若干**色段**（线色 + 针数），全部针迹编为全局
  针号 `1..N`。
- `confirmed_pos` 为已确认绣好的最后一针，**起绣前为 0**；续绣/领针均从
  `confirmed_pos + 1` 开始。
- 机台领针得到**批次** `[start_stitch, end_stitch]`（含端点），可跨色段，
  响应中附色段分解。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/frames` | 新建绣框，可随附按顺序排列的色段 |
| POST | `/frames/{id}/segments` | 按缝制顺序追加色段 |
| POST | `/frames/{id}/batches` | 机台领针（请求号幂等） |
| POST | `/batches/{id}/complete` | 整批完工回报（只推进一次） |
| POST | `/batches/{id}/break` | 按批号报断线，批次作废并停发 |
| POST | `/batches/{id}/verify` | 工人按故障批号核针 |
| GET | `/frames/{id}` | 针位、色段、状态、待核范围 |
| GET | `/frames/{id}/pending` | 待核范围 |
| GET | `/frames/{id}/batches` | 领针历史 |

## 业务规则

1. **领针**：机台报 `max_stitches`（针数上限）和 `request_id`（请求号）。
   从 `confirmed_pos + 1` 起发放连续针迹，可跨色段，尾批按剩余针数截断。
2. **单批在绣**：同一绣框存在在绣批或待核批时拒发新批（数据库部分唯一
   索引兜底），须等该批完工或核针。
3. **幂等**：同一 `request_id` 重发返回原批（HTTP 200）；请求号被参数不同
   的请求占用返回 409。
4. **完工**：整批完工回报把 `confirmed_pos` 推进到批末针，**只推进一次**；
   重复回报返回 `advanced: false`，针位不变。
5. **断线**：机台按批号报断线，该批即作废（`voided`），绣框停发新批，
   `GET /frames/{id}/pending` 列出待核范围（作废批的针迹区间）。
6. **核针**：工人按故障批号核定最后绣好的一针，可填**本批内针位**
   `[start, end]` 或**领批前已确认针位**（即 `start - 1`，一针未绣好），
   其余取值 422 拒绝。核针后 `confirmed_pos` 更新为核定值，续绣从后一针
   开始。
7. **作废批禁操作**：作废批（含已核针）的完工回报与领针重发一律 409 拒绝，
   重启后依旧；针位与待核范围仍可查询。

## 演示流程（/docs 或 scripts/demo.sh）

```bash
bash scripts/demo.sh
```

1. `POST /frames` 建"牡丹图"：红 1000 → 金 800 → 蓝 500。
2. `POST /frames/1/batches`（`request_id=M01-0001`, `max_stitches=1500`）
   领得第 1–1500 针，跨红/金两色段；重发同号返回原批。
3. `POST /batches/1/complete` 完工，针位推进到 1500（重复回报不再推进）。
4. 领第二批 1501–2300 后 `POST /batches/2/break` 报断线：批次作废、
   停发新批、待核范围为 1501–2300。
5. 作废批的完工回报、领针重发均被 409 拒绝。
6. `POST /batches/2/verify` 核定最后绣好第 1800 针。
7. 再领针从 1801 开始，完成续绣。

## 自测

```bash
pytest            # 19 个用例：领针/幂等/完工一次/断线/核针/续绣/重启持久化
```
