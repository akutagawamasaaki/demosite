#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ゲーム最新アップデート確認ツール ローカルサーバ

役割:
  - index.html / 静的ファイルの配信（同一オリジンのためCORS不要）
  - GameWith のアプデまとめページを取得し、見出しから更新情報を抽出
  - 取得結果を data.json にキャッシュ

エンドポイント:
  GET  /                     index.html
  GET  /api/games            data.json を返却（無ければ sources.json から雛形生成）
  POST /api/refresh?id=ID    指定タイトルを再取得し data.json を更新
  POST /api/refresh-all      全タイトルを順次再取得

起動: python3 server.py  （ブラウザで http://localhost:8765 ）
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urljoin

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCES_PATH = os.path.join(BASE_DIR, "sources.json")
DATA_PATH = os.path.join(BASE_DIR, "data.json")
PORT = int(os.environ.get("PORT", "8765"))
JST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ----------------------------------------------------------------------------
# GameWith パーサー
# ----------------------------------------------------------------------------
CHAR_SEC = ["新キャラ", "新エージェント", "新オペレーター", "新規キャラ"]
CONTENT_KW = ["新コンテンツ", "新ストーリー", "新マップ", "新エリア", "新任務",
              "新イベント", "新ボス", "新祈願", "新装備", "メインストーリー", "新シティ"]
STOP_KW = ["ガチャ", "音動機", "光円錐", "武器", "ボンプ", "メンテ", "過去",
           "予告番組", "生放送", "交換コード", "配布", "スケジュール", "改善",
           "仕様", "PV", "ロードマップ", "補填"]
JUNK_RE = re.compile(r"(一覧|ランキング|記事|データベース|関連|おすすめ|シミュ|評価|掲示板|まとめ$|の最強|攻略|アイコン|システム|その他)")
BAD_NAME = re.compile(r"(情報|光円錐|音動機|武器|ガチャ|復刻|コンテンツ|ストーリー|イベント|聖遺物|音骸|コラボ|装備|ハーモニー|アクセサリ|^新|・$|^・)")
DATE_RE = re.compile(r"(\d{1,2}[/／]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)")
NAME_RE = re.compile(r"新キャラ[「【]([^」】]+)[」】]|新キャラ[：:]\s*([^\s、。]+?)(?:が|を|実装|登場|$)")
IMPL_RE = re.compile(r"(?:に|^|・)([ぁ-んァ-ヶ一-龠ー・]{2,10})が(?:実装|登場|参戦)")


def _clean(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s)).strip()


PLACEHOLDER_IMG = re.compile(r"transparent1px|blank\.|data:image|/1px\.|spacer", re.I)


def _img_src(tag):
    """img タグから実体の画像URLを返す。遅延読込のプレースホルダ（1px透過等）は
    避け、data-original / data-src を優先する。無ければ src。"""
    for attr in ("data-original", "data-src"):
        m = re.search(attr + r'="([^"]+)"', tag)
        if m and not PLACEHOLDER_IMG.search(m.group(1)):
            return m.group(1)
    m = re.search(r'(?:^|\s)src="([^"]+)"', tag)
    return m.group(1) if m and not PLACEHOLDER_IMG.search(m.group(1)) else None


def _img_map(html):
    """ページ内の <img alt="名前" src="…"> から 名前→画像URL の対応表を作る。"""
    m = {}
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        a = re.search(r'alt="([^"]*)"', tag)
        s = _img_src(tag)
        if a and s and a.group(1).strip():
            m.setdefault(a.group(1).strip(), s)
    return m


def parse_gamewith(html):
    """GameWith のアプデまとめページHTMLから更新情報を抽出する。"""
    mt = re.search(r"<title>([^<]*)</title>", html)
    title = _clean(mt.group(1)) if mt else ""
    md = re.search(r'<meta name="description" content="([^"]*)"', html)
    desc = _clean(md.group(1)) if md else ""

    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", html)
    heads = [_clean(h) for h in re.findall(r"(?is)<h[23][^>]*>(.*?)</h[23]>", t)]
    heads = [h for h in heads if h]
    imgs = _img_map(html)

    # バージョン
    blob = title + " " + desc + " " + " ".join(heads[:30])
    vm = re.search(r"Ver\.?\s*([\d.]+)", blob)
    if vm:
        version = "Ver." + vm.group(1)
    else:
        bm = re.search(r"「([^」]+)」", title) or re.search(r"｜([^｜【】]+?)【", title)
        version = bm.group(1).strip() if bm else ""

    # 今後のスケジュール表から「現行より先のバージョン」の予定日を抽出（暫定）
    cur = re.search(r"(\d+\.\d+)", version)
    gw_next = _schedule_next(html, cur.group(1) if cur else None)

    # 新キャラ（名前＋画像）
    names, mode = [], None
    for h in heads:
        nm = NAME_RE.search(h)
        if nm:
            name = (nm.group(1) or nm.group(2) or "").strip()
            if name and not BAD_NAME.search(name) and not JUNK_RE.search(name):
                names.append(name)
                continue
        im = IMPL_RE.search(h)
        if im and "復刻" not in h:
            name = im.group(1).strip()
            if name and not BAD_NAME.search(name) and not JUNK_RE.search(name):
                names.append(name)
        if any(k in h for k in CHAR_SEC) and not JUNK_RE.search(h):
            mode = "char"
            continue
        if any(k in h for k in CONTENT_KW):
            mode = None
            continue
        if any(k in h for k in STOP_KW):
            mode = None
            continue
        if (mode == "char" and 1 < len(h) <= 12
                and not JUNK_RE.search(h) and not BAD_NAME.search(h)
                and not DATE_RE.search(h)):
            names.append(h)

    names = list(dict.fromkeys(names))[:6]
    characters = [{"name": n, "img": imgs.get(n)} for n in names]
    return {
        "version": version,
        "new_characters": characters,
        "summary": desc,
        "gw_next": gw_next,  # (version, date) or None
    }


# ----------------------------------------------------------------------------
# 次バージョン予定日の抽出（GameWithスケジュール表 → gamsgoリーク）
# ----------------------------------------------------------------------------
VTOK_RE = re.compile(r"(\d+)\.(\d+)")
# 年の断片（2026/06 → 26/06）を拾わないよう、スラッシュ表記は前後の数字を除外する
NEXT_DATE_RE = re.compile(
    r"(\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日|\d{1,2}月頃|(?<!\d)\d{1,2}[/／]\d{1,2}(?!\d))")


