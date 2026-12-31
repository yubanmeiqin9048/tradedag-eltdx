# tradedag-eltdx（6.0.0 行情与选股来源插件）

`eltdx` 是 [TradeDAG](https://github.com/yubanmeiqin9048/TradeDAG) 的独立行情与选股来源插件。它提供沪深普通 A 股与二级市场竞价**场内 ETF**（沪市约定前缀末位 `0`、深市 `158`/`159`）的实时报价、五档盘口、开收盘最终竞价、实时 `IOPV`、辅助事实（名称、品种分类、当日回转属性 `t_plus_zero`、风险警示 `st`、停牌状态、当日涨跌停价 `upper_limit` / `lower_limit`、股本、上市日期、所属行业、所属板块）、历史 K 线、多年份单日 1 分钟历史分时、按日历史分笔成交明细、不复权历史日线区间、除权除息与股本变动记录及候选名单，并支持沪深指数参考证券（沪市 `000xxx`/`880xxx`、深市 `399xxx`）的实时报价、基础事实与历史行情读取。需要 Python 3.14+ 以及支持通用插件框架 v3、`tradedag_sdk.market` v8 和 `tradedag_sdk.sources` v3 的 TradeDAG 工作台。

插件身份、版本号、框架主版本、Python 版本要求、依赖、入口点与能力统一由根目录 `pyproject.toml`（`[project]`、`[project.entry-points."tradedag.plugins"]` 与 `[tool.tradedag]`）静态声明（`plugin_id = "eltdx"`、`market = 8`、`sources = 3`）。

## 安装与更新

1. 本仓库是标准 Python 插件包（发行版名 `tradedag-eltdx`），可在工作台 **设置 → 插件管理 → 安装插件** 中通过 Git 仓库、ZIP 安装包或本地目录安装与升级；也可在目标 Python 环境中直接安装本仓库（开发调试使用 `-e` 可编辑安装）并运行离线契约检查：

   ```bash
   python -m pip install -e .
   python -m tradedag_sdk check .
   ```

2. 更新时可在保留原有配置与能力选用的前提下升级同 ID 插件；宿主先启动并验证新实例，切换后等待旧轮次和在途请求结束，再关闭旧实例的底层客户端。离线检查不会调用 `start()`，也不会导入 `eltdx` 或建立网络连接。

## 配置与启用

1. 在工作台的插件设置中按需为"行情来源"和"选股来源"选用 `eltdx`，填写配置并保存。
   - **行情地址（`endpoint`）** 可选，格式为 `主机:端口`。报价和全市场证券目录使用此地址，留空时使用 SDK 默认行情主机。板块成分与 MAC 自定义字段报价（`t_plus_zero`、`IOPV`、当日涨跌停价 `upper_limit` / `lower_limit`）使用 SDK 的独立 MAC 协议和默认主机。无需凭据。
   - **选股板块代码（`board_codes`）** 可选。填写通达信六位板块代码，例如 `880472,880515`。每个代码在来源节点中对应一条「通达信板块」策略。留空时提供全市场策略。
2. 同时启用"行情来源"与"选股来源"时，两项能力共用同一插件实例、配置与请求槽；修改配置、更新版本或切换选用后，新实例按新配置整体生效，旧实例随后排空并释放。
3. 在工作流的来源节点选择「全市场（沪深普通 A 股）」（`all_a_shares`）、「全市场（沪深场内 ETF）」（`all_etfs`）或已配置的「通达信板块」（`board:<code>`）策略。每条策略由工作台首次读到完整名单后形成当日快照，供后续轮次复用。

## 协议与口径说明

- **连接与传输**：底层通过上游 `eltdx` 标准入口 `TdxClient.from_hosts()` 复用原生 `PooledSocketTransport` 连接池与专用竞价/资金流服务器池（默认多主站按 2 台服务器 × 每台 2 条连接 = 4 槽分散，显式配置单个 `endpoint` 时收敛为 1 台 × 2 条连接 = 2 槽）；启动不主动探测主机（自动复用用户本地缓存排名），启用 30 秒低优先级空闲心跳保活，单次原生请求超时为 8 秒。对外能力调用由请求槽串行进入，单次读取以调用方传入的 `deadline` 为截止时间（不另设内部固定秒数上限），支持协作停止及时唤醒、最多一次传输重试与成员软失败隔离；当主连接池或竞价/资金流专用子池进入上游不可恢复的 `FAILED*` 状态（含静默吞错导致池失效的场景）时，托管会话自动安全关闭旧资源并重建客户端自愈，插件关闭时排空请求槽并独立容错关闭全部子池。
- **标的精度与单位**：所有证券价格以元为单位、数量以股（场内 ETF 为份）为单位（手数乘以 100）；价格为零按缺失（`None`）处理，不补零。普通 A 股最小报价单位为 `0.01` 元，场内 ETF 为 `0.001` 元。读取场内 ETF 实时报价或最终竞价前会按需预加载对应交易所的证券目录精度表并校验每手 `100` 份及小数位数（普通股 `2` 位、场内 ETF `3` 位），确保冷启动下含 `551` 在内的全部号段均按三位小数解码。
- **盘中实时 `IOPV`**：`quotes` 在请求字段包含 `iopv` 时，仅对集合中的场内 ETF 通过 MAC `0x122B` 自定义字段报价每批最多 80 只读取实时参考净值，正值四舍五入保留 4 位小数（`0.0001` 元）；普通 A 股、参考指数以及返回零值或非正值的场内 ETF（如货币 ETF）统一返回 `None`。MAC 临时读取失败时仅在对应场内 ETF 上附加字段级 `Problem("read_failed", field="iopv")`，不阻断最新价与其他成员读取。
- **辅助事实、风险警示、停牌位与当日涨跌停价（`facts`）**：
  - 按当日证券目录返回 `SecurityFacts.security.name` 与品种身份（`ordinary_a_share` / `exchange_traded_etf`）；未读取或未查到名称时返回 `None`，不沿用请求名称。请求 `st` 时普通 A 股按目录名称判定、场内 ETF 与参考指数为 `False`；仅请求 `suspended` 时按每批最多 80 只调用 `quotes.legacy` 解析停牌位并保留来源时间。普通 A 股的 `t_plus_zero` 固定为 `False`；场内 ETF 的 `st` 固定为 `False`，并通过 MAC `0x122B` 的 `STOCK_TAG_FLAGS` 标志位提取 `t_plus_zero`（无法确认时返回 `None`），且跳过个股财报股本与个股行业查询，不因无个股财务/行业记录触发整批失败。
  - **当日涨跌停价（`upper_limit` / `lower_limit`）**：仅在 `facts` 请求字段包含 `upper_limit` 或 `lower_limit` 时，对在围沪深普通 A 股与场内 ETF 按每批最多 80 只统一通过 MAC `0x122B` 自定义字段报价直接批量读取 `BUY_PRICE_LIMIT` / `SELL_PRICE_LIMIT`（与场内 ETF 的 `t_plus_zero` 同批请求时合并在单次报文中，无插件内涨跌停缓存），校验有限正值且下界不高于上界后按证券最小报价单位（普通 A 股 `0.01` 元、场内 ETF `0.001` 元）四舍五入；无涨跌幅限制（如新股前五日、未上市品种）、参考指数或返回零/无效值时置空（`None`）。MAC 发生软失败时，保留其余辅助事实字段并在对应证券的 `SecurityFacts.problems` 中附加字段级 `Problem("read_failed", field="upper_limit"/"lower_limit")`，不盲目回退推算；`quotes` 不再读取或推算涨跌停价。
- **逐日涨停事件与历史收盘封板补算（`closing_limits`）**：逐日涨停事件优先采信明确命中的封板与炸板记录。对普通 A 股，名单缺席可通过 `closing_limits` 与 `LimitBasis` 按连续两日有效不复权日线、上市日期和除权除息记录补算已收盘状态；上市前五个交易日、日线断档、上市日期缺失、价格越界或规则无法确定时保持未知（主板在 2026-07-06 前、创业板在 2020-08-24 前缺少历史适用规则，仅采信原始事件，[上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml)）。对**场内 ETF**，因缺乏历史逐日适用涨跌幅与上市窗口依据，`closing_limits` 不作猜测补算，直接返回 `None`；日线有效性校验与除权除息参考价计算按证券最小报价单位兼容两位与三位小数。
- **全市场龙虎榜（`dragon_board`）**：使用 `CWServ.tdxsj_lhbd_lhbzl` 的指定日模式，核对返回日期，按宿主标的范围收录沪深普通 A 股与场内 ETF 并校验交易所匹配与去重；对范围外的北交所证券、可转债、LOF、公募 REITs、沪市一级市场申赎/认购代码等静默跳过，不触发整日读取失败。两市均有有效记录才按完整名单处理，空榜和单市场榜单不判定为未上榜。
- **行业、所属板块、资金流、五档盘口与最终竞价**：
  - 个股行业使用当前 `hy_name`（场内 ETF 与参考指数不查询）；通用所属板块（`blocks`）通过 MAC `0x1218` 个股所属板块查询读取行业、概念、风格、地区等板块名称集合（跳过参考指数，未返回有效板块时保持 `None`）；实时 `quotes` 的涨跌幅 `change_rate` 采用 0..1 比例口径（`last / previous_close - 1`，`0.05` 表示 `5%`），请求 `main_net_inflow` 时于 09:30 后按批（每批最多 80 只，单只传标量，跳过参考指数）调用上游原生 `money_flow.daily` 并仅采用当日记录；请求 `auction_amount`、`auction_unmatched_amount` 或 `auction_unmatched_ratio` 时于 09:25 后按单次 `auctions.series`（`0x056a`）报文从开盘竞价时段（`09:15:00`–`09:26:00`）末点读取（不调用 `trades.today`），核对证券身份、当日归属并拒收晚于当前时刻的前日残留点位：`auction_amount` 要求同点已匹配量大于零且价格与开盘价一致，优先取快照 `open_amount_yuan`，缺失时按末点价与已匹配股/份数补算；未匹配净额（`auction_unmatched_amount`，单位元，买余正、卖余负，未匹配量为零返回 `Decimal(0)`，缺少有效正价返回 `None`）与未匹配比（`auction_unmatched_ratio`，比例口径，`-0.03` 表示 `-3%`，同点已匹配量为零返回 `None`）不要求末点价与开盘价相等；读取软失败时保留其余报价字段并对请求的未匹配字段附加字段级 `Problem("read_failed")`，参考指数跳过。
  - 五档保留档次和真实零股。深度数据仅提供无日期的日内变动时刻，盘口时间与序号留空，`book_stamp.identity_problem` 说明原因。宿主据连续五档价量识别重复采集。
  - 最终竞价从 `trades.today` 当日成交明细核实 09:25 的开盘撮合和 15:00 的正式成交，并按证券最小报价单位（普通股 `0.01` 元、场内 ETF `0.001` 元）换算原始价位。仅接受对应分钟唯一的正式记录，忽略试撮快照；核验当日归属时核对竞价序列自带的服务器交易日或补发一次心跳确认当前交易日（拒收缺失日期且无法确认会话归属的结果），并拒收明显晚于当前时刻的前日残留明细。成交手数乘以 100，保留零量，价量缺失或记录无法核实时返回缺失原因。
- **批量与分页（`market` v8 纯批量契约）**：插件实现 `quotes`、`facts`、`histories`、`intraday_bars`、`daily_bars_range` 与 `capital_changes` 6 个纯批量必需原语，以及 `historical_day_facts`、`historical_trades`、`auction`、`dragon_board`、`limit_events`、`closing_limits` 6 个可选能力。批量快照、五档盘口（仅 `"book" in fields` 时按批调用 `quotes.get_depth` 读取，指数跳过）、停牌位（仅 `"suspended" in fields` 时按批调用 `quotes.legacy` 读取）与财务数据每批最多读取 80 只证券；单只证券缺失、不支持或成员级解析失败逐项返回 `Problem`（`missing_input` / `history_short` / `unsupported` / 成员级 `read_failed`），公共传输故障、超时与非法区间（`start_date > end_date`）整体抛出 `Rejected`。`histories` 按 offset 分组批量读取每页最多 800 根历史 K 线（单元素传标量），缺失根数返回成员级 `Problem("history_short")`，进行中 K 线保留首页采集时点。
- **多年份历史原语（`market` v8）**：
  - **单日历史 1 分钟序列（`intraday_bars`）**：读取前预加载对应交易所证券目录精度表并优先使用整数毫元价位按最小报价单位（普通 A 股/指数 `0.01` 元、场内 ETF `0.001` 元）四舍五入解码。目标交易日完整落在 1 分钟 K 线滚动窗口内（存在更早交易日记录锚定昨收与早盘完整性，且仅以空页作为分页终点）时优先返回原生 1 分钟 OHLC K 线（`series_kind="ohlc"`）并保留有效昨收与开盘价；跨出滚动窗口或触及窗口最旧边界截断的历史日期自动回退调用 `0x0fb4` 按日历史 240 点分时接口（`series_kind="tick_series"`），严格核对返回交易日、转换 `09:31`–`11:30` 与 `13:01`–`15:00` 共 240 个分钟点及成交股/份数（参考指数成交量额保持 `None`），停牌或全天零成交日返回合法空序列。在单一请求槽内通过上游原生批量接口（每批最多 80 只，单只传标量）并发拉取分页与分时序列。
  - **不复权历史日线区间（`daily_bars_range`）**：按 offset 分组每批最多 80 只、每页最多 800 根批量读取不复权历史日线（单只传标量，仅以空页或早于 `start_date` 结束分页），同时覆盖普通 A 股、场内 ETF 与参考指数；普通 A 股无在市日线时在预算与停止信号约束下批量分页回退查询 `0x052b` 退市证券历史日线并在早于 `start_date` 时提前停止，命中退市记录时标记 `delisted=True`，非退市证券的软缺失隔离为空序列且 `delisted=False`。
  - **除权除息与股本变动（`capital_changes`）**：按每批最多 75 只（单只传标量）调用 `0x000f` 批量读取除权除息（每 10 股派现、送转、配股与配股价）及股本变动记录（变动后流通股本与总股本，单位股），按生效除权日升序返回；参考指数直接返回空集合，成员级缺失或解析失败返回 `Problem("read_failed")`。
  - **按日历史分笔成交明细（`historical_trades`）**：读取前预加载并校验对应交易所证券目录精度表，按每页最多 1800 笔分页调用 `0x0fc6`（受请求槽预算截止时间与协作停止信号约束），逆页序拼接并保持页内原始先后顺序。`0x0fc6` 仅携带分钟级 `time_minutes` 与当日顺序 `index`（解码为分钟桶起点 `HH:MM:00` 及升序 `index`），返回结果显式声明 `timestamp_precision="minute"`。成交价严格按 `price_acc_raw × 最小报价单位` 解码（普通 A 股 `0.01` 元、场内 ETF `0.001` 元，避免含 `551` 号段在内的前缀小数位偏差），成交手数乘以 `100` 换算为股数/份数；自动过滤 `status_raw == 8` 的非成交竞价试撮快照，准确区分 `09:25` 开盘竞价（`opening_match`）、连续竞价（`continuous`）、`15:00` 收盘竞价（`closing_match`）与 `15:05–15:30`（或 `status_raw == 5`）盘后固定价格成交（`after_hours_fixed`）并保留主买/主卖/中性方向。当远期无历史分笔、停牌无有效成交或上游返回交易日缺失/不符时抛出成员级 `Problem("missing_input")`，公共连接与超时故障仍抛出 `read_failed`/`timeout`。
  - **历史逐日增强事实（`historical_day_facts`）**：历史 `09:25` 撮合（`trades.opening_match_history`）、当日资金流（`money_flow.daily`）与历史资金流（`money_flow.history`）按批（每批最多 80 只，单只传标量）调用上游原生批量接口读取并在批量软失败时回退逐只隔离，竞价未匹配序列按只读取；读取前预加载并校验证券目录精度（单只证券目录精度不符逐项返回 `Problem("read_failed")`），按单证券、单子项隔离软缺失（单子项无记录、日期不符或软失败仅留空该字段，不中断同批其余证券；公共网络或超时故障整体抛出 `Rejected`，可选资金流子项的传输断连除外）：
    - **历史涨跌停边界（`upper_limit`、`lower_limit`）**：仅对历史规则无歧义的普通 A 股（科创板 `688xxx`、`2020-08-24` 及之后的创业板 `300xxx`/`301xxx`、`2026-07-06` 及之后的主板）通过 `helpers.daily_price_limits` 核对交易日并返回按 `0.01` 元四舍五入的正值上下界（上市前五日无涨跌幅或规则未覆盖返回 `None`）；对 `2026-07-06` 前无法证明历史 ST 状态的主板、历史场内 ETF 及参考指数均保持 `None`，绝不虚构比例。
    - **历史每日股本（`total_shares`、`circulating_shares`）**：上游不提供独立的按日历史股本接口，本方法统一保持 `None`（不在此重复拉取或缓存 `0x000f` 与财务股本），由宿主通过 `capital_changes` 与 `facts` 统一还原与缓存。
    - **历史 `09:25` 开盘竞价（`opening_auction_price`、`opening_auction_shares`、`opening_auction_unmatched_shares`、`opening_auction_unmatched_amount`）**：跳过参考指数；普通 A 股与场内 ETF 在开盘竞价结束后通过 `trades.opening_match_history` 核对交易日并按 `Decimal(price_acc_raw) * 最小报价单位` 与 `手数 × 100` 解码正式 `09:25` 成交价量（剔除试撮快照），并独立通过 `auctions.series(..., date=trading_date)` 严格筛选 `09:15:00`–`09:26:00`（`33300 <= time_seconds <= 33960`）末点读取未匹配净量（`unmatched_signed_raw × 100`，排除午盘收盘竞价点位）与未匹配净额（单位元，未匹配量为零返回 `Decimal(0)`，其余按末点有效正价乘以未匹配股/份数计算，缺少有效正价返回 `None`）。
    - **已收盘日度主力净流入（`daily_main_net_inflow`，单位元）**：仅对已收盘普通 A 股，距当前北京自然日 15 天内优先匹配 `money_flow.daily` 近 5 日记录，距今 120 天内未命中时回退查询 `money_flow.history(..., days=60)`（核对 `"N001"` 交易日、证券代码与 `"N004"` 有限数值）；盘中未收盘、超出窗口、场内 ETF、参考指数，或资金流可选 HTTP/辅助接口发生断连与软失败时均隔离返回 `None` 并记录脱敏 `eltdx.money_flow_failed` 警告（请求总预算超时或收到停止信号时仍中断返回超时）。
- **参考指数**：沪深主要指数与板块指数（沪市 `000xxx`/`880xxx`、深市 `399xxx`）作为行情参考证券支持单只与批量实时报价、基础事实、历史 K 线、单日历史分时及不复权历史日线区间读取；指数报价跳过五档盘口、实时 `IOPV` 与涨跌停价推算，不纳入全市场或板块选股候选名单。
- **选股来源策略（`sources` v3）**：
  - `all_a_shares`（「全市场（沪深普通 A 股）」）：读取沪深两市证券目录，仅输出目录分类为普通 A 股且符合宿主普通 A 股范围的代码。
  - `all_etfs`（「全市场（沪深场内 ETF）」）：读取沪深两市证券目录，仅输出目录分类为场内 ETF 且符合宿主在围场内 ETF 代码规则（含沪市末位 `0` 过滤）的代码。
  - `board:<code>`（「通达信板块」）：读取通达信板块成分名单，按宿主标的范围透传普通 A 股与场内 ETF，过滤参考指数及范围外品种。
  - 上述策略均反映当前最新证券目录或板块成分，统一声明 `point_in_time = False`；`read` 接受显式业务评估时点 `as_of`，核验 `trading_date` 与 `as_of` 北京自然日一致且不晚于当前真实北京自然日，并以 `as_of`（北京时间）记录 `received_at`（网络请求截止时间仅依据真实墙钟与 `deadline`）。
  - 全市场和板块名单直接在 `SourceObservation.members` 的每个 `Security.name` 中提供名称，空白名称记为 `None`。均核对分页总数，读取失败时交给工作台重试；板块接口返回零条原始记录时按失败处理。
- 交易日历（`trading_day`、`held_days`）与五秒缓存新鲜度由宿主统一承担，不由本插件提供。
- `eltdx` 第三方许可证保留在本仓库 `third_party/eltdx-3.4.2-LICENSE.txt`，仅限非商业学习与研究用途。

## 开发检查

在插件仓库根目录创建并激活 Python 3.14+ 虚拟环境，安装开发依赖（含 `tradedag-sdk`、`pytest`、`ruff`、`ty`）后运行：

```bash
python -m pip install -e ".[dev]"
ruff check .
ruff format --check .
ty check
python -m tradedag_sdk check .
python -m pytest -q
```
