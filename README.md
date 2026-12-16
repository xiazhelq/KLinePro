# KLinePro Web — 真实几何的 K 线看盘

一个本地网页看盘（TradingView Lightweight Charts + 自写精确蜡烛渲染）。
**做它的真实原因：现有平台把 K 线画歪了——所以这里按「几何真实」画。**

![screenshot](screenshot.png)

---

## 一、为什么做这个：K 线渲染偏差实测

### 1) TradingView Lightweight Charts（内置蜡烛）

源码 `candlesticks-renderer.ts`：

```js
let top    = Math.round(Math.min(bar.openY, bar.closeY) * verticalPixelRatio);
let bottom = Math.round(Math.max(bar.openY, bar.closeY) * verticalPixelRatio);
ctx.fillRect(left, top, right - left + 1, bottom - top + 1);
```

偏差公式（h 为几何高度，y 为浮点坐标）：

```
Δh = (round(y_bottom) − round(y_top) + 1) − (y_bottom − y_top)
```

- 两端 `round()` 各引入 ±0.5px；`+1` 是 inclusive 的末行
- 实测（13 根 d=0.02…3.0）：**最大 1.900 px，平均 +1.305 px**；小实体相对误差可到 +376%
- 高度为 0 时可能变成 2px

### 2) moomoo（富途）——反编译结论

`FTQuote.dll`（16.33.17808）里蜡烛体的绘制：

```c
// CChartLineItem::paint → 蜡烛体
QRectF(x = 左 + 0.5, y = 顶, w = max(1, 右−左) − 1.0, h = 底 − 顶);   // 浮点
QBrush(color) 或 setBrush(0)        // 实心 / 空心
QPen(color) 1px 描边
QPainter::drawPath(path)             // pen + brush 一起画
if (v23 < 3.5) drawLines(...)        // 极小实体 → 一条横线
```

- **X 方向做了 ±0.5 补偿**（竖边锐利），Y 方向没有 → 描边向上下各扩 0.5px
- **不是像素取整**：实体墨量的小数部分均匀分布（不是整数聚集）
- 实测（002077 日线，与腾讯前复权日线对齐）：**墨量 − 几何高度中位 +0.55 px**
  （上 +0.25 / 下 +0.29，对称；n=13）
- Qt 5.15.2 复现：`QPainterPath.addRect` + 同色 `QPen(1px)` → 墨量 − h = **+0.88 ~ +1.00 px**（与 h 无关）；不设 pen → 0.00
- 相对误差公式：`误差% = 描边 px ÷ 实体像素高 × 100`
  （5% 门槛 ⇔ 实体 < 18px，按当时缩放）
- 旧版富途牛牛（32 位、SOUI、无 QPainter）无法对照

### 3) 三方对比

| 实现 | 垂直坐标 | 额外多出 | 机制 |
|---|---|---|---|
| TradingView LWC 内置 | `round()` 到整像素 | **+1.3 px** | 像素吸附 + 高度 +1 |
| **moomoo** | **浮点** | **≈ +0.55 px**（Qt 模拟 +0.9） | 1px 同色描边 |
| **KLinePro ExactCandles** | **浮点** | **0.007 px** | 纯浮点填充，不取整、不描边 |

**结论：moomoo 和 TradingView 的"多出"数字接近，但原因不同——TV 来自像素取整（随机、看小数位置），moomoo 来自描边（常数偏置）。KLinePro 两者都没有。**

---

## 二、功能

- **精确蜡烛**：`addCustomSeries` 浮点绘制，实体高 = |y_close − y_open|，实测最大误差 0.007px
- **阳K线 实心/空心**可切换（空心：只描边，影线不穿过实体）
- **对数/线性**价格轴自动切换（跨度 > 5 倍用对数）；对数模式等距网格
- **副图**：RVI（80/20 稀疏点线、无右侧刻度数字、无末值标签）、RSI + CCI 组合
- **价格轴标签**：现价 + 周期倒计时同框
- **成交量**：按通达信公式 `C vs REF(C,1)` 配色（#5C9279 / #C65B5B / #69736E）
- **自选列表**分组、主题配色面板、设置面板（localStorage 持久化）
- 三市场：crypto（Binance）、美股、A 股（前复权）

## 三、运行

```bash
pip install requests yfinance akshare
python server.py 8848
# 浏览器打开 http://127.0.0.1:8848
```

- **代理要自己配**：需要访问币安/美股而本机有代理时，设环境变量
  `KLPRO_PROXY=http://127.0.0.1:7897`（Windows：`set KLPRO_PROXY=...`）。
  代理不是必须的，代码里没有任何默认代理地址。
- 数据源：Binance 公共 API、yfinance / 新浪美股、东财 / 新浪 / 腾讯 A 股。

## 四、免责

数据来自公开接口，可能延迟或有误；本项目仅供学习研究，**不构成投资建议**。

## 五、许可

MIT（见 LICENSE）。内置的 `lwc.js` 是 TradingView Lightweight Charts v4.2.0（Apache-2.0，见 THIRD_PARTY_NOTICES.md）。