def _ver_tuple(s):
    m = re.match(r"(\d+)\.(\d+)", s or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _norm_date(d):
    m = re.search(r"(\d{1,2})月(\d{1,2})日", d)
    if m:
        return f"{int(m.group(1))}/{int(m.group(2))}"
    m = re.search(r"(\d{1,2})月頃", d)
    if m:
        return f"{int(m.group(1))}月頃"
    m = re.search(r"(\d{4})年(\d{1,2})月$", d)
    if m:
        return f"{int(m.group(2))}月頃"
    return d.replace("／", "/")


def _table_rows(html):
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            yield " ".join(_clean(c) for c in re.findall(r"(?is)<t[dh].*?</t[dh]>", r))


def _schedule_next(html, cur=None):
    """GameWith の「今後のスケジュール表」から次回アップデートのバージョンと予定日を返す。

    予定日は「今日以降で最も近い行」を採用する。現行版の自動判定は誤りやすい
    （アプデ直前は次版が現行と誤検出される）ため、版番号ではなく日付で選ぶ。
    誤検出を避けるため、表頭に「アップデート日」と「バージョン/Ver」を含む
    スケジュール表のみを対象とする。
    """
    today = datetime.now(JST).date()
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        head = _clean(tbl)
        if "アップデート日" not in head or ("バージョン" not in head and "Ver" not in head):
            continue
        cands = []
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            row = " ".join(_clean(c) for c in re.findall(r"(?is)<t[dh].*?</t[dh]>", r))
            vm = VTOK_RE.search(row)
            dm = NEXT_DATE_RE.search(row)
            if vm and dm:
                cands.append(((int(vm.group(1)), int(vm.group(2))), dm.group(1)))
        if not cands:
            continue
        # 今日以降で配信日が最も近い行を採用する。
        ahead = [(dt, v, d) for v, d in cands if (dt := _md_date(d)) and dt >= today]
        if ahead:
            _, v, d = min(ahead)
            return (f"{v[0]}.{v[1]}", _norm_date(d))
    return None


BLOCK_IMG = re.compile(
    r"(icon|logo|gamsgo|ブログ|chatgpt|netflix|spotify|youtube|premium|claude|"
    r"twitter|facebook|pinterest|line|reddit|telegram|linkedin|wechat|"
    r"gacha|チャージ|ガチャ|^x$|画像$)", re.I)


def _norm_name(s):
    return re.sub(r"（.*?）|[\s・･、,（）()【】「」]", "", s)


def _char_img_map(html):
    """gamsgo のキャラクター画像から 名前→画像URL の対応表を作る。"""
    m = {}
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        a = re.search(r'alt="([^"]*)"', tag)
        s = _img_src(tag)
        if (a and s and a.group(1).strip()
                and "gamsgocdn" in s and not BLOCK_IMG.search(a.group(1))):
            m.setdefault(a.group(1).strip(), s)
    return m


def _match_img(name, imap):
    if name in imap:
        return imap[name]
    nn = _norm_name(name)
    if len(nn) < 2:
        return None
    for alt, src in imap.items():
        na = _norm_name(alt)
        if na and (nn in na or na in nn):
            return src
    return None


def _valid_name(nm):
    return nm and len(nm) <= 16 and "。" not in nm and not re.fullmatch(r"[\d.★☆]+", nm)


# GameWith のガチャスケジュール等で「近日実装予定」を示す見出し文の型。
UPCOMING_CHAR_RE = [
    re.compile(r"([ァ-ヶー]{2,8}|[一-龠]{2,6})はいつ実装"),
    re.compile(r"([ァ-ヶー]{2,8}|[一-龠]{2,6})は[一-龠]属性のキャラ"),
    re.compile(r"\d{1,2}月\d{1,2}日\([日月火水木金土]\)([ァ-ヶーA-Za-z一-龠]{2,10})実装"),
]


_GACHA_RANK = re.compile(r"(?:★5|★５|SSランク|Sランク|限定)[^「]{0,8}「([^」]+)」")
_GACHA_BADNAME = re.compile(r"Ver|まで|以降|一覧|交換|スタンダード|通常|\d")


def _gacha_row_chars(name_cell, period_cell):
    """ガチャ表の1行からピックアップキャラ名を取り出す。
    ピックアップ対象「○○」の最高レアを優先し、無ければガチャ名から抽出する。"""
    out = []
    for m in _GACHA_RANK.finditer(period_cell + " " + name_cell):
        nm = re.sub(r"[（(].*?[）)]", "", m.group(1)).strip()
        if _valid_name(nm) and len(nm) >= 2 and not _GACHA_BADNAME.search(nm) and nm not in out:
            out.append(nm)
    pickup = re.fullmatch(r"(.+?)ピックアップガチャ", name_cell.lstrip("▼▶ "))
    if not out and pickup and _valid_name(pickup.group(1)):
        return [pickup.group(1)]
    if not out and "ガチャ" in name_cell and not re.search(r"武器|祈願|シミュ|PICKUP|契約", name_cell):
        nm = re.sub(r"[（(].*?[）)]", "", name_cell).replace("ガチャ", "").strip()
        if _valid_name(nm) and len(nm) >= 2 and not _GACHA_BADNAME.search(nm):
            out.append(nm)
    return out


def gacha_chars(html):
    """GameWith のガチャスケジュールページから、現在開催中のキャラガチャの
    ピックアップキャラ名を返す。開催中が無ければ直近の開催予定を返す。"""
    today = datetime.now(JST).date()
    cur, upcoming = [], []
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        flat = _clean(tbl)
        if "おすすめ度" not in flat and "オススメ度" not in flat and "ピックアップ" not in flat and "PU対象" not in flat:
            continue
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            raw_cells = re.findall(r"(?is)<t[dh].*?</t[dh]>", r)
            cells = [_clean(c) for c in raw_cells]
            if len(cells) < 2:
                continue
            c0 = re.sub(r"▶.*$", "", cells[0]).strip()
            anchor = re.search(r'''href=["']#([^"']+)["']''', raw_cells[0])
            if anchor:
                heading = re.search(r'(?is)<h[23]\b[^>]*id="' + re.escape(anchor.group(1))
                                    + r'"[^>]*>(.*?)</h[23]>', html)
                if heading:
                    c0 = _clean(heading.group(1))
            if any(w in c0 for w in ("武器", "音動機", "光円錐", "モチーフ", "集録", "常設", "恒常",
                                    "愛用カード", "愛用遺物", "使徒選択")):
                continue
            period = " ".join(cells[1:])
            names = []
            for pm in re.finditer(r"【PU対象】\s*([^【]+)", period):
                nm = re.sub(r"[（(].*?[）)]", "", pm.group(1)).strip()
                if _valid_name(nm) and nm not in names:
                    names.append(nm)
            if not names:
                names = _gacha_row_chars(c0, period)
            if not names:
                continue
            period_match = re.search(r"【開催期間】\s*([^【]+)", period)
            dates_text = period_match.group(1) if period_match else period
            dm = re.findall(r"(?:(\d{4})[年/／])?(\d{1,2})[月/／](\d{1,2})", dates_text)
            if not dm:
                continue
            def date_at(index):
                y, m, d = dm[index]
                try:
                    return datetime(int(y) if y else today.year, int(m), int(d)).date()
                except ValueError:
                    return None

            end_only = (len(dm) == 1 and "から" not in dates_text
                        and ("まで" in dates_text or re.search(
                            r"[~〜～]\s*(?:\d{4}[年/／])?\d{1,2}[月/／]\d{1,2}", dates_text)))
            start = None if end_only else date_at(0)
            end = date_at(0) if end_only else (date_at(1) if len(dm) >= 2 else None)
            if ((end_only and end and today <= end)
                    or (start and ((end and start <= today <= end) or (not end and start <= today)))):
                cur += [n for n in names if n not in cur]
            elif start and start > today:
                upcoming.append((start, names))
        if cur or upcoming:
            break
    if cur:
        return cur[:6]
    if upcoming:
        upcoming.sort(key=lambda x: x[0])
        return upcoming[0][1][:6]
    return []


def gw_upcoming_chars(html, exclude=()):
    """GameWith のガチャスケジュール等から近日実装予定の新キャラ名を抽出する。

    リーク（gamsgo）が無いタイトル向けのフォールバック。
    「○○はいつ実装」「○○は△属性のキャラ」のような未実装キャラ特有の表現を拾う。
    """
    txt = _clean(html)
    imap = _img_map(html)
    ex = {_norm_name(e) for e in exclude if e}
    names = []
    for rx in UPCOMING_CHAR_RE:
        for m in rx.finditer(txt):
            nm = m.group(1).strip()
            nn = _norm_name(nm)
            if (_valid_name(nm) and not BAD_NAME.search(nm) and not JUNK_RE.search(nm)
                    and nn not in ex and nm not in names):
                names.append(nm)
        if names:
            break
    return [{"name": n, "img": _match_img(n, imap)} for n in names[:5]]


def _sched_tables(html):
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        head = _clean(tbl)
        if "バージョン" in head and ("キャラ" in head or "時期" in head or "実装" in head):
            yield tbl


def _table_next(html, cur):
    """スケジュール表（テーブル）のみから現行版より先のバージョンと予定日を返す。"""
    curt = _ver_tuple(cur)
    if not curt:
        return None
    cands = []
    for tbl in _sched_tables(html):
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            row = " ".join(_clean(c) for c in re.findall(r"(?is)<t[dh].*?</t[dh]>", r))
            vm = VTOK_RE.search(row)
            dm = NEXT_DATE_RE.search(row)
            if vm and dm:
                cands.append(((int(vm.group(1)), int(vm.group(2))), dm.group(1)))
    fut = sorted([(v, d) for v, d in cands if v > curt])
    return (f"{fut[0][0][0]}.{fut[0][0][1]}", _norm_date(fut[0][1])) if fut else None


def _sched_chars(html, nv, imap):
    """スケジュール表のキャラクター列から、対象バージョンの新キャラを抽出する。"""
    out = []
    for tbl in _sched_tables(html):
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            cells = [_clean(c) for c in re.findall(r"(?is)<t[dh].*?</t[dh]>", r)]
            if len(cells) >= 3 and cells[0].startswith(nv):
                nm = re.split(r"[（(]", cells[2])[0].strip()
                if _valid_name(nm) and nm not in out:
                    out.append(nm)
    return [{"name": n, "img": _match_img(n, imap)} for n in out[:5]]


_PORTRAIT_JUNK = re.compile(
    r"キャラクター|一覧|まとめ|アイコン|ガチャ|攻略|リーク|コード|配信|ガイド|概要|"
    r"ライブ|速報|スケジュール|公式|情報|チャージ|更新|予告|ビルド|一枚絵|"
    r"マーケティング|チーム|異能者|バナー|広告|立ち絵|新キャラ|"
    r"武器|式|粛陣|時代|連結|デビュー|ファーサイト|イベント|覚醒|昇進|素材")


def _strip_game_prefix(nm, games):
    """alt 先頭のゲーム名を除去する。間にスペースが入る表記（「エンド フィールド X」）にも対応。"""
    ns = re.sub(r"\s", "", nm)
    for e in sorted((re.sub(r"\s", "", g) for g in games if g), key=len, reverse=True):
        if e and len(ns) > len(e) and ns.startswith(e):
            cnt = 0
            for idx, ch in enumerate(nm):
                if not ch.isspace():
                    cnt += 1
                if cnt == len(e):
                    return nm[idx + 1:].lstrip(" 　・/／")
    return nm


def _leak_portrait_chars(html, exclude=(), limit=10):
    """gamsgo のキャラ専用ポートレート画像（正方形）からキャラ名＋画像を掲載順に抽出する。

    横長のリストサムネ（76x42 等）は使わず、正方形画像のみを対象にすることで、
    各キャラに正しい立ち絵サムネを割り当てる。alt 先頭のゲーム名や
    「○○のキャラクター画像」表記は除去する。
    """
    games = [e for e in exclude if e]
    ex_norm = {_norm_name(e) for e in games}
    out, used = [], set()
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        src = _img_src(tag)
        if not src or "gamsgocdn" not in src or "REPLACE_ME" in src:
            continue
        wm = re.search(r'width="?(\d+)', tag)
        hm = re.search(r'height="?(\d+)', tag)
        am = re.search(r"aspect-ratio:\s*(\d+)\s*/\s*(\d+)", tag)
        square = (wm and hm and wm.group(1) == hm.group(1)) or (am and am.group(1) == am.group(2))
        if not square:
            continue
        a = re.search(r'alt="([^"]*)"', tag)
        if not a:
            continue
        nm = re.split(r"[（(]", a.group(1).replace("のキャラクター画像", ""))[0]
        nm = _strip_game_prefix(nm, games)
        nm = re.sub(r"\d+(?:\.\d+)?", "", nm).strip(" 　・/／")
        nn = _norm_name(nm)
        key = "".join(sorted(nn))  # 語順違い（「A B」と「B A」）を同一視
        if not _valid_name(nm) or len(nn) < 1 or nn in used or key in used:  # 1文字名（心 等）も許可
            continue
        if re.fullmatch(r"[A-Za-z ]+", nm) or _PORTRAIT_JUNK.search(nm):
            continue
        if nn in ex_norm:  # ゲーム名そのものだけ除外（先頭ゲーム名は除去済み）
            continue
        used.add(nn)
        used.add(key)
        out.append({"name": nm, "img": src})
        if len(out) >= limit:
            break
    return out


def _dedup_chars(chars):
    """キャラ配列を名前の正規化キーで重複排除する（語順違いも同一視）。"""
    out, used = [], set()
    for c in chars:
        nn = _norm_name(c.get("name", ""))
        key = "".join(sorted(nn))
        if not nn or nn in used or key in used:
            continue
        used.add(nn)
        used.add(key)
        out.append(c)
    return out


def _leak_chars(html, imap, exclude):
    """リーク新キャラ＋サムネ。正方形ポートレート画像を最優先で使う。"""
    return _leak_portrait_chars(html, exclude) or _banner_chars(html, imap, exclude)


def gw_schedule_banner_chars(html):
    """GameWith の「前半/後半/コラボ(M/D~M/D)」ガチャスケジュール表から、
    現在開催中のバナーのキャラ名を返す（スタレ等）。無ければ直近の開催予定。"""
    today = datetime.now(JST).date()
    year = today.year
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        flat = _clean(tbl)
        if not re.search(r"(前半|後半|コラボ|ピックアップ)[^（(]{0,4}[（(]\d", flat):
            continue
        sections, pending = [], None
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            cells = [_clean(c) for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", r)]
            nonempty = [c for c in cells if c]
            joined = " ".join(cells)
            pm = re.search(r"[（(](\d{1,2})/(\d{1,2})\s*[~〜～]\s*([^)）]*)[)）]", joined)
            if pm and len(nonempty) <= 1:  # 見出し行「前半(7/15~8/5)」
                try:
                    start = datetime(year, int(pm.group(1)), int(pm.group(2))).date()
                except ValueError:
                    start = None
                em = re.search(r"(\d{1,2})/(\d{1,2})", pm.group(3))
                try:
                    end = datetime(year, int(em.group(1)), int(em.group(2))).date() if em else None
                except ValueError:
                    end = None
                pending = (start, end or datetime(year + 1, 12, 31).date())
            elif pending:
                names = [c for c in cells if c and _valid_name(c)
                         and not re.search(r"\d/\d|前半|後半|コラボ|開催", c)]
                if names:
                    sections.append((pending[0], pending[1], names))
                pending = None
        cur = [n for s, e, n in sections if s and s <= today <= e]
        if cur:
            return cur[0][:6]
        up = sorted((s, n) for s, e, n in sections if s and s > today)
        if up:
            return up[0][1][:6]
        if sections:
            return sections[0][2][:6]
    return []


def gw_new_char_section(html):
    """GameWith の「Ver X.X 新キャラ情報」メニューから、現行版の新キャラ名＋
    キャラページURLを掲載順に返す。戻り値: [(name, url), ...]。"""
    m = re.search(r"(?is)新キャラ情報\s*</div>\s*<ul>(.*?)</ul>", html)
    if not m:
        return []
    out, seen = [], set()
    for a in re.finditer(r"""(?is)<a[^>]*href=["']([^"']+)["'][^>]*>([^<]+)</a>""", m.group(1)):
        nm = _clean(a.group(2))
        if nm and _valid_name(nm) and nm not in seen:
            seen.add(nm)
            out.append((nm, a.group(1)))
    return out[:6]


def gamerch_pickup_chars(html, limit=6):
    """gamerch のピックアップ救出キャラ（width=50 の小アイコン）を掲載順に抽出する。
    救出パートナー（width=80）は対象外。"""
    out, used = [], set()
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        if 'width="50"' not in tag:
            continue
        a = re.search(r'alt="([^"]*)"', tag)
        src = _img_src(tag)
        if not a or not src:
            continue
        nm = re.split(r"[（(]", a.group(1))[0].strip()
        nn = _norm_name(nm)
        if not _valid_name(nm) or len(nn) < 1 or nn in used:
            continue
        if _PORTRAIT_JUNK.search(nm) or re.fullmatch(r"[A-Za-z ]+", nm):
            continue
        used.add(nn)
        out.append({"name": nm, "img": src})
        if len(out) >= limit:
            break
    return out


def _banner_chars(html, imap, exclude):
    """リーク記事のキャラクター画像（gamsgocdn）からキャラ名＋画像を抽出する。

    alt 先頭のゲーム名・バージョン表記を除去し、各キャラがサムネ付きで並ぶようにする。
    """
    games = [e for e in exclude if e]  # ゲーム名（先頭から除去する対象）
    ex_norm = {_norm_name(e) for e in games}
    out, used_src, used_name = [], set(), set()
    for alt, src in imap.items():
        if src in used_src:
            continue
        nm = _strip_game_prefix(re.split(r"[（(]", alt)[0], games)  # 「原神 サンドローネ」→「サンドローネ」
        nm = re.sub(r"\d+(?:\.\d+)?", "", nm).strip(" 　・/／")
        nn = _norm_name(nm)
        if not _valid_name(nm) or len(nn) < 2:
            continue
        if re.fullmatch(r"[A-Za-z ]+", nm) or _PORTRAIT_JUNK.search(nm):
            continue
        key = "".join(sorted(nn))  # 語順違いを同一視
        if nn in used_name or key in used_name or nn in ex_norm:
            continue
        used_src.add(src)
        used_name.add(nn)
        used_name.add(key)
        out.append({"name": nm, "img": src})
        if len(out) >= 6:
            break
    return out


def gamsgo_next(html, cur):
    """gamsgo 記事から現行版より先のバージョンと予定日を返す。

    日程表（厳密）→ 全テーブルの行 → 本文「Ver/バージョン X.Y …日付」の順に探す。
    """
    curt = _ver_tuple(cur)
    if not curt:
        return None
    # 1) 厳密な日程表
    t = _table_next(html, cur)
    if t:
        return t
    # 2) 全テーブルの行（バージョン＋日付が同一行にあるもの）
    cands = []
    for row in _table_rows(html):
        vm = VTOK_RE.search(row)
        dm = NEXT_DATE_RE.search(row)
        if vm and dm:
            cands.append(((int(vm.group(1)), int(vm.group(2))), dm.group(1)))
    fut = sorted([(v, d) for v, d in cands if v > curt])
    if fut:
        return (f"{fut[0][0][0]}.{fut[0][0][1]}", _norm_date(fut[0][1]))
    # 3) 本文テキスト
    txt = _clean(html)
    txtc = []
    for m in re.finditer(r"(?:Ver\.?|バージョン)\s*(\d+)\.(\d+)[^。\n]{0,30}?" + NEXT_DATE_RE.pattern, txt):
        txtc.append(((int(m.group(1)), int(m.group(2))), m.group(3)))
    fut = sorted([(v, d) for v, d in txtc if v > curt])
    return (f"{fut[0][0][0]}.{fut[0][0][1]}", _norm_date(fut[0][1])) if fut else None


def resolve_gamsgo(url, cur, exclude_chars):
    """gamsgo の URL から次バージョンの「予定日」と「新キャラ（画像付き）」を解決する。

    リーク一覧ページに日程表があればそこから、ハブ（記事一覧）ページなら
    現行版の直後にあたるバナー／リーク記事へ辿って抽出する。
    戻り値: (version, date, characters, 参照URL) ／ 取得不可なら (None, None, [], url)
    """
    html = gamsgo_get(url)
    curt = _ver_tuple(cur)
    article = re.search(r"(?is)<article\b[^>]*>.*?</article>", html)
    content = article.group(0) if article else html

    # A) 設定URL自体に日程表がある（genshin/hsr/wuwa の -leaks ページ）
    t = _table_next(content, cur)
    if t:
        imap = _char_img_map(content)
        # 専用ポートレート→画像付き→日程表テキストの順でリーク新キャラを取る。
        chars = _leak_chars(content, imap, exclude_chars) or _sched_chars(content, t[0], imap)
        return t[0], t[1], chars, url

    # B) ハブのみリンクを辿る。記事中の関連記事は別タイトルを含むため辿らない。
    if curt and not article:
        cands = []
        for m in re.finditer(r'href="(/ja/blog/[a-z0-9\-]+)"', html):
            slug = m.group(1)
            if not re.search(r"(banner|leak)", slug):
                continue
            vm = re.search(r"(\d+)-(\d+)", slug)
            if vm and (int(vm.group(1)), int(vm.group(2))) > curt:
                cands.append(((int(vm.group(1)), int(vm.group(2))), slug))
        for v, slug in sorted(cands):
            art_url = "https://www.gamsgo.com" + slug
            try:
                art = gamsgo_get(art_url)
            except Exception:  # noqa: BLE001
                continue
            res = gamsgo_next(art, cur)
            if res:
                imap = _char_img_map(art)
                chars = (_leak_chars(art, imap, exclude_chars)
                         or _sched_chars(art, res[0], imap))
                return res[0], res[1], chars, art_url

    # C) 本文テキストから日付のみ
    res = gamsgo_next(content, cur)
    if res:
        imap = _char_img_map(content)
        chars = _leak_chars(content, imap, exclude_chars)
        return res[0], res[1], chars, url
    # D) 日付が取れなくてもポートレートがあればリーク新キャラだけ返す。
    portraits = _leak_portrait_chars(content, exclude_chars)
    if portraits:
        return (None, None, portraits, url)
    return (None, None, [], url)


# data-rank-pattern → ランクラベル（tier番号1始まりで対応づけ）
TIER_LABELS = {
    "1": ["SS", "S", "A", "B", "C"],
    "2": ["SS", "S+", "S", "A+", "A", "B", "C"],
    "4": ["SSS", "SS", "S", "A", "B", "C", "D"],  # ゼンゼロ・トリッカル等はSSS始まり
}
TIER_LABELS_DEFAULT = ["SS", "S+", "S", "A+", "A", "B", "C", "D"]


def _tier_widget(html):
    """先頭の w-tier-table-ui ウィジェットから (labels, [(name, tier, img), ...]) を返す。"""
    i = html.find("w-tier-table-ui")
    if i < 0:
        return [], []
    pm = re.search(r'data-rank-pattern="([^"]*)"', html[i:i + 260])
    labels = TIER_LABELS.get(pm.group(1) if pm else "", TIER_LABELS_DEFAULT)
    j = html.find("</ol>", i)
    block = html[i:j] if j > 0 else html[i:i + 60000]
    items = []
    for li in re.findall(r"<li ([^>]*)>", block):
        nm = re.search(r'd-name="([^"]*)"', li)
        tm = re.search(r'd-tier="(\d+)"', li)
        im = re.search(r'd-img="([^"]*)"', li)
        if nm and tm and nm.group(1).strip():
            items.append((nm.group(1).strip(), int(tm.group(1)), im.group(1) if im else ""))
    return labels, items


def _tier_links(html):
    """ティアウィジェットの各キャラの個別ページURL（d-link）を 名前→URL で返す。"""
    i = html.find("w-tier-table-ui")
    if i < 0:
        return {}
    j = html.find("</ol>", i)
    block = html[i:j] if j > 0 else html[i:i + 60000]
    m = {}
    for li in re.findall(r"<li ([^>]*)>", block):
        nm = re.search(r'd-name="([^"]*)"', li)
        lk = re.search(r'd-link="([^"]*)"', li)
        if nm and lk and nm.group(1).strip():
            m.setdefault(nm.group(1).strip(), lk.group(1))
    return m


def _tier_aliases(html, links):
    """同一キャラページにリンクする別名を、ランキングの名前へ対応付ける。"""
    def url_key(url):
        parsed = urlparse(urljoin("https://gamewith.jp", url))
        return parsed.netloc, parsed.path.rstrip("/")

    canonical = {url_key(url): name for name, url in links.items() if url}
    aliases = {}
    for anchor in re.finditer(r'''(?is)<a\b[^>]*href=(["'])(.*?)\1[^>]*>(.*?)</a>''', html):
        name = _clean(anchor.group(3))
        target = canonical.get(url_key(anchor.group(2)))
        if target and _valid_name(name):
            aliases.setdefault(name, target)
    return aliases


def _md_date(s):
    """ "7/1" や "7月1日" を当年の date に変換する。比較不能なら None。 """
    m = re.search(r"(\d{1,2})[/／](\d{1,2})", s or "") or re.search(r"(\d{1,2})月(\d{1,2})日", s or "")
    if not m:
        return None
    try:
        return datetime(datetime.now(JST).year, int(m.group(1)), int(m.group(2))).date()
    except ValueError:
        return None


def _pick_future(dates):
    """候補日付（"M/D" 等の文字列）から、今日以降で最も近い日付を選んで返す。

    過去日は採用しない。該当が無ければ ""。
    年末年始をまたぐ場合（半年以上前の日付＝翌年扱い）にも対応する。
    """
    today = datetime.now(JST).date()
    parsed = [(dt, d) for d in dates if (dt := _md_date(d))]
    future = [(dt, d) for dt, d in parsed if dt >= today]
    if future:
        return min(future)[1]
    roll = [(dt.replace(year=dt.year + 1), d) for dt, d in parsed if (today - dt).days > 180]
    return min(roll)[1] if roll else ""


def parse_tier(html):
    """最強キャラランキングを上位4ランクだけ返す。戻り値: [{rank, chars:[...]}]（強い順）。"""
    labels, items = _tier_widget(html)
    by_tier = {}
    for name, tier, _ in items:
        by_tier.setdefault(tier, []).append(name)
    out = []
    for t in sorted(by_tier):
        rank = labels[t - 1] if 1 <= t <= len(labels) else f"Tier{t}"
        out.append({"rank": rank, "chars": by_tier[t]})
    return out[:4]


def _parse_full_date(s):
    """ "2026/06/24" / "2026年6月24日" / "6/24" / "6月24日" を date に。年が無ければ当年。"""
    m = re.search(r"(?:(\d{4})[年/／.])?(\d{1,2})[/／月](\d{1,2})", s or "")
    if not m:
        return None
    y = int(m.group(1)) if m.group(1) else datetime.now(JST).year
    try:
        return datetime(y, int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


# 「開催[期間/:] START 〜 END」形式の期間（GameWith・game8・年付き/曜日付きに対応）。
_RANGE_RE = re.compile(
    r"開催[:：]?(?:期間)?[】:：\s]*"
    r"((?:\d{4}[年/／.])?\d{1,2}[/／月]\d{1,2})日?"
    r"[^〜～~]{0,16}[〜～~]\s*"
    r"((?:\d{4}[年/／.])?\d{1,2}[/／月]\d{1,2})")


def starrail_update_date(html):
    """スタレの単独のアップデート日欄から、当日を含む直近の配信日を返す。"""
    today = datetime.now(JST).date()
    dates = []
    for row in re.findall(r"(?is)<tr\b.*?</tr>", html):
        cells = [_clean(c) for c in re.findall(r"(?is)<t[dh]\b.*?</t[dh]>", row)]
        if len(cells) != 2 or cells[0] != "アップデート日":
            continue
        if re.match(r"\d{4}[年/／.]", cells[1]):
            day = _parse_full_date(cells[1])
            if day and day >= today:
                dates.append(day)
    if dates:
        day = min(dates)
        return f"{day.month}/{day.day}"
    return ""


def endfield_schedule_date(html):
    """Game8の目次・見出しから、ガチャ更新予定の月日だけを取得する。"""
    for title in re.findall(r"(?is)<(h[23]|a)\b[^>]*>(.*?)</\1>", html):
        m = re.fullmatch(r"次のガチャ更新予定は\s*(\d{1,2}月\d{1,2}日)(?:以降)?", _clean(title[1]))
        if m:
            day = _pick_future([_norm_date(m[1])])
            if day:
                return day, "Game8（ガチャ更新予定）"
    return None


def genshin_schedule_date(html):
    """原神のおすすめ度表から次のガチャ開始日、または現行ガチャの終了日を返す。"""
    today = datetime.now(JST).date()
    starts, ends = [], []
    for table in re.findall(r"(?is)<table\b.*?</table>", html):
        if "おすすめ度" not in table:
            continue
        for row in re.findall(r"(?is)<tr\b.*?</tr>", table):
            cells = [_clean(c) for c in re.findall(r"(?is)<td\b.*?</td>", row)]
            if len(cells) < 2 or "ガチャ" not in cells[0] or re.search("武器|常設|集録", cells[0]):
                continue
            m = re.search(r"(\d{1,2})/(\d{1,2})\([日月火水木金土]\)\s*[~〜～]\s*"
                          r"(\d{1,2})/(\d{1,2})\([日月火水木金土]\)", cells[1])
            if not m:
                continue
            sm, sd, em, ed = map(int, m.groups())
            year = today.year + (sm - today.month < -6) - (sm - today.month > 6)
            try:
                start = datetime(year, sm, sd).date()
                end = datetime(year + (em < sm), em, ed).date()
            except ValueError:
                continue
            if end < start:
                continue
            if today <= start:
                starts.append(start)
            elif today <= end:
                ends.append(end)
    if starts or ends:
        day = min(starts or ends)
        return f"{day.month}/{day.day}", "GameWith（ガチャ開始日）" if starts else "予測（PU終了日）"
    return None


def banner_end_in_text(html):
    """ガチャ表の終了日だけの行や、本文にある現行ガチャ期間を読む。"""
    dates = []
    for row in re.findall(r"(?is)<tr\b.*?</tr>", html):
        text = _clean(row)
        if "ガチャ" not in text or re.search("武器|愛用カード|使徒選択|恒常|モチーフ", text):
            continue
        match = re.search(r"ガチャ[★☆・\s]*[〜～~]\s*(\d{1,2})[月/](\d{1,2})", text)
        if match:
            dates.append(f"{int(match[1])}/{int(match[2])}")
    body = _clean(re.sub(r"(?is)<(script|style)\b.*?</\1>", "", html))
    today = datetime.now(JST).date()
    periods = re.findall(r"(?:ガチャ|ピックアップ|新キャラ|復刻キャラ)[^。]{0,25}?(?:全期間|開催期間|期間)[：:\s】]*"
                         r"(\d{1,2})[/月](\d{1,2})日?[^。〜～~]{0,12}[〜～~]\s*"
                         r"(\d{1,2})[/月](\d{1,2})", body)
    periods += re.findall(r"ガチャ情報\s*【前半】(\d{1,2})/(\d{1,2})[^。]{0,180}?【後半】(\d{1,2})/(\d{1,2})", body)
    for period in periods:
        sm, sd, em, ed = map(int, period)
        year = today.year - (sm - today.month > 6)
        try:
            start = datetime(year, sm, sd).date()
            end = datetime(year + (em < sm), em, ed).date()
        except ValueError:
            continue
        if start <= today <= end:
            dates.append(f"{em}/{ed}")
    return _pick_future(dates)


def pu_end_date(html):
    """次回アップデートの予測日を取り出す。戻り値: "M/D"（無ければ ""）。

    まず「現在開催中のガチャ期間」の終了日（＝次回開始日）を年付きで厳密判定する。
    取れない場合は、開催期間の終了日／実装日／放送日から今日以降で最も近い日付を返す。
    イベント（タワーバトル等）の終了日はアップデート日ではないため除外する。
    """
    txt = _clean(html)
    today = datetime.now(JST).date()

    # 1) 現在開催中のガチャ期間（START〜END）の終了日を最優先で採用する。
    ends = []
    for m in _RANGE_RE.finditer(txt):
        ctx = txt[max(0, m.start() - 30):m.end() + 30]
        if not re.search(r"ガチャ|ピックアップ|PU|オススメ度|おすすめ度|配信", ctx):
            continue
        if re.search(r"イベント|タワー|ログインボーナス|総選挙", ctx) and "ガチャ" not in ctx:
            continue
        s = _parse_full_date(m.group(1))
        e = _parse_full_date(m.group(2))
        if s and e and s <= today <= e:
            ends.append(e)
    # 「M/D(曜)～M/D(曜)」形式のガチャ期間（開催キーワード無し。原神のおすすめ度表）。
    for m in re.finditer(r"(\d{1,2})/(\d{1,2})\([日月火水木金土]\)\s*[~〜～]\s*(\d{1,2})/(\d{1,2})\([日月火水木金土]\)", txt):
        ctx = txt[max(0, m.start() - 40):m.end() + 10]
        if not re.search(r"ガチャ|ピックアップ|おすすめ度|オススメ度", ctx):
            continue
        s = _parse_full_date(f"{m.group(1)}/{m.group(2)}")
        e = _parse_full_date(f"{m.group(3)}/{m.group(4)}")
        if s and e and s <= today <= e:
            ends.append(e)
    if ends:
        e = min(ends)
        return f"{e.month}/{e.day}"

    # 2) フォールバック: 開催期間の終了日／実装日／放送日 → 今日以降で最も近い日付。
    cands = []
    for m in re.finditer(r"開催期間[^〜～~]{0,40}[〜～~]\s*(?:\d{4}年)?\s*(\d{1,2})[月/](\d{1,2})", txt):
        ctx = txt[max(0, m.start() - 40):m.end() + 45]
        has_gacha = re.search(r"ガチャ|ピックアップ|PU", ctx)
        has_event = re.search(r"イベント|タワー|ログインボーナス|総選挙|キャンペーン|攻略", ctx)
        if has_event and not has_gacha:
            continue  # イベント終了日は次回更新日ではないので除外
        cands.append(f"{int(m.group(1))}/{int(m.group(2))}")
    for m in re.finditer(r"(\d{1,2})[月/](\d{1,2})日?\([日月火水木金土]\)[^。]{0,12}(?:実装|リリース)", txt):
        cands.append(f"{int(m.group(1))}/{int(m.group(2))}")
    for m in re.finditer(r"(\d{1,2})月(\d{1,2})日\([日月火水木金土]\)[^。]{0,18}(?:公式放送|生放送|特番|放送)", txt):
        cands.append(f"{int(m.group(1))}/{int(m.group(2))}")
    # 「開催期間】M月D日(曜)…まで」= 現行ガチャの終了日のみ表記（P5X等）＝次回更新日。
    for m in re.finditer(r"開催期間[】：:\s]*(?:\d{4}年)?\s*(\d{1,2})[月/](\d{1,2})日?[^。〜～~]{0,15}まで", txt):
        cands.append(f"{int(m.group(1))}/{int(m.group(2))}")
    return _pick_future(cands)


def parse_tier_gamerch(html):
    """gamerch（カオゼロ等）の最強ランキングから上位3ランクを返す。
    総合タブ（tab-1）の strongest ブロックを使う。戻り値: [{rank, chars:[...]}]
    """
    i = html.find('data-tab-body="tab-1"')
    k = html.find('data-tab-body="tab-2"')
    body = html[i:k] if (i >= 0 and k > i) else (html[i:] if i >= 0 else html)
    marks = list(re.finditer(r'class="strongest-t\d+"[^>]*>\s*<p>([^<]+)</p>', body))
    out = []
    for idx, m in enumerate(marks):
        rank = _clean(m.group(1))
        end = marks[idx + 1].start() if idx + 1 < len(marks) else m.end() + 5000
        seg = body[m.end():end]
        names = list(dict.fromkeys(a for a in re.findall(r'alt="([^"]+)"', seg) if a))
        if rank and names:
            out.append({"rank": rank, "chars": names})
    return out[:4]


def _tier_links_gamerch(html):
    """gamerch の最強ランキング各キャラの個別ページURLを 名前→URL で返す。"""
    i = html.find('data-tab-body="tab-1"')
    k = html.find('data-tab-body="tab-2"')
    body = html[i:k] if (i >= 0 and k > i) else (html[i:] if i >= 0 else html)
    m = {}
    for li in re.findall(r"(?is)<li\b[^>]*>.*?</li>", body):
        h = re.search(r'href="(https://gamerch\.com/[^"]+)"', li)
        a = re.search(r'alt="([^"]+)"', li)
        if h and a and a.group(1).strip():
            m.setdefault(a.group(1).strip(), h.group(1))
    return m


# ----------------------------------------------------------------------------
# game8 パーサー（GameWith が更新停止したタイトル用。例: エンドフィールド）
# ----------------------------------------------------------------------------
def _game8_rank_table(html):
    """game8 の最強ランキング表（rank バナー alt を含む最初の table）を返す（旧形式）。"""
    for tbl in re.findall(r"(?is)<table.*?</table>", html):
        if re.search(r'alt="[SABCD]{1,2}\+?バナー"', tbl):
            return tbl
    return None


def parse_tier_game8(html):
    """game8 の最強キャラランキングを [{rank, chars:[...]}] で返す。

    旧形式（rank バナー行の表）を優先。無い場合（ランキングがJS描画になった等）は、
    各キャラの評価表（アイコン＋「S画像」等のランクバッジ）を集約してランキングを作る。
    バッジも無い場合は、本文のランク別評価・解説からキャラを抽出する。
    """
    tbl = _game8_rank_table(html)
    if tbl:
        out = []
        for r in re.findall(r"(?is)<tr.*?</tr>", tbl):
            rm = re.search(r'alt="([SABCD]{1,2}\+?)バナー"', r)
            if not rm:
                continue
            names = list(dict.fromkeys(
                a.strip() for a in re.findall(r'alt="([^"]*?)のアイコン"', r) if a.strip()))
            if names:
                out.append({"rank": rm.group(1), "chars": names})
        if out:
            return out[:4]
    # 新形式: 各キャラ評価表（アイコン1つ＋「X画像/Xバナー」ランクバッジ）を集約。
    by = {}
    for t in re.findall(r"(?is)<table.*?</table>", html):
        icon = re.search(r'alt="([^"]*?)のアイコン"', t)
        rank = re.search(r'alt="(SS|S\+|S|A|B|C|D)(?:画像|バナー)"', t)
        if icon and rank:
            by.setdefault(rank.group(1), []).append(icon.group(1).strip())
    order = ["SS", "S+", "S", "A", "B", "C", "D"]
    if by:
        return [{"rank": r, "chars": list(dict.fromkeys(by[r]))} for r in order if by.get(r)][:4]
    # JS描画の表にランクバッジが無い場合、本文のランク別評価・解説を使う。
    sections = []
    for level in (2, 3):
        sections.extend(re.finditer(
            rf"(?is)<h{level}\b[^>]*>(.*?)</h{level}>(.*?)(?=<h{level}\b|<h2\b|$)", html))
    for section in sections:
        rank = re.fullmatch(r"(SS|S\+|[SABCD])ランク(?:キャラの評価・解説)?", _clean(section.group(1)))
        if not rank:
            continue
        # 個別評価の見出しがある場合、相性のいいキャラの行は含めない。
        body = section.group(2)
        headings = [_clean(h) for h in re.findall(r"(?is)<h3\b[^>]*>(.*?)</h3>", body)]
        rated = [n for n in headings if _valid_name(n) and f'alt="{n}画像"' in body]
        if rated:
            by.setdefault(rank.group(1), []).extend(rated)
            continue
        for row in re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", section.group(2)):
            cell = re.search(r"(?is)<td\b[^>]*>(.*?)</td>", row)
            if not cell:
                continue
            for anchor in re.finditer(r'(?is)<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', cell.group(1)):
                name = _clean(anchor.group(2))
                icon = re.search(r'alt="([^"]+?)(?:のアイコン|画像)"', anchor.group(2))
                if icon and icon.group(1).strip() == name and _valid_name(name):
                    by.setdefault(rank.group(1), []).append(name)
    return [{"rank": r, "chars": list(dict.fromkeys(by[r]))} for r in order if by.get(r)]


def _game8_char_maps(html):
    """game8 ページから 名前→キャラページURL と 名前→アイコン画像 を返す。

    ランキング表のリンクだけでなく、ナビ/評価表の <a href=".../数字">名前</a> と
    「○○のアイコン」画像も拾い、新旧どちらの構造でも名前で引けるようにする。
    """
    link, img = {}, {}
    for m in re.finditer(r'(?is)<a[^>]*href="(https://game8\.jp/[a-z0-9\-]+/\d+)"[^>]*>(.*?)</a>', html):
        inner = m.group(2)
        am = re.search(r'alt="([^"]*?)(?:のアイコン|画像)"', inner)
        txt = _clean(re.sub(r"(?is)<img\b[^>]*>", "", inner))
        nm = am.group(1).strip() if am else (txt if 1 < len(txt) <= 16 else "")
        if not nm:
            continue
        link.setdefault(nm, m.group(1))
        if am:
            for itag in re.findall(r"<img\b[^>]*>", inner):
                if re.search(r'alt="[^"]*?(?:のアイコン|画像)"', itag):
                    img.setdefault(nm, _img_src(itag))
                    break
    return link, img


def _tier_char_count(tier):
    return sum(len(t.get("chars", [])) for t in (tier or []))


def _merge_tier(base, updates):
    """base（前回の完全なランキング）に updates（新規パース）のキャラを差し込む。
    updates の各キャラは、指定ランクへ移動（他ランクからは除去）する。新キャラは追加。"""
    merged = [{"rank": t["rank"], "chars": list(t.get("chars", []))} for t in base]
    rankmap = {t["rank"]: t for t in merged}
    for u in updates:
        for nm in u.get("chars", []):
            for t in merged:  # 既存の別ランクから除去
                if nm in t["chars"]:
                    t["chars"].remove(nm)
            tgt = rankmap.get(u["rank"])
            if not tgt:
                tgt = {"rank": u["rank"], "chars": []}
                merged.append(tgt)
                rankmap[u["rank"]] = tgt
            if nm not in tgt["chars"]:
                tgt["chars"].insert(0, nm)
    return [t for t in merged if t["chars"]]


def _game8_icon_map(html):
    """game8 ページの「○○のアイコン／○○画像／○○ガチャ」画像から 名前→画像URL を作る。
    ランキングに未掲載の新キャラ（例: ティフォロス）のサムネをガチャページから拾うため。"""
    m = {}
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        a = re.search(r'alt="([^"]+?)(のアイコン|画像|ガチャ|ピックアップガチャ)"', tag)
        if not a:
            continue
        src = _img_src(tag)
        if src and "game8" in src:
            m.setdefault(a.group(1).strip(), src)
    return m


def silverpalace_banner(html):
    """白銀の城の期間限定演目から限定キャラと終了日を取得する。"""
    today = datetime.now(JST).date()
    names, ends = [], []
    for table in re.findall(r"(?is)<table\b.*?</table>", html):
        if "【期間限定演目】" not in table:
            continue
        period = re.search(r"開催期間\s*(サーバーオープン後|\d{4}/\d{1,2}/\d{1,2})"
                           r"[^〜～~]{0,24}[〜～~]\s*(\d{4}/\d{1,2}/\d{1,2})", _clean(table))
        if not period:
            continue
        start = today if period[1] == "サーバーオープン後" else _parse_full_date(period[1])
        end = _parse_full_date(period[2])
        if not (start and end and start <= today <= end):
            continue
        ends.append(end)
        for row in re.findall(r"(?is)<tr\b.*?</tr>", table):
            if "ピックアップ" in row:
                names.extend(re.findall(r"(\S+)\s+限定", _clean(row).partition("ピックアップ")[2]))
    return list(dict.fromkeys(names)), (f"{min(ends).month}/{min(ends).day}" if ends else "")


def game8_gacha_chars(html):
    """game8 のガチャスケジュール表から、現在開催中のキャラガチャのPUキャラ名を返す。
    開催中が無ければ直近の開催予定を返す。"""
    today = datetime.now(JST).date()
    cur, up = [], []
    for r in re.findall(r"(?is)<tr.*?</tr>", html):
        row = _clean(r)
        pm = re.search(r"PU(?:キャラ|[★☆]5)\s*([ァ-ヶーА-я・一-龠]{2,12})", row)
        if not pm:
            continue
        rng = _RANGE_RE.search(row)
        if not rng:
            continue
        s = _parse_full_date(rng.group(1))
        e = _parse_full_date(rng.group(2))
        nm = pm.group(1).strip()
        if s and e and s <= today <= e:
            if nm not in cur:
                cur.append(nm)
        elif s and s > today:
            up.append((s, nm))
    if cur:
        return cur[:6]
    return [n for _, n in sorted(up)][:3]


# ----------------------------------------------------------------------------
# df2（ドールズフロントライン2）: 最強＝baskmedia（役割別ティア）／ガチャ＝wikiru
# ----------------------------------------------------------------------------
def _df2_tier_boxes(html):
    """baskmedia の役割別ティア表（先頭のTierリストのみ）を (tier, role, [(name,link,img)]) で返す。"""
    boxes = re.findall(
        r'(?is)<div class="cap_box_ttl">.*?<strong>([^<]+)</strong>.*?</div>(.*?)'
        r'(?=<div class="cap_box_ttl">|</article>)', html)
    out, prev = [], 0
    for title, content in boxes:
        m = re.search(r"(.+?)[（(](?:Tier|ティア)?(\d)[）)]", title.strip())
        if not m:
            continue
        role, tier = _clean(m.group(1)), int(m.group(2))
        if tier < prev and prev >= 2:  # 2つ目のティア表に入ったら打ち切り
            break
        prev = tier
        if not 1 <= tier <= 3:
            continue
        items = []
        for it in re.split(r"swell-block-box-menu__item", content)[1:]:
            nm = re.search(r'__text">([^<]+)<', it)
            href = re.search(r'href="(https://baskmedia[^"]+)"', it)
            imgm = re.search(r"<img\b[^>]*>", it)
            if nm:
                items.append((_clean(nm.group(1)),
                              href.group(1) if href else None,
                              _img_src(imgm.group(0)) if imgm else None))
        if items:
            out.append((tier, role, items))
    return out


def parse_tier_df2(html):
    """役割ごとに分けた上位3ティアを返す。rank は「T1 アタッカー」等。"""
    return [{"rank": f"T{tier} {role}", "chars": [n for n, _, _ in items]}
            for tier, role, items in _df2_tier_boxes(html)]


def _df2_tier_links(html):
    m = {}
    for _, _, items in _df2_tier_boxes(html):
        for n, link, _img in items:
            if link:
                m.setdefault(n, link)
    return m


def parse_df2_pickup(html, base="https://dollsfrontline2.wikiru.jp/"):
    """wikiru の「ピックアップ訪問」表の SSR 行から、開催中PUキャラ（名前＋画像＋リンク）を返す。"""
    i = html.find("ピックアップ訪問")
    if i < 0:
        return []
    tm = re.search(r'(?is)<table class="style_table".*?</table>', html[i:])
    if not tm:
        return []
    rowm = re.search(r"(?is)<tr>\s*<th[^>]*>.*?SSR.*?</th>(.*?)</tr>", tm.group(0))
    if not rowm:
        return []
    out, seen = [], set()
    for cell in re.findall(r"(?is)<td.*?</td>", rowm.group(1)):
        am = re.search(r'href="([^"]+)"[^>]*title="([^"]+)"', cell)
        if not am:
            continue
        name = _clean(am.group(2))
        if not name or name in seen:
            continue
        seen.add(name)
        imgm = re.search(r'data-src="([^"]+)"', cell)
        out.append({"name": name,
                    "img": urljoin(base, imgm.group(1)) if imgm else None,
                    "url": urljoin(base, am.group(1))})
    return out[:8]


_LATEST_STOP = re.compile(r"(最強キャラランキング|評価履歴|みんな|最強評価の基準|の評価詳細|キャラ一覧)")
_LATEST_DELIM = set(" 　\t「（(：:/／、，＞>】▼｜|』\"")


def latest_chars(html):
    """ティアページの「最新キャラ」節から現行の新規・復刻キャラ名を抽出する。
    取れない場合はガチャアイコン番号が最大（＝直近実装）のキャラ1体を返す。
    """
    labels, items = _tier_widget(html)
    if not items:
        return []
    txt = _clean(html)
    rost = sorted({n for n, _, _ in items if len(n) >= 2}, key=len, reverse=True)
    for m in re.finditer(r"最新キャラ(?:の評価|考察|情報まとめ|の最強ランキング)?", txt):
        region = txt[m.end():m.end() + 110]
        st = _LATEST_STOP.search(region)
        if st:
            region = region[:st.start()]
        masked, found = region, []
        for n in rost:
            for mt in re.finditer(re.escape(n), masked):
                before = masked[mt.start() - 1] if mt.start() > 0 else " "
                if before in _LATEST_DELIM:
                    found.append((mt.start(), n))
                    masked = masked[:mt.start()] + ("\x00" * len(n)) + masked[mt.end():]
                    break
        if found:
            return [n for _, n in sorted(found)]
    # フォールバック: ガチャアイコン番号が最大のキャラ（直近実装）
    best = None
    for name, _, img in items:
        m = re.search(r"(\d+)(?!.*\d)", img)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), name)
    return [best[1]] if best else []


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code not in (500, 502, 503, 504) or attempt == 2:
                raise
            exc.close()
            time.sleep(2 ** attempt)


# gamsgo のリーク記事は直叩きで 500 になることがあり、ブログトップ経由でないと
# 取得できない。Cookie を保持した opener でトップ（と2ページ目）を踏んでから、
# Referer 付き・5xx リトライで記事を取得する。
GAMSGO_BLOG_TOP = "https://www.gamsgo.com/ja/blog"
_gamsgo_opener = None
_gamsgo_warmed = False


def _get_gamsgo_opener():
    global _gamsgo_opener, _gamsgo_warmed
    if _gamsgo_opener is None:
        import http.cookiejar
        cj = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        op.addheaders = [("User-Agent", UA), ("Accept-Language", "ja")]
        _gamsgo_opener = op
    if not _gamsgo_warmed:
        for u in (GAMSGO_BLOG_TOP, GAMSGO_BLOG_TOP + "?page=2"):
            try:
                _gamsgo_opener.open(u, timeout=20).read()
            except Exception:  # noqa: BLE001
                pass
        _gamsgo_warmed = True
    return _gamsgo_opener


# gamsgo は環境（クラウド／一部IP）から 403 が返り続けることがある。取得に
# 成功したHTMLをディスクに保存し、失敗時はそのキャッシュを再パースに使うことで、
# 「取得できない間、古い誤ったキャラが残り続ける」事態を防ぐ（キャッシュを更新すれば
# 次回以降のパースに正しく反映される）。
GAMSGO_CACHE_DIR = os.path.join(BASE_DIR, "gamsgo_cache")


def _gamsgo_cache_path(url):
    import hashlib
    return os.path.join(GAMSGO_CACHE_DIR, hashlib.md5(url.encode()).hexdigest()[:16] + ".html")


def gamsgo_get(url, timeout=20, tries=4):
    """gamsgo 用の取得。ブログトップを踏んだセッションで Referer 付き取得、5xx はリトライ。

    成功時はHTMLをキャッシュに保存し、全リトライ失敗時（403等）は直近成功HTMLの
    キャッシュがあればそれを返す（無ければ例外を送出）。
    """
    op = _get_gamsgo_opener()
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={"Referer": GAMSGO_BLOG_TOP})
        try:
            with op.open(req, timeout=timeout) as r:
                html = r.read().decode("utf-8", errors="replace")
            try:
                os.makedirs(GAMSGO_CACHE_DIR, exist_ok=True)
                with open(_gamsgo_cache_path(url), "w", encoding="utf-8") as f:
                    f.write(html)
            except Exception:  # noqa: BLE001
                pass
            return html
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    cp = _gamsgo_cache_path(url)
    if os.path.exists(cp):
        try:
            with open(cp, encoding="utf-8") as f:
                html = f.read()
            sys.stderr.write(f"[gamsgo] fetch failed ({last}); using cached HTML for {url}\n")
            return html
        except Exception:  # noqa: BLE001
            pass
    raise last


