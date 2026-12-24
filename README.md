# tradedag-eltdx（2.0.0 行情与选股来源插件）

`eltdx` 是 [TradeDAG](https://github.com/yubanmeiqin9048/TradeDAG) 的独立行情与选股来源插件。它提供沪深普通 A 股实时报价、五档盘口、开收盘最终竞价、辅助事实（名称、分类、停牌状态、股本、上市日期、所属行业）、历史 K 线、全市场广度（当日实时截面与已收盘日线历史）及候选股票名单，并支持沪深指数参考证券（沪市 `000xxx`/`880xxx`、深市 `399xxx`）的实时报价、基础事实与历史 K 线读取。需要 Python 3.14+ 以及支持通用插件框架 v2、`app.plugin_api.market` v4 和 `app.plugin_api.sources` v1 的 TradeDAG 工作台。

插件身份、版本号、框架主版本、Python 版本要求、依赖、入口点与能力统一由根目录 `pyproject.toml`（`[project]`、`[project.entry-points."tradedag.plugins"]` 与 `[tool.tradedag]`）静态声明（`plugin_id = "eltdx"`、`market = 4`、`sources = 1`）。

## 安装与更新

1. 本仓库是标准 Python 插件包（发行版名 `tradedag-eltdx`），可在工作台 **设置 → 插件管理 → 安装插件** 中通过 Git 仓库、ZIP 安装包或本地目录安装与升级；也可在工作台虚拟环境中直接安装（开发调试使用 `-e` 可编辑链接）：

   ```powershell
   .\.venv\Scripts\python.exe -m pip install -e plugins\eltdx
   .\.venv\Scripts\python.exe -m app.plugin_api check plugins\eltdx
   ```

   ```bash
   ./.venv/bin/python -m pip install -e plugins/eltdx
   ./.venv/bin/python -m app.plugin_api check plugins/eltdx
   ```

2. 更新时可在保留原有配置与能力选用的前提下升级同 ID 插件；宿主先启动并验证新实例，切换后等待旧轮次和在途请求结束，再关闭旧实例的底层客户端。离线检查不会调用 `start()`，也不会导入 `eltdx` 或建立网络连接。

## 配置与启用

1. 在工作台的插件设置中按需为"行情来源"和"选股来源"选用 `eltdx`，填写配置并保存。
   - **行情地址（`endpoint`）** 可选，格式为 `主机:端口`。报价和全市场证券目录使用此地址，留空时使用 SDK 默认行情主机。板块查询使用 SDK 的独立板块协议和默认主机。无需凭据。
   - **选股板块代码（`board_codes`）** 可选。填写通达信六位板块代码，例如 `880472,880515`。每个代码在来源节点中对应一条「通达信板块」策略。留空时只提供全市场策略。
2. 同时启用"行情来源"与"选股来源"时，两项能力共用同一插件实例、配置与请求槽；修改配置、更新版本或切换选用后，新实例按新配置整体生效，旧实例随后排空并释放。
3. 在工作流的来源节点选择「全市场（沪深普通 A 股）」或已配置的「通达信板块」策略。每条策略由工作台首次读到完整名单后形成当日快照，供后续轮次复用。

## 协议与口径说明

- 龙虎榜使用 `CWServ.tdxsj_lhbd_lhbzl` 的指定日模式，核对返回日期，过滤北交所和可转债，按证券去重。两市均有有效记录才按完整名单处理，这是近期数据的工程判断，不是上游完整性保证；空榜和单市场榜单不判定为未上榜。
- 全市场广度实时截面（`market_breadth`）通过 `helpers.market_stat()`（`sh880005`/`sh880001`/`sh880006`）读取上涨、下跌、平盘、涨停、跌停家数与全市场成交额（单位元），再结合当日 `f10.limit_up_down_list` 明细计算炸板家数与最高连板数（优先取服务端 `highest_board_level`，缺省时回退涨停行 `board_level` 最大值）。采集时点 `Stamp.received_at` 在两次上游请求均完成后记录，避免首段耗时立即耗尽宿主缓存新鲜度。明细尚未就绪、日期不符、含未识别状态或单个连板单元格无效时保留已核实统计字段与炸板家数，对缺失或失败字段记录字段级 `Problem`，绝不补零；上涨占比 `up / (up + down + flat)` 与封板率 `limit_up / (limit_up + broken)` 使用 `0..1` 比例口径，分母为零或依赖缺失/失败时返回 `None` 并附原因。主统计读取失败、回包无效、超时或协作停止时整体拒绝。
- 全市场广度历史日线（`market_breadth_history`）调用 `f10.limit_up_down_list(..., include_summary=True)`，按 `market_overview`（`N002`–`N007`，成交额单位元）与逐股明细汇总已收盘交易日（对请求 `days` 去重，包含北京时间 15:00 当刻且不晚于 `as_of` 与当前时刻）并按交易日升序对齐。单日部分字段或单个连板单元格缺失/无效时保留其余已核实字段与字段级 `Problem`；完全缺席日期不补零，闭市请求窗口无任何有效记录、返回重复交易日、回包无效或传输失败时按 `read_failed` 拒绝，空闭市窗口仍核验协作停止信号与截止时点。全部广度读取均复用单客户端请求槽、绝对截止时点与协作停止信号。
- `eltdx` 3.4.2 广度接口的上游限制：
  - `helpers.market_stat()` 依赖 `sh880005`/`sh880001`/`sh880006` 伪指数的批量 `0x053e` 位置映射，上游缺行时存在补零风险，插件无法从返回值区分真实零值与缺行补零。
  - `f10.limit_up_down_list()` 走独立 HTTP `7615` 网关（非实时行情通道），拥有独立的客户端超时（默认 `8.0s`）；`F10Client._post` 会将 `TimeoutError` 封装为 `TransportError("TQLEX request timed out...")` 而非 `ResponseTimeoutError`，插件据此识别超时并直接以 `timeout` 拒绝而不重试。此外，Python `eltdx` 3.4.2 的 `LimitBoardLadder` 不暴露 `summary_ok` 字段，仅能依据 `ok`、`market_overview` 与逐行记录校验有效性。
  - 实时截面中 `limit_up_count` 来自 `helpers.market_stat()`，`broken_limit_count` 来自 `f10.limit_up_down_list()`，两者源自不同接口与时刻，盘中可能出现口径差异；`highest_board` 优先采用服务端 `zglb`（`highest_board_level`），仅在该字段缺失时回退为涨停行 `board_level` 最大值。

- 逐日涨停事件优先采信明确命中的封板与炸板记录。通过 `closing_limits` 和 `LimitBasis` 扩展，名单缺席可按证券补算已收盘状态，要求连续两个交易日的有效不复权日线、上市日期和权益变动记录。按除权除息修正参考价，再与当日报价共用涨跌停价计算规则。推算依据随 `stamp.limit_basis` 返回，开板次数和封单金额仍取原始记录。
- 上市前五个交易日、日线断档、上市日期缺失、价格越界或规则无法确定时，补算保持未知。主板在 2026-07-06 前缺少历史风险警示身份，创业板在 2020-08-24 前缺少适用规则，这些日期仅采信原始事件。[上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)
- 行业使用当前 `hy_name`，资金流仅采用当日记录。公式的开盘竞价要求当日 09:25 最终撮合记录与开盘价一致。
- 五档保留档次和真实零股。深度数据仅提供无日期的日内变动时刻，盘口时间与序号留空，`book_stamp.identity_problem` 说明原因。宿主据连续五档价量识别重复采集。
- 最终竞价从 `trades.today` 当日成交明细核实 09:25 的开盘撮合和 15:00 的正式成交。仅接受对应分钟唯一的正式记录，忽略试撮快照；由于 `0x0fc5` 报文不含交易日期，核验当日归属时优先读取当前连接缓存的服务器握手或心跳日期（跨日长连接未断线时补发一次心跳刷新），并拒收明显晚于当前时刻的前日残留明细。成交手数乘以 100，保留零量，价量缺失或记录无法核实时返回缺失原因。

- 所有证券价格以元为单位、数量以股为单位（手数乘以 100）；价格为零按缺失（`None`）处理，不补零。
- 行情辅助事实通过 `SecurityFacts.security.name` 返回当日目录名称，批量读取仍按 `name` 字段请求。未读取或未查到名称时返回 `None`，不沿用请求中的旧名称。全市场和板块名单直接在 `SourceObservation.members` 的每个 `Security.name` 中提供名称，空白名称记为 `None`。证券始终按市场和代码区分。
- 批量快照和财务数据每批最多读取 80 只证券，单只证券缺失逐项返回 `Problem("missing_input")`，公共传输故障整体拒绝。
- 历史 K 线按每页最多 800 根分页读取，缺失根数抛出 `history_short`；进行中 K 线保留首页采集时点。
- 涨跌停价按证券目录与昨收参考价推算（创业板/科创板 20%，主板 10%，新股 N/C、未股改 S、含"退"或名称未知不推算）。
- 沪深主要指数与板块指数（沪市 `000xxx`/`880xxx`、深市 `399xxx`）作为行情参考证券支持单只与批量实时报价、基础事实及历史 K 线读取；指数报价跳过五档盘口与涨跌停价推算，不纳入全市场或板块选股候选名单。
- 交易日历（`trading_day`、`held_days`）与五秒缓存新鲜度由宿主统一承担，不由本插件提供。
- 全市场读取沪深两市代码表并按普通 A 股分类过滤。板块读取通达信成分名单，再按宿主的沪深普通 A 股范围过滤。两种读取均核对分页总数，读取失败时交给工作台重试。板块接口返回零条原始记录时按失败处理，因为该响应也用于未知板块。
- `eltdx` 第三方许可证保留在本仓库 `third_party/eltdx-3.4.2-LICENSE.txt`，仅限非商业学习与研究用途。

## 开发检查

先初始化工作台开发环境并安装插件依赖。将插件放入 `<工作台>/plugins/eltdx/` 后，在插件目录用工作台虚拟环境运行：

```powershell
..\..\.venv\Scripts\python.exe -m pytest -q
..\..\.venv\Scripts\ruff.exe check .
..\..\.venv\Scripts\ruff.exe format --check .
..\..\.venv\Scripts\ty.exe check --python ..\..\.venv\Scripts\python.exe
```

```bash
../../.venv/bin/python -m pytest -q
../../.venv/bin/ruff check .
../../.venv/bin/ruff format --check .
../../.venv/bin/ty check --python ../../.venv/bin/python
```

在工作台根目录运行离线契约检查：

```powershell
.\.venv\Scripts\python.exe -m app.plugin_api check plugins\eltdx
```

```bash
./.venv/bin/python -m app.plugin_api check plugins/eltdx
```
