# Polymarket 单边价值预测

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
