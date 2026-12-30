# 數據源與口徑

| 類別 | 主源 | 備源/補充 | 口徑與失敗處理 |
|---|---|---|---|
| 美股/指數/商品 | TradingView Scanner（非官方免 key） | Yahoo Finance chart/spark | 主源失敗逐 symbol 降 Yahoo 並標 source；延遲/收市日期分開標，唔冒充即時 |
| 市值 | TradingView | Yahoo quoteSummary | 缺失顯示未核實，唔用靜態舊值冒充新值 |
| 美債 2Y | FRED DGS2 fredgraph.csv | Federal Reserve H.15；Treasury | 同一序列先可替代；太舊標 stale |
| 市場廣度 | Stage2Stocks advance-decline | 無可靠免費備源時灰色 | 抓取失敗唔造數 |
| 加密 | Gate.io public spot | CoinGecko | 24h 滾動同日線分開標 |
| BTC ETF 流 | Farside | TFTC | 標數據日期；來源衝突保留主源並記錄 |
| 恐懼貪婪 | alternative.me | 無 | 標日期 |
| 新聞 | RSS（WSJ/CNBC 等） | Jin10 MCP（需自備 token） | 標來源/時間；翻譯失敗保留原文標示 |
| SEC 申報 | data.sec.gov / www.sec.gov | 無 | CIK 鎖定、限速、accession+filing date 引用；缺申報標未核實 |
| 估值輸入 | TradingView/Yahoo 等逐欄 provenance | 無 | price/EPS/EV/PS 每欄要有 source/as_of/delay；口徑未核實唔出綠燈/目標價 |

## 刷新建議
- 行情面板：每 30 分鐘；美股收市數據同加密即時數據分開標日期。
- 每日報告：主人時區朝早生成，失敗保留上一版並通知，唔靜默。
- SEC 週報：每週一次；摘錄同推論分開，引用唔齊就拒絕發布該段。
