---
name: git-sync
description: 檢查 GitHub 上所有分支的進度，把本機沒有的、落後的分支同步下來；會衝突或兩邊各自有新 commit 時先預演、列出衝突，讓使用者決定怎麼處理
argument-hint: [不給 = 檢查並同步全部；給分支名 = 只處理那幾個]
disable-model-invocation: true
---

把 GitHub（`origin`）上的分支同步到本機。

使用者補充說明：$ARGUMENTS

## 鐵則

- **安全的動作直接做**：`git fetch`、建立本機還沒有的分支、純快轉（本機只落後、沒有自己的 commit）。這些不會弄丟任何東西。
- **以下每一次都先問使用者**：合併（兩邊各有新 commit）、刪除本機分支、`git stash`、切換分支（工作目錄不乾淨時）。
- **絕對不做**：`git push`（推上去用 `/commit-push`）、`--force`、`reset --hard`、`rebase`、`git checkout -- <檔案>` / `git restore`（會丟掉使用者沒提交的修改）、自己挑衝突的哪一邊。
- 合併的 commit 訊息用 git 預設的，不加任何 AI 署名。

## 1. 抓最新狀態

```bash
git fetch --prune origin
git branch --show-current
git status --short
```

工作目錄有未提交的修改 → 記下來，回報時列出。這會限制「目前所在的分支」能做什麼（見第 2 步），**其他分支照樣可以同步**。

## 2. 每個分支分類

對 `origin/*` 的每個分支（略過 `origin/HEAD`）和每個本機分支，算：

```bash
git rev-list --count <本機>..origin/<分支>   # 本機落後幾個
git rev-list --count origin/<分支>..<本機>   # 本機領先幾個（還沒推）
```

| 狀況 | 怎麼判斷 | 做什麼 |
|---|---|---|
| 本機沒有 | 沒有 `refs/heads/<分支>` | 直接建立並追蹤：`git branch --track <分支> origin/<分支>`（不切換、不動工作目錄） |
| 一樣 | 落後 0、領先 0 | 不用動 |
| 只落後 | 落後 > 0、領先 0 | 快轉，見下 |
| 只領先 | 落後 0、領先 > 0 | 不動。回報「本機有 N 個 commit 還沒推」，建議 `/commit-push` |
| 兩邊都有新的（分岔） | 落後 > 0、領先 > 0 | **先預演，再問**，見第 3 步 |
| 遠端已刪除 | 本機分支的 upstream 是 `[gone]`（`git branch -vv`） | 不動。列出來問要不要刪本機分支（只用 `git branch -d`，不用 `-D`） |
| 只在本機 | 沒有 upstream、遠端也沒有 | 不動。回報「只在本機，還沒推上 GitHub」 |

**快轉的做法**：

- 不是目前所在的分支：`git fetch origin <分支>:<分支>`（git 只在能快轉時才更新，不能就拒絕，不會動工作目錄）。
- 目前所在的分支：`git merge --ff-only origin/<分支>`。
  - 工作目錄有修改、而且遠端改到同一批檔案 → git 會拒絕。**不要 stash、不要丟修改**，停下來回報是哪些檔案，問使用者要先 commit（`/commit-push`）、先 stash，還是這個分支先不同步。

## 3. 分岔的分支：先預演，再問

不動任何檔案，先看合併會不會衝突：

```bash
git merge-tree --write-tree --name-only <本機分支> origin/<分支>
```

- exit 0 → 不會衝突。
- exit 1 → 會衝突。輸出第一行是 tree id，接著到空行為止是衝突的檔案，空行之後是 `CONFLICT (content): …` 這類說明（衝突種類，例如兩邊都改、一邊刪一邊改）。

每個分岔的分支都整理成這樣問使用者（用 AskUserQuestion，一個分支一題）：

```txt
<分支>：本機有 A 個 commit 沒推，GitHub 上有 B 個 commit 本機沒有
  本機的：  <git log --oneline origin/<分支>..<分支>>
  GitHub 的：<git log --oneline <分支>..origin/<分支>>
  預演結果：不會衝突 ／ 會衝突：<檔案清單>
```

選項：

1. **合併**（推薦，沒衝突時）：把 GitHub 的進度合進本機，兩邊的 commit 都保留。
2. **先不處理**：本機維持原樣，之後再說。
3. **看差異再決定**：對每個衝突檔案跑 `git diff <分支>...origin/<分支> -- <檔案>` 和 `git diff origin/<分支>...<分支> -- <檔案>`，用白話說明兩邊各改了什麼，再問一次。

使用者選合併：

- 這個分支不是目前所在的分支，又要切過去才能合併，而且工作目錄不乾淨 → 先問要 commit 還是 stash，不要自己決定。
- 乾淨的話：`git switch <分支>` → `git merge origin/<分支>`。
  - 沒衝突 → 完成，回到原本的分支。
  - 有衝突 → 停在衝突狀態，**不要自己解**。用 `git diff --name-only --diff-filter=U` 列出檔案，對每個檔案說明「本機這邊是…，GitHub 那邊是…」，問使用者每個檔案要：
    - 用本機的（`git checkout --ours <檔案>`）
    - 用 GitHub 的（`git checkout --theirs <檔案>`）
    - 兩邊都要、由使用者口述怎麼合 → 照使用者說的改，改完給使用者看結果
    - 放棄這次合併（`git merge --abort`，回到合併前的樣子）
  - 全部檔案都決定後：`git add <檔案>`（逐一加）→ `git commit --no-edit`。改到的 `.py` 跑 `python3 -m py_compile`。
- 最後切回使用者原本所在的分支。

## 4. 回報

```txt
目前分支：<分支>   未提交修改：<有／無，列檔案>

| 分支 | 本機落後 | 本機領先 | 做了什麼 | 還要你處理 |
```

「做了什麼」只用：`新建`、`已快轉`、`已合併`、`一樣`、`沒動`。
最後一行：本機現在和 GitHub 一致的分支有幾個；還有哪些要使用者處理（沒推的、分岔先不處理的、遠端已刪的）。
本機有分支領先 GitHub → 提醒用 `/commit-push` 推上去；分支已經合進 main → 提醒 `/merge-check 清理`。
