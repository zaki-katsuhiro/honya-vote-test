#!/usr/bin/env python3
"""本屋大賞 投票サイト（ローカル試作版）

起動:   /usr/bin/python3 server.py          → http://127.0.0.1:8790
お試し: /usr/bin/python3 server.py --demo   → データを消してお試しデータを入れて起動

個人情報は預からない方針:
  - 書店員さんの氏名・メール等は一切受け取らない
  - 投票IDに紐づくのは「どの店のIDか」だけ
  - アクセス元の記録はメモリ上だけ（再起動で消える／ファイルに残さない）
"""
import csv
import difflib
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
DB_PATH = os.path.join(DATA_DIR, "vote.db")
PW_PATH = os.path.join(DATA_DIR, "admin_password.txt")
STATIC = os.path.join(BASE, "static")
PORT = int(os.environ.get("PORT", "8790"))

# ---- 設定（あとで決める項目はここで切り替え） ----
MAX_BOOKS = 5
# 1冊目〜5冊目の点数。全部1なら「5冊とも同じ1票」。順位制にするなら [5,4,3,2,1] など
POINTS = [1, 1, 1, 1, 1]
ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 見間違えやすい 0/O・1/I を除外
ID_LEN = 12
FAIL_LIMIT = 10          # ID入力ミスがこの回数を超えたら
FAIL_WINDOW = 600        # この秒数のあいだ一時停止
MAX_STAFF_PER_STORE = 200

write_lock = threading.Lock()
fail_log = defaultdict(list)       # 接続元 → 失敗時刻（メモリのみ）
admin_sessions = {}                # トークン → 有効期限


# ------------------------------------------------------------------ DB
def db():
    con = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    return con


SCHEMA = """
CREATE TABLE IF NOT EXISTS stores(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, branch TEXT, pref TEXT,
  contact TEXT, staff_count INTEGER, status TEXT DEFAULT 'pending',
  created_at TEXT);
CREATE TABLE IF NOT EXISTS ballots(
  code TEXT PRIMARY KEY, store_id INTEGER NOT NULL, issued_at TEXT, used_at TEXT, void_at TEXT);
CREATE TABLE IF NOT EXISTS vote_items(
  id INTEGER PRIMARY KEY, code TEXT NOT NULL, position INTEGER,
  book_id TEXT, title TEXT, author TEXT);
CREATE TABLE IF NOT EXISTS books(
  book_id TEXT PRIMARY KEY, title TEXT, author TEXT, publisher TEXT, pubdate TEXT, yomi TEXT);
CREATE TABLE IF NOT EXISTS merges(src TEXT PRIMARY KEY, dst TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dismissed(a TEXT, b TEXT, PRIMARY KEY(a, b));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY, store_id INTEGER, kind TEXT, to_addr TEXT, subject TEXT, body TEXT,
  created_at TEXT, status TEXT, note TEXT);
"""


BOOKS, BOOK_BY_ID, BOOK_INFO = [], {}, {}


def load_books():
    """books.json（国会図書館サーチから作った本物の一覧）があればそれを、なければお試しの架空データを使う"""
    real = os.path.join(BASE, "books.json")
    if os.path.exists(real):
        with open(real, encoding="utf-8") as f:
            data = json.load(f)
        books = data["books"]
        BOOK_INFO.update({"period": data.get("period"), "source": data.get("source"), "real": True})
    else:
        with open(os.path.join(BASE, "books_sample.json"), encoding="utf-8") as f:
            books = json.load(f)
        BOOK_INFO.update({"period": None, "source": "架空のお試しデータ", "real": False})
    for b in books:
        if "title_yomi" not in b:
            t, _, a = (b.get("yomi") or "").partition(" ")
            b["title_yomi"], b["author_yomi"] = t, a
        for k in ("publisher", "pubdate", "series", "edition", "cover"):
            b.setdefault(k, "")
        b["_t"] = norm(b["title"]) + "\t" + norm(b["title_yomi"])
        b["_a"] = norm(b["author"]) + "\t" + norm(b["author_yomi"]) + "\t" + norm(b["series"])
    BOOKS[:] = books
    BOOK_BY_ID.clear()
    BOOK_BY_ID.update({b["book_id"]: b for b in books})


def public_book(b):
    return {k: b[k] for k in ("book_id", "title", "author", "publisher", "pubdate", "series", "edition", "cover")}


def search_books(q):
    kw = norm(q)
    if not kw:
        return []
    hits = []
    for b in BOOKS:
        if kw in b["_t"]:
            rank = 0 if b["_t"].startswith(kw) else 1
        elif kw in b["_a"]:
            rank = 2
        else:
            continue
        hits.append((rank, b))
    hits.sort(key=lambda x: (x[0], -int((x[1]["pubdate"] or "0").replace("-", "") or 0)))
    return [public_book(b) for _, b in hits[:30]]


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = db()
    con.executescript(SCHEMA)
    for table, col in (("ballots", "void_at"), ("stores", "view_token"), ("stores", "email")):
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    old = get_setting(con, "open")
    con.execute("INSERT OR IGNORE INTO settings VALUES('paused',?)", ("1" if old == "0" else "0",))
    con.execute("INSERT OR IGNORE INTO settings VALUES('start','')")
    con.execute("INSERT OR IGNORE INTO settings VALUES('end','')")
    con.execute("INSERT OR IGNORE INTO settings VALUES('auto_max','0')")
    con.close()
    if not os.path.exists(PW_PATH):
        with open(PW_PATH, "w") as f:
            f.write(secrets.token_urlsafe(9))
        os.chmod(PW_PATH, 0o600)


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_setting(con, k):
    r = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def vote_state(con):
    """受付期間（開始・締切の日時）と一時停止から、いま投票できるかを決める"""
    paused = get_setting(con, "paused") == "1"
    start, end = get_setting(con, "start") or "", get_setting(con, "end") or ""
    now = datetime.now().strftime("%Y-%m-%dT%H:%M")
    if paused:
        st = "paused"
    elif start and now < start:
        st = "before"
    elif end and now > end:
        st = "closed"
    else:
        st = "open"
    return {"state": st, "open": st == "open", "start": start, "end": end, "paused": paused,
            "now": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}


