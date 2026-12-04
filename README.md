# 非遗文化传承保护平台

非遗传承人、保护单位和专家协作管理非遗项目申报、传承人认定、技艺记录、文化活动组织和濒危等级评估，确保每项非遗技艺得到系统性记录与活态传承。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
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
| 非遗项目 | `heritage_item` | 项目档案 | 项目名称、所属类别、申报地区 |
| 传承人名录 | `inheritor` | 传承人 | 姓名、代表技艺、传承谱系 |
| 技艺实录 | `skill_record` | 记录影像 | 关联项目、记录日期、记录形式 |
| 传习所 | `workshop` | 传习场所 | 场所名称、依托单位、学员容量 |
| 授徒记录 | `training` | 授徒台账 | 师傅姓名、徒弟姓名、传授技艺 |
| 展演活动 | `exhibition` | 活动方案 | 活动名称、展演形式、举办时间 |
| 田野调查 | `survey` | 调查报告 | 调查地点、调查对象、发现内容 |
| 濒危评估 | `endangerment` | 评估档案 | 评估项目、濒危等级、评估依据 |
| 专项经费 | `funding` | 经费拨付 | 拨款项目、拨付金额、用途说明 |
| 专家评审 | `audit` | 评审意见 | 评审项目、评审专家、评审结论 |
| 文献档案 | `documentation` | 文献条目 | 文献标题、文献类型、索引编号 |
| 修复保护 | `restoration` | 修复记录 | 修复对象、病害描述、修复方案 |
| 文创开发 | `product_dev` | 产品档案 | 产品名称、融入技艺、设计稿号 |
| 民俗节庆 | `festival` | 节庆安排 | 节庆名称、举办地点、时间安排 |
| 数字档案 | `digital_archive` | 数字化 | 源文件、格式转换、分辨率 |
| 合作交流 | `cooperation` | 合作协议 | 合作方、合作内容、签署日期 |
| 知识产权 | `rights` | 产权登记 | 权利类型、登记号、权利人 |
| 年度报告 | `annual_report` | 年报档案 | 报告年度、完成事项、资金使用 |

## 专项经费金额迁移对账（十进制分协议）

`funding.拨付金额` 的存量有两种旧表示：数据库 JSON 数字（沿用「元」口径，如 `200000`、`12.5`）
和旧表单录入文本（如 `120000元`、`12.5万元`、`￥12,345.67`、`待定`）。新协议把规范金额统一为
**整数分（`amount_fen`，1 元 = 100 分）**，用 `Decimal` 精确换算，不做浮点取整。

核心实现：

| 文件 | 职责 |
| --- | --- |
| `backend/app/amounts.py` | 金额协议解析：JSON 数字 / 表单文本（含万元、千分位、中文大写）/ 新版协议对象；待核分类与旧格式投影 |
| `backend/app/funding_migration.py` | 迁移对账凭单、到账凭证、幂等重放、冲突核查、读取模式回滚、实支台账、年报资金页关联 |
| `backend/app/routers/funding_migration.py` | `/api/funding-migration/*` 与 `/api/annual_report/{id}/fund-page` 接口 |
| `backend/tests/test_amount_migration.py` | 规约不变量与跨版本场景测试（41 条） |
| `frontend/src/components/FundingMigrationPanel.vue` | 专项经费页：迁移、凭单、待核跟进、到账登记、回滚 |
| `frontend/src/components/AnnualFundPanel.vue` | 年度报告页：资金页选择报告并关联对账凭单 |

待核规则（命中即 `待核`，规范分额为空，**绝不把无意义文本解释成 0 元**）：

- 纯数字文本没有单位标记 → `UNIT_UNCLEAR`，由经办人确认单位后落账；
- 换算到元后超过两位小数、不能整除到分 → `TOO_MANY_DECIMALS`；
- 空值、`待定`/`暂估`/`abc` 等无法解析 → `EMPTY_AMOUNT` / `UNPARSEABLE_TEXT`；
- 负数或新版协议对象缺少 `amount_fen` → `NEGATIVE_AMOUNT` / `INVALID_AMOUNT`。

关键接口：

```text
POST /api/funding-migration/run                 # 全量/单笔迁移，幂等可重放（空体=全量）
GET  /api/funding-migration/vouchers            # 对账凭单清单（status/year/project/approval_no）
GET  /api/funding-migration/vouchers/{no}       # 凭单详情：原提交值、规范分额、核查轨迹
POST /api/funding-migration/vouchers/{no}/verify    # 经办人跟进：确认单位或录入规范元值
POST /api/funding-migration/vouchers/{no}/reconcile # 冲突核查（basis=arrival 以到账凭证为准）
POST /api/funding-migration/arrivals            # 登记实际到账凭证（receipt_no 幂等）
GET  /api/funding-migration/expenditure?year=2026   # 实支台账：去重总额 + 待核具体拨款 + 冲突
GET/POST /api/funding-migration/read-mode       # canonical（分协议）/ legacy（旧格式读取）
POST /api/funding-migration/rollback            # 回滚旧读取（只切适配器，保留凭单/到账/核拨）
GET  /api/annual_report/{report_id}/fund-page   # 年报资金页：已关联/候选凭单 + 同规则实支
POST /api/annual_report/{report_id}/vouchers    # 关联凭单（幂等）
DELETE /api/annual_report/{report_id}/vouchers/{voucher_no}
```

工作流与对账不变量：

1. 经办人先在「专项经费」提交旧表单文本或新版分协议表单，并执行「核拨经费」（固化 `核拨号`）；
2. 系统迁移存量生成**金额迁移对账凭单**，凭单单独保存用于年报的规范金额；业务记录的原始
   `拨付金额` 与历史核拨始终可复阅，迁移不覆盖原值；
3. 经办人在「年度报告」资金页选择年报并关联凭单；年报聚合 `/api/business/aggregate/{year}`
   与年报登记备注均按同一分协议规则取数；
4. 实支只计「已核拨（已确认）+ 已核对 + 冲突已核查」的拨款，按 `核拨号/登记编号` 去重：
   兼容期重放同一已核拨号、同一到账凭证重放都只计一次；待核拨款逐条列示（项目、核拨号、
   原录入值、原因），不计入总额；
5. 新旧金额口径冲突时登记实际到账凭证，以到账金额完成核查；
6. 回滚旧读取只切换读取适配器，不删除凭单/到账凭证/年报关联，也不修改或隐去此前核拨。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