# ----------------------------------------------------------------------------
# データ管理
# ----------------------------------------------------------------------------
def load_sources():
    with open(SOURCES_PATH, encoding="utf-8") as f:
        return json.load(f)


def _clear_leaks(game):
    """旧キャッシュを読み込んだ場合も、リーク情報を復活させない。"""
    game = {**game, "gamsgo": None, "leak_characters": [], "leak_url": ""}
    if "gamsgo" in game.get("date_source", "") or "リーク" in game.get("date_source", ""):
        game.update(release_date="未定", next_version="", date_source="",
                    date_url=game.get("gacha_url") or game.get("next_date_url") or game.get("url", ""))
    return game


def load_data():
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        data["games"] = [_clear_leaks(game) for game in data["games"]]
        return data
    # 雛形（未取得状態）
    games = []
    for s in load_sources():
        g = dict(s)
        g.update({"version": "", "release_date": "", "next_version": "",
                  "date_source": "", "date_url": s.get("url", ""),
                  "new_characters": [], "leak_characters": [], "leak_url": "",
                  "char_links": {}, "gacha_url": s.get("gacha_url") or s.get("next_date_url") or "",
                  "summary": "", "tier": [], "banner_chars": [],
                  "fetched_at": None, "error": None})
        games.append(g)
    return {"updated_at": None, "games": games}