def closed_message(v):
    if v["state"] == "before":
        return "投票の受付はまだ始まっていません（{}から）。".format(v["start"].replace("T", " "))
    if v["state"] == "closed":
        return "投票の受付は締め切りました。"
    return "現在、投票の受付を一時停止しています。"


# ------------------------------------------------------------------ ID
def new_code():
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LEN))


def clean_code(s):
    s = unicodedata.normalize("NFKC", s or "").upper()
    return re.sub(r"[^A-Z0-9]", "", s)


def fmt_code(c):
    return "-".join(c[i:i + 4] for i in range(0, len(c), 4))


def issue_codes(con, store_id, n):
    made = []
    while len(made) < n:
        c = new_code()
        try:
            con.execute("INSERT INTO ballots(code, store_id, issued_at) VALUES(?,?,?)",
                        (c, store_id, now_str()))
            made.append(c)
        except sqlite3.IntegrityError:
            pass  # 万一の重複は作り直す
    return made


# ------------------------------------------------------------------ 表記ゆれ対策
_PUNCT = re.compile(r"[\s・、。,\.!！\?？「」『』\(\)（）\[\]【】〈〉《》\"'’‘“”~〜‐\-―—:：;；/／]")


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)  # カタカナ→ひらがな
    return _PUNCT.sub("", s)


def item_key(book_id, title, author):
    if book_id:
        return "b:" + book_id
    return "t:" + norm(title) + "|" + norm(author)


def resolve(key, merges):
    seen = set()
    while key in merges and key not in seen:
        seen.add(key)
        key = merges[key]
    return key


def load_merges(con):
    return {r["src"]: r["dst"] for r in con.execute("SELECT src, dst FROM merges")}


def aggregate(con):
    """全票を名寄せ後のグループ単位にまとめる"""
    merges = load_merges(con)
    books = BOOK_BY_ID
    groups = {}
    rows = con.execute("""SELECT v.*, b.store_id FROM vote_items v
                          JOIN ballots b ON b.code = v.code""").fetchall()
    for r in rows:
        raw = item_key(r["book_id"], r["title"], r["author"])
        k = resolve(raw, merges)
        g = groups.setdefault(k, {"key": k, "points": 0, "votes": 0, "stores": set(),
                                  "labels": Counter(), "raw_keys": Counter()})
        pos = r["position"] or 1
        g["points"] += POINTS[pos - 1] if pos <= len(POINTS) else 0
        g["votes"] += 1
        g["stores"].add(r["store_id"])
        g["labels"][(r["title"] or "", r["author"] or "")] += 1
        g["raw_keys"][raw] += 1
    out = []
    for k, g in groups.items():
        yomi = ("", "")
        if k.startswith("b:") and k[2:] in books:
            b = books[k[2:]]
            title, author, from_cat = b["title"], b["author"], True
            yomi = (b["title_yomi"], b["author_yomi"])
        else:
            (title, author), _ = g["labels"].most_common(1)[0]
            from_cat = False
        variants = [{"title": t, "author": a, "count": n} for (t, a), n in g["labels"].most_common()]
        cover = books[k[2:]]["cover"] if from_cat else ""
        out.append({"key": k, "title": title, "author": author, "from_catalog": from_cat, "yomi": yomi, "cover": cover,
                    "points": g["points"], "votes": g["votes"], "stores": len(g["stores"]),
                    "variants": variants, "merged_from": len(g["raw_keys"])})
    out.sort(key=lambda x: (-x["points"], -x["votes"], x["title"]))
    rank = 0
    prev = None
    for i, x in enumerate(out, 1):
        if (x["points"], x["votes"]) != prev:
            rank = i
            prev = (x["points"], x["votes"])
        x["rank"] = rank
    return out


def forms(g, i):
    """表記と読みがなの両方を比べる材料にする（i=0 書名／1 著者）"""
    vals = [norm(g["title"] if i == 0 else g["author"]), norm(g["yomi"][i])]
    for v in g["variants"]:
        vals.append(norm(v["title"] if i == 0 else v["author"]))
    return [v for v in dict.fromkeys(vals) if v]


def best_sim(xs, ys):
    best = 0.0
    for x in xs:
        for y in ys:
            best = max(best, difflib.SequenceMatcher(None, x, y).ratio())
    return best


def key_labels(con):
    """内部の記号ではなく書名・著者名で見せるための対応表"""
    labels = {}
    for r in con.execute("SELECT book_id, title, author FROM vote_items"):
        labels.setdefault(item_key(r["book_id"], r["title"], r["author"]),
                          f'{r["title"]}（{r["author"] or "著者なし"}）')
    for b in BOOKS:
        labels["b:" + b["book_id"]] = f'{b["title"]}（{b["author"]}）'
    return labels


