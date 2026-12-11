/* 本屋大賞 投票サイト：テスト版（GitHub Pages用）
 * server.py と同じ仕組みを、ブラウザの中だけで動くように書き直したもの。
 * データはこの端末のブラウザ（localStorage）にだけ保存され、ほかの人とは共有されない。
 */
(function () {
  "use strict";
  const KEY = "honyaVoteDemo_v3", ADMIN_KEY = "honyaVoteDemoAdmin";
  const MAX_BOOKS = 5, POINTS = [1, 1, 1, 1, 1], MAX_STAFF = 200, DEMO_PW = "demo";
  const ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const BOOKS = window.__BOOKS__ || [], BOOK_INFO = window.__BOOK_INFO__ || {real: false, period: null};
  const bookById = Object.fromEntries(BOOKS.map(b => [b.book_id, b]));
  const pub = b => ({book_id: b.book_id, title: b.title, author: b.author, publisher: b.publisher || "", pubdate: b.pubdate || "", series: b.series || "", edition: b.edition || "", cover: b.cover || ""});
  let db = null, fails = [];

  // ---------- 保存 ----------
  const save = () => localStorage.setItem(KEY, JSON.stringify(db));
  function load() {
    if (db) return;
    try { db = JSON.parse(localStorage.getItem(KEY)); } catch (e) { db = null; }
    if (!db) seed();
  }
  const pad = n => String(n).padStart(2, "0");
  const fmtDate = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const nowStr = () => fmtDate(new Date());
  const parseDate = s => new Date(s.replace(" ", "T"));

  // ---------- ID ----------
  function newCode() { const a = new Uint32Array(12); crypto.getRandomValues(a); return Array.from(a, x => ALPHA[x % 32]).join(""); }
  const cleanCode = s => String(s || "").normalize("NFKC").toUpperCase().replace(/[^A-Z0-9]/g, "");
  const fmtCode = c => (c.match(/.{1,4}/g) || []).join("-");
  function issue(storeId, n) {
    const have = new Set(db.ballots.map(b => b.code)), made = [];
    while (made.length < n) {
      const c = newCode(); if (have.has(c)) continue;
      have.add(c); db.ballots.push({code: c, store_id: storeId, issued_at: nowStr(), used_at: null, void_at: null}); made.push(c);
    }
    return made;
  }

  // ---------- 表記ゆれ対策 ----------
  const PUNCT = /[\s・、。,.!！?？「」『』()（）\[\]【】〈〉《》"'’‘“”~〜‐\-―—:：;；\/／]/g;
  function norm(s) {
    s = String(s || "").normalize("NFKC").toLowerCase();
    s = s.replace(/[ァ-ヶ]/g, c => String.fromCharCode(c.charCodeAt(0) - 0x60));
    return s.replace(PUNCT, "");
  }
  for (const b of BOOKS) {
    if (b.title_yomi === undefined) { const y = b.yomi || "", i = y.indexOf(" "); b.title_yomi = i < 0 ? y : y.slice(0, i); b.author_yomi = i < 0 ? "" : y.slice(i + 1); }
    b._t = norm(b.title) + "\t" + norm(b.title_yomi); b._a = norm(b.author) + "\t" + norm(b.author_yomi) + "\t" + norm(b.series);
  }
  function searchBooks(q) {
    const kw = norm(q); if (!kw) return [];
    const hits = [];
    for (const b of BOOKS) {
      let r; if (b._t.includes(kw)) r = b._t.startsWith(kw) ? 0 : 1; else if (b._a.includes(kw)) r = 2; else continue;
      hits.push([r, b]);
    }
    hits.sort((x, y) => x[0] - y[0] || (y[1].pubdate || "").localeCompare(x[1].pubdate || ""));
    return hits.slice(0, 30).map(h => pub(h[1]));
  }
  // 受付期間
  const isoMin = d => fmtDate(d).replace(" ", "T").slice(0, 16);
  function voteState() {
    const st = db.settings, now = isoMin(new Date());
    const state = st.paused ? "paused" : st.start && now < st.start ? "before" : st.end && now > st.end ? "closed" : "open";
    return {state, open: state === "open", start: st.start || "", end: st.end || "", paused: !!st.paused, now: fmtDate(new Date()).replace(" ", "T")};
  }
  const closedMsg = v => v.state === "before" ? `投票の受付はまだ始まっていません（${v.start.replace("T", " ")}から）。` : v.state === "closed" ? "投票の受付は締め切りました。" : "現在、投票の受付を一時停止しています。";
  const token = () => { const a = new Uint8Array(12); crypto.getRandomValues(a); return Array.from(a, x => x.toString(16).padStart(2, "0")).join(""); };
  const itemKey = (bid, t, a) => bid ? "b:" + bid : "t:" + norm(t) + "|" + norm(a);
  function resolve(k) { const seen = new Set(); while (db.merges[k] && !seen.has(k)) { seen.add(k); k = db.merges[k]; } return k; }
  // 似ている度（Pythonのdifflibと同じ考え方）
  function matchLen(a, b, alo, ahi, blo, bhi) {
    let best = 0, bi = alo, bj = blo;
    for (let i = alo; i < ahi; i++) for (let j = blo; j < bhi; j++) {
      let k = 0; while (i + k < ahi && j + k < bhi && a[i + k] === b[j + k]) k++;
      if (k > best) { best = k; bi = i; bj = j; }
    }
    return best ? best + matchLen(a, b, alo, bi, blo, bj) + matchLen(a, b, bi + best, ahi, bj + best, bhi) : 0;
  }
  const ratio = (a, b) => (a.length + b.length) ? 2 * matchLen(a, b, 0, a.length, 0, b.length) / (a.length + b.length) : 1;

  const ballotMap = () => Object.fromEntries(db.ballots.map(b => [b.code, b]));
  const storeName = s => (s.name + " " + (s.branch || "")).trim();

  function aggregate() {
    const bm = ballotMap(), groups = {};
    for (const r of db.items) {
      const raw = itemKey(r.book_id, r.title, r.author), k = resolve(raw);
      const g = groups[k] || (groups[k] = {key: k, points: 0, votes: 0, stores: new Set(), labels: {}, raw: new Set()});
      g.points += POINTS[r.position - 1] || 0; g.votes++;
      g.stores.add(bm[r.code].store_id);
      const lk = JSON.stringify([r.title || "", r.author || ""]); g.labels[lk] = (g.labels[lk] || 0) + 1;
      g.raw.add(raw);
    }
    const out = Object.values(groups).map(g => {
      const variants = Object.entries(g.labels).sort((x, y) => y[1] - x[1]).map(([lk, n]) => { const [t, a] = JSON.parse(lk); return {title: t, author: a, count: n}; });
      let title, author, fromCat = false, yomi = ["", ""];
      const b = g.key.startsWith("b:") && bookById[g.key.slice(2)];
      if (b) { title = b.title; author = b.author; fromCat = true; yomi = [b.title_yomi || "", b.author_yomi || ""]; }
      else { title = variants[0].title; author = variants[0].author; }
      return {key: g.key, title, author, from_catalog: fromCat, yomi, cover: b ? (b.cover || "") : "", points: g.points, votes: g.votes, stores: g.stores.size, variants, merged_from: g.raw.size};
    });
    out.sort((x, y) => y.points - x.points || y.votes - x.votes || (x.title < y.title ? -1 : 1));
    let rank = 0, prev = null;
    out.forEach((x, i) => { const cur = x.points + "/" + x.votes; if (cur !== prev) { rank = i + 1; prev = cur; } x.rank = rank; });
    return out;
  }

  function forms(g, i) {
    const vals = [norm(i ? g.author : g.title), norm(g.yomi[i])];
    for (const v of g.variants) vals.push(norm(i ? v.author : v.title));
    return [...new Set(vals)].filter(Boolean);
  }
  const bestSim = (xs, ys) => { let b = 0; for (const x of xs) for (const y of ys) b = Math.max(b, ratio(x, y)); return b; };

  function suggestions() {
    const gs = aggregate(), dis = new Set(db.dismissed), out = [];
    for (let i = 0; i < gs.length; i++) for (let j = i + 1; j < gs.length; j++) {
      const g1 = gs[i], g2 = gs[j], pair = [g1.key, g2.key].sort().join("\t");
      if (dis.has(pair)) continue;
      const t1 = forms(g1, 0), t2 = forms(g2, 0);
      let ts = bestSim(t1, t2);
      if (t1.some(a => t2.some(b => a.includes(b) || b.includes(a)))) ts = Math.max(ts, 0.85);
      const hasA = forms(g1, 1).length && forms(g2, 1).length;
      const us = hasA ? bestSim(forms(g1, 1), forms(g2, 1)) : null;
      if (ts < 0.7 || (us !== null && us < 0.5)) continue;
      const score = ts * 0.7 + (us !== null ? us : 0.5) * 0.3;
      let keep = g1, absorb = g2;
      if ((g2.from_catalog && !g1.from_catalog) || (g2.from_catalog === g1.from_catalog && g2.votes > g1.votes)) { keep = g2; absorb = g1; }
      out.push({score: Math.round(score * 100) / 100, keep, absorb});
    }
    return out.sort((a, b) => b.score - a.score).slice(0, 100);
  }

  function anomalies() {
    const res = [];
    for (const s of db.stores.filter(s => s.status === "approved")) {
      const bs = db.ballots.filter(b => b.store_id === s.id && !b.void_at), used = bs.filter(b => b.used_at);
      const sets = {};
      for (const b of used) {
        const ks = db.items.filter(r => r.code === b.code).map(r => resolve(itemKey(r.book_id, r.title, r.author))).sort().join("\n");
        sets[ks] = (sets[ks] || 0) + 1;
      }
      const sameMax = Math.max(0, ...Object.values(sets));
      const times = used.map(b => parseDate(b.used_at).getTime()).sort((a, b) => a - b);
      let burst = 0, lo = 0;
      for (let hi = 0; hi < times.length; hi++) { while (times[hi] - times[lo] > 600000) lo++; burst = Math.max(burst, hi - lo + 1); }
      const flags = [];
      if (sameMax >= 3) flags.push(`まったく同じ組み合わせの票が${sameMax}票`);
      if (burst >= 5) flags.push(`10分以内に${burst}票が集中`);
      if (bs.length && used.length === bs.length && bs.length >= 10) flags.push("配布したIDがすべて使われている（10枚以上）");
      res.push({store_id: s.id, store: storeName(s), issued: bs.length, used: used.length,
        rate: bs.length ? Math.round(used.length / bs.length * 100) : 0, same_max: sameMax, burst, flags});
    }
    return res.sort((a, b) => b.flags.length - a.flags.length || a.store_id - b.store_id);
  }

  function keyLabels() {
    const lab = {};
    for (const r of db.items) { const k = itemKey(r.book_id, r.title, r.author); if (!lab[k]) lab[k] = `${r.title}（${r.author || "著者なし"}）`; }
    for (const b of BOOKS) lab["b:" + b.book_id] = `${b.title}（${b.author}）`;
    return lab;
  }

  function dashboard() {
    const live = db.ballots.filter(b => !b.void_at), used = db.ballots.filter(b => b.used_at);
    const t = {stores: db.stores.filter(s => s.status === "approved").length, pending: db.stores.filter(s => s.status === "pending").length,
      issued: live.length, used: used.length, void: db.ballots.length - live.length, open: voteState().open, vote: voteState()};
    t.rate = t.issued ? Math.round(t.used / t.issued * 100) : 0;
    const dc = {}; for (const b of used) { const d = b.used_at.slice(0, 10); dc[d] = (dc[d] || 0) + 1; }
    const daily = Object.keys(dc).sort().map(day => ({day, n: dc[day]}));
    const pm = {};
    for (const s of db.stores.filter(s => s.status === "approved")) {
      const p = pm[s.pref] || (pm[s.pref] = {pref: s.pref, stores: 0, issued: 0, used: 0}); p.stores++;
      for (const b of db.ballots.filter(b => b.store_id === s.id)) { if (!b.void_at) p.issued++; if (b.used_at) p.used++; }
    }
    const prefs = Object.values(pm).map(p => ({...p, rate: p.issued ? Math.round(p.used / p.issued * 100) : 0})).sort((a, b) => b.used - a.used);
    return {totals: t, daily, prefs, flagged: anomalies().filter(a => a.flags.length), top: aggregate().slice(0, 5),
      pending: db.stores.filter(s => s.status === "pending"), suggestions: suggestions().length};
  }

  function storeDetail(id) {
    const s = db.stores.find(s => s.id === id); if (!s) return null;
    const bs = db.ballots.filter(b => b.store_id === id);
    const codes = new Set(bs.map(b => b.code)), cnt = {};
    for (const r of db.items) if (codes.has(r.code)) cnt[r.title] = (cnt[r.title] || 0) + 1;
    const a = anomalies().find(x => x.store_id === id);
    return {store: s, flags: a ? a.flags : [],
      ballots: bs.map(b => ({code: fmtCode(b.code), issued_at: b.issued_at, used_at: b.used_at, void_at: b.void_at,
        status: b.void_at ? "void" : b.used_at ? "used" : "unused"})),
      books: Object.entries(cnt).sort((x, y) => y[1] - x[1]).slice(0, 10).map(([title, n]) => ({title, n}))};
  }

  // ---------- お店へのメール（テスト版は送らず控えだけ） ----------
  const baseUrl = () => new URL("./", location.href).href;
  function periodText() {
    const v = voteState(), f = x => { if (!x) return "未定"; const d = new Date(x);
      return `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日（${"日月火水木金土"[d.getDay()]}）${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`; };
    return `${f(v.start)} 〜 ${f(v.end)}`;
  }
  function mailText(s, kind) {
    const name = storeName(s), sign = "\n\n――――――――――\n本屋大賞 実行委員会 事務局\n※このメールは送信専用です。";
    if (kind === "received") return ["【本屋大賞】参加のお申し込みを受け付けました",
      `${name} ご担当者さま\n\n本屋大賞の投票へのお申し込みをありがとうございます。\n以下の内容で受け付けました。\n\n・お店：${name}（${s.pref}）\n・投票券（ID）の発行枚数：${s.staff_count}枚\n\n事務局で内容を確認したあと、投票券（ID）を発行し、このメールアドレスへお知らせします。しばらくお待ちください。` + sign];
    const n = db.ballots.filter(b => b.store_id === s.id && !b.void_at).length, base = baseUrl();
    return ["【本屋大賞】投票券（ID）を発行しました",
      `${name} ご担当者さま\n\n本屋大賞の投票券（ID）を ${n}枚 発行しました。\n\n■ お店専用のページ\n${base}status.html?t=${s.view_token}\n\nこのページから、投票券の印刷と、何枚が投票に使われたかの確認ができます。\n印刷した投票券は点線で切り取り、従業員さん1人に1枚ずつお配りください。\n※このページのアドレスはお店の方だけで管理し、外には出さないでください。\n\n■ 投票の受付期間\n${periodText()}\n\n■ 投票ページ（従業員さんが投票するページ）\n${base}` + sign];
  }
  function sendMail(s, kind) {
    const [subject, body] = mailText(s, kind);
    db.outbox = db.outbox || [];
    db.outbox.push({id: db.outbox.length + 1, store_id: s.id, kind, to_addr: s.email, subject, body, created_at: nowStr(), status: "saved", note: "テスト版のため実際には送っていません"});
    return {status: "saved", subject, body, to: s.email};
  }
  function approveStore(s, n) { s.status = "approved"; s.view_token = s.view_token || token(); return issue(s.id, n); }

  // ---------- 窓口（server.py と同じ住所・同じ返事） ----------
  const ok = (body) => ({status: 200, body: {ok: true, ...body}});
  const ng = (error, status = 400) => ({status, body: {ok: false, error}});
  const isAdmin = () => Number(localStorage.getItem(ADMIN_KEY) || 0) > Date.now();
  const tooMany = () => { const cut = Date.now() - 600000; fails = fails.filter(t => t > cut); return fails.length >= 10; };

  function route(method, path, q, d) {
    if (method === "GET") {
      if (path === "/api/status") return {status: 200, body: {...voteState(), max_books: MAX_BOOKS, books: BOOK_INFO, total_books: BOOKS.length}};
      if (path === "/api/books") return {status: 200, body: {books: searchBooks(q.q)}};
      if (path === "/api/store-status") {
        if (tooMany()) return ng("しばらく時間をおいてください", 429);
        const s = q.t && db.stores.find(s => s.view_token === q.t && s.status === "approved");
        if (!s) { fails.push(Date.now()); return ng("このページは見つかりません。届いたURLをもう一度ご確認ください。", 404); }
        const issued = db.ballots.filter(b => b.store_id === s.id && !b.void_at).length, used = db.ballots.filter(b => b.store_id === s.id && b.used_at).length;
        return ok({store: storeName(s), issued, used, unused: issued - used, rate: issued ? Math.round(used / issued * 100) : 0, vote: voteState()});
      }
      if (path === "/api/store-ballots") {
        if (tooMany()) return ng("しばらく時間をおいてください", 429);
        const s = q.t && db.stores.find(s => s.view_token === q.t && s.status === "approved");
        if (!s) { fails.push(Date.now()); return ng("このページは見つかりません。届いたURLをもう一度ご確認ください。", 404); }
        return {status: 200, body: {store: {name: s.name, branch: s.branch}, ballots: db.ballots.filter(b => b.store_id === s.id && !b.void_at).map(b => ({code: fmtCode(b.code), used: false}))}};
      }
      if (!path.startsWith("/api/admin/")) return ng("not found", 404);
      if (!isAdmin()) return ng("ログインしてください", 401);
      if (path === "/api/admin/outbox") {
        const mails = (db.outbox || []).slice().reverse().map(m => { const s = db.stores.find(s => s.id === m.store_id) || {}; return {...m, name: s.name, branch: s.branch}; });
        return {status: 200, body: {mails, smtp: false, auto_max: db.settings.auto_max || 0}};
      }
      if (path === "/api/admin/stores") {
        const stores = db.stores.map(s => ({...s,
          issued: db.ballots.filter(b => b.store_id === s.id && !b.void_at).length,
          used: db.ballots.filter(b => b.store_id === s.id && b.used_at).length}))
          .sort((a, b) => (a.status === "approved") - (b.status === "approved") || b.id - a.id);
        return {status: 200, body: {stores, open: voteState().open, vote: voteState(), auto_max: db.settings.auto_max || 0}};
      }
      if (path === "/api/admin/ballots") {
        const s = db.stores.find(s => s.id === +q.store_id); if (!s) return ng("店舗がありません", 404);
        return {status: 200, body: {store: s, ballots: db.ballots.filter(b => b.store_id === s.id && !b.void_at).map(b => ({code: fmtCode(b.code), raw: b.code, used: !!b.used_at}))}};
      }
      if (path === "/api/admin/dashboard") return {status: 200, body: dashboard()};
      if (path === "/api/admin/store") { const d = storeDetail(+q.id); return d ? {status: 200, body: d} : ng("店舗がありません", 404); }
      if (path === "/api/admin/results") return {status: 200, body: {results: aggregate(), points: POINTS,
        ballots_used: db.ballots.filter(b => b.used_at).length, ballots_issued: db.ballots.filter(b => !b.void_at).length}};
      if (path === "/api/admin/suggestions") {
        const lab = keyLabels();
        return {status: 200, body: {suggestions: suggestions(), merges: Object.entries(db.merges).reverse().map(([src, dst]) => ({src, dst, src_label: lab[src] || src, dst_label: lab[dst] || dst}))}};
      }
      if (path === "/api/admin/anomalies") return {status: 200, body: {stores: anomalies()}};
      return ng("not found", 404);
    }
    // POST
    if (path === "/api/check") {
      if (tooMany()) return ng("入力ミスが続いたため、しばらく受付を止めています。10分ほど後にお試しください。", 429);
      const code = cleanCode(d.code), b = db.ballots.find(b => b.code === code);
      if (!b) { fails.push(Date.now()); return ng("このIDは見つかりません。投票券の文字をもう一度ご確認ください。"); }
      if (b.void_at) return ng("このIDは無効になっています。お店の担当の方にご確認ください。");
      if (b.used_at) return ng("このIDはすでに投票に使われています。");
      if (!voteState().open) return ng(closedMsg(voteState()));
      return ok({code: fmtCode(code), store: storeName(db.stores.find(s => s.id === b.store_id))});
    }
    if (path === "/api/vote") {
      if (tooMany()) return ng("しばらく時間をおいてください", 429);
      if (!voteState().open) return ng(closedMsg(voteState()));
      const code = cleanCode(d.code), items = Array.isArray(d.items) ? d.items : [];
      if (items.length < 1 || items.length > MAX_BOOKS) return ng(`本は1冊以上${MAX_BOOKS}冊までで選んでください。`);
      const clean = [], keys = new Set();
      for (const it of items) {
        let bid = String(it.book_id || "").trim(), t, a;
        if (bid) { const bk = bookById[bid]; if (!bk) return ng("本の情報が正しくありません。選び直してください。"); t = bk.title; a = bk.author; }
        else { t = String(it.title || "").trim().slice(0, 100); a = String(it.author || "").trim().slice(0, 60); bid = null; if (!t) return ng("書名が空の本があります。"); }
        const k = itemKey(bid, t, a); if (keys.has(k)) return ng(`同じ本が2回選ばれています：${t}`);
        keys.add(k); clean.push([bid, t, a]);
      }
      const b = db.ballots.find(b => b.code === code);
      if (!b) { fails.push(Date.now()); return ng("このIDは見つかりません。"); }
      if (b.used_at || b.void_at) return ng("このIDはすでに投票に使われているか、無効になっています。");
      b.used_at = nowStr();
      clean.forEach(([bid, t, a], i) => db.items.push({code, position: i + 1, book_id: bid, title: t, author: a}));
      save(); return ok({});
    }
    if (path === "/api/store-apply") {
      const f = k => String(d[k] || "").trim();
      const n = parseInt(d.staff_count, 10) || 0;
      if (!f("name") || !f("pref")) return ng("書店名と都道府県は必須です。");
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(f("email"))) return ng("投票券のお知らせを送るメールアドレスを正しく入力してください。");
      if (f("email") !== f("email2")) return ng("確認用のメールアドレスが一致しません。");
      if (n < 1 || n > MAX_STAFF) return ng(`発行枚数は1〜${MAX_STAFF}枚で入力してください。`);
      if (!d.agree) return ng("「IDは従業員1人に1枚配る」への同意が必要です。");
      const s = {id: ++db.seq, name: f("name").slice(0, 80), branch: f("branch").slice(0, 80), pref: f("pref"), contact: f("contact").slice(0, 40), email: f("email").slice(0, 120), staff_count: n, status: "pending", created_at: nowStr(), view_token: null};
      db.stores.push(s);
      const auto = n <= (db.settings.auto_max || 0);
      if (auto) approveStore(s, n);
      const mail = sendMail(s, auto ? "issued" : "received");
      save(); return ok({auto, mail_status: mail.status, mail_preview: mail});
    }
    if (path === "/api/admin/login") {
      if (tooMany()) return ng("しばらく時間をおいてください", 429);
      if (String(d.password || "") !== DEMO_PW) { fails.push(Date.now()); return ng("パスワードが違います", 401); }
      localStorage.setItem(ADMIN_KEY, String(Date.now() + 8 * 3600 * 1000)); return ok({});
    }
    if (!path.startsWith("/api/admin/")) return ng("not found", 404);
    if (!isAdmin()) return ng("ログインしてください", 401);
    const res = adminPost(path, d); save(); return res;
  }

  function adminPost(p, d) {
    if (p === "/api/admin/approve") {
      const s = db.stores.find(s => s.id === +d.id); if (!s) return ng("店舗がありません", 404);
      const n = +(d.count || s.staff_count); if (!(n >= 1 && n <= MAX_STAFF)) return ng("発行枚数が正しくありません");
      if (s.status === "approved") return ng("この店舗はもう承認済みです");
      const made = approveStore(s, n), mail = s.email ? sendMail(s, "issued") : {status: "none"};
      return ok({issued: made.length, mail_status: mail.status});
    }
    if (p === "/api/admin/resend") {
      const s = db.stores.find(s => s.id === +d.id); if (!s || !s.email) return ng("メールアドレスが登録されていません");
      return ok({mail_status: sendMail(s, s.status === "approved" ? "issued" : "received").status});
    }
    if (p === "/api/admin/auto") {
      const m = parseInt(d.auto_max, 10); if (!(m >= 0 && m <= MAX_STAFF)) return ng(`0〜${MAX_STAFF}で入力してください`);
      db.settings.auto_max = m; return ok({});
    }
    if (p === "/api/admin/add-ids") {
      const s = db.stores.find(s => s.id === +d.id && s.status === "approved"); if (!s) return ng("承認済みの店舗だけ追加発行できます");
      const n = +d.count, have = db.ballots.filter(b => b.store_id === s.id && !b.void_at).length;
      if (!(n >= 1) || have + n > MAX_STAFF) return ng(`1店舗あたり${MAX_STAFF}枚までです`);
      return ok({issued: issue(s.id, n).length});
    }
    if (p === "/api/admin/void-id") {
      const b = db.ballots.find(b => b.code === cleanCode(d.code));
      if (!b || b.used_at || b.void_at) return ng("未使用のIDだけ無効にできます");
      b.void_at = nowStr(); const nw = d.reissue ? issue(b.store_id, 1)[0] : null;
      return ok({new_code: nw ? fmtCode(nw) : null});
    }
    if (p === "/api/admin/reject") { const s = db.stores.find(s => s.id === +d.id && s.status === "pending"); if (s) s.status = "rejected"; return ok({}); }
    if (p === "/api/admin/merge") {
      const src = String(d.src), dst = String(d.dst);
      if (src === dst || resolve(dst) === src) return ng("同じものはまとめられません");
      db.merges[src] = dst; return ok({});
    }
    if (p === "/api/admin/unmerge") { delete db.merges[String(d.src)]; return ok({}); }
    if (p === "/api/admin/dismiss") { const k = [String(d.a), String(d.b)].sort().join("\t"); if (!db.dismissed.includes(k)) db.dismissed.push(k); return ok({}); }
    if (p === "/api/admin/settings") {
      const re = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})?$/, start = String(d.start || ""), end = String(d.end || "");
      if (!re.test(start) || !re.test(end)) return ng("日時の形が正しくありません");
      if (start && end && start >= end) return ng("締切は開始より後にしてください");
      db.settings = {...db.settings, paused: !!d.paused, start, end}; return ok({});
    }
    return ng("not found", 404);
  }

  // ---------- お試しデータ ----------
  function pickDemoBooks(n = 24) {
    const pool = BOOKS.filter(b => b.author && !b.edition && b.title.length <= 18 && b.title_yomi && b.author_yomi);
    let good = pool.filter(b => b.cover); if (good.length < n) good = pool.length >= n ? pool : BOOKS;
    const step = Math.max(1, Math.floor(good.length / (n * 2))), seen = new Set(), out = [];
    for (const b of good.filter((_, i) => i % step === 0).concat(good)) {
      if (!seen.has(b.title)) { seen.add(b.title); out.push(b); }
      if (out.length === n) break;
    }
    return out;
  }
  const kana = s => String(s).replace(/[ァ-ヶ]/g, c => String.fromCharCode(c.charCodeAt(0) - 0x60)).replace(/・/g, " ");
  function seed() {
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const start = new Date(today.getTime() - 7 * 86400000), end = new Date(today.getTime() + 21 * 86400000 + (23 * 60 + 59) * 60000);
    db = {seq: 0, stores: [], ballots: [], items: [], merges: {}, dismissed: [], outbox: [], settings: {paused: false, start: isoMin(start), end: isoMin(end), auto_max: 30}};
    const add = (name, branch, pref, contact, email, n, status) => { const s = {id: ++db.seq, name, branch, pref, contact, email, staff_count: n, status, created_at: nowStr(), view_token: status === "approved" ? token() : null}; db.stores.push(s); return s.id; };
    const sids = [add("ひかり書店", "駅前店", "東京都", "03-0000-0001", "hikari-ekimae@example.com", 8, "approved"),
      add("ブックス青葉", "本店", "宮城県", "", "aoba-shop@example.com", 12, "approved"),
      add("さくら堂書店", "天神店", "福岡県", "092-000-0003", "sakuradou-tenjin@example.com", 10, "approved")];
    add("みなと書房", "", "神奈川県", "045-000-0004", "minato-shobo@example.com", 40, "pending");
    const codes = {}; sids.forEach((id, i) => codes[id] = issue(id, [8, 12, 10][i]));
    const pk = pickDemoBooks(), P = i => pk[i - 1];
    const B = i => [P(i).book_id, null, null];
    const kanaAuthor = i => [null, P(i).title, kana(P(i).author_yomi)];
    const dropLast = i => [null, P(i).title.slice(0, -1), P(i).author];
    const wideSpace = i => [null, P(i).title, P(i).author.slice(0, 2) + "\u3000" + P(i).author.slice(2)];
    const noAuthor = i => [null, P(i).title, ""];
    const plan = [
      [[B(1), B(2), B(5), B(8), B(12)], [B(1), B(4), B(6), wideSpace(2)], [dropLast(1), B(9), B(15)], [B(2), B(5), B(18), B(19), B(20)], [kanaAuthor(1), B(7), B(13)]],
      [[B(5), B(1), B(11), B(17)], [B(3), B(14), B(16)], [B(2), B(1), dropLast(5), B(21)], [B(23), B(22), B(24)], [wideSpace(8), B(6), B(10)], [noAuthor(9), B(12)]],
      [...Array(6)].map(() => [B(24), B(22), B(21), B(20), B(19)]).concat([[B(1), B(2)]]),
    ];
    const base = Date.now() - 3 * 86400000;
    sids.forEach((sid, si) => plan[si].forEach((v, i) => {
      const code = codes[sid][i], b = db.ballots.find(b => b.code === code);
      b.used_at = fmtDate(new Date(si === 2 && i < 6 ? base + 30 * 3600000 + i * 60000 : base + (i * 7 + sid) * 3600000));
      v.forEach(([bid, t, a], pos) => { if (bid) { t = bookById[bid].title; a = bookById[bid].author; } db.items.push({code, position: pos + 1, book_id: bid, title: t, author: a}); });
    }));
    for (const st of db.stores) sendMail(st, st.status === "approved" ? "issued" : "received");
    save();
  }

  // ---------- 通信の差し替え ----------
  const realFetch = window.fetch.bind(window);
  window.fetch = async function (url, opt = {}) {
    const u = new URL(url, location.href), i = u.pathname.indexOf("/api/");
    if (i < 0) return realFetch(url, opt);
    load();
    let body = {}; try { body = opt.body ? JSON.parse(opt.body) : {}; } catch (e) {}
    const r = route((opt.method || "GET").toUpperCase(), u.pathname.slice(i), Object.fromEntries(u.searchParams), body);
    return new Response(JSON.stringify(r.body), {status: r.status, headers: {"Content-Type": "application/json"}});
  };

  // CSV書き出し
  window.demoExportCsv = function () {
    load(); if (!isAdmin()) return;
    const q = v => `"${String(v).replace(/"/g, '""')}"`;
    const rows = [["順位", "書名", "著者", "点数", "票数", "投票店舗数", "表記ゆれ"]].concat(aggregate().map(x =>
      [x.rank, x.title, x.author, x.points, x.votes, x.stores, x.variants.map(v => `${v.title}（${v.author}）×${v.count}`).join(" / ")]));
    const blob = new Blob(["﻿" + rows.map(r => r.map(q).join(",")).join("\r\n")], {type: "text/csv"});
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "results.csv"; a.click();
  };
  window.demoReset = function () {
    if (!confirm("この端末に保存されたテスト用データを消して、お試しデータに戻します。よろしいですか？")) return;
    localStorage.removeItem(KEY); db = null; load(); location.reload();
  };

  // 投票ページ：お試し用IDをすぐ使えるように
  document.addEventListener("DOMContentLoaded", () => {
    const s1 = document.getElementById("s1"), input = document.getElementById("code");
    if (!s1 || !input) return;
    const box = document.createElement("div");
    box.className = "msg info"; box.style.marginTop = "14px";
    box.innerHTML = `<b>テスト用：</b>未使用のお試しIDを押すと入力欄に入ります。<div class="row" id="demoIds" style="margin-top:6px"></div>`;
    s1.appendChild(box);
    load();
    db.ballots.filter(b => !b.used_at && !b.void_at).slice(0, 4).forEach(b => {
      const btn = document.createElement("button"); btn.className = "ghost small code"; btn.textContent = fmtCode(b.code);
      btn.onclick = () => { input.value = fmtCode(b.code); }; box.querySelector("#demoIds").appendChild(btn);
    });
  });
})();
