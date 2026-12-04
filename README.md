# Polymarket 单边价值预测

每日最高气温的限价单在下面「气温区间」一节，入口是 `python weather.py`。球赛价值扫描仍用 `python main.py`。

## 气温区间

只做 Polymarket 上「某城某一天最高气温」这种区间盘，而且市场说明里要写明：观测先换算到华氏或摄氏，再按一半向上取整成整数度。没有这句规则的盘（例如只写小数精度、不写怎么归入整数区间）会跳过。

概率用 Open-Meteo 的 GFS 集合预报，数有多少个成员的日最高气温落在这个区间。这是格点上的日最高，结算用的是机场例行报里的最高值，两者不是同一个数。

卖价比这个概率至少低 8 个点、并且不超过 25 个点，才在卖价下一档挂买单。挂单价仍然比概率至少低 8 个点。差出 25 个点以上的不挂：格点日最高和机场观测经常偏一两度，那种差距不是可下的单。挂单不吃单，手续费按 0 计。单笔最多 10 美元。当天已经亏掉 30 美元就不再挂新单。

```bash
python weather.py demo
python weather.py scan
python weather.py scan --paper
python weather.py positions
python weather.py settle --city Paris --date 2026-12-06 --degrees 7
```

`scan` 只打印。`--paper` 记在 `data/weather_state.json`。报告在 `reports/weather_latest.md`。

已经结算的日子可以回放。Open-Meteo 只保留最近几天的集合成员，更早的日期不会用别的预报补上。

```bash
python weather.py week
```

真下单要自己的钱包密钥，并且两个开关一起打开。没有密钥时不会发送订单。

```bash
# .env 里设置 POLYMARKET_PRIVATE_KEY 和 POLYMARKET_WALLET_ADDRESS
python weather.py scan --live --confirm-live
```

这会向 Polymarket 发 post-only 买单，占用钱包里的 USDC。卖单没有在限价上成交之前，钱还在挂单里。押错区间会亏掉这笔本金。

## 球赛价值扫描

只用 Polymarket 的卖价，对照你自己写在 `forecasts.yaml` 里的胜率。扣费后的期望优势达到门槛，才按四分之一凯利给出模拟注码。

这不是无风险套利。押错会亏掉该笔本金和手续费。程序不会向 Polymarket 自动下单，账户里的单要你自己在网页上下。

胜率不会由程序生成。没有你的判断，扫描结果就是空的。

## 怎么算

Polymarket 卖价 `p` 换成赔率 `1/p`。扣掉滑点和手续费后：

```
优势 = 你的胜率 × 执行赔率 / (1 + 手续费) - 1
```

默认手续费 2%，滑点 0.5%，优势至少 3% 才出注。注码是四分之一凯利，并且不超过资金的 5%。同一场只留优势最大的一个方向。

`config.yaml` 里的 `value_bet` 可以改这些数。

## 快速开始

```bash
pip install -r requirements.txt

# 离线演示：有优势才下，并展示押中 / 押错
python demo.py

# 编辑 forecasts.yaml，把 enabled 改为 true，填上你的胜率
python main.py

# 记入本地模拟盘并写报告
python main.py --paper
python simulate.py live
```

## 模拟盘

```bash
python simulate.py demo
python simulate.py live --reset
python simulate.py report
```

报告页面：`python web.py`，打开 `http://127.0.0.1:8081`。

## 配置

胜率写在 `forecasts.yaml`。门槛、凯利比例和手续费在 `config.yaml` 的 `value_bet`。Polymarket 联赛列表仍是 `sources.polymarket_leagues`。

## 项目结构

```
taoli/
├── main.py              # 价值扫描入口
├── demo.py              # 离线演示
├── forecasts.yaml       # 你的胜率
├── config.yaml          # 门槛与联赛
└── src/
    ├── value_bet.py     # 优势与注码
    ├── polymarket.py    # Polymarket 行情
    └── paper_trade.py   # 模拟盘
```

## 注意事项

- 用的是可成交卖价，不是中间价
- 优势来自你填写的胜率。胜率不准时，期望是负的
- 模拟盘亏了，只说明这套数字在该赛果下会亏本金
- 网页上的注码不会发到你的 Polymarket 账户
