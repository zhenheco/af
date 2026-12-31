## 使用者偏好（自 magpie 記憶搬入，2026-12-09）

### 規則

- af 專案的 skills/af/SKILL.md 約定：本 repo 的 skills/af/SKILL.md 是完整版，一律透過本 repo 的 PR 修改。magpie Library 的副本（$HOME/.config/magpie/library/skills/af/SKILL.md）與 CC Cli 的副本（擁有者 vault 的 agents-skills/af/SKILL.md）是另外改寫的精簡版，只有這兩份必須彼此逐位元組相同；不可用本 repo 的版本覆蓋它們。（取代 2026-11-13 的舊規則；記錄於 2026-12-26）
- af 專案命名決策：擁有者於 2026-11-12 決定專案名稱統一為「af」，移除第二個名稱「af-lite」（文件、程式碼、路徑皆是）。目錄與檔名未更名、行為不變。之後文件與程式碼不得再出現 af-lite。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）
- af 專案 gate 自動合併規則（2026-11-06 起）：已完成的 flow 由 gate 自動合併，但付款類 diff 一律留給擁有者決定；合併後刪除遠端分支時，刪除以已證明的 SHA 為租約（leased）；推送過的分支絕不視為已合併。gate merge 會用 --match-head-commit 做 squash merge，合併後自動移除 flow 的 worktree 與分支（2026-11-12）。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）
- af 專案 cleanup 規則（af cleanup --worktrees）：對 active flow，cleanup 本身不刪任何東西，只判斷是否關閉紀錄，移除走既有的 completed-flow 路徑 remove_flow(repo, id)。關閉條件須有 PR 證明：分支存在時，MERGED 的 PR 必須正好在本地分支 tip，且 worktree 乾淨、HEAD 在該 tip；分支已消失時，MERGED PR 的 head 分支須為 af/<id> 且無已註冊的 worktree。所有條件在 edit_flow 鎖內由 closing_blocker 一次判定（gh 查詢在鎖外）。對 active flow，祖先關係（ancestry）絕不算合併證明（剛開始、無 commit 的 flow 是 base 的祖先）；completed flow 仍可用祖先證明。被否決的方案：用 expected_tip 參數搭配 git update-ref -d 再 detach HEAD，因為可能讓 commit 變成不可達，remove_flow 因此還原為 a759587 的形式。文件不得宣稱「commit 永不遺失」，只能說關閉 active flow 不刪除任何東西、移除沿用 completed-flow 路徑與其檢查、已 commit 到 flow 分支的工作由原子 compare-and-delete 保留。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）

### 做法

- af 專案測試約定：離線 unittest 套件以 `bash tests/run.sh` 執行（包裝 tests/run.py，預設同時跑 3 份、每份各用自己的暫時 HOME 跑 unittest discover，AF_TEST_JOBS 可改份數）；測試用拋棄式 git repo（core.hooksPath 設為空目錄），PATH 放假的 gitleaks 與 test-runner（記錄到 $TEST_LOG），絕不呼叫真的 pi、codex、claude、gh。每個 review 找出的 bug 都要補回歸測試（集中在 test_review_regressions.py）；每個新增 commit 的測試必須斷言該 commit 仍可達（reachable）。Reviewer 必須與 writer 不同公司（selection 強制），僅當所有候選都與 writer 同公司才允許同公司審查。（why：從 Hindsight 知識頁 Conventions and patterns 萃取（2026-11-13）；記錄於 2026-11-13）

### 事實

- af 專案設定規則：global baseline（~/.config/af/af.config.json）的 high_risk_paths 與專案清單採「聯集、last-match 語意」合併（2026-10-20 修訂，先前「前置（prepend）」的說法已失效）；只合併 high_risk_paths；專案 config 省略 roles 時繼承全域 roles（2026-10-31）；全域 config 存在但無效或不可讀時 fail closed。Claude candidate 的 base_sha 以外，base_url（僅 https）與 api_key_command 為選填，但要用就須同時設定，key 指令失敗、空輸出或逾時則該次嘗試在 CLI 啟動前失敗（2026-10-25 修訂）。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）
- af 專案信任模型：README 定位 worker 為「可信但會犯錯」，防護針對失誤而非惡意 worker。範圍外：不防惡意 worker、af 不輪詢 CI（只有 gate merge 步驟會合併）。已知限制：pi 與 claude 的工具設定無法完全把檔案工具限制在 worktree 內（Claude 的 user settings、hooks、file tools 皆未受限）。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）
- af 專案踩坑（2026-10-26）：真實的 quota 中止訊息沒有符合任何已設定的 pattern，導致 failover 從未觸發。因此 lib/dispatch.py 內建 pattern（usage limit、quota will reset、rate limit exceeded、429 too many requests、insufficient_quota、quota exceeded）套用於 stderr 最後 20 個非空行；自訂 pattern 仍比對整個 stderr。failover 只在 worktree HEAD 與 ignored+untracked 狀態都沒變時才安全，否則 dispatch 停止；全部候選都 quota 中止則回 waiting_for_quota（exit 75）。（why：從 Hindsight 知識頁 Key decisions and rationale 萃取（2026-11-13）；記錄於 2026-11-13）
