#!/usr/bin/env python3
"""対象期間に出た「日本の小説」の一覧を、国立国会図書館サーチから集めて books.json を作る。
表紙画像のありかは openBD（出版業界の書誌データ）から引く。

    /usr/bin/python3 build_books.py 2025-12 2026-11

- 日本の小説＝図書の分類番号 913.6
- 1か月ずつ取りに行き、1秒ずつ間をあけて相手に負担をかけない
- ISBN が同じものは1冊にまとめる
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "books.json")
UA = {"User-Agent": "honya-vote-test/0.1 (book list builder)"}
NS = {"dc": "http://purl.org/dc/elements/1.1/", "dcndl": "http://ndl.go.jp/dcndl/terms/",
      "dcterms": "http://purl.org/dc/terms/", "xsi": "http://www.w3.org/2001/XMLSchema-instance",
      "openSearch": "http://a9.com/-/spec/opensearchrss/1.0/"}
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


def get(url, data=None):
    if data is None:  # 国会図書館サーチは curl で1件ずつ・間をあけて取りに行く
        import subprocess
        for i in range(5):
            r = subprocess.run(["curl", "-s", "-f", "--max-time", "180", url], capture_output=True)
            if r.returncode == 0 and r.stdout:
                return r.stdout
            print("  再試行", i + 1, "（少し待ちます）")
            time.sleep(20 * (i + 1))
        raise SystemExit("取得できませんでした: " + url)
    req = urllib.request.Request(url, data=data, headers=UA)
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:
            print("  再試行", i + 1, e)
            time.sleep(3 * (i + 1))
    raise SystemExit("取得できませんでした: " + url)


def months(a, b):
    y, m = map(int, a.split("-"))
    y2, m2 = map(int, b.split("-"))
    while (y, m) <= (y2, m2):
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def last_day(y, m):
    return [31, 29 if y % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]


def clean_name(s):
    # 「泡坂, 妻夫, 1933-2009」→「泡坂妻夫」
    parts = [p.strip() for p in s.split(",")]
    parts = [p for p in parts if p and not re.match(r"^[\d\-?]+$", p)]
    return "".join(parts)


def isbn13(s):
    d = re.sub(r"[^0-9Xx]", "", s or "")
    if len(d) == 13:
        return d
    if len(d) == 10:
        core = "978" + d[:9]
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core))
        return core + str((10 - total % 10) % 10)
    return ""


def parse(xml):
    root = ET.fromstring(xml)
    total = int(root.findtext(".//openSearch:totalResults", "0", NS))
    books = []
    for it in root.iter("item"):
        isbn = ""
        for ident in it.findall("dc:identifier", NS):
            if ident.get(XSI_TYPE) == "dcndl:ISBN":
                isbn = isbn13(ident.text)
                break
        if not isbn:
            continue  # ISBNがないもの（非売品など）は対象外
        creators = [clean_name(c.text or "") for c in it.findall("dc:creator", NS)]
        cyomi = [clean_name(c.text or "") for c in it.findall("dcndl:creatorTranscription", NS)]
        title = (it.findtext("dc:title", "", NS) or "").strip()
        vol = (it.findtext("dcndl:volume", "", NS) or "").strip()
        if vol:
            title = f"{title} {vol}"
        m = re.match(r"(\d{4})\D*(\d{1,2})?", it.findtext("dcterms:issued", "", NS) or "")
        issued = (m.group(1) + ("-%02d" % int(m.group(2)) if m.group(2) else "")) if m else ""
        books.append({
            "book_id": isbn,
            "title": title,
            "author": "・".join([c for c in creators if c][:3]),
            "publisher": (it.findtext("dc:publisher", "", NS) or "").strip(),
            "pubdate": issued[:7],
            "title_yomi": (it.findtext("dcndl:titleTranscription", "", NS) or "").strip(),
            "author_yomi": "・".join([c for c in cyomi if c][:3]),
            "series": (it.findtext("dcndl:seriesTitle", "", NS) or "").split(";")[0].strip(),
            "edition": (it.findtext("dcndl:edition", "", NS) or "").strip(),
        })
    return total, books


def main():
    a, b = sys.argv[1:3] if len(sys.argv) >= 3 else ("2025-12", "2026-11")
    seen = {}
    from datetime import date, timedelta

    def fetch(d1, d2):
        """1回で取れるのは500件まで。超える期間は半分に分けて取り直す"""
        q = urllib.parse.urlencode({"ndc": "913.6", "mediatype": "books", "cnt": 500, "idx": 1,
                                    "from": d1.isoformat(), "until": d2.isoformat()})
        total, books = parse(get("https://ndlsearch.ndl.go.jp/api/opensearch?" + q))
        time.sleep(3)
        if total > 500 and d1 < d2:
            mid = d1 + (d2 - d1) / 2
            fetch(d1, mid)
            fetch(mid + timedelta(days=1), d2)
            return
        for bk in books:
            seen.setdefault(bk["book_id"], bk)
        print(f"{d1}〜{d2}: {len(books)}/{total} 件（累計 {len(seen)} 冊）", flush=True)

    for y, m in months(a, b):
        fetch(date(y, m, 1), date(y, m, last_day(y, m)))

    # 表紙画像のありか（openBD）。1回に1000冊ずつ問い合わせる
    isbns = list(seen)
    covers = 0
    for i in range(0, len(isbns), 1000):
        chunk = isbns[i:i + 1000]
        data = json.loads(get("https://api.openbd.jp/v1/get", urllib.parse.urlencode({"isbn": ",".join(chunk)}).encode()))
        for isbn, d in zip(chunk, data):
            cover = (d or {}).get("summary", {}).get("cover", "")
            if cover:
                seen[isbn]["cover"] = cover
                covers += 1
        time.sleep(1)
    books = sorted(seen.values(), key=lambda x: (x["pubdate"], x["title"]))
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"period": [a, b], "source": "国立国会図書館サーチ（NDC 913.6）／表紙：openBD",
                   "built_at": time.strftime("%Y-%m-%d"), "books": books}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"完了：{len(books)} 冊（表紙あり {covers} 冊）→ {OUT}")


if __name__ == "__main__":
    main()