def save_data(data):
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def now_iso():
    return datetime.now(JST).isoformat(timespec="seconds")


def refresh_one(source, prev=None):
    """1タイトルを取得・解析し、ソース情報とマージした辞書を返す。

    次バージョンの予定日は攻略サイトのスケジュール表・PU終了日を参照する。
    出典は date_source に保持する。

    取得に失敗した場合、前回の正常データ（prev）があればそれを保持し、
    エラーで上書きしない（クラウド実行時の 403 等で表示が壊れるのを防ぐ）。
    """
    source = {**source, "gamsgo": None}
    prev = _clear_leaks(prev) if prev else None
    g = dict(source)
    provider = source.get("provider", "gamewith")
    pages, failures = {}, {}

    def read_page(url):
        if not url:
            return ""
        if url not in pages:
            try:
                pages[url] = http_get(url)
            except OSError as exc:
                failures[url] = f"{type(exc).__name__}: {exc}"
                print(f"{url}: {failures[url]}", file=sys.stderr)
                pages[url] = ""
        return pages[url]

    try:
        gw_next, announced = None, ""
        update_html = read_page(source["url"]) if provider == "gamewith" else ""
        if update_html:
            if source.get("id") == "starrail":
                announced = starrail_update_date(update_html)
            parsed = parse_gamewith(update_html)
            gw_next = parsed.pop("gw_next", None)
            g.update(parsed)
        else:
            for key in ("version", "summary"):
                g[key] = (prev or {}).get(key, "")

        next_ver, release, date_source, date_url = "", "未定", "", source["url"]

        # 配信予定日は攻略サイトの次回日・現行PU終了日から取得する。
        nd_html = read_page(source.get("next_date_url"))
        silver_names = []
        if source["id"] == "silverpalace":
            silver_names, pu = silverpalace_banner(nd_html)
        else:
            pu = pu_end_date(nd_html)
        pu_url = source.get("next_date_url")
        if provider == "gamewith" and not pu:
            for url in dict.fromkeys((pu_url, source.get("gacha_url"), source["url"])):
                page = read_page(url)
                pu = banner_end_in_text(page)
                if not pu and url == source.get("gacha_url") and url != pu_url:
                    pu = pu_end_date(page)
                if pu:
                    pu_url = url
                    break

        schedule = None
        if nd_html and source.get("id") == "genshin":
            schedule = genshin_schedule_date(nd_html)
        elif nd_html and source.get("id") == "endfield":
            schedule = endfield_schedule_date(nd_html)
        if announced:
            release, date_source = announced, "GameWith（アップデート日）"
        elif gw_next:
            next_ver, release = gw_next
            date_source = "GameWith（暫定）"
        elif schedule:
            release, date_source = schedule
        elif pu:
            release, date_source = pu, "予測（PU終了日）"
        elif source.get("manual_date") and (lambda d: d and d >= datetime.now(JST).date())(_md_date(source["manual_date"])):
            # 手動指定日（過去日になったら使わない。マサに更新依頼する運用）。
            release, date_source = source["manual_date"], "手動（予測）"
        # 次回配信予定リンクは攻略サイトへ。
        # 優先: ガチャスケジュール → 次回日ページ → 更新まとめページ。
        if schedule:
            date_url = source["next_date_url"]
        elif not announced and not gw_next:
            date_url = pu_url or source.get("gacha_url") or source["url"]

        g.update({"release_date": release, "next_version": next_ver,
                  "date_source": date_source, "date_url": date_url,
                  "new_characters": [], "leak_characters": [],
                  "leak_url": "", "char_links": {},
                  "gacha_url": source.get("gacha_url") or source.get("next_date_url") or ""})

        # 最強キャラランキング（tier_url がある場合のみ）。
        # 赤字対象（現行の新規・復刻キャラ）はティアページの「最新キャラ」節から取る。
        if source.get("tier_url"):
            try:
                tier_html = read_page(source["tier_url"])
                if provider == "gamerch":
                    tier = parse_tier_gamerch(tier_html)
                    g["char_links"] = _tier_links_gamerch(tier_html)
                    # キャラガチャ: gamerch のピックアップ救出キャラ（width=50 アイコン）。
                    # キャラページリンクはランキングの char_links から補完する。
                    gp_url = source.get("gacha_url") or source.get("next_date_url") or source["url"]
                    try:
                        picks = gamerch_pickup_chars(read_page(gp_url))
                    except Exception:  # noqa: BLE001
                        picks = []
                    for c in picks:
                        c["url"] = _match_img(c["name"], g["char_links"])
                    g["new_characters"] = picks
                    # キャラガチャのキャラをランキングで赤字にするため banner_chars に入れる。
                    g["banner_chars"] = [c["name"] for c in picks]
                elif provider == "df2":
                    tier = parse_tier_df2(tier_html)
                    g["banner_chars"] = []
                    g["char_links"] = _df2_tier_links(tier_html)
                    # キャラガチャ: wikiru のピックアップ訪問（SSR）。名前・画像・リンクを持つ。
                    try:
                        g["new_characters"] = parse_df2_pickup(read_page(source["gacha_url"])) \
                            if source.get("gacha_url") else []
                    except Exception:  # noqa: BLE001
                        g["new_characters"] = []
                elif provider == "game8":
                    tier = parse_tier_game8(tier_html)
                    # ランキングがJS描画で薄くなった場合は前回値へ新キャラを差し込んで維持。
                    if prev and prev.get("tier") and _tier_char_count(tier) < _tier_char_count(prev["tier"]):
                        tier = _merge_tier(prev["tier"], tier)
                    g["banner_chars"] = []
                    link, img = _game8_char_maps(tier_html)
                    g["char_links"] = link
                    # キャラガチャ: game8 ガチャページの現行PUキャラ。サムネはランキングのアイコン →
                    # ガチャページのアイコンの順で補完。
                    names, gimg = [], {}
                    if source.get("gacha_url"):
                        try:
                            if source["id"] == "silverpalace":
                                gh, names = nd_html or "", silver_names
                            else:
                                gh = read_page(source["gacha_url"])
                                names = game8_gacha_chars(gh)
                            gimg = _game8_icon_map(gh)
                        except Exception:  # noqa: BLE001
                            names = []
                    g["new_characters"] = [
                        {"name": n,
                         "img": _match_img(n, img) or _match_img(n, gimg),
                         "url": _match_img(n, link)} for n in names]
                    # キャラガチャのキャラをランキングで赤字にする。
                    g["banner_chars"] = list(names)
                else:
                    tier = parse_tier(tier_html)
                    g["banner_chars"] = latest_chars(tier_html)
                    # キャラガチャ: ガチャスケジュールページの開催中ピックアップを優先。
                    # 取得できない場合はティアページの「最新キャラ」を使う。サムネはティアページ。
                    # 現行版の新キャラ（「Ver X.X 新キャラ情報」メニュー、名前＋キャラページURL）
                    # キャラリンク補完用（「Ver X.X 新キャラ情報」メニューのキャラページURL）
                    section = gw_new_char_section(tier_html) or (gw_new_char_section(nd_html) if nd_html else [])
                    seclink = {n: u for n, u in section}
                    # キャラガチャ名: 開催中バナーを優先で取る。
                    # 1) おすすめ度PU表 → 2) 前半/後半スケジュール → 3) ティアの最新キャラ。
                    names = []
                    if source.get("gacha_url"):
                        try:
                            names = gacha_chars(read_page(source["gacha_url"]))
                        except Exception:  # noqa: BLE001
                            names = []
                    if not names and nd_html:
                        names = gw_schedule_banner_chars(nd_html) or gacha_chars(nd_html)
                    if not names:
                        names = gw_schedule_banner_chars(tier_html)
                    if not names:
                        names = g["banner_chars"]
                    timg = {n: img for n, _, img in _tier_widget(tier_html)[1] if img}
                    tlink = _tier_links(tier_html)
                    for alias, canonical in _tier_aliases(tier_html, tlink).items():
                        if alias not in names:
                            continue
                        if canonical in timg:
                            timg.setdefault(alias, timg[canonical])
                        tlink.setdefault(alias, tlink[canonical])
                    g["char_links"] = tlink
                    # サムネはランキング優先。無い場合は攻略サイトのページ画像で補完する。
                    page_images = _img_map(nd_html) if nd_html else {}
                    if names:
                        g["banner_chars"] = list(dict.fromkeys(list(names) + g.get("banner_chars", [])))
                    g["new_characters"] = [{"name": n,
                                            "img": _match_img(n, timg) or _match_img(n, page_images),
                                            "url": _match_img(n, tlink) or seclink.get(n)} for n in names]
            except Exception:  # noqa: BLE001
                tier = []
                g["banner_chars"] = []
            g["tier"] = tier
            g["tier_url"] = source["tier_url"]
        else:
            g["tier"] = []
            g["banner_chars"] = []

        # 是正処置: 取得が空になった項目は前回値を保持して「消さない」。
        # GameWith のティアウィジェットは JS 描画/Cloudflare で空HTMLになる事があり、
        # そのまま上書きするとランキング等が消えてしまうため。
        if prev:
            for key in ("tier", "char_links", "banner_chars", "new_characters"):
                if not g.get(key) and prev.get(key):
                    g[key] = prev[key]
            if not g.get("tier_url") and prev.get("tier_url"):
                g["tier_url"] = prev["tier_url"]

        g["fetched_at"] = now_iso()
        g["error"] = None
        if release == "未定" and any(url in failures for url in (source["url"], source.get("next_date_url"), source.get("gacha_url"))):
            g["error"] = next(iter(failures.values()))
            if prev and prev.get("release_date") and _pick_future([prev["release_date"]]):
                for key in ("release_date", "date_source", "date_url", "next_version"):
                    if key in prev:
                        g[key] = prev[key]
                g["stale_since"] = prev.get("stale_since") or prev.get("fetched_at")
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        # 前回の正常データがあれば保持し、エラーで上書きしない。
        if prev:
            g = dict(prev)
            g.update({k: source[k] for k in source})  # ソース定義は最新に追従
            g["error"] = err
            g["stale_since"] = prev.get("stale_since") or prev.get("fetched_at")
            return g
        g.update({"version": "", "release_date": "未定", "next_version": "",
                  "date_source": "", "date_url": source.get("url", ""),
                  "new_characters": [], "leak_characters": [], "leak_url": "",
                  "char_links": {}, "gacha_url": source.get("gacha_url") or source.get("next_date_url") or "",
                  "summary": "", "tier": [], "banner_chars": []})
        g["fetched_at"] = now_iso()
        g["error"] = err
    return g


