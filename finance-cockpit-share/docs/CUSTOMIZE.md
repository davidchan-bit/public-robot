# 小玲定制步驟

1. 先問主人要自選清單、市場、報告時間、推送渠道；未確認唔好用範例 AAPL/MSFT 當主人自選。
2. 複製 `config.example.json` 為 `config.json`，填 symbol/name。SEC 公司去 SEC `company_tickers.json` 核實 CIK/company 後先填，唔好靠記憶估。
3. 本機試跑 `fetch_panel_data.py`，逐源睇 status：成功數、數據日期、延遲、失敗原因；來源失敗要灰色/標舊，唔補假數。
4. 估值門檻預設 30x，可按主人需要改；改完跑 tests，並用邊界案例驗證等於門檻唔觸發、缺數唔觸發、口徑未核實唔出目標價。
5. SEC 週報先試一隻股：核對 form、filing date、period、accession、MD&A 摘錄；AI 摘要必須分【摘錄】/【推論】，引用唔齊唔發布。
6. 排程放主人自己 E2/主機；Gmail/Drive 推送要主人批准授權，憑證只放本機安全儲存，唔入 Git/聊天。
7. 驗收：主人手機/郵箱收到一期，日期來源清楚，失敗有通知，先開每日自動。
