# 海洋牧场监测管理平台

养殖企业登记养殖区、记录水质检测与投喂数据，追踪鱼苗投放到收获的全周期。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/views/SignOffView.vue        收购签认清单/码头凭据工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装（含 signoff.ts）
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/signoff.py   收购签认清单导出/回填/改约/对账接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/signoff.py  签认凭据、幂等回填、改约与对账领域服务
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          SQLite 持久化数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 养殖区登记 | `aquafarm` | 养殖区 | 海域编号、养殖品种、投放密度 |
| 水质检测 | `water_test` | 水质记录 | 监测点位、pH值、溶解氧 |
| 投喂记录 | `feed_log` | 投喂批次 | 饲料类型、投喂量、投喂时间 |
| 鱼苗投放 | `fry_batch` | 鱼苗批次 | 鱼苗品种、投放数量、来源苗场 |
| 收获批次 | `harvest` | 收获批次 | 收获日期、养殖区、出塘规格 |
| 设备维护 | `equip_maint` | 养殖设备 | 设备名称、安装位置、型号 |
| 疫病防治 | `disease_ctrl` | 防治记录 | 养殖区、病症描述、用药名称 |
| 环境观测 | `env_observe` | 环境数据 | 观测日期、气温、海风等级 |
| 人员排班 | `schedule` | 值班记录 | 值班日期、值班人员、负责区域 |
| 销售合同 | `sale_contract` | 销售合同 | 合同编号、收购商、品种 |
| 船只调度 | `ship_schedule` | 作业船只 | 船名、船号、作业类型 |
| 环境评估 | `env_assess` | 评估报告 | 评估日期、评估区域、评估指标 |
| 溯源链 | `trace_link` | 溯源码 | 产品批次、溯源码、养殖区 |
| 巡塘记录 | `patrol` | 巡塘日志 | 巡塘日期、巡塘区域、异常现象 |
| 饲料采购 | `feed_purchase` | 采购记录 | 采购日期、供应商、饲料类型 |
| 质量检测 | `quality` | 质检报告 | 检测日期、检测批次、检测项目 |
| 证照管理 | `certificate` | 资质证照 | 证照名称、发证机关、有效期 |
| 亲本管理 | `parent_fish` | 亲本档案 | 亲本编号、品种、来源 |
| 成本核算 | `cost_calc` | 成本科目 | 科目名称、费用类型、金额 |
| 合规检查 | `audit_check` | 检查记录 | 检查日期、检查部门、检查内容 |

## 收购签认链路（按出塘批次导出码头签收凭据）

收获批次的通用导出只是数据清单；现场签收另走一条“导出凭据 → 码头签纸单 → 回办公室回填 → 合同核销”的链路，
由 `app/services/signoff.py` 与 `app/routers/signoff.py` 实现，前端入口为侧边栏「收购签认」(`/signoff`)。

- **导出签认清单**：按 `harvest_id`（收获批次）或批次编号（如 `H6`）+ `收购商` + `委托重量kg` 生成
  可回填的 CSV 凭据，每行带稳定的**导出行号/行代码**（如 `H6-1`）、收购商、批次、这次委托重量，
  并快照收获原表的**约定规格**。带 `paper_no`（纸单编号，如 `H6`）重复导出或下载副本只取回同一张凭据，
  不新增委托、不释放重量。
  - `GET /api/signoff/export?paper_no=H6&batch=H6&buyer=...&weight=1200`（下载 CSV，`format=json` 返回凭据）
  - `POST /api/signoff/sheets`、`POST /api/harvest/{harvest_id}/sign-sheet`
  - `GET /api/signoff/sheets`、`GET /api/signoff/sheets/{id}`、`GET /api/signoff/sheets/{id}/export`（副本）
- **回单回填（幂等）**：`POST /api/signoff/backfill`，按 `paper_no` + `lines[{line_no|line_code, actual_weight_kg, signer}]`
  登记实装。同一纸单/同一导出行的重复回填（含响应中断重试、并发重复提交）只产生一次台账签收与合同核销，
  首次签认时间与原表约定规格保持不变；回填自动写入 `contract_signoff` 合同签收台账并更新销售合同
  `已签收重量kg / 核销重量kg / 签收状态`。清单与收购商绑定，其他收购商回填返回 `BUYER_MISMATCH`。
- **改约**：`POST /api/signoff/reassign`，把源行“尚未实装确认”的重量（`委托 − 已实装`）转到另一车/另一收购商的
  新凭据（如 `H6-R1`）。已实际装车的重量锁定、不可回到可用余量；源行委托同步调减，转出的 200kg 由接收车辆
  凭新行签认，两辆车不会各签一次。
- **对账**：`GET /api/signoff/reconcile?batch=H6`（或 `paper_no` / `harvest_id`）返回实际可确认重量、
  已委托/待签认/可用余量、台账明细，以及 `remaining_issues`（每条未决问题带 `负责人/owner`）与 `问题负责人`；
  `GET /api/signoff/batches` 列出全部批次账目，`GET /api/signoff/ledger` 查询合同签收台账。
- **合同正式签收**：回填即同步核销；也可由销售合同按导出行号显式办理：
  `POST /api/sale_contract/{contract_id}/sign-off {"line_codes":["H6-1"]}`，
  或统一动作 `POST /api/sale_contract/{id}/actions {"action":"码头签收核销"}`。

所有写操作在单个 `BEGIN IMMEDIATE` 事务内跨 `sign_sheet / contract_signoff / signoff_issue / harvest /
sale_contract` 原子提交，进程内另有串行锁；改约与回填同时到达时，后到事务只能看到先提交的结果，
账目始终守恒（台账核销合计 ≤ 批次总量，同一幂等键只有一条签收）。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
