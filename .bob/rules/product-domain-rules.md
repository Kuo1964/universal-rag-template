---
description: 產品領域邊界與 CLI/術語防護規則（依據目前啟用之 profiles/<ACTIVE_PROFILE>.yaml 動態維護）
globs: "**/*"
alwaysApply: true
---

# 產品領域防護規則 (Product Domain Rules)

本檔案定義目前啟用產品線的領域邊界、同義詞與指令規範，會隨著 `profiles/<ACTIVE_PROFILE>.yaml` 切換或透過 `init-product-rag` 技能自動更新。

## 預設通用模式 (`profiles/default.yaml`)
* **適用範圍**：任何放入 `raw_data/pdfs/` 的產品手冊與 `raw_data/web_urls.txt` 中的技術文件網站。
* **網站爬取策略**：預設採同網域且同路徑前綴遞迴擷取（無特定產品字詞限制），並自動清理導覽列轉為乾淨 Markdown 寫入雙軌索引。
* **指令與規格約束**：回答任何產品指令或架構邊界時，必須以 `search_kb` 檢索回傳之文檔與當前 `profiles/<ACTIVE_PROFILE>.yaml` 所列之 `domain_guardrails` 與 `cli_validation` 為最高準據。
* **切換新產品提示**：若要客製化專屬產品線，請執行 `init-product-rag` 技能建立新的 YAML 設定檔並於 `.env` 更新 `ACTIVE_PROFILE`。

## 目前啟用：IBM SAN Volume Controller and FlashSystem (`profiles/flashsystem.yaml`)
* **適用範圍**：IBM FlashSystem 5000 / 7000 / 9000 系列與 SAN Volume Controller (SVC)，Storage Virtualize 8.4.x ~ 9.2.x，來源為 `ibm.com/docs/en/flashsystem-*` 與 `sanvolumecontroller`。
* **CLI 防幻覺**：僅可使用 Profile `allowlist` 內的指令；`chnodeip`、`lserrorlog`、`lserrorevent`、`lsdate`、`importvdisk`、`mkstoragepartition`、`lsstoragepartition` 為廢棄或不存在，需改用 `chportethernet / cfgportip`、`lseventlog`、`showtimezone / lstimezones`、`mkvdisk -image`、`mkpartition`、`lspartition / lsgridpartition`。
* **硬體與架構邊界**：
  * NVMe 控制機箱無原生 SAS 連接埠，連接 SAS 擴充櫃需對稱選配 PCIe SAS 介面卡。
  * 單一 VDisk 的 Volume Mirroring 最多 2 個 Copies。
  * 跨系統 Volume Mobility（8.4.2+）無需 Remote Mirroring 授權；Policy-Based Replication 演練使用 `chvolumegroupreplication`。
* **版本提醒**：不同版本（8.4 ~ 9.2）與不同機型（5x00 / 7x00 / 9x00 / SVC）的指令與功能可能不同，回答時必須標明所依據的版本與來源。
* **來源標註**：每一條技術論點與 CLI 段落末尾必須標註 `[來源: ...]`。
