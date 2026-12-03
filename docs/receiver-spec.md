# VIDAS KUBE 接收程式規格

## PRD 使用需求

檢驗人員透過 Windows 桌面程式查看 VIDAS KUBE／BCI Connect 傳出的檢體結果。設備管理者提供 FTP 連線設定，操作者可將 LIS 檢驗要求 XML 放入待送資料夾。操作者可在報告頁查看檢體條碼、病歷號、檢驗項目、結果與單位、狀態及接收時間，並透過連線日誌辨識待重試與待確認的檔案。

## SDD 程式設計

程式是 FTP 用戶端，預設使用埠 21、被動模式與 30 秒輪詢。連線設定在儲存時驗證，包含密碼在內的設定只在本次執行期間有效。操作步驟與人工核對方式見[使用說明](../02_使用說明/README.md)。

**收件與索引。** 每輪先從伺服器 `/upload` 下載結果 XML，再處理送單。可解析的原始 XML 以原子替換方式存入 `資料/結果`。單一格式錯誤會記錄並在下一輪重試，同輪仍可處理後續結果與待送要求。

報告頁讀取 `資料/結果資料.jsonl`。開始連線時會先以本機原始 XML 補建索引，連線後每輪亦可恢復索引寫入失敗。程式按檔名與 XML 內容去重，保留可解析的舊列，略過損壞列，從現存原始 XML 補回缺列。檔案狀態相同時略過重讀內容，需補登或修復時以原子替換更新索引。若本機仍有有效的同名原始 XML，程式會略過該遠端檔案。

**送單與封存。** `待送檢驗要求` 中的 XML 驗證失敗時留在原處。驗證成功後，程式先將檔案移入 `待確認`，比對內容仍與驗證時相同，才以 FTP `STOR` 傳至伺服器 `/download`。

| 本機狀態 | 觸發條件與後續處理 |
| --- | --- |
| `待確認` | 上傳前暫存。檔案內容不符、FTP 拒絕或中斷，或成功後無法記錄本機狀態時，原檔留在此處等人工核對。程式記錄狀態，需人工核對後才能再次排入上傳。 |
| `待封存` | FTP 回覆上傳成功，且已記下本機狀態。封存若失敗，下輪只重試本機封存。 |
| `已送出` | 已完成本機封存。有同名封存檔時使用工作編號區分。 |

同名要求仍在「待確認」或「待封存」時，新的同名待送檔會暫停上傳。FTP 成功只代表檔案已交付 FTP 伺服器。儀器是否受理須由設備端紀錄確認。實作見[接收程式](../01_程式/vidas_kube_receiver.pyw)。

程式收到停止指示後會停止啟動新的上傳，已開始的上傳依原流程記錄狀態。若指示到達時檔案已暫存、上傳尚未開始，程式嘗試放回待送資料夾。放回失敗時會記錄在日誌並保留原檔。

## TDD 測試設計與驗收

使用含 Tkinter 的 Python，從 Repo 根目錄執行 `python -m unittest discover -s tests -v`。下列驗收使用假 FTP、暫存資料夾及故障注入。測試來源見[回歸測試](../tests/test_receiver.py)。

| 驗收情境 | 既有測試 |
| --- | --- |
| 壞 XML 之後，正常結果可入索引，同輪可送單 | `test_invalid_xml_does_not_block_later_result_or_outbound_poll` |
| 原始 XML 在索引寫入失敗、FTP 離線、舊索引損壞或索引剛寫入即被移除時仍可補回 | `test_recovers_original_file_after_index_write_failure_and_restart`<br>`test_local_index_recovers_on_start_even_if_ftp_is_unavailable`<br>`test_torn_legacy_index_rebuild_keeps_good_rows_and_drops_replays`<br>`test_next_poll_recovers_index_removed_immediately_after_commit` |
| 本機原始 XML 移除後，可下載同名新內容並保留新舊索引列。輪詢略過未變檔案，有變更或寫入失敗時重新處理 | `test_reused_result_filename_keeps_old_and_new_content`<br>`test_idle_poll_skips_raw_reads_but_changed_files_and_failed_writes_retry` |
| FTP 回覆中斷或無法落本機紀錄時保留待確認。已確認的上傳遇到封存失敗時只重試封存 | `test_lost_stor_reply_retains_original_and_blocks_same_name`<br>`test_acknowledged_stor_without_local_receipt_stays_pending_confirmation`<br>`test_successful_stor_is_not_repeated_after_archive_failure` |
| 驗證後變動的檔案不會上傳。同一行程的兩個接收執行緒同時讀到同一份待送檔時，只上傳一次 | `test_request_changed_after_validation_is_not_sent`<br>`test_competing_workers_only_transfer_the_same_queued_file_once` |
| 下載或暫存期間停止時保留待送要求。同名新檔受保護，已啟動的上傳仍完成本機狀態更新 | `test_stop_during_result_download_never_starts_an_upload`<br>`test_stop_after_staging_restores_the_unsent_request`<br>`test_stop_after_staging_does_not_overwrite_new_same_name_file`<br>`test_stop_during_upload_finishes_inflight_job_only` |

**實機未驗證。** 以上測試覆蓋本機收送與檔案恢復。報告頁欄位與 BCI Connect 實際收送仍待用實機資料驗證，KUBE 受理狀態須核對設備端紀錄。
