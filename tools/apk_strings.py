"""从 APK 的 dex/resources 里提取 URL、ZTE 域名、可疑端口串，给协议分析打底。

  uv run tools/apk_strings.py <apk路径>
"""

import re
import sys
import zipfile
from collections import Counter

URL = re.compile(rb"https?://[\x21-\x7e]{4,200}")
ZTE = re.compile(rb"[\x20-\x7e]{0,60}\.(?:zte\.com\.cn|zte\.com|ztehome\.com\.cn|ztems\.com)[\x20-\x7e]{0,60}")
# 独立出现的 4 位数字端口提示（配 host 时有参考价值）
PORTY = re.compile(rb"[\x20-\x7e]{0,40}(?:port|PORT|Port)[\x20-\x7e]{0,10}[\x20-\x7e]{0,40}")


def main():
    apk = sys.argv[1]
    z = zipfile.ZipFile(apk)
    urls, hosts, portlines = set(), set(), Counter()
    for name in z.namelist():
        if not (name.endswith(".dex") or name.endswith(".xml") or name == "resources.arsc"):
            continue
        data = z.read(name)
        for m in URL.finditer(data):
            s = m.group(0).decode("ascii", "replace")
            s = s.split('"')[0].split("'")[0].split("\\")[0]
            if len(s) > 6:
                urls.add(s)
        for m in ZTE.finditer(data):
            hosts.add(m.group(0).decode("ascii", "replace").strip())
    print(f"--- URL（去重 {len(urls)} 条，前 60）---")
    for u in sorted(urls)[:60]:
        print(u)
    print(f"--- 含 ZTE 域名的串（去重 {len(hosts)} 条，前 40）---")
    for h in sorted(hosts)[:40]:
        print(h)


if __name__ == "__main__":
    main()