def suggestions(con):
    """同じ本かもしれない組み合わせを似ている順に出す（決めるのは人）"""
    groups = aggregate(con)
    dismissed = {(r["a"], r["b"]) for r in con.execute("SELECT a, b FROM dismissed")}
    out = []
    for i in range(len(groups)):
        for j in range(i + 1, len(groups)):
            g1, g2 = groups[i], groups[j]
            a, b = sorted([g1["key"], g2["key"]])
            if (a, b) in dismissed:
                continue
            ts = best_sim(forms(g1, 0), forms(g2, 0))
            if any(a and b and (a in b or b in a) for a in forms(g1, 0) for b in forms(g2, 0)):
                ts = max(ts, 0.85)
            has_author = any(forms(g1, 1)) and any(forms(g2, 1))
            us = best_sim(forms(g1, 1), forms(g2, 1)) if has_author else None
            if ts < 0.7:
                continue
            if us is not None and us < 0.5:
                continue
            score = ts * 0.7 + (us if us is not None else 0.5) * 0.3
            # 票の多いほう（または本のリストにあるほう）に寄せる
            keep, absorb = (g1, g2)
            if (g2["from_catalog"] and not g1["from_catalog"]) or \
               (g2["from_catalog"] == g1["from_catalog"] and g2["votes"] > g1["votes"]):
                keep, absorb = g2, g1
            out.append({"score": round(score, 2), "keep": keep, "absorb": absorb,
                        "title_sim": round(ts, 2), "author_sim": None if us is None else round(us, 2)})
    out.sort(key=lambda x: -x["score"])
    return out[:100]


def anomalies(con):
    merges = load_merges(con)
    stores = [dict(r) for r in con.execute("SELECT * FROM stores WHERE status='approved' ORDER BY id")]
    res = []
    for s in stores:
        ballots = con.execute("SELECT code, used_at FROM ballots WHERE store_id=? AND void_at IS NULL",
                              (s["id"],)).fetchall()
        issued = len(ballots)
        used = [b for b in ballots if b["used_at"]]
        sets = Counter()
        for b in used:
            ks = [resolve(item_key(r["book_id"], r["title"], r["author"]), merges)
                  for r in con.execute("SELECT * FROM vote_items WHERE code=?", (b["code"],))]
            sets[tuple(sorted(ks))] += 1
        same_max = max(sets.values()) if sets else 0
        times = sorted(datetime.strptime(b["used_at"], "%Y-%m-%d %H:%M:%S") for b in used)
        burst = 0
        lo = 0
        for hi in range(len(times)):
            while times[hi] - times[lo] > timedelta(minutes=10):
                lo += 1
            burst = max(burst, hi - lo + 1)
        flags = []
        if same_max >= 3:
            flags.append(f"まったく同じ組み合わせの票が{same_max}票")
        if burst >= 5:
            flags.append(f"10分以内に{burst}票が集中")
        if issued and len(used) == issued and issued >= 10:
            flags.append("配布したIDがすべて使われている（10枚以上）")
        res.append({"store_id": s["id"], "store": (s["name"] + " " + (s["branch"] or "")).strip(),
                    "issued": issued, "used": len(used),
                    "rate": round(len(used) / issued * 100) if issued else 0,
                    "same_max": same_max, "burst": burst, "flags": flags})
    res.sort(key=lambda x: (-len(x["flags"]), x["store_id"]))
    return res


def dashboard(con):
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    tot = {
        "stores": one("SELECT COUNT(*) FROM stores WHERE status='approved'"),
        "pending": one("SELECT COUNT(*) FROM stores WHERE status='pending'"),
        "issued": one("SELECT COUNT(*) FROM ballots WHERE void_at IS NULL"),
        "used": one("SELECT COUNT(*) FROM ballots WHERE used_at IS NOT NULL"),
        "void": one("SELECT COUNT(*) FROM ballots WHERE void_at IS NOT NULL"),
        "open": vote_state(con)["open"],
    }
    tot["vote"] = vote_state(con)
    tot["rate"] = round(tot["used"] / tot["issued"] * 100) if tot["issued"] else 0
    daily = [dict(r) for r in con.execute("""SELECT substr(used_at,1,10) day, COUNT(*) n FROM ballots
        WHERE used_at IS NOT NULL GROUP BY day ORDER BY day""")]
    prefs = [dict(r) for r in con.execute("""SELECT s.pref, COUNT(DISTINCT s.id) stores,
        SUM(b.void_at IS NULL) issued, SUM(b.used_at IS NOT NULL) used
        FROM stores s JOIN ballots b ON b.store_id=s.id WHERE s.status='approved'
        GROUP BY s.pref ORDER BY used DESC""")]
    for p in prefs:
        p["rate"] = round(p["used"] / p["issued"] * 100) if p["issued"] else 0
    flagged = [a for a in anomalies(con) if a["flags"]]
    top = aggregate(con)[:5]
    pending = [dict(r) for r in con.execute("SELECT id, name, branch, pref, staff_count, created_at FROM stores "
                                            "WHERE status='pending' ORDER BY id")]
    return {"totals": tot, "daily": daily, "prefs": prefs, "flagged": flagged, "top": top,
            "pending": pending, "suggestions": len(suggestions(con))}


