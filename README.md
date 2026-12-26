# SemSearch

**English** · [繁體中文](README.zh-TW.md)

![test](../../actions/workflows/test.yml/badge.svg)

**Find files and apps on your Mac by describing them, in any language.**

Spotlight only finds a file when you remember words from its name. SemSearch understands what
you mean, so you can find a file even when you have no idea what it is called. Everything runs
on your Mac: your files and searches never leave it.

[![SemSearch demo: Spotlight finds nothing for “our Japan trip plan”, SemSearch finds Kansai_2026.md](docs/demo-video.jpg)](https://youtu.be/FPExL5MBMQY)

**[▶ Watch the demo on YouTube](https://youtu.be/FPExL5MBMQY)** (with sound)

## What it can do

| You type | It finds | Why Spotlight can't |
|---|---|---|
| how much is my rent | a lease saved as `Document (3).txt` | “rent” is in neither the name nor the text |
| when is my car insurance due | `scan_0042.pdf`, a “motor vehicle policy” | it matches meaning, not words |
| beef noodle soup recipe | `紅燒牛肉麵.md` | English question, Chinese file |
| note-taking app | Notes, Goodnotes, OneNote | it knows what each app is for |
| trash | the Trash | places work too |

| An English question finds a lease named `Document (3).txt` | A Chinese question finds an English PDF (Chinese interface) |
|---|---|
| ![“how much is my rent” finds Document (3).txt](docs/screenshot-en.png) | ![「車險什麼時候要續約」 finds scan_0042.pdf](docs/screenshot-zh.png) |

*(The video and screenshots use fictional example files from the [`demo/`](demo) folder.)*

## Install

**You need** a Mac with Apple silicon (M1 or newer) and macOS 14 (Sonoma) or later, and about 2 GB of free space.
Intel Macs with macOS 13 (Ventura) or later work too, but building the index takes several times
longer, and the optional PyTorch features (`"embed_backend": "torch"`, the reranker) are not available there.
On an Intel Mac, install from source (below) with Python 3.11 to 3.13, e.g. from
[python.org](https://www.python.org/downloads/macos/); Homebrew no longer has Python builds for Intel Macs.

**With [Homebrew](https://brew.sh)** (one line; no Xcode tools needed on Apple silicon with macOS 15 or later):

```bash
brew install kuanlinb/tap/semsearch && semsearch-install
```

**Or from source** (needs `xcode-select --install` once):

```bash
git clone https://github.com/kuanlinb/semsearch.git
cd semsearch
./install.sh
```

Then **click “Allow”** when macOS asks whether SemSearch may read your Documents, Desktop and
Downloads.

That's it. SemSearch now starts automatically when you log in. What happens next:

- The first time, it downloads the language model (about 600 MB, only once).
- **File names are searchable within minutes** (about 15 minutes for 165,000 files). Reading the
  text inside every document takes longer, from minutes for a small folder to about 2 hours for
  165,000 files; you can search while it works.
- Updating: `brew upgrade semsearch && semsearch-install`, or `git pull && ./install.sh`.
- Removing: `semsearch-uninstall` (then `brew uninstall semsearch`), or `./uninstall.sh`.
- From source, keep the `semsearch` folder where it is: the app runs from it.

> From source you need Python 3.11 to 3.14. If the installer says yours is not one of them, run
> `brew install python@3.13` (or install [uv](https://github.com/astral-sh/uv)) and run `./install.sh` again.
> Already ran `brew uninstall semsearch` without `semsearch-uninstall`? See
> [removing what is left](docs/troubleshooting.md#removing-what-is-left).

## How to use

Press **⌥ Space** (Option + Space), type what you are looking for in your own words, and press **↩**.

| Key | Does |
|---|---|
| ↩ | Open the file or app |
| ⌘ ↩ | Show it in Finder |
| ⌘ Y | Quick Look preview |
| ⌘ C | Copy the file (paste it in Finder, or as a path in text) |
| ⌥ ⌘ C | Copy the path |
| Tab | Show the other matches from the same folder |
| ⌘ 1 – ⌘ 6 | Only documents, PDFs, slides and sheets, images or folders (⌘ 1 is all) |
| ⌘ F | Search the same words in Finder |
| ↑ (empty box) | Bring back an earlier search; ↑ again goes further back |
| Esc | Clear the search, press again to close |

**Tips**

- Describe it the way you would to a friend: *“the slides about attention from class”*,
  *“receipt for the new laptop”*.
- Add a type word to narrow it down: *“… pdf”*, *“… slides”*, *“… folder”*, *“… app”*.
- Ask in any language; the file can be in another one.
- Want ⌘Space? It can [replace Spotlight's shortcut](docs/troubleshooting.md#use-space-instead-of-spotlight); Spotlight keeps the 🔍 key.
- ⌥ Space does nothing? Another app is using it: pick another shortcut under **Shortcut**, from the menu-bar icon or the gear in the search box ([more](docs/troubleshooting.md#space-does-nothing)).
- Also available from the menu-bar icon, in a browser at `http://127.0.0.1:8799` (8800, 8801… for other accounts on the same Mac), and in
  Terminal as `ss "your question"`.

## Features

- **Reads inside your files**: PDF, Word, PowerPoint, Excel, Markdown, plain text, notebooks, and
  the text in screenshots and scanned PDFs. Of a long document, roughly the first 10,000 characters
  ([limits](docs/troubleshooting.md#limitations)).
- **Finds apps by what they do**: “take a screenshot” finds Screenshot, “video call” finds FaceTime.
- **Any language**: ask in Chinese, find an English file, and the other way round.
- **Understands when and from where**: *“the quote Amy sent on LINE last week”* looks only at
  last week's files that came from LINE. A chip shows the conditions; ✕ drops them.
- **Shows the answer**: the sentence that answers your question is highlighted in each result,
  even when the file is in another language, with the page number for PDFs.
- **Interface in your language**: English, 繁體中文, 简体中文, 日本語 and 한국어, following your Mac.
  [Add yours](l10n/README.md).
- **Learns what you use**: files you open often move up.
- **Stays up to date**: new, edited, moved and deleted files show up in about a minute, in every folder it indexes.
- **Cloud-friendly**: files that are only in iCloud, OneDrive, Google Drive or Dropbox are found by
  name and never downloaded.
- **Private**: runs entirely on your Mac. An optional [GPU reranker](remote/README.md) on another
  machine of yours can sharpen the ranking.

## How well it works

[`eval/lookalike`](eval/lookalike) is a test set of 249 fictional files where every topic has
look-alikes (three leases, three vehicle policies, 18 months of utility bills), with 76 questions. With the
default model (bge-m3, int8, no reranker) on an M4 Mac:

| Questions | Right file first | In the first three |
|---|---|---|
| All 76 | 60 | 69 |
| Chinese question, English file (12) | 5 | 8 |
| English question, Chinese file (15) | 9 | 13 |

The numbers are from [`onnx-int8.json`](eval/lookalike/results/onnx-int8.json), a run from October
2026; it was not repeated for every release. The files are made up, so your own may do better or worse. The
[test set's README](eval/lookalike/README.md) has the other kinds of questions, the results with a
reranker, and the commands to run it yourself.

## Learn more

- [Configuration](docs/configuration.md): add folders, exclude paths, turn OCR off, change the port
- [How it works](docs/how-it-works.md): architecture, the search pipeline, how the model was chosen
- [Limitations, uninstall and development](docs/troubleshooting.md)
- [Security](SECURITY.md) and [changelog](CHANGELOG.md)

**Contributions are welcome**, from translations to app descriptions: see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
