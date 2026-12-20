<p align="center"><img src="assets/Shotbox.iconset/icon_256x256@2x.png" width="96" alt="Shotbox"></p>

<h1 align="center">Shotbox</h1>

<p align="center"><b>Screenshots you can find again by any word in them. A free, open-source Mac menu bar app that reads your screenshots on-device.</b></p>

<p align="center">English · <a href="README.zh-CN.md">中文</a> · <a href="https://box.gatheon.com/en/?ct=github-shotbox">Website</a> · <a href="https://github.com/depthsky2016/shotbox/releases/latest">Download</a></p>

A Mac menu bar screenshot tool. After each capture it reads the text in the image on your Mac and gives the shot a title, so months later you can type one word you remember from the image and get the original back. Website and download: [box.gatheon.com](https://box.gatheon.com/en/).

<p align="center">
  <a href="https://box.gatheon.com/en/?ct=github-shotbox-badge"><img src="https://img.shields.io/badge/Website-box.gatheon.com-5A52D9?style=for-the-badge&logo=safari&logoColor=white" height="40" alt="Website: box.gatheon.com"></a>
  &nbsp;
  <a href="https://github.com/depthsky2016/shotbox/releases/latest"><img src="https://img.shields.io/badge/Download-Free%20%C2%B7%20Mac-1F1A13?style=for-the-badge&logo=apple&logoColor=white" height="40" alt="Download"></a>
</p>

![Shotbox library](https://box.gatheon.com/box-img/01-grid-en.webp)

## What it does

- Finds the original image. Every screenshot is run through text recognition locally and gets a title. Type a word you remember and the matching image comes back.
- Pulls verification codes, amounts, dates, phone numbers and URLs out of the image as fields you can copy, so you do not retype them from a picture.
- Scrolling capture. Press Option-Command-K, scroll a web page, chat or document, and the frames are stitched into one tall image.
- A small card appears after each capture, so you can copy, annotate, save or discard it right away.
- Opens a local-only MCP connection for AI clients such as Claude. A client can search your screenshots within the scope you grant, and nothing goes through a cloud relay.

## Install

- Website: https://box.gatheon.com
- Homebrew: `brew install --cask gatheon-apps/tap/shotbox`
- GitHub Releases: the Releases page of this repository

Requires macOS 13 or later on an Apple silicon Mac (M1 or newer); Intel Macs are not supported yet. The official build is notarized by Apple. The download is about 200 MB because it bundles the recognition models and a Python runtime.

## Privacy

- Text recognition runs on your Mac, works offline, and needs no account.
- The official build sends anonymous usage statistics by default: counts of feature use, duration ranges and failure types. No screenshots, recognized text, titles or paths. You can turn it off in Settings.
- A build you compile yourself sends no statistics unless you set an endpoint at build time.

## Run and build from source

You need macOS 13 or later, Python 3.14 (the pinned dependencies were verified on 3.14.5, and the MCP launcher script refers to the python3.14 directory), and the Xcode command line tools (`swiftc` compiles the hotkey helper).

Run the unit tests:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m unittest discover -s tests -p "test_*.py"
```

Scripts in `tests/` whose names start with `e2e_` open windows, capture the screen or simulate input. Run those by hand on a real desktop; they are not part of the command above.

Run from source:

```bash
pip install -r requirements-runtime.txt
python ensure_ocr_models.py     # download and verify the OCR models (about 30 MB)
swiftc -O hotkey/main.swift -o bin/shotbox-hotkey
python run.py                   # a menu bar icon appears; the UI is at http://127.0.0.1:5176/
```

The models are the detection and recognition ONNX files of PP-OCRv6 small. Their URLs and sha256 sums are in `assets/ocr-models/MANIFEST.json`, and `ensure_ocr_models.py` downloads them.

Build the app:

```bash
./build.sh
```

The result is `dist/Shotbox.app`. The script creates a venv, installs dependencies, compiles the hotkey helper, downloads the models, packages with py2app and signs ad hoc. Set `CODESIGN_IDENTITY` to use your own signing identity. It does not install into /Applications and does not register a login item.

A self-built app differs from the official one in a few ways:

- No auto-update. Sparkle is only configured when both `SHOTBOX_FEED_URL` and `SHOTBOX_SU_PUBLIC_KEY` are set, and you add Sparkle.framework to the app yourself.
- The default Bundle ID is `dev.local.shotbox`, which differs from the official build, so macOS treats them as different apps. Screen Recording, Accessibility and similar permissions must be granted again for your build, and again after each rebuild when signing ad hoc. Use `SHOTBOX_BUNDLE_ID` to choose another value.
- No anonymous statistics. To point at your own collector, set `SHOTBOX_TELEMETRY_ENDPOINT` and `SHOTBOX_OPTIN_ENDPOINT`.
- The login item label follows the Bundle ID (read from the app's Info.plist when packaged, the default when run from source). Only the pasteboard names in the end-to-end tests and a few comments still carry the official identifier; they do not affect use.

On first run macOS asks for Screen Recording (the built-in shutter and scrolling capture need it) and Accessibility (prompted when a feature needs it). Passively watching screenshot files needs no Screen Recording permission.

Data is stored in `~/Library/Application Support/Shotbox`.

## Layout

```
shotbox/            app source (Python): capture, recognition, storage, search UI, settings, MCP
shotbox/ui/         HTML / CSS / JS for the settings page
hotkey/main.swift   global hotkey helper (Swift)
bin/                two launcher scripts bundled into the app (shotbox-mcp, shotbox-ai-plugin)
assets/             icons, menu bar icon, OCR model manifest
tests/              unit tests and end-to-end scripts
run.py              start from source
setup.py            py2app configuration
build.sh            one-step build script
ensure_ocr_models.py  model download and verification
install.sh          installs the latest official release from its update feed
```

## About the developer

I have a day job and build products with AI in the two hours I get each evening. I write down how it all works at [Side Giants](https://sidegiants.com/en/?ct=github-shotbox) and post shorter notes [on X](https://x.com/sidegiants). More tools and recent posts are on [my GitHub profile](https://github.com/depthsky2016).

- [Filewise](https://github.com/depthsky2016/filewise): renames files by what is inside them, on-device. An open-source Hazel alternative that needs no rules.
- [Zapthen](https://github.com/depthsky2016/zapthen): hold the right mouse button to open a panel that searches apps, does quick math and browses the clipboard.
- [Freshen](https://github.com/depthsky2016/freshen): checks every app on your Mac for updates at once, installs them in one click and keeps the old version for 3 days.

## License

The source code is released under the MIT License, see [LICENSE](LICENSE). The name and icons of Shotbox are not covered by it, see [TRADEMARK.md](TRADEMARK.md). Third-party components are listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

## Feedback

Open an issue in this repository, or write to shotbox@gatheon.com.
