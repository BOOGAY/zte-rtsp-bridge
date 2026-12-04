"""在 APK 的 dex 里定向搜索流媒体/取流相关关键词的上下文。

  uv run tools/apk_keywords.py <apk路径>
"""

import re
import sys
import zipfile

KEYWORDS = [
    re.compile(rb"ossx[\x20-\x7e]{0,80}"),
    re.compile(rb"playUrl[\x20-\x7e]{0,60}"),
    re.compile(rb"getVideo[\x20-\x7e]{0,60}"),
    re.compile(rb"rtsp[\x20-\x7e]{0,60}"),
    re.compile(rb"p2p[\x20-\x7e]{0,60}"),
    re.compile(rb"liveStream[\x20-\x7e]{0,60}"),
    re.compile(rb"[Ll]ive/[a-zA-Z0-9_/]{2,40}"),
    re.compile(rb"startLive[\x20-\x7e]{0,60}"),
    re.compile(rb"streamUrl[\x20-\x7e]{0,60}"),
    re.compile(rb"videoUrl[\x20-\x7e]{0,60}"),
    re.compile(rb"mediaSer[\x20-\x7e]{0,60}"),
    re.compile(rb"8443[\x20-\x7e]{0,40}"),
    re.compile(rb"5443[\x20-\x7e]{0,40}"),
    re.compile(rb"554[\x20-\x7e]{0,40}"),
    re.compile(rb"vtm[\x20-\x7e]{0,60}"),
    re.compile(rb"zcloud[\x20-\x7e]{0,60}"),
    re.compile(rb"tutk[\x20-\x7e]{0,60}"),
    re.compile(rb"anythinglink[\x20-\x7e]{0,60}"),
    re.compile(rb"PPPP[\x20-\x7e]{0,40}"),
]


def main():
    apk = sys.argv[1]
    z = zipfile.ZipFile(apk)
    found = {}
    for name in z.namelist():
        if not name.endswith(".dex"):
            continue
        data = z.read(name)
        for pat in KEYWORDS:
            for m in pat.finditer(data):
                s = m.group(0).decode("ascii", "replace").strip()
                if len(s) >= 6:
                    found.setdefault(pat.pattern.decode().split("[")[0].split("\\")[0], set()).add(s)
    for kw, vals in sorted(found.items()):
        print(f"=== {kw} ({len(vals)}) ===")
        for v in sorted(vals)[:15]:
            print(" ", v[:160])


if __name__ == "__main__":
    main()