def store_detail(con, sid):
    s = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
    if not s:
        return None
    ballots = [{"code": fmt_code(r["code"]), "issued_at": r["issued_at"], "used_at": r["used_at"],
                "void_at": r["void_at"],
                "status": "void" if r["void_at"] else ("used" if r["used_at"] else "unused")}
               for r in con.execute("SELECT * FROM ballots WHERE store_id=? ORDER BY issued_at, code", (sid,))]
    books = Counter()
    for r in con.execute("""SELECT v.title FROM vote_items v JOIN ballots b ON b.code=v.code
                            WHERE b.store_id=?""", (sid,)):
        books[r["title"]] += 1
    flags = next((a["flags"] for a in anomalies(con) if a["store_id"] == sid), [])
    return {"store": dict(s), "ballots": ballots, "flags": flags,
            "books": [{"title": t, "n": n} for t, n in books.most_common(10)]}


# ------------------------------------------------------------------ メール
SMTP_PATH = os.path.join(DATA_DIR, "smtp.json")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def store_name(s):
    return (s["name"] + " " + (s["branch"] or "")).strip()


def period_text(con):
    v = vote_state(con)

    def f(x):
        if not x:
            return "未定"
        d = datetime.strptime(x, "%Y-%m-%dT%H:%M")
        return f"{d.year}年{d.month}月{d.day}日（{'月火水木金土日'[d.weekday()]}）{d.hour}:{d.minute:02d}"
    return f"{f(v['start'])} 〜 {f(v['end'])}"


def mail_text(con, s, kind, base):
    """お店に送るメールの文面。kind: received（受付）／issued（発行）"""
    name = store_name(s)
    sign = "\n\n――――――――――\n本屋大賞 実行委員会 事務局\n※このメールは送信専用です。"
    if kind == "received":
        return ("【本屋大賞】参加のお申し込みを受け付けました",
                f"{name} ご担当者さま\n\n本屋大賞の投票へのお申し込みをありがとうございます。\n"
                f"以下の内容で受け付けました。\n\n・お店：{name}（{s['pref']}）\n・投票券（ID）の発行枚数：{s['staff_count']}枚\n\n"
                "事務局で内容を確認したあと、投票券（ID）を発行し、このメールアドレスへお知らせします。"
                "しばらくお待ちください。" + sign)
    n = con.execute("SELECT COUNT(*) FROM ballots WHERE store_id=? AND void_at IS NULL", (s["id"],)).fetchone()[0]
    page = base + "status.html?t=" + s["view_token"]
    return ("【本屋大賞】投票券（ID）を発行しました",
            f"{name} ご担当者さま\n\n本屋大賞の投票券（ID）を {n}枚 発行しました。\n\n"
            f"■ お店専用のページ\n{page}\n\n"
            "このページから、投票券の印刷と、何枚が投票に使われたかの確認ができます。\n"
            "印刷した投票券は点線で切り取り、従業員さん1人に1枚ずつお配りください。\n"
            "※このページのアドレスはお店の方だけで管理し、外には出さないでください。\n\n"
            f"■ 投票の受付期間\n{period_text(con)}\n\n"
            f"■ 投票ページ（従業員さんが投票するページ）\n{base}" + sign)


def send_mail(con, s, kind, base):
    """送ったメールは必ず控え（outbox）に残す。data/smtp.json があれば実際に送る"""
    subject, body = mail_text(con, s, kind, base)
    status, note = "saved", "送信設定がないため控えだけ保存"
    if os.path.exists(SMTP_PATH):
        try:
            import smtplib
            from email.message import EmailMessage
            with open(SMTP_PATH) as f:
                cfg = json.load(f)
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = subject, cfg["from"], s["email"]
            m.set_content(body)
            with smtplib.SMTP(cfg["host"], int(cfg.get("port", 587)), timeout=15) as smtp:
                smtp.starttls()
                smtp.login(cfg["user"], cfg["password"])
                smtp.send_message(m)
            status, note = "sent", ""
        except Exception as e:
            status, note = "error", str(e)[:200]
    con.execute("INSERT INTO outbox(store_id, kind, to_addr, subject, body, created_at, status, note) VALUES(?,?,?,?,?,?,?,?)",
                (s["id"], kind, s["email"], subject, body, now_str(), status, note))
    return {"status": status, "subject": subject, "body": body, "to": s["email"]}


