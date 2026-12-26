# Configuration

[← Back to README](../README.md)

Optional `~/.semsearch/config.json` (any subset of these keys):

```json
{
  "extra_roots": ["~/Notes", "~/Papers"],
  "names_only_roots": ["~/code"],
  "exclude_substrings": ["/private/", "secret"],
  "reranker": "BAAI/bge-reranker-v2-m3"
}
```

| Key | Default | Meaning |
|---|---|---|
| `roots` | Documents, Desktop, Downloads, File Provider drives, iCloud Drive, Applications folders | Folders to index. Setting it **replaces** the default list. A folder taken out leaves the index after two full scans at least an hour apart. If that is more than half of the index (and at least 200 entries), everything is kept, in case of a typo; `.venv/bin/python -m semsearch.indexer --full` rebuilds without it. |
| `extra_roots` | `[]` | Added to `roots`; the easy way to add a folder. |
| `hot_roots` | Downloads, Desktop | Rescanned every 30 min, besides the file watcher (every folder in `roots` is watched and a change is indexed within about a minute). Must also be in `roots`. |
| `names_only_roots` | `[]` | Index file names only, never read contents. Not watched (code changes all the time): rescanned every 30 min. |
| `exclude_substrings` | `[]` | Skip files and folders whose full path contains any of these. |
| `model` | `BAAI/bge-m3` | Embedding model. **Changing it rebuilds the whole index.** |
| `embed_backend` | `"onnx"` | `"onnx"`: bge-m3 quantized to int8 on ONNX Runtime, no PyTorch needed (smaller install, starts faster, indexes about 3× slower). `"torch"`: PyTorch on the Apple GPU; run `install.sh` again to add PyTorch. Indexes built before 0.1.3 keep `"torch"`. **Changing it rebuilds the whole index.** |
| `onnx_model` | (download) | A local folder with `model.onnx`, `model.onnx_data` and `tokenizer.json` to use instead of the download. |
| `conditions` | `true` | Time and source words in a query become filters: *“the quote Amy sent on LINE last week”* searches *“quote”* among last week's files that came from LINE. A chip in the search box shows them; its ✕ searches without them. If no file meets them, the query is searched as typed. Sources: the app or site a file was downloaded or received with (LINE, AirDrop, Safari, Chrome, Gmail, Slack, Telegram and more). `false` turns it off. |
| `reranker` | `""` (off) | Cross-encoder model id, e.g. `BAAI/bge-reranker-v2-m3` (2.2 GB download; needs PyTorch, which `install.sh` then adds). Slow on a laptop: about 8 s per search on an M4 with the defaults. With a reranker, weaker results are dimmed and unrelated ones hidden; the cut-offs are calibrated for this model. |
| `rerank_top` | `40` | How many results the reranker re-scores. Below 40, the results after them, up to the 40th, are shown dimmed instead of hidden. |
| `remote_reranker` | `""` (off) | URL of a [remote reranker](../remote/README.md), e.g. `http://127.0.0.1:8798`. Used before the local `reranker`; falls back to it, or to the fast order, when unreachable. |
| `remote_reranker_ssh` | `""` | SSH host (e.g. `my-gpu-box`) the service keeps a tunnel to for `remote_reranker`'s port. |
| `ocr_minutes` | `15` | Minutes per index run spent on OCR; the rest continues next run. `0` turns OCR off. |
| `port` | `8799` | Local port of the search service (or set `SEMSEARCH_PORT`). Other accounts on the same Mac default to 8800, 8801… so each has its own service. |
| `max_server_mb` | `5000` | Memory limit of the search service in MB. Past it the service restarts itself (at most once an hour, never in its first 10 minutes); after that it only shows a notification. `0` turns it off. |
| `max_indexer_mb` | `4000` | Memory limit of the indexer in MB. Past it the run stops and the next scheduled run continues. `0` turns it off. |
| `hotkey` | `"option+space"` | Shortcut that opens the search box. Easiest to change from the menu-bar icon (**Shortcut**); here any combination works, e.g. `"option+shift+space"` or `"cmd+shift+k"`: `cmd`, `option`, `control`, `shift` plus `space`, a letter or a digit. Takes effect when the app restarts. |

If the file is not valid JSON, or a setting has the wrong type (a number where a list belongs),
search keeps working with the defaults, the menu names the problem, and the index is not updated
until the file is fixed: indexing with half the settings could otherwise remove files from it.
A single folder in place of a list (`"roots": "~/Notes"`) is read as a one-item list. Package folders
(`node_modules`, `.venv`, `.git`, build output…) are always skipped, and a folder of hundreds of
machine-named files (a dataset: `frame_000123.png`, `IMG_0001.jpg`) is indexed as one entry.
Screenshots, files you named yourself, and everything directly on the Desktop or in Downloads are
always indexed one by one. Legacy, non-File-Provider sync folders
such as `~/Dropbox` are not added automatically: put them in `extra_roots`.
