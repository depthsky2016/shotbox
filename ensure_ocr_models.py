#!/usr/bin/env python3
"""OCR 模型打包预检 —— build.sh / release.sh 在 py2app 打包前必跑一遍。

读 assets/ocr-models/MANIFEST.json，校验 PP-OCRv6 det/rec 权重是否存在且 sha256
与清单一致；缺失或校验不过、且清单配了下载 url 就 curl 自动补下载后再校验一遍；
仍然不过就打印原因、非零退出，让调用方（build.sh/release.sh 的 `|| die`）中止构建。

这是 2026-09-06 P0 回归事故（0.9.2 装机版 OCR 全废）后补的闸：当初 v6 权重是手工
拷进 venv 的 site-packages，从未纳入构建流程，venv 一重建就静默消失、打出的包只剩
PP-OCRv3 兜底也没人发现。ocr.py 运行时的有序回退能保证「权重缺失≠整条链死掉」，
但**打包阶段就该拦住"权重没跟着一起打包"这件事**，不能指望回退逻辑长期兜底。

用法：
    ./.venv/bin/python ensure_ocr_models.py           # 校验+缺失自动下载，失败非零退出
    ./.venv/bin/python ensure_ocr_models.py --check    # 只校验不下载（CI/快速自检）
"""
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(ROOT, "assets", "ocr-models")
MANIFEST_PATH = os.path.join(MODELS_DIR, "MANIFEST.json")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify(path, expected_sha256):
    if not os.path.isfile(path):
        return False, "文件不存在"
    actual = _sha256(path)
    if actual != expected_sha256:
        return False, "sha256 不符（期望 %s…，实际 %s…）" % (expected_sha256[:12], actual[:12])
    return True, "OK"


def _download(url, dest):
    print("  下载 %s" % url, flush=True)
    tmp = dest + ".part"
    try:
        subprocess.run(["curl", "-fsSL", "--max-time", "300", "-o", tmp, url], check=True)
    except (subprocess.CalledProcessError, OSError) as e:
        print("  下载失败: %s" % e, flush=True)
        if os.path.exists(tmp):
            os.remove(tmp)
        return False
    os.replace(tmp, dest)
    return True


def main(argv):
    check_only = "--check" in argv

    if not os.path.isfile(MANIFEST_PATH):
        print("缺 MANIFEST.json: %s" % MANIFEST_PATH, flush=True)
        return 1
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    files = manifest.get("files") or []
    if not files:
        print("MANIFEST.json 里没有 files 列表: %s" % MANIFEST_PATH, flush=True)
        return 1

    ok_all = True
    for entry in files:
        name = entry["name"]
        expected_sha = entry["sha256"]
        url = entry.get("url") or ""
        path = os.path.join(MODELS_DIR, name)

        ok, reason = _verify(path, expected_sha)
        if ok:
            print("  OK  %s" % name, flush=True)
            continue

        print("  缺失/不一致  %s（%s）" % (name, reason), flush=True)
        if check_only:
            ok_all = False
            continue
        if not url:
            print("  %s: MANIFEST 未配下载 url，无法自动补齐" % name, flush=True)
            ok_all = False
            continue
        if not _download(url, path):
            ok_all = False
            continue
        ok2, reason2 = _verify(path, expected_sha)
        if ok2:
            print("  OK  %s（下载后校验通过）" % name, flush=True)
        else:
            print("  %s: 下载后仍不通过 —— %s" % (name, reason2), flush=True)
            ok_all = False

    if ok_all:
        print("OCR 模型预检通过：PP-OCRv6 det/rec 权重齐全且 sha256 一致", flush=True)
        return 0
    print("OCR 模型预检未通过 —— 中止构建，绝不允许打出只剩 PP-OCRv3 兜底的包", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