def approve_store(con, sid, n):
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE stores SET status='approved', view_token=COALESCE(view_token, ?) WHERE id=?",
                (secrets.token_urlsafe(12), sid))
    made = issue_codes(con, sid, n)
    con.execute("COMMIT")
    return made


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "VoteProto/1.0"

    def log_message(self, fmt, *args):
        # アクセス元を記録しない（画面に要点だけ出す）
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    # --- 共通
    def send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def err(self, msg, status=400):
        self.send_json({"ok": False, "error": msg}, status)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 100_000:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def client(self):
        return self.client_address[0]

    def is_admin(self):
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        t = c.get("adm")
        if not t:
            return False
        exp = admin_sessions.get(t.value)
        return bool(exp and exp > time.time())

    def too_many_fails(self):
        ip = self.client()
        cut = time.time() - FAIL_WINDOW
        fail_log[ip] = [t for t in fail_log[ip] if t > cut]
        return len(fail_log[ip]) >= FAIL_LIMIT

    def add_fail(self):
        fail_log[self.client()].append(time.time())

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        fp = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not fp.startswith(STATIC) or not os.path.isfile(fp):
            self.send_error(404)
            return
        ctype = {".html": "text/html", ".css": "text/css", ".js": "application/javascript",
                 ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".png": "image/png"}.get(os.path.splitext(fp)[1], "application/octet-stream")
        with open(fp, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("text", "application/javascript")) else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # --- GET
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path
        if not p.startswith("/api/"):
            return self.static(p)
        con = db()
        try:
            if p == "/api/status":
                return self.send_json(dict(vote_state(con), max_books=MAX_BOOKS, books=BOOK_INFO, total_books=len(BOOKS)))
            if p == "/api/books":
                return self.send_json({"books": search_books((q.get("q") or [""])[0])})
            if p == "/api/store-status":
                if self.too_many_fails():
                    return self.err("しばらく時間をおいてください", 429)
                t = (q.get("t") or [""])[0]
                s = con.execute("SELECT * FROM stores WHERE view_token=? AND status='approved'", (t,)).fetchone() if t else None
                if not s:
                    self.add_fail()
                    return self.err("このページは見つかりません。届いたURLをもう一度ご確認ください。", 404)
                one = lambda sql: con.execute(sql, (s["id"],)).fetchone()[0]
                issued = one("SELECT COUNT(*) FROM ballots WHERE store_id=? AND void_at IS NULL")
                used = one("SELECT COUNT(*) FROM ballots WHERE store_id=? AND used_at IS NOT NULL")
                return self.send_json({"ok": True, "store": (s["name"] + " " + (s["branch"] or "")).strip(),
                                       "issued": issued, "used": used, "unused": issued - used,
                                       "rate": round(used / issued * 100) if issued else 0, "vote": vote_state(con)})
            if p == "/api/store-ballots":
                if self.too_many_fails():
                    return self.err("しばらく時間をおいてください", 429)
                t = (q.get("t") or [""])[0]
                s = con.execute("SELECT * FROM stores WHERE view_token=? AND status='approved'", (t,)).fetchone() if t else None
                if not s:
                    self.add_fail()
                    return self.err("このページは見つかりません。届いたURLをもう一度ご確認ください。", 404)
                rows = con.execute("SELECT code FROM ballots WHERE store_id=? AND void_at IS NULL ORDER BY issued_at, code",
                                   (s["id"],)).fetchall()
                return self.send_json({"store": {"name": s["name"], "branch": s["branch"]},
                                       "ballots": [{"code": fmt_code(r["code"]), "used": False} for r in rows]})
            if not p.startswith("/api/admin/"):
                return self.err("not found", 404)
            if not self.is_admin():
                return self.err("ログインしてください", 401)
            if p == "/api/admin/outbox":
                rows = con.execute("SELECT o.*, s.name, s.branch FROM outbox o LEFT JOIN stores s ON s.id=o.store_id "
                                   "ORDER BY o.id DESC LIMIT 200").fetchall()
                return self.send_json({"mails": [dict(r) for r in rows], "smtp": os.path.exists(SMTP_PATH),
                                       "auto_max": int(get_setting(con, "auto_max") or 0)})
            if p == "/api/admin/stores":
                rows = con.execute("""SELECT s.*,
                    (SELECT COUNT(*) FROM ballots b WHERE b.store_id=s.id AND void_at IS NULL) issued,
                    (SELECT COUNT(*) FROM ballots b WHERE b.store_id=s.id AND used_at IS NOT NULL) used
                    FROM stores s ORDER BY s.status='approved', s.id DESC""").fetchall()
                return self.send_json({"stores": [dict(r) for r in rows], "open": vote_state(con)["open"],
                                       "vote": vote_state(con), "auto_max": int(get_setting(con, "auto_max") or 0)})
            if p == "/api/admin/ballots":
                sid = int((q.get("store_id") or ["0"])[0])
                s = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
                if not s:
                    return self.err("店舗がありません", 404)
                rows = con.execute("SELECT code, used_at FROM ballots WHERE store_id=? AND void_at IS NULL "
                                   "ORDER BY issued_at, code", (sid,)).fetchall()
                return self.send_json({"store": dict(s), "ballots": [
                    {"code": fmt_code(r["code"]), "raw": r["code"], "used": bool(r["used_at"])} for r in rows]})
            if p == "/api/admin/dashboard":
                return self.send_json(dashboard(con))
            if p == "/api/admin/store":
                sid = int((q.get("id") or ["0"])[0])
                d = store_detail(con, sid)
                return self.send_json(d) if d else self.err("店舗がありません", 404)
            if p == "/api/admin/results":
                total = con.execute("SELECT COUNT(*) FROM ballots WHERE used_at IS NOT NULL").fetchone()[0]
                issued = con.execute("SELECT COUNT(*) FROM ballots WHERE void_at IS NULL").fetchone()[0]
                return self.send_json({"results": aggregate(con), "ballots_used": total,
                                       "ballots_issued": issued, "points": POINTS})
            if p == "/api/admin/suggestions":
                lab = key_labels(con)
                merged = [dict(r, src_label=lab.get(r["src"], r["src"]), dst_label=lab.get(r["dst"], r["dst"]))
                          for r in con.execute("SELECT * FROM merges ORDER BY rowid DESC")]
                return self.send_json({"suggestions": suggestions(con), "merges": merged})
            if p == "/api/admin/anomalies":
                return self.send_json({"stores": anomalies(con)})
            if p == "/api/admin/export.csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["順位", "書名", "著者", "点数", "票数", "投票店舗数", "表記ゆれ"])
                for x in aggregate(con):
                    w.writerow([x["rank"], x["title"], x["author"], x["points"], x["votes"], x["stores"],
                                " / ".join(f'{v["title"]}（{v["author"]}）×{v["count"]}' for v in x["variants"])])
                data = ("﻿" + buf.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", "attachment; filename=results.csv")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self.err("not found", 404)
        finally:
            con.close()

    # --- POST
    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        d = self.body()
        con = db()
        try:
            if p == "/api/check":
                return self.api_check(con, d)
            if p == "/api/vote":
                with write_lock:
                    return self.api_vote(con, d)
            if p == "/api/store-apply":
                return self.api_apply(con, d)
            if p == "/api/admin/login":
                if self.too_many_fails():
                    return self.err("しばらく時間をおいてください", 429)
                with open(PW_PATH) as f:
                    pw = f.read().strip()
                if not secrets.compare_digest(str(d.get("password", "")), pw):
                    self.add_fail()
                    return self.err("パスワードが違います", 401)
                t = secrets.token_urlsafe(24)
                admin_sessions[t] = time.time() + 8 * 3600
                return self.send_json({"ok": True}, extra_headers={
                    "Set-Cookie": f"adm={t}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800"})
            if not p.startswith("/api/admin/"):
                return self.err("not found", 404)
            if not self.is_admin():
                return self.err("ログインしてください", 401)
            with write_lock:
                return self.admin_post(con, p, d)
        finally:
            con.close()

    def api_check(self, con, d):
        if self.too_many_fails():
            return self.err("入力ミスが続いたため、しばらく受付を止めています。10分ほど後にお試しください。", 429)
        code = clean_code(d.get("code"))
        r = con.execute("""SELECT b.used_at, b.void_at, s.name, s.branch FROM ballots b
                           JOIN stores s ON s.id=b.store_id WHERE b.code=?""", (code,)).fetchone()
        if not r:
            self.add_fail()
            return self.err("このIDは見つかりません。投票券の文字をもう一度ご確認ください。")
        if r["void_at"]:
            return self.err("このIDは無効になっています。お店の担当の方にご確認ください。")
        if r["used_at"]:
            return self.err("このIDはすでに投票に使われています。")
        v = vote_state(con)
        if not v["open"]:
            return self.err(closed_message(v))
        return self.send_json({"ok": True, "code": fmt_code(code),
                               "store": (r["name"] + " " + (r["branch"] or "")).strip()})

    def api_vote(self, con, d):
        if self.too_many_fails():
            return self.err("しばらく時間をおいてください", 429)
        v = vote_state(con)
        if not v["open"]:
            return self.err(closed_message(v))
        code = clean_code(d.get("code"))
        items = d.get("items") or []
        if not isinstance(items, list) or not (1 <= len(items) <= MAX_BOOKS):
            return self.err(f"本は1冊以上{MAX_BOOKS}冊までで選んでください。")
        clean, keys = [], set()
        for it in items:
            bid = str(it.get("book_id") or "").strip()
            if bid:
                b = BOOK_BY_ID.get(bid)
                if not b:
                    return self.err("本の情報が正しくありません。選び直してください。")
                t, a = b["title"], b["author"]
            else:
                t = str(it.get("title") or "").strip()[:100]
                a = str(it.get("author") or "").strip()[:60]
                if not t:
                    return self.err("書名が空の本があります。")
                bid = None
            k = item_key(bid, t, a)
            if k in keys:
                return self.err(f"同じ本が2回選ばれています：{t}")
            keys.add(k)
            clean.append((bid, t, a))
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute("UPDATE ballots SET used_at=? WHERE code=? AND used_at IS NULL AND void_at IS NULL",
                              (now_str(), code))
            if cur.rowcount != 1:
                con.execute("ROLLBACK")
                exists = con.execute("SELECT 1 FROM ballots WHERE code=?", (code,)).fetchone()
                if not exists:
                    self.add_fail()
                    return self.err("このIDは見つかりません。")
                return self.err("このIDはすでに投票に使われているか、無効になっています。")
            for i, (bid, t, a) in enumerate(clean, 1):
                con.execute("INSERT INTO vote_items(code, position, book_id, title, author) VALUES(?,?,?,?,?)",
                            (code, i, bid, t, a))
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        return self.send_json({"ok": True})

    def base_url(self):
        return f"http://{self.headers.get('Host') or '127.0.0.1:%d' % PORT}/"

    def api_apply(self, con, d):
        name = str(d.get("name") or "").strip()[:80]
        branch = str(d.get("branch") or "").strip()[:80]
        pref = str(d.get("pref") or "").strip()[:10]
        email = str(d.get("email") or "").strip()[:120]
        contact = str(d.get("contact") or "").strip()[:40]
        try:
            n = int(d.get("staff_count"))
        except Exception:
            n = 0
        if not name or not pref:
            return self.err("書店名と都道府県は必須です。")
        if not EMAIL_RE.match(email):
            return self.err("投票券のお知らせを送るメールアドレスを正しく入力してください。")
        if email != str(d.get("email2") or "").strip():
            return self.err("確認用のメールアドレスが一致しません。")
        if not (1 <= n <= MAX_STAFF_PER_STORE):
            return self.err(f"発行枚数は1〜{MAX_STAFF_PER_STORE}枚で入力してください。")
        if not d.get("agree"):
            return self.err("「IDは従業員1人に1枚配る」への同意が必要です。")
        with write_lock:
            cur = con.execute("INSERT INTO stores(name, branch, pref, contact, email, staff_count, created_at) VALUES(?,?,?,?,?,?,?)",
                              (name, branch, pref, contact, email, n, now_str()))
            sid = cur.lastrowid
            auto_max = int(get_setting(con, "auto_max") or 0)
            auto = 0 < n <= auto_max
            if auto:
                approve_store(con, sid, n)
            s = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
            mail = send_mail(con, s, "issued" if auto else "received", self.base_url())
        return self.send_json({"ok": True, "auto": auto, "mail_status": mail["status"]})

    def admin_post(self, con, p, d):
        if p == "/api/admin/approve":
            sid = int(d.get("id") or 0)
            s = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
            if not s:
                return self.err("店舗がありません", 404)
            n = int(d.get("count") or s["staff_count"] or 0)
            if not (1 <= n <= MAX_STAFF_PER_STORE):
                return self.err("発行枚数が正しくありません")
            if s["status"] == "approved":
                return self.err("この店舗はもう承認済みです")
            made = approve_store(con, sid, n)
            s = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
            mail = send_mail(con, s, "issued", self.base_url()) if s["email"] else {"status": "none"}
            return self.send_json({"ok": True, "issued": len(made), "mail_status": mail["status"]})
        if p == "/api/admin/resend":
            s = con.execute("SELECT * FROM stores WHERE id=?", (int(d.get("id") or 0),)).fetchone()
            if not s or not s["email"]:
                return self.err("メールアドレスが登録されていません")
            mail = send_mail(con, s, "issued" if s["status"] == "approved" else "received", self.base_url())
            return self.send_json({"ok": True, "mail_status": mail["status"]})
        if p == "/api/admin/add-ids":
            sid = int(d.get("id") or 0)
            n = int(d.get("count") or 0)
            s = con.execute("SELECT * FROM stores WHERE id=? AND status='approved'", (sid,)).fetchone()
            if not s:
                return self.err("承認済みの店舗だけ追加発行できます")
            have = con.execute("SELECT COUNT(*) FROM ballots WHERE store_id=? AND void_at IS NULL", (sid,)).fetchone()[0]
            if not (1 <= n) or have + n > MAX_STAFF_PER_STORE:
                return self.err(f"1店舗あたり{MAX_STAFF_PER_STORE}枚までです")
            con.execute("BEGIN IMMEDIATE")
            made = issue_codes(con, sid, n)
            con.execute("COMMIT")
            return self.send_json({"ok": True, "issued": len(made)})
        if p == "/api/admin/void-id":
            code = clean_code(d.get("code"))
            con.execute("BEGIN IMMEDIATE")
            r = con.execute("SELECT * FROM ballots WHERE code=?", (code,)).fetchone()
            if not r or r["used_at"] or r["void_at"]:
                con.execute("ROLLBACK")
                return self.err("未使用のIDだけ無効にできます")
            con.execute("UPDATE ballots SET void_at=? WHERE code=?", (now_str(), code))
            new = issue_codes(con, r["store_id"], 1)[0] if d.get("reissue") else None
            con.execute("COMMIT")
            return self.send_json({"ok": True, "new_code": fmt_code(new) if new else None})
        if p == "/api/admin/reject":
            con.execute("UPDATE stores SET status='rejected' WHERE id=? AND status='pending'", (int(d.get("id") or 0),))
            return self.send_json({"ok": True})
        if p == "/api/admin/merge":
            src, dst = str(d.get("src")), str(d.get("dst"))
            merges = load_merges(con)
            if resolve(dst, merges) == src or src == dst:
                return self.err("同じものはまとめられません")
            con.execute("INSERT OR REPLACE INTO merges VALUES(?,?)", (src, dst))
            return self.send_json({"ok": True})
        if p == "/api/admin/unmerge":
            con.execute("DELETE FROM merges WHERE src=?", (str(d.get("src")),))
            return self.send_json({"ok": True})
        if p == "/api/admin/dismiss":
            a, b = sorted([str(d.get("a")), str(d.get("b"))])
            con.execute("INSERT OR IGNORE INTO dismissed VALUES(?,?)", (a, b))
            return self.send_json({"ok": True})
        if p == "/api/admin/settings":
            pat = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})?$")
            start, end = str(d.get("start") or ""), str(d.get("end") or "")
            if not pat.match(start) or not pat.match(end):
                return self.err("日時の形が正しくありません")
            if start and end and start >= end:
                return self.err("締切は開始より後にしてください")
            con.execute("INSERT OR REPLACE INTO settings VALUES('paused',?)", ("1" if d.get("paused") else "0",))
            con.execute("INSERT OR REPLACE INTO settings VALUES('start',?)", (start,))
            con.execute("INSERT OR REPLACE INTO settings VALUES('end',?)", (end,))
            return self.send_json({"ok": True})
        if p == "/api/admin/auto":
            try:
                m = int(d.get("auto_max") or 0)
            except Exception:
                return self.err("数字で入力してください")
            if not (0 <= m <= MAX_STAFF_PER_STORE):
                return self.err(f"0〜{MAX_STAFF_PER_STORE}で入力してください")
            con.execute("INSERT OR REPLACE INTO settings VALUES('auto_max',?)", (str(m),))
            return self.send_json({"ok": True})
        return self.err("not found", 404)