def refresh(ids=None):
    sources = load_sources()
    if ids:
        sources = [s for s in sources if s["id"] in ids]
    data = load_data()
    by_id = {g["id"]: g for g in data["games"]}
    for s in sources:
        by_id[s["id"]] = refresh_one(s, prev=by_id.get(s["id"]))
        time.sleep(0.4)  # 取得元への配慮
    # sources.json の順序を維持
    order = [s["id"] for s in load_sources()]
    data["games"] = [by_id[i] for i in order if i in by_id]
    data["updated_at"] = now_iso()
    save_data(data)
    return data


# ----------------------------------------------------------------------------
# HTTP ハンドラ
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, name, ctype):
        path = os.path.join(BASE_DIR, name)
        if not os.path.exists(path):
            self._send(404, {"error": "not found"})
            return
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    def do_GET(self):
        p = urlparse(self.path)
        if p.path in ("/", "/index.html"):
            self._serve_file("index.html", "text/html; charset=utf-8")
        elif p.path == "/sources.json":
            self._serve_file("sources.json", "application/json; charset=utf-8")
        elif p.path == "/api/games":
            self._send(200, load_data())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        try:
            if p.path == "/api/refresh":
                q = parse_qs(p.query)
                gid = q.get("id", [None])[0]
                if not gid:
                    self._send(400, {"error": "id required"})
                    return
                data = refresh(ids=[gid])
                game = next((g for g in data["games"] if g["id"] == gid), None)
                self._send(200, {"updated_at": data["updated_at"], "game": game})
            elif p.path == "/api/refresh-all":
                self._send(200, refresh())
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": f"{type(e).__name__}: {e}"})


def main():
    os.chdir(BASE_DIR)

    # ヘッドレス更新モード（GitHub Actions などサーバを立てない環境用）
    # python3 server.py --refresh  → 全タイトルを取得して data.json を書き出し終了
    if "--refresh" in sys.argv:
        data = refresh()
        print(f"updated_at: {data['updated_at']}")
        for g in data["games"]:
            nv = g.get("next_version") or "-"
            bc = ", ".join(g.get("banner_chars", [])) or "-"
            err = f"  ERROR: {g['error']}" if g.get("error") else ""
            print(f"  {g['short']}: 次{nv} {g['release_date']} / tier{len(g.get('tier', []))}段 / 最新[{bc}]{err}")
        return

    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}/"
    print(f"ゲーム最新アップデート確認ツール 起動: {url}")
    print("停止: Ctrl+C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました。")
        httpd.shutdown()



def fetch_gamsgo_leaks(gamsgo_url, cache_dir=None):
    if "lufel.net" in str(gamsgo_url):
        return [{"name": "🔗 スケジュール表を直接確認する", "img": "", "url": "https://lufel.net/jp/schedule/"}]
    return original_fetch_gamsgo_leaks(gamsgo_url, cache_dir)

if __name__ == "__main__":
    main()
