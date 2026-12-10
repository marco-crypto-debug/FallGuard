# FallGuard — 長者居家跌倒守護與單雲台 AI 追蹤系統

FallGuard 整合 Raspberry Pi 5 本地 NCNN 邊緣推論、STS 串列雙軸雲台人員鎖定追蹤、Cloudflare Workers + Durable Objects 即時中繼，以及支援 PWA 與手機網頁推播／警報音效的繁體中文網頁控制台。

---

## 1. 系統架構與模型整合

### 遠端線上服務（Cloudflare）
- **網頁控制台（Web Console）**：`https://fallguard-web.marcoattck.workers.dev`
- **即時中繼服務（Relay Worker）**：`https://fallguard-relay.marcoattck.workers.dev`

### Raspberry Pi 5（`HKUAI`）模型與硬體配置
- **人體／人頭追蹤模型**：`/home/group4/gimbal/best_ncnn_model`（沿用既有 `head` / `helmet` 偵測模型，維持低延遲穩定單人鎖定追蹤）
- **自訓練跌倒偵測模型**：`/home/group4/gimbal/fall_best_ncnn_model`（由 `/Users/marco/Downloads/results/best.pt` 轉出，支援類別 `Fall Detected`、`Sitting`、`Walking`）
- **姿態幾何對照模型**：`/home/group4/gimbal/yolo11n-pose_ncnn_model`（COCO 17 關鍵點，搭配軀幹傾角、長寬比、高度壓縮比與下降速度之時序融合分類器，用於評測對照與 `pose` / `hybrid` 模式）
- **雲台串列控制**：`/dev/ttyUSB0`、鮑率 `115200`、`pan_dir = -1`、`tilt_dir = -1`（中心點 `2048`）
- **攝影機裝置**：`/dev/video0`

---

## 2. 一鍵啟動與部署指令

### 本機一鍵啟動（建議使用）
```bash
# 部署 Worker + Web 控制台、重啟 Pi 代理、檢查連線並開啟瀏覽器控制台
./start_all.sh

# 若已完成雲端部署，僅重啟 Pi 並檢查狀態（不自動開啟瀏覽器）
./start_all.sh --skip-deploy --no-open
```

### 部署至遠端 Raspberry Pi
```bash
# 停止舊程序、上傳 pi/*.py 與 start_fallguard.sh、上傳並保留既有追蹤模型、匯出 NCNN 模型並啟動
./scripts/deploy_pi.sh
```

### 在 Raspberry Pi 本機直接啟動／重啟
```bash
bash /home/group4/gimbal/start_fallguard.sh
```

---

## 3. 網頁控制台操作流程

1. **預覽與目標框判讀（黃框／綠框）**：
   - 未開始追蹤前（預覽模式）：畫面中**所有**偵測到的人臉／頭部皆以**黃色框**標示，而最接近畫面中心點、即將被鎖定追蹤的候選目標則以**綠色框**標示。
   - 開始追蹤並鎖定目標後：雲台會持續跟隨該單一鎖定人員，鎖定目標的人臉框及其關聯的全身邊界框與姿態標籤（如 `Fall Detected`、`Sitting`、`Walking`）皆以**綠色框**標示，畫面中其餘非鎖定人員則維持**黃色框**標示。
2. **切換鎖定對象（重新選擇目標）**：
   - 若畫面有多人或需要重新挑選主要追蹤對象，點擊控制台上的 **「重新選擇目標」** 按鈕（發送 `reselect_target`），雲台會解除目前鎖定並重新選擇最明確的單一人員進行鎖定。
3. **手動啟動跌倒偵測（4 態同步按鈕）**：
   - 確認雲台置中與追蹤穩定後，點擊 **「開始偵測跌倒」** 按鈕手動啟動偵測：
     - `待機中`：**「開始偵測跌倒」**（僅執行追蹤，不觸發跌倒警報）
     - `監察中`：**「停止偵測跌倒（監察中）」**
     - `疑似跌倒倒數`：**「偵測到疑似跌倒（倒數 Xs）」**
     - `警報觸發`：**「已觸發跌倒警報！（點擊停止／重設）」**
4. **啟用手機推播與警報音效**：
   - 點擊 **「啟用手機推播與警報音效」** 授權瀏覽器通知並註冊 Service Worker（`sw.js`）Web Push 訂閱，同時解鎖 Web Audio 雙音緊急警報音效；iOS Safari 請依提示先「加入主畫面」以啟用背景推播。
   - 可使用 **「測試推播與音效」** 與 **「靜音警報音效」** 進行即時測試與消音。

---

## 4. 測試與模型評測指令

### 單元與整合測試（本機執行）
```bash
# Pi 雲台控制、目標鎖定與跌倒偵測模組測試
python3 -m unittest tests/test_pi_gimbal_and_detector.py

# Cloudflare Worker 中繼、狀態機與 RFC 8291/8292 Web Push 測試
node tests/test_worker_relay.mjs

# 網頁控制台與 PWA Service Worker 合約測試
node tests/test_web_console.mjs
```

### R3 跌倒偵測模型評測對照（Ablation & Pi 5 實機測試）
```bash
# 模式 A：本機確定性合成場景對照評測（比較 head_heuristic、pose_bbox_only、fallguard_pose_temporal、custom_fall_yolo）
python3 pi/benchmark_fall.py --synthetic

# 模式 B：在 Raspberry Pi 5 實機執行 NCNN 攝影機延遲與偵測評測（需先停止佔用 /dev/video0 的 fall_guard.py）
/home/group4/gimbal/.venv/bin/python /home/group4/gimbal/benchmark_fall.py \
  --live-camera --frames 60 \
  --model /home/group4/gimbal/best_ncnn_model \
  --fall-model /home/group4/gimbal/fall_best_ncnn_model \
  --pose-model /home/group4/gimbal/yolo11n-pose_ncnn_model

# 模式 B（影片資料夾評測）：以實拍影片驗證準確率、誤報率與推論延遲
/home/group4/gimbal/.venv/bin/python /home/group4/gimbal/benchmark_fall.py \
  --video-dir /path/to/videos
```