# ------------------------------------------------------------------ お試しデータ
def pick_demo_books(n=24):
    """お試しの票に使う本を一覧から選ぶ（表紙があり、版の違いがない本を期間全体からまんべんなく）"""
    pool = [b for b in BOOKS if b["author"] and not b["edition"] and len(b["title"]) <= 18
            and b["title_yomi"] and b["author_yomi"]]
    good = [b for b in pool if b["cover"]] or pool
    if len(good) < n:
        good = pool if len(pool) >= n else BOOKS
    seen, out = set(), []
    step = max(1, len(good) // (n * 2))
    for b in good[::step] + good:
        if b["title"] not in seen:
            seen.add(b["title"])
            out.append(b)
        if len(out) == n:
            break
    return out


def kana(s):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s).replace("・", " ")


def demo_plan(pick):
    """お試しの票。書き間違い（手入力）も混ぜて、名寄せと不正チェックを試せるようにする"""
    B = lambda i: (pick[i - 1]["book_id"], None, None)
    kana_author = lambda i: (None, pick[i - 1]["title"], kana(pick[i - 1]["author_yomi"]))
    drop_last = lambda i: (None, pick[i - 1]["title"][:-1], pick[i - 1]["author"])
    wide_space = lambda i: (None, pick[i - 1]["title"], pick[i - 1]["author"][:2] + "\u3000" + pick[i - 1]["author"][2:])
    no_author = lambda i: (None, pick[i - 1]["title"], "")
    return [
        [  # 1店目：ふつうの投票＋書き間違い
            [B(1), B(2), B(5), B(8), B(12)],
            [B(1), B(4), B(6), wide_space(2)],
            [drop_last(1), B(9), B(15)],
            [B(2), B(5), B(18), B(19), B(20)],
            [kana_author(1), B(7), B(13)],
        ],
        [  # 2店目
            [B(5), B(1), B(11), B(17)],
            [B(3), B(14), B(16)],
            [B(2), B(1), drop_last(5), B(21)],
            [B(23), B(22), B(24)],
            [wide_space(8), B(6), B(10)],
            [no_author(9), B(12)],
        ],
        # 3店目：不自然な集中（同じ5冊×6票を数分のあいだに）
        [[B(24), B(22), B(21), B(20), B(19)] for _ in range(6)] + [[B(1), B(2)]],
    ]


