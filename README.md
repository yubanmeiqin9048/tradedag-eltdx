# tradedag-eltdx（2.0.0 行情与选股来源插件）

`eltdx` 是 [TradeDAG](https://github.com/yubanmeiqin9048/TradeDAG) 的独立行情与选股来源插件。它提供沪深普通 A 股与二级市场竞价**场内 ETF**（沪市约定前缀末位 `0`、深市 `158`/`159`）的实时报价、五档盘口、开收盘最终竞价、实时 `IOPV`、辅助事实（名称、品种分类、当日回转属性 `t_plus_zero`、停牌与 ST 状态、股本、上市日期、所属行业）、历史 K 线及候选名单，并支持沪深指数参考证券（沪市 `000xxx`/`880xxx`、深市 `399xxx`）的实时报价、基础事实与历史 K 线读取。需要 Python 3.14+ 以及支持通用插件框架 v2、`app.plugin_api.market` v4 和 `app.plugin_api.sources` v1 的 TradeDAG 工作台。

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
   - **行情地址（`endpoint`）** 可选，格式为 `主机:端口`。报价、特殊涨跌停表和全市场证券目录使用此地址，留空时使用 SDK 默认行情主机。板块成分与 MAC 自定义字段报价（`t_plus_zero`、`IOPV`）使用 SDK 的独立 MAC 协议和默认主机。无需凭据。
   - **选股板块代码（`board_codes`）** 可选。填写通达信六位板块代码，例如 `880472,880515`。每个代码在来源节点中对应一条「通达信板块」策略。留空时提供全市场策略。
2. 同时启用"行情来源"与"选股来源"时，两项能力共用同一插件实例、配置与请求槽；修改配置、更新版本或切换选用后，新实例按新配置整体生效，旧实例随后排空并释放。
3. 在工作流的来源节点选择「全市场（沪深普通 A 股）」（`all_a_shares`）、「全市场（沪深场内 ETF）」（`all_etfs`）或已配置的「通达信板块」（`board:<code>`）策略。每条策略由工作台首次读到完整名单后形成当日快照，供后续轮次复用。

## 协议与口径说明

- **标的精度与单位**：所有证券价格以元为单位、数量以股（场内 ETF 为份）为单位（手数乘以 100）；价格为零按缺失（`None`）处理，不补零。普通 A 股最小报价单位为 `0.01` 元，场内 ETF 为 `0.001` 元。读取场内 ETF 实时报价或最终竞价前会按需预加载对应交易所的证券目录精度表并校验每手 `100` 份及小数位数（普通股 `2` 位、场内 ETF `3` 位），确保冷启动下含 `551` 在内的全部号段均按三位小数解码。
- **盘中实时 `IOPV`**：`quote_many` 在请求字段包含 `iopv` 时，仅对集合中的场内 ETF 通过 MAC `0x122B` 自定义字段报价每批最多 80 只读取实时参考净值，正值四舍五入保留 4 位小数（`0.0001` 元）；普通 A 股、参考指数以及返回零值或非正值的场内 ETF（如货币 ETF）统一返回 `None`。MAC 临时读取失败时仅在对应场内 ETF 上附加字段级 `Problem("read_failed", field="iopv")`，不阻断最新价与其他成员读取。
- **辅助事实与当日回转（`t_plus_zero`）**：按当日证券目录返回 `SecurityFacts.security.name`、品种身份（`ordinary_a_share` / `exchange_traded_etf`）与停牌状态；未读取或未查到名称时返回 `None`，不沿用请求名称。普通 A 股的 `t_plus_zero` 固定为 `False`；场内 ETF 的 `st` 固定为 `False`，并通过 MAC `0x122B` 的 `STOCK_TAG_FLAGS` 标志位提取 `t_plus_zero`（无法确认时返回 `None`），且跳过个股财报股本与个股行业查询，不因无个股财务/行业记录触发整批失败。
- **当日涨跌停价**：
  - **普通 A 股**：按证券目录与昨收参考价以 `0.01` 元四舍五入推算（创业板/科创板 20%，主板 10%，新股 `N`/`C`、未股改 `S`、含“退”或名称未知不推算）。
  - **场内 ETF**：优先采用上游服务端下发的当日特殊涨跌停表（`limits.scan_special()`，按交易日缓存），校验有限正值并按 `0.001` 元四舍五入，精确覆盖深市 `158`/`159` 中的 ±20% 创业板/双创 ETF、沪市科创 ±20% ETF 及特殊调整标的；未出现在特殊表中的常规已挂牌场内 ETF 按有效昨收（沪市 `588`/`589` 为 ±20%，其余为 ±10%）以 `0.001` 元四舍五入推算，上市首日 `N`/`C` 开头、`S`、含“退”或名称/分类未知时置空（`None`）。特殊涨跌停表发生软失败时，保留实时报价其余字段并在对应场内 ETF 上返回字段级 `Problem("read_failed", field="upper_limit"/"lower_limit")`，不以 10% 盲目替代。
- **逐日涨停事件与历史收盘封板补算（`closing_limits`）**：逐日涨停事件优先采信明确命中的封板与炸板记录。对普通 A 股，名单缺席可通过 `closing_limits` 与 `LimitBasis` 按连续两日有效不复权日线、上市日期和除权除息记录补算已收盘状态；上市前五个交易日、日线断档、上市日期缺失、价格越界或规则无法确定时保持未知（主板在 2026-07-06 前、创业板在 2020-08-24 前缺少历史适用规则，仅采信原始事件，[上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)）。对**场内 ETF**，因缺乏历史逐日适用涨跌幅与上市窗口依据，`closing_limits` 不作猜测补算，直接返回 `None`；日线有效性校验与除权除息参考价计算按证券最小报价单位兼容两位与三位小数。
- **全市场龙虎榜（`dragon_board`）**：使用 `CWServ.tdxsj_lhbd_lhbzl` 的指定日模式，核对返回日期，按宿主标的范围收录沪深普通 A 股与场内 ETF 并校验交易所匹配与去重；对范围外的北交所证券、可转债、LOF、公募 REITs、沪市一级市场申赎/认购代码等静默跳过，不触发整日读取失败。两市均有有效记录才按完整名单处理，空榜和单市场榜单不判定为未上榜。
- **行业、所属板块、资金流、五档盘口与最终竞价**：
  - 个股行业使用当前 `hy_name`（场内 ETF 与参考指数不查询）；通用所属板块（`blocks`）通过 MAC `0x1218` 个股所属板块查询读取行业、概念、风格、地区等板块名称集合（跳过参考指数，未返回有效板块时保持 `None`）；资金流仅采用当日记录；公式的开盘竞价最终价与金额要求当日 09:25 最终撮合记录与开盘价一致；开盘集合竞价未匹配净量（`auction_unmatched_shares`，股/份，买余正、卖余负）与未匹配比（`auction_unmatched_ratio`，比例口径，`-0.03` 表示 `-3%`）于 09:25 后按需从 `auctions.series`（`0x056a`）开盘竞价时段（`09:15:00`–`09:26:00`）末点读取，核对证券身份、当日归属并拒收晚于当前时刻的前日残留点位，不要求该过程快照价与开盘价相等；同点已匹配量为零时未匹配比返回 `None`，读取软失败时保留其余报价字段并附加字段级 `Problem("read_failed")`，参考指数跳过。
  - 五档保留档次和真实零股。深度数据仅提供无日期的日内变动时刻，盘口时间与序号留空，`book_stamp.identity_problem` 说明原因。宿主据连续五档价量识别重复采集。
  - 最终竞价从 `trades.today` 当日成交明细核实 09:25 的开盘撮合和 15:00 的正式成交，并按证券最小报价单位（普通股 `0.01` 元、场内 ETF `0.001` 元）换算原始价位。仅接受对应分钟唯一的正式记录，忽略试撮快照；核验当日归属时优先读取连接缓存的服务器握手或心跳日期（跨日长连接未断线时补发一次心跳刷新），并拒收明显晚于当前时刻的前日残留明细。成交手数乘以 100，保留零量，价量缺失或记录无法核实时返回缺失原因。
- **批量与分页**：批量快照和财务数据每批最多读取 80 只证券，单只证券缺失逐项返回 `Problem("missing_input")`，公共传输故障整体拒绝。历史 K 线按每页最多 800 根分页读取，缺失根数抛出 `history_short`；进行中 K 线保留首页采集时点。
- **参考指数**：沪深主要指数与板块指数（沪市 `000xxx`/`880xxx`、深市 `399xxx`）作为行情参考证券支持单只与批量实时报价、基础事实及历史 K 线读取；指数报价跳过五档盘口、实时 `IOPV` 与涨跌停价推算，不纳入全市场或板块选股候选名单。
- **选股来源策略**：
  - `all_a_shares`（「全市场（沪深普通 A 股）」）：读取沪深两市证券目录，仅输出目录分类为普通 A 股且符合宿主普通 A 股范围的代码。
  - `all_etfs`（「全市场（沪深场内 ETF）」）：读取沪深两市证券目录，仅输出目录分类为场内 ETF 且符合宿主在围场内 ETF 代码规则（含沪市末位 `0` 过滤）的代码。
  - `board:<code>`（「通达信板块」）：读取通达信板块成分名单，按宿主标的范围透传普通 A 股与场内 ETF，过滤参考指数及范围外品种。
  - 全市场和板块名单直接在 `SourceObservation.members` 的每个 `Security.name` 中提供名称，空白名称记为 `None`。均核对分页总数，读取失败时交给工作台重试；板块接口返回零条原始记录时按失败处理。
- 交易日历（`trading_day`、`held_days`）与五秒缓存新鲜度由宿主统一承担，不由本插件提供。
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
