# Backend

後端專案服務與相關工具說明。

## 功能開發流程 (Feature Planning)

新功能（例如產品目錄、訂單）請先對齊前端契約、寫計畫文件並經人工確認，再交給 AI 實作。流程如下。

### 1. 對齊 OpenAPI 契約

從前端專案複製最新的 `openapi.yaml`，**刪掉尚未開始實作的 API**（只留下本階段要做的 paths / schemas），**合併進**本專案的 `prompts/openapi.yaml`（已實作功能的契約都留在這一份）。

此檔是後端的契約來源：之後的計畫與實作都以它為準。不要在各功能資料夾再放一份 `openapi.yaml`。

### 2. 與 AI 討論並寫入獨立計畫資料夾

與 AI 討論本階段的實作計畫與所有細節（範圍、資料模型、搜尋規則、前後端差異、未決問題等），產出的文件放在 `prompts/` 底下**新建的獨立資料夾**（例如 `prompts/products/`），不要混進其他功能的計畫裡。

建議至少包含：

- 總覽與範圍（in / out of scope）
- API 契約對照
- 資料模型
- 業務規則
- 前端需配合的變更
- 未決問題

可參考現有的 `prompts/products/`。

### 3. 先上傳計畫供人討論

計畫文件可以先 commit / 上傳，讓其他人 review 範圍與細節。**此時不必實作程式**。

### 4. 確認後再交給 AI 實作

實作計畫確定後，再把該資料夾內的文件（以及已合併的 `prompts/openapi.yaml`）交給 AI 開始寫程式、migration 與測試。

---

## 靜態網頁伺服器 (Static Web Server)

專案提供 `serve_frontend.py`，使用 Python 內建的 `http.server` 託管已編譯的前端靜態資源（支援 Vue/React 等 SPA 前端路由 Fallback 機制，避免頁面重整出現 404）。

### 啟動方式

```bash
# 預設託管 ../freds-pos-fe/dist，監聽 port 3000
python3 serve_frontend.py
```

### 常用參數（透過環境變數）

```bash
# 自訂靜態檔案路徑
STATIC_DIR=../freds-pos-fe/dist python3 serve_frontend.py

# 自訂 Port
PORT=8080 python3 serve_frontend.py
```

---

## Python 開發環境設定 (venv)

為了避免套件衝突並確保使用正確的版本，建議使用 Python 內建的 `venv` 建立獨立虛擬環境：

### 1. 建立虛擬環境

```bash
# 在 be 目錄下建立 .venv 虛擬環境
python3 -m venv .venv
```

### 2. 啟用虛擬環境

- **Linux / macOS / WSL**：
  ```bash
  source .venv/bin/activate
  ```
- **Windows (Command Prompt / PowerShell)**：
  ```powershell
  .venv\Scripts\activate
  ```

> 啟用後，終端機提示字元前會出現 `(.venv)`，此時所有的 `pip install` 都會安裝於此隔離環境內。

### 3. 安裝與管理套件

```bash
# 確保 pip 為最新版
pip install --upgrade pip

# 依據 requirements.txt 安裝指定版本的套件
pip install -r requirements.txt
```

若有新增或更新套件，記得將版本鎖定寫入設定檔：

```bash
# 將當前環境安裝的套件版本輸出到 requirements.txt
pip freeze > requirements.txt
```

### 4. 退出虛擬環境

```bash
deactivate
```

---

## FastAPI 後端服務 (FastAPI Service)

後端主要 API 服務位於 `src/` 目錄，基於 FastAPI 框架打造，支援自動 OpenAPI 文件產生、Pydantic 資料驗證以及模組化路由。

### 目錄結構

```
src/
├── main.py                 # 應用程式入口點 (FastAPI App, CORS, Root 端點)
├── core/                   # 核心配置 (環境變數設定 Settings, 資料庫連線介面)
│   ├── config.py
│   └── database.py
├── api/                    # 路由層
│   ├── deps.py             # 依賴注入 (Dependencies)
│   └── v1/                 # API v1 版本路由
│       ├── api.py          # 路由彙整
│       └── endpoints/      # 端點邏輯 (health, products, orders 等)
├── schemas/                # Pydantic 資料驗證模型 (Request/Response DTO)
│   ├── common.py
│   ├── product.py
│   └── order.py
├── models/                 # ORM / 資料實體模型 (保留未來資料庫擴充)
└── services/               # 業務邏輯層
    └── product_service.py
```

