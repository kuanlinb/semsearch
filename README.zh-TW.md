# SemSearch

[English](README.md) · **繁體中文**

**用一句話描述，就能在 Mac 上找到檔案和 App，什麼語言都可以。**

Spotlight 要記得檔名裡的字才找得到。SemSearch 看得懂意思，就算完全不記得檔案叫什麼也找得到。全部在你的 Mac 上執行，檔案和搜尋內容都不會上傳。

[![SemSearch 示範：「our Japan trip plan」Spotlight 找不到，SemSearch 找到 Kansai_2026.md](docs/demo-video.jpg)](https://youtu.be/FPExL5MBMQY)

**[▶ 在 YouTube 看示範影片](https://youtu.be/FPExL5MBMQY)**（有聲音）

## 它能做什麼

| 你打的字 | 它找到的 | Spotlight 為什麼找不到 |
|---|---|---|
| 房租多少 | 存成 `Document (3).txt` 的租約 | 檔名和內文都沒有「房租」 |
| 車險什麼時候要續約 | `scan_0042.pdf`（一份 motor vehicle policy） | 它比對的是意思，不是字 |
| beef noodle soup recipe | `紅燒牛肉麵.md` | 英文問、中文檔 |
| 寫筆記的 app | 備忘錄、Goodnotes、OneNote | 它知道每個 App 是做什麼的 |
| 垃圾桶 | 垃圾桶 | 常用位置也找得到 |

| 英文問題找到叫 `Document (3).txt` 的租約 | 中文問題找到英文 PDF（中文介面） |
|---|---|
| ![“how much is my rent” 找到 Document (3).txt](docs/screenshot-en.png) | ![「車險什麼時候要續約」找到 scan_0042.pdf](docs/screenshot-zh.png) |

*（影片和截圖用的都是 [`demo/`](demo) 資料夾裡的虛構範例檔案。）*

## 安裝

**需要**：M1 以後的 Mac（Apple 晶片）、macOS 14（Sonoma）以上、約 2 GB 空間。
Intel 的 Mac 搭配 macOS 13（Ventura）以上也能用，但建索引會慢好幾倍，也不能用需要 PyTorch 的選用功能（`"embed_backend": "torch"`、重新排序）。
Intel 的 Mac 請用下面的「從原始碼安裝」，並先裝好 Python 3.11 到 3.13，例如從 [python.org](https://www.python.org/downloads/macos/) 下載；Homebrew 已經不提供 Intel Mac 的 Python。

**用 [Homebrew](https://brew.sh) 安裝**（一行；Apple 晶片加 macOS 15 以上不用裝 Xcode 工具）：

```bash
brew install kuanlinb/tap/semsearch && semsearch-install
```

**或從原始碼安裝**（要先執行一次 `xcode-select --install`）：

```bash
git clone https://github.com/kuanlinb/semsearch.git
cd semsearch
./install.sh
```

裝好後，**macOS 詢問能不能讀取「文件」「桌面」「下載項目」時，按「允許」。**

這樣就好了。之後每次登入會自動啟動。接下來會發生的事：

- 第一次會下載語言模型（約 600 MB，只下載一次）。
- **幾分鐘內就能用檔名搜尋**，16 萬個檔案大約 15 分鐘。讀完所有文件的內文要比較久，資料少的話幾分鐘，16 萬個檔案大約 2 小時，期間可以照常搜尋。
- 更新：`brew upgrade semsearch && semsearch-install`，或 `git pull && ./install.sh`。
- 移除：`semsearch-uninstall`（再執行 `brew uninstall semsearch`），或 `./uninstall.sh`。
- 從原始碼安裝的話，`semsearch` 資料夾請不要移動或刪除，App 會從那裡執行。

> 從原始碼安裝需要 Python 3.11 到 3.14。安裝程式說版本不合時，執行 `brew install python@3.13`（或安裝 [uv](https://github.com/astral-sh/uv)）後，再跑一次 `./install.sh`。
> 已經直接 `brew uninstall semsearch`、沒先跑 `semsearch-uninstall`？看[清掉剩下的東西](docs/troubleshooting.md#removing-what-is-left)。

## 怎麼用

按 **⌥ Space**（Option＋空白鍵），用自己的話描述要找的東西，按 **↩** 開啟。

| 按鍵 | 功能 |
|---|---|
| ↩ | 開啟檔案或 App |
| ⌘ ↩ | 在 Finder 顯示 |
| ⌘ Y | 快速查看 |
| ⌘ C | 拷貝檔案（在 Finder 貼上是檔案，在文字裡貼上是路徑） |
| ⌥ ⌘ C | 拷貝路徑 |
| Tab | 展開同資料夾的其他結果 |
| ⌘ 1 – ⌘ 6 | 只看文件、PDF、簡報和試算表、圖片或資料夾（⌘ 1 是全部） |
| ⌘ F | 用同一句話在 Finder 搜尋 |
| ↑（搜尋框空白時） | 叫出之前搜過的字，再按 ↑ 往前找 |
| Esc | 清空搜尋，再按一次關閉 |

**小技巧**

- 像跟朋友說話一樣描述：「上課講 attention 的投影片」「新筆電的收據」。
- 加上類型字可以縮小範圍：「…pdf」「…簡報」「…資料夾」「…app」。
- 用中文問、檔案是英文也找得到，反過來也可以。
- 想用 ⌘ 空白鍵？可以[把 Spotlight 的快捷鍵讓出來](docs/troubleshooting.md#use-space-instead-of-spotlight)，Spotlight 改用鍵盤上的 🔍 鍵開。
- 按 ⌥ Space 沒反應？通常是別的 App 佔用了這個快捷鍵，點選單列的 SemSearch 圖示或搜尋框右邊的齒輪，在「快捷鍵」裡換一個就好。選單列看不到圖示的話，從「應用程式」資料夾再打開一次 SemSearch，搜尋框就會出現（[詳細說明](docs/troubleshooting.md#space-does-nothing)）。
- 也可以從選單列的放大鏡圖示、瀏覽器 `http://127.0.0.1:8799`（同一台 Mac 的其他帳號是 8800、8801…），或終端機 `ss "你的問題"` 來搜尋。
- 介面語言跟著系統：支援英文、繁體中文、簡體中文、日文、韓文，其他語言顯示英文。

## 特色

- **會讀內文**：PDF、Word、PowerPoint、Excel、Markdown、純文字、Jupyter 筆記本，連截圖和掃描版 PDF 裡的字也讀得到。很長的文件大約只讀前 10,000 個字元（[限制](docs/troubleshooting.md#limitations)）。
- **用途找 App**：打「截圖」會找到截圖 App，打「開視訊會議」會找到 FaceTime。
- **什麼語言都可以**：中文問找到英文檔，英文問找到中文檔。
- **聽得懂時間和來源**：打「上週 LINE 傳來的報價單」，只會在上週從 LINE 收到的檔案裡找。搜尋框會顯示條件標籤，按 ✕ 就取消條件。
- **直接標出答案**：結果裡會把回答你問題的那一句標出來，檔案是別的語言也一樣；PDF 還會標出第幾頁。
- **介面支援五種語言**：英文、繁體中文、簡體中文、日文、韓文，跟著系統切換。歡迎[幫忙翻譯其他語言](l10n/README.md)。
- **越用越準**：常打開的檔案會往前排，紀錄只存在你的 Mac。
- **自動保持最新**：在任何建索引的資料夾裡新增、修改、搬移或刪除檔案，大約一分鐘後就反映在搜尋結果。
- **雲端硬碟**：iCloud、OneDrive、Google Drive、Dropbox 裡只在雲端的檔案，只用檔名找，不會下載。
- **隱私**：全部在你的 Mac 上執行。也可以選擇用你另一台有顯示卡的電腦幫忙[重新排序](remote/README.md)，讓結果更準。

## 找得準不準

[`eval/lookalike`](eval/lookalike) 是一組測試資料：249 個虛構的檔案，每個主題都有長得很像的檔案（三份租約、三份汽機車保單、18 個月的水電帳單），再配上 76 個問題。用預設模型（bge-m3，int8，不加重新排序）在 M4 的 Mac 上測的結果：

| 問題 | 正確檔案排第一 | 排在前三 |
|---|---|---|
| 全部 76 題 | 60 | 69 |
| 中文問、英文檔（12 題） | 5 | 8 |
| 英文問、中文檔（15 題） | 9 | 13 |

數字出自 [`onnx-int8.json`](eval/lookalike/results/onnx-int8.json)，是 2026 年 10 月跑的，沒有每一版都重測。檔案都是編出來的，用在你自己的檔案上可能更好，也可能更差。其他類型的題目、加上重新排序的結果，以及自己重跑的指令，都在[測試資料的說明](eval/lookalike/README.md)（英文）。

## 進一步了解

以下文件目前是英文：

- [設定](docs/configuration.md)：加入資料夾、排除路徑、關閉文字辨識、更改連接埠
- [運作方式](docs/how-it-works.md)：架構圖、搜尋流程、模型怎麼選的
- [限制、移除與開發](docs/troubleshooting.md)
- [安全性](SECURITY.md)與[更新紀錄](CHANGELOG.md)

**歡迎一起參與**，翻譯介面、補充 App 用途說明都很有幫助，詳見 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 授權

MIT，見 [LICENSE](LICENSE)。
