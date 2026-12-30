# 金融駕駛艙共享版（數據源與腳本邏輯）

俾小玲按主人需要定制自選股。呢個倉庫只共享數據源、抓取/計算邏輯同安全規則，唔包含任何人嘅私人自選清單、持倉、帳戶、token、API key 或生產主機資料。

## 內容
- `src/fetch_panel_data.py`：行情、指數、商品、廣度、加密、ETF、新聞抓取與來源狀態/降級邏輯（Python stdlib）。
- `src/valuation.py`：30x Forward P/E / EV-EBITDA 篩選；逐欄來源、日期、延遲、口徑核實先可觸發，缺數灰色，唔係投資建議。
- `src/sec_weekly_memo.py`：SEC 10-K/10-Q/20-F 最新申報、MD&A 摘錄、摘錄/推論分離與引用機械驗證；CIK 由設定檔鎖定。
- `docs/DATA_SOURCES.md`：數據源、口徑、備源與失敗處理。
- `docs/CUSTOMIZE.md`：小玲定制自選、排程、推送與驗收步驟。
- `config.example.json`：範例格式；複製為 `config.json` 後填主人自選。

## 快速開始
```bash
cp config.example.json config.json
# 編輯 config.json：填主人自選 symbol/name；SEC 公司再填經 SEC 核實嘅 cik/company
python3 src/fetch_panel_data.py --out output/panel-data.json --state output/state.json
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 安全邊界
- 唔好將 token/API key/密碼 commit 入 Git；用環境變量或本機 600 權限檔案。
- Jin10 可選：設定 `JIN10_TOKEN_FILE` 指向本機 token 檔；冇 token 時新聞降級，唔作假。
- SEC：設定 `SEC_USER_AGENT` 為自己聯絡方式；遵守 SEC fair access，腳本已限速。
- Gemini 週報可選：設定 `GEMINI_POOL_DIR`；冇正確 key 就停喺 SEC 摘錄，唔靜默轉付費模型。
- 每個數字要標來源、數據日期、延遲；來源失敗保留舊值必須標舊日期，唔冒充即時。
- 篩選/摘要唔係投資建議，唔顯示持倉推斷。