### 啟動 FastAPI 服務

在啟動虛擬環境並安裝 `requirements.txt` 後，可透過以下方式啟動：

```bash
# 方式一：使用本地輔助腳本（自動啟用 .venv 並啟動熱重載）
./run_backend.sh

# 方式二：直接使用 uvicorn 標準指令
uvicorn src.main:app --reload --host 0.0.0.0 --port 8000
```

### 互動式 API 文件 (Swagger & ReDoc)

服務啟動後，可直接在瀏覽器造訪：
- **Swagger UI**：[http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc**：[http://localhost:8000/redoc](http://localhost:8000/redoc)
- **健康檢查**：[http://localhost:8000/api/v1/health](http://localhost:8000/api/v1/health)

---

## Google 登入

業務 API：`staff` 需要已選門市的 session。`admin` 尚未選門市也可以使用業務 API；`POST /api/v1/checkout/orders` 在沒有選門市時回 `403` `AUTH_STORE_REQUIRED`。此時商品的 `loginStoreQuantity` 與 `loginStoreReturnedQuantity` 是 `null`，不是 `0`。`GET /api/v1/health` 與根路徑除外。設定與前端契約見 `prompts/auth/01-fe-contract.md`。

正式環境至少要：

- `DEBUG=false`
- `GOOGLE_CLIENT_ID`：Google Cloud 的 OAuth 用戶端 ID，可逗號分隔多個。不要把 client secret 放到前端。
- `AUTH_BOOTSTRAP_ADMIN_EMAIL`：只在 `oauth_account` 還是空的時寫入一位管理員。不要填前端示範信箱。寫入後這個變數不再賦權，刪掉它也不會刪帳號。
- `AUTH_BOOTSTRAP_ADMIN_NAME`：選填。空白時顯示名稱用 email。
- 套用 migration：`alembic upgrade head`
- 與前端同一輪上線。這次之後未帶 session 的業務請求會回 401。

Google 用戶端只用 OpenID 的 email（ID token），不要加 Gmail 範圍。

## 分支與部署

- `main`：正式站，對應 Vercel Production，使用正式環境的 Supabase 資料庫。
- `develop`：測試站（staging），對應 `develop` 分支的 Vercel Preview，使用獨立的測試用 Supabase 資料庫。

| 分支 | 環境 | 前端 | 後端 |
| --- | --- | --- | --- |
| `main` | 正式站 | https://freds-pos.vercel.app | https://freds-pos-be.vercel.app |
| `develop` | 測試站 | https://freds-pos-dev.vercel.app | https://freds-pos-be-dev.vercel.app |

測試站也可以用 Vercel 自動產生的分支網域：前端 `https://freds-pos-fe-git-develop-fred-s-pos.vercel.app`，後端 `https://freds-pos-be-git-develop-fred-s-pos.vercel.app`。`https://freds-pos-fe.vercel.app` 會導向正式站前端。

正式站與測試站可能共用同一個 Supabase pooler 主機，靠 Postgres 帳號 `postgres.<project-ref>` 區分。備份、清空、匯入等腳本會顯示確認用的「帳號@host:port/資料庫名稱」（例如 `postgres.abcd1234fake@db.example.com:5432/postgres`），不會顯示密碼。細節見下方「備份資料」「清空資料」「匯入舊系統資料」。

GitHub 預設分支是 `develop`。一般功能請開 PR 到 `develop`，在測試站驗證後再上線。上線時開一支 `develop` → `main` 的 PR。緊急修正從 `main` 開 `hotfix/*` 分支，PR 合進 `main` 後，務必再把 `main` 合回 `develop`，以免下次上線蓋掉修正。

有 schema 變更時，先對測試站資料庫執行 `alembic upgrade head`，確認無誤後再對正式站執行。指令細節見下方「資料庫遷移」。

## 資料庫遷移 (Alembic)

資料庫 schema 變更請透過 Alembic migration，不要直接改資料庫。連線字串由 `.env` 的 `SQLALCHEMY_DATABASE_URI` 注入（見 `alembic/env.py`），預設為本地 SQLite `sqlite:///./freds_pos.db`。請在專案根目錄、已啟用虛擬環境後執行下列指令。

### 套用 migration（更新資料庫）

```bash
# 查看目前資料庫版本
alembic current

# 套用所有尚未執行的 migration
alembic upgrade head
```

成功後 `alembic current` 會顯示最新 revision（例如 `9fea24686b8f`）。Git commit 只保存 `alembic/versions/` 裡的檔案；真正改資料庫的是 `alembic upgrade head`。

### 新增 schema 變更

先改 `src/models/` 的 ORM，再產生 migration 並套用：

```bash
# 依模型差異自動產生 migration 檔
alembic revision --autogenerate -m "describe the change"

# 檢查產生的檔案後套用
alembic upgrade head
```

Migration 檔會寫入 `alembic/versions/`，請一併提交到版控。

### 其他常用指令

```bash
# 遷移歷史
alembic history

# 預覽即將執行的 SQL（不寫入資料庫）
alembic upgrade head --sql

# 回退一個版本
alembic downgrade -1
```

## 備份資料（`scripts/backup_db.py`）

把目前的資料庫做成一份備份，不會改任何資料。連線字串優先順序與 `clear_db.py` 相同（`--url` ＞ `--env-file` ＞ 環境變數 ＞ `.env`）。畫面會顯示確認用的「帳號@host:port/資料庫名稱」（例如 `postgres.abcd1234fake@db.example.com:5432/postgres`），不會顯示密碼。正式與測試站若共用同一個 pooler 主機，會靠帳號（Supabase 為 `postgres.<project-ref>`）區分。

PostgreSQL 使用 `pg_dump` 自訂格式（`-Fc --no-owner --no-privileges`），預設寫到 `backups/freds-pos-<資料庫或帳號>-YYYYMMDD-HHMM.dump`（台北時間）。可用 `--output` 指定路徑。`backups/` 已列入 `.gitignore`。SQLite 則複製資料庫檔（副檔名 `.db`）。

Supabase 的 transaction pooler（埠 `6543`）無法可靠執行 `pg_dump`，腳本會直接結束，請改用 session pooler（埠 `5432`）或直連。`pg_dump` 主要版本比伺服器舊、或系統找不到 `pg_dump` 時也會結束並說明原因。

備份是唯讀操作：在終端機會先顯示目標，按 Enter 後才執行（Ctrl-C 可取消）；加上 `--yes`、或非終端機（例如腳本、測試）會直接開始。

還原會先清掉目標庫既有物件，請只對可丟棄的資料庫執行。指令裡不要寫入密碼：

```bash
# 備份（本機或 session pooler / 直連）
python scripts/backup_db.py --env-file .env.local
python scripts/backup_db.py --url postgresql://USER@127.0.0.1:5432/freds_pos --yes
python scripts/backup_db.py --output /tmp/freds.dump --yes

# 還原到可丟棄的資料庫
pg_restore --no-owner --clean -d postgresql://USER@127.0.0.1:5432/freds_pos backups/freds-pos-example-20260102-1530.dump
```

## 清空資料（`scripts/clear_db.py`）

這個指令會清空資料庫裡的營運資料，**永遠保留** `oauth_account`（Google 登入白名單／帳號）與 `alembic_version`（migration 版本）。可以用 `--only` 或互動選單只清一部分；沒指定範圍時，在終端機會出現選單，非 TTY（例如管線）則預設清全部，避免卡住。清空門市或據點後，需要重新建立才能繼續結帳。

預設是試跑，不會刪除任何資料。真正刪除時必須加上 `--execute`，並手動輸入畫面顯示的「帳號@host:port/資料庫名稱」（例如 `postgres.abcd1234fake@db.example.com:6543/postgres`）確認。正式與測試站若共用同一個 pooler 主機，會靠帳號（Supabase 為 `postgres.<project-ref>`）區分。沒有略過確認的開關；無法輸入確認字串時會安全中止。畫面與紀錄不會顯示資料庫密碼。

可選範圍：

- `orders`：訂單與付款（`checkout_order`、`checkout_order_item`、`checkout_payment`、`checkout_payment_change`）
- `customers`：會員（`customer`）
- `products`：商品與門市商品清單（`product`、`store_product`）
- `inventory`：庫存數量與異動紀錄（`product_inventory`、`inventory_receipt`、`inventory_movement`）
- `stores`：門市與門市商品清單（`store_branch`、`store_product`）
- `locations`：庫存據點（`inventory_location`）
- `sessions`：登入 session（`auth_session`）
- `all`：以上全部，以及資料庫裡其他未保留、未分組的資料表

若選到的資料表被其他未選資料表以非 `SET NULL` 的外鍵參照，會自動一併清空那些相依資料，並在計畫中說明原因。例如選 `products` 會帶入 `orders` 與 `inventory`；選 `locations` 會帶入 `stores` 與 `inventory`。只清 `customers`、保留訂單時，因為 `checkout_order.customer_id` 是 `ON DELETE SET NULL`，會改用 `DELETE`（PostgreSQL 不能只 `TRUNCATE customer`），訂單會留下且 `customer_id` 會被設成空值。

連線字串優先順序：`--url` ＞ `--env-file PATH`（明確指定時會覆寫環境變數，檔案不存在則結束）＞ 環境變數 `SQLALCHEMY_DATABASE_URI` 或 `DATABASE_URL` ＞ 專案根目錄的 `.env`。支援 `postgres://` 與 `postgresql://`。請在專案根目錄、已啟用虛擬環境後執行：

```bash
# 試跑：終端機會出現選單；非 TTY 則預設列出全部會清空的資料表
python scripts/clear_db.py

# 只清訂單（試跑）
python scripts/clear_db.py --only orders

# 只清會員：訂單會留下，customer_id 會被設成空值
python scripts/clear_db.py --only customers --execute

# 從指定的 env 檔讀連線字串，並用互動選單選擇範圍
python scripts/clear_db.py --env-file .env.local --interactive

# 指定連線字串並清空全部（除了帳號與 migration 版本）
python scripts/clear_db.py --url postgresql://USER@127.0.0.1:5432/freds_pos --all --execute
```

請只對可丟棄的資料庫執行 `--execute`，不要對正式環境誤跑。

## 匯入舊系統資料（`scripts/import_legacy_excel.py`）

正式切換時，把舊系統（Google Sheets）匯出的 Excel 匯入新系統。會讀五張工作表：

- `Product_Master` → 商品（`product`）：以貨號 `SKU` 完全相同為鍵。沒有就新增，有就更新品名、品牌、條碼、售價（`MSRP` → `list_price`）；`備註 (Note)` 有值才更新備註。`scale` 新增時留空。貨號空白的列拒絕；品名空白改用貨號並提醒；品牌空白填「無」；條碼空白填「00000000」；售價空白填 0。
- `Inventory_Snapshot` → 庫存（`product_inventory`）：把 `Current_Stock` 寫到 `--location`（預設系統地點「公司總倉」）。是「設定成」檔案數量，不是加上去，重跑不會重複加庫存。有變動的列會寫一筆類別「匯入」的庫存異動。舊系統的負數庫存預設設為 0（`--negative-stock zero|keep|skip`）。
- `Defect_Log` → 瑕疵庫存：依貨號加總數量，「設定成」預設退貨點的庫存。預設退貨點是預設門市綁定的退貨地點，找不到時用系統地點「退貨品」（`--defect-location` 可指定）。
- `Customer_Master` → 會員（`customer`）：以正規化後的手機為鍵。沒有手機的會員依工作表順序填入不重複的假號 `00000001`、`00000002`…（跳過資料庫已用的號碼）並在報告裡提醒，重跑時用姓名完全相同對回原本的假號；共用同一個 email 的會員全部拒絕並列在報告裡。舊系統等級、群組、運費設定寫進備註（`--no-customer-note` 可關掉）；會員等級與累計消費不會被改動。
- `Transaction_Log` → 歷史結帳單（`checkout_order` / `checkout_order_item` / `checkout_payment`）：一個 `Order_Group_ID` 一張單，單號沿用舊系統編號，重跑時已存在的單不會重複。渠道「官網」記在官網門市（`--online-store`），門市與 Wholesale-Pre 記在預設門市；時間視為台北時間，營業日用台北日期。付款方式對應：現金→現金、LinePay→LINE Pay、刷卡→信用卡、官網刷卡結帳→官網刷卡、官網貨到付款／賣貨便→貨到付款、匯款(中信)→轉帳(中信)、匯款(聯邦)→轉帳(聯邦)。Unpaid、Cancelled 與數量空白的品項略過；待出貨的單照樣匯入成完成單，備註寫「待出貨」。「(點數折抵)」品項標記點數折抵；低於建議價記為手動改價；高於建議價記為手動改價（加價，折讓為負，原價維持建議價）。找不到的貨號建立隱藏的佔位商品（已刪除狀態），沒有貨號的品項記在 `LEGACY-NO-SKU`。收銀員 id 固定 `legacy-import`、名稱用舊系統建檔人。歷史訂單**不扣庫存、不寫庫存異動、不改會員累計消費**，但會出現在日報表與會員訂單紀錄裡。匯總報告會列出訂單數、品項數、金額合計，並與舊系統營收欄＋運費對帳。

不匯入預購、進貨、`User_Master` 帳號、設定與點數；不會建立門市或庫存地點，也不會改門市商品清單。請先建好門市（預設門市與「官網」）與庫存地點再匯入。

預設是試跑：印出匯總報告（各類新增／更新／不變／拒絕筆數、拒絕原因與提醒的統計，並逐列列出失敗的列），同時寫一份逐列報告 CSV（`--report`，預設 `legacy_import_report_時間.csv`，含所有提醒），不寫入資料。加上 `--show-warnings` 會在畫面上也逐列列出有提醒的列。加上 `--execute` 才會寫入，必須手動輸入畫面顯示的「帳號@host:port/資料庫名稱」（例如 `postgres.abcd1234fake@db.example.com:6543/postgres`）確認。正式與測試站若共用同一個 pooler 主機，會靠帳號（Supabase 為 `postgres.<project-ref>`）區分。全部在同一個交易裡完成，失敗就整批復原，完成後再印一次匯入結果。有被拒絕的列時，`--execute` 預設不寫入；看過報告、確定要略過那些列，再加上 `--allow-rejects`。

其他選項：`--only products,stock,defects,customers,orders`（只匯入部分）、`--online-store 名稱`、`--vip-price-column none|Price_A_Std|Price_A_Bulk|Price_B`（預設不寫 VIP 價）、`--default-brand`、`--default-barcode`、`--operator 名稱`。連線字串的優先順序與 `clear_db.py` 相同（`--url` ＞ `--env-file` ＞ 環境變數 ＞ `.env`），畫面與紀錄不會顯示資料庫密碼。報告裡的手機只顯示末三碼。

```bash
# 試跑：看會匯入幾筆、哪些列失敗
python scripts/import_legacy_excel.py old.xlsx

# 正式切換：先清空測試資料，再試跑、確認報告後寫入
python scripts/clear_db.py --env-file .env.prod --only orders,customers,products,inventory --execute
python scripts/import_legacy_excel.py old.xlsx --env-file .env.prod --report report.csv
python scripts/import_legacy_excel.py old.xlsx --env-file .env.prod --allow-rejects --execute

# 只匯入商品與會員，畫面上列出所有提醒
python scripts/import_legacy_excel.py old.xlsx --only products,customers --show-warnings

# 指定庫存地點與瑕疵退貨點
python scripts/import_legacy_excel.py old.xlsx --location 公司總倉 --defect-location 退貨品
```

## 測試

預設使用一個暫存的 SQLite 檔，不需要另外準備資料庫。沒有設定 `TEST_DATABASE_URI` 時就是這個預設，既有的 CI 不用改：

```bash
pytest
```

庫存地點的外鍵在 PostgreSQL 上會一直生效。SQLite 只在個別測試打開 `PRAGMA foreign_keys` 時才檢查。要用 PostgreSQL 跑同一套測試，準備一個可丟棄的資料庫，再設定 `TEST_DATABASE_URI`。不要把正式資料庫的連線字串放在這裡。

```bash
TEST_DATABASE_URI=postgresql://USER:PASSWORD@127.0.0.1:5432/freds_test pytest
```

`postgres://` 與 `postgresql://` 都會轉成 `postgresql+psycopg2://`。