def seed_demo():
    for f in (DB_PATH, DB_PATH + "-journal", DB_PATH + "-wal"):
        if os.path.exists(f):
            os.remove(f)
    init_db()
    con = db()
    stores = [("ひかり書店", "駅前店", "東京都", "03-0000-0001", "hikari-ekimae@example.com", 8),
              ("ブックス青葉", "本店", "宮城県", "", "aoba-shop@example.com", 12),
              ("さくら堂書店", "天神店", "福岡県", "092-000-0003", "sakuradou-tenjin@example.com", 10)]
    sids = []
    for s in stores:
        cur = con.execute("INSERT INTO stores(name, branch, pref, contact, email, staff_count, status, created_at, view_token) "
                          "VALUES(?,?,?,?,?,?,'approved',?,?)", s + (now_str(), secrets.token_urlsafe(12)))
        sids.append(cur.lastrowid)
    cur = con.execute("INSERT INTO stores(name, branch, pref, contact, email, staff_count, created_at) VALUES(?,?,?,?,?,?,?)",
                      ("みなと書房", "", "神奈川県", "045-000-0004", "minato-shobo@example.com", 40, now_str()))
    pending_id = cur.lastrowid
    con.execute("UPDATE settings SET v='30' WHERE k='auto_max'")
    # 受付期間：お試しでは「1週間前から3週間後まで」
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    con.execute("UPDATE settings SET v=? WHERE k='start'", ((today - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M"),))
    con.execute("UPDATE settings SET v=? WHERE k='end'", ((today + timedelta(days=21, hours=23, minutes=59)).strftime("%Y-%m-%dT%H:%M"),))
    codes = {sid: issue_codes(con, sid, n) for sid, n in zip(sids, [8, 12, 10])}
    plan = dict(zip(sids, demo_plan(pick_demo_books())))
    base = datetime.now() - timedelta(days=3)
    for sid, votes in plan.items():
        for i, v in enumerate(votes):
            code = codes[sid][i]
            if sid == sids[2] and i < 6:
                t = base + timedelta(hours=30, minutes=i)
            else:
                t = base + timedelta(hours=i * 7 + sid)
            con.execute("UPDATE ballots SET used_at=? WHERE code=?", (t.strftime("%Y-%m-%d %H:%M:%S"), code))
            for pos, (bid, title, author) in enumerate(v, 1):
                if bid:
                    title, author = BOOK_BY_ID[bid]["title"], BOOK_BY_ID[bid]["author"]
                con.execute("INSERT INTO vote_items(code, position, book_id, title, author) VALUES(?,?,?,?,?)",
                            (code, pos, bid, title, author))
    base_url = f"http://127.0.0.1:{PORT}/"
    for sid in sids + [pending_id]:
        st = con.execute("SELECT * FROM stores WHERE id=?", (sid,)).fetchone()
        send_mail(con, st, "issued" if st["status"] == "approved" else "received", base_url)
    con.close()
    print("お試しデータを入れました（3店舗承認済み・1店舗申請中・投票18票）")


def main():
    load_books()
    print(f"本の一覧：{len(BOOKS)}冊（{BOOK_INFO['source']}）")
    if "--demo" in sys.argv:
        seed_demo()
    else:
        init_db()
    with open(PW_PATH) as f:
        pw = f.read().strip()
    print(f"投票ページ   : http://127.0.0.1:{PORT}/")
    print(f"店舗申請     : http://127.0.0.1:{PORT}/store.html")
    print(f"管理ページ   : http://127.0.0.1:{PORT}/admin.html  （パスワードは data/admin_password.txt）")
    sys.stdout.flush()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
