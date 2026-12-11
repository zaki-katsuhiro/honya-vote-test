#!/usr/bin/env python3
"""GitHub Pages 用のテスト版（docs/）を static/ から作り直す。

    /usr/bin/python3 build_static.py

- 画面（static/ の HTML・CSS・画像）はそのまま使い、住所の書き方だけ公開先に合わせて直す
- 裏側の仕組みは demo/demo-api.js（ブラウザの中だけで動く版）に差し替える
- 「テスト版」の帯と、検索エンジンに載せない指定を全ページに入れる
"""
import json
import os
import shutil

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "static")
OUT = os.path.join(BASE, "docs")

BANNER = """<div style="background:#fff4d6;color:#5c3d00;font-size:13px;padding:8px 16px;line-height:1.6;border-bottom:1px solid #f0d58a">
<b>テスト版です。</b>入力した内容はお使いの端末のブラウザの中だけに保存され、ほかの人とは共有されません。本は実在の本の一覧ですが、票と書店はすべて架空のお試しデータです。
<span style="white-space:nowrap">｜ <a href="index.html">投票ページ</a> ｜ <a href="store.html">店舗申請</a> ｜ <a href="admin.html">管理ページ</a></span>
</div>"""

HEAD = """<meta name="robots" content="noindex, nofollow">
<!-- noindex -->
<script src="books.js"></script>
<script src="demo-api.js"></script>
</head>"""


def must_replace(s, a, b, name):
    if a not in s:
        raise SystemExit(f"[{name}] 置き換え元が見つかりません: {a[:40]}")
    return s.replace(a, b)


def main():
    if os.path.exists(OUT):
        shutil.rmtree(OUT)
    os.makedirs(OUT)
    shutil.copytree(os.path.join(SRC, "img"), os.path.join(OUT, "img"))
    shutil.copy(os.path.join(SRC, "style.css"), OUT)
    shutil.copy(os.path.join(BASE, "demo", "demo-api.js"), OUT)
    real = os.path.join(BASE, "books.json")
    if os.path.exists(real):
        with open(real, encoding="utf-8") as f:
            data = json.load(f)
        keep = ("book_id", "title", "author", "publisher", "pubdate", "series", "edition", "cover", "title_yomi", "author_yomi")
        books = [{k: b[k] for k in keep if b.get(k)} for b in data["books"]]
        info = {"real": True, "period": data["period"], "source": data["source"]}
    else:
        with open(os.path.join(BASE, "books_sample.json"), encoding="utf-8") as f:
            books = json.load(f)
        info = {"real": False, "period": None, "source": "架空のお試しデータ"}
    with open(os.path.join(OUT, "books.js"), "w", encoding="utf-8") as f:
        f.write("window.__BOOK_INFO__ = " + json.dumps(info, ensure_ascii=False) + ";\n")
        f.write("window.__BOOKS__ = " + json.dumps(books, ensure_ascii=False, separators=(",", ":")) + ";\n")
    print(f"本の一覧：{len(books)}冊（{info['source']}）")

    for name in ("index.html", "store.html", "admin.html", "print.html", "status.html"):
        with open(os.path.join(SRC, name), encoding="utf-8") as f:
            s = f.read()
        s = s.replace('href="/style.css"', 'href="style.css"').replace('src="/img/', 'src="img/')
        s = s.replace('"/print.html?store=', '"print.html?store=')
        s = must_replace(s, "</head>", HEAD, name)
        if name != "print.html":
            s = s.replace("<body>", "<body>\n" + BANNER, 1).replace('<body class="admin">', '<body class="admin">\n' + BANNER, 1)
        if name == "admin.html":
            s = must_replace(s, '<a href="/api/admin/export.csv">', '<a href="#" onclick="demoExportCsv();return false">', name)
            s = must_replace(s, '<p class="muted">事務局専用です。</p>',
                             '<p class="muted">事務局専用です。<br><b>テスト版のパスワード：demo</b></p>', name)
            s = must_replace(s, '<p class="muted">冊数や点数の変更は、試作版ではプログラムの設定で切り替えます（README参照）。</p>',
                             '<p class="muted">冊数や点数の変更は、試作版ではプログラムの設定で切り替えます（README参照）。</p>\n'
                             '        <h2 style="margin-top:18px">テスト用データ</h2><p class="muted">この端末に保存された内容を消して、最初のお試しデータに戻します。</p>'
                             '<button class="danger" onclick="demoReset()">お試しデータに戻す</button>', name)
            s = s.replace(".layout { display: grid", ".layout { display: grid")
        if name == "print.html":
            s = must_replace(s, 'const url = location.origin + "/";', 'const url = location.href.replace(/print\\.html.*$/, "");', name)
        with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
            f.write(s)
    # 管理ページの左メニューが帯の分だけずれないように
    with open(os.path.join(OUT, "style.css"), "a", encoding="utf-8") as f:
        f.write("\n.side { height: auto; min-height: 100vh; }\n")
    open(os.path.join(OUT, ".nojekyll"), "w").close()
    print("docs/ を作り直しました")


if __name__ == "__main__":
    main()
