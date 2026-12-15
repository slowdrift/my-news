# -*- coding: utf-8 -*-
"""
個人専用ニュースアプリ — 収集スクリプト（Phase 4.5：データ/表示の分離）

feeds.json に書かれたフィードを取得・整形・フィルタし、結果を data.json に出力する。
表示（HTML描画）は index.html + app.js がブラウザ側で data.json を読んで行う。

設計方針:
- 取れたものだけ出力する（1つのフィードが失敗しても全体は止めない）
- 取得ゼロ件・エラーは fetch.log に記録して後から分かるようにする
- 自動要約はしない（RSSの見出し＋リード文をそのまま使う）
- 秘密のフィードURLはコードにも feeds.json にも書かず、環境変数（.env / Secrets）から渡す

使い方:
    pip install -r requirements.txt
    python build_news.py        # → data.json を生成
"""

import collections
import datetime
import html
import json
import math
import os
import re
import socket
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import feedparser

# このスクリプトのあるフォルダ（出力先・設定・.env の基準）
BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    """簡易 .env ローダ（外部ライブラリ不要）。

    `KEY=VALUE` 形式の行を os.environ に読み込む。すでに環境変数が
    設定済みの場合（GitHub Actions の Secrets 等）はそちらを優先する。
    秘密のURLをコードに直書きせず、ローカルは .env、CIは Secrets で渡すため。
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


# フィードを組み立てる前に .env を読み込む（無ければ何もしない）
load_env(BASE_DIR / ".env")

# ----------------------------------------------------------------------------
# 設定ファイル・出力先
# ----------------------------------------------------------------------------

FEEDS_FILE = BASE_DIR / "feeds.json"     # フィード定義（編集はここ）
PAYWALL_FILE = BASE_DIR / "paywall.json"  # 有料媒体リスト（編集はここ）
OUTPUT_DATA = BASE_DIR / "data.js"       # 生成物（表示用データを JS に埋め込む）
LOG_FILE = BASE_DIR / "fetch.log"        # 取得ログ（追記）
ARCHIVE_FILE = BASE_DIR / "archive.json"  # これまでに見つけた記事の蓄積（消さずに貯める）
# 一度見た記事の「初めて見た日時」の控え（見出し → 日時）。
# 蓄積から一度消えた記事が入り直したとき、日時を今に戻さないために使う。
# （実測：上限で押し出された記事や、テーマ内で条件の違う検索が拾った記事が
#   消えては入り直し、そのたびに「新着」として出ていた。1回の収集で15件）
SEEN_FILE = BASE_DIR / "seen.json"
SEEN_MAX = 30000   # 増えすぎたら古いものから忘れる
SEEN = {}

# 公式配信の記事が載っているサイト → 媒体名（feeds.json の via）。収集のたびに作る
VIA_BY_HOST = {}


def seen_key(title: str) -> str:
    """見出しから記憶の鍵を作る。短すぎる見出しは別記事と衝突しうるので使わない。"""
    k = normalize_title(title or "")
    return k if len(k) >= 8 else ""


def load_seen(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        return {}


def save_seen(path: Path, archive) -> None:
    """蓄積にある記事の日時を控えに足して保存する（早いほうを残す）。"""
    for items in archive.values():
        for a in items:
            k, t = seen_key(a.get("title")), a.get("first_seen")
            if k and t and (k not in SEEN or t < SEEN[k]):
                SEEN[k] = t
    if len(SEEN) > SEEN_MAX:
        for k in sorted(SEEN, key=SEEN.get)[:len(SEEN) - SEEN_MAX]:
            del SEEN[k]
    path.write_text(json.dumps(SEEN, ensure_ascii=False, sort_keys=True), encoding="utf-8")

# 1テーマあたり蓄積しておく上限。超えたら配信日の古いものから捨てる。
# ※ 既読かどうかは収集側から分からないため、未読でも古ければ捨てられる。
#    テーマごとに feeds.json の "keep" で変更できる（人物テーマは到達しないことが多い）。
ARCHIVE_MAX_PER_GROUP = 500


def load_archive(path: Path):
    """これまでに見つけた記事の蓄積を読む。無ければ空。

    形式: { "テーマ名": [ {記事…, "first_seen": ISO日時}, ... ] }
    毎回ゼロから取り直すと、未読のまま消えてしまう記事が出るため貯めておく。
    """
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}  # 壊れていても全体は止めず、作り直す


def save_archive(path: Path, archive) -> None:
    path.write_text(json.dumps(archive, ensure_ascii=False, indent=1), encoding="utf-8")


def merge_into_archive(archive, group_name, items, now_iso, cap=None, news_theme=True, seed=False):
    """今回取得した記事を蓄積へ統合する。

    - すでにある記事（同じURL）は残し、first_seen を保つ
    - 新しい記事には first_seen（初めて見つけた日時）を付ける
      → これが「NEW」判定の根拠になる（記事の配信日ではなく、アプリに入ってきた日）
    """
    old_items = archive.get(group_name, [])
    by_link = {}
    for a in old_items:
        if a.get("link"):
            by_link[a["link"]] = a

    for a in items:
        link = a.get("link")
        if not link:
            continue
        if link in by_link:
            # 既にある記事：初めて見つけた日時は維持し、中身だけ最新に更新する
            a["first_seen"] = by_link[link].get("first_seen", now_iso)
            if by_link[link].get("seed"):
                a["seed"] = True   # 「足した日の分」の印も引き継ぐ
        elif SEEN.get(seen_key(a.get("title"))):
            # 蓄積からは消えていたが、以前に見た記事。日時を戻さない（新着に出さない）
            a["first_seen"] = SEEN[seen_key(a.get("title"))]
        else:
            a["first_seen"] = now_iso
            if seed:
                # テーマを足した日に入った記事は「過去の分」。新着としては騒がない
                # （実測：実教出版を足した日、過去2か月のお知らせ7件が朝刊に並んだ）
                a["seed"] = True
        by_link[link] = a

    # 見出しでも重複をまとめる。
    # Googleの中継URLは日によって変わるため、URLだけでは同じ記事を見分けられない
    #（実測：同じ hicbc.com の記事が別URLで3件貯まっていた）。
    merged = dedupe_by_title(list(by_link.values()), news_theme)
    # 新しい順に整え、上限を超えた分は古いものから捨てる
    merged.sort(key=lambda x: x.get("dt") or "", reverse=True)
    archive[group_name] = merged[:(cap or ARCHIVE_MAX_PER_GROUP)]
    return archive[group_name]


def better_record(a, b):
    """同じ記事の2件から、残す方を選ぶ。

    直リンクのほうが読者にとって扱いやすく（中継URLを経由しない）、
    有料判定を実ページで確認済みの記録も価値が高い。
    """
    def score(x):
        n = 0
        if x.get("link") and "news.google.com" not in x["link"]:
            n += 2
        if x.get("pwv"):
            n += 1
        return n
    return a if score(a) >= score(b) else b


# ---- 終わったセールを見分ける ----------------------------------------------
# セール情報は「いつまでか」が命で、終わった告知は読んでも仕方がない。
# 配信からの日数だけでは落とせない（9/12に配信された「7月のプライムデー」の
# まとめ記事が残っていた）ので、見出しそのものから期日を読む。
SALE_DATE_RE = re.compile(r"(\d{1,2})\s*[/月]\s*(\d{1,2})")
SALE_END_HINT = ("まで", "迄", "最終日", "～", "~", "〜", "-")
# 年に一度のセールは開催月が決まっている。月が離れていれば古い記事とみなす。
SALE_SEASONS = [
    (("プライムデー", "prime day"), (6, 8)),
    (("新生活", "新学期"), (2, 4)),
    (("初売り", "福袋"), (12, 2)),
    (("ブラックフライデー", "black friday"), (10, 12)),
    (("サイバーマンデー", "cyber monday"), (11, 1)),
]


def month_in_range(month: int, lo: int, hi: int) -> bool:
    """月が範囲に入るか（12月→1月のような年またぎも見る）。"""
    return lo <= month <= hi if lo <= hi else (month >= lo or month <= hi)


def sale_expired(title: str, dt_iso: str, now=None) -> bool:
    """終わったセールの告知なら True。判断できなければ False（残す）。"""
    title = title or ""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        posted = datetime.datetime.fromisoformat(dt_iso)
    except Exception:
        return False

    low = title.lower()
    for words, (lo, hi) in SALE_SEASONS:
        if any(w in low for w in words) and not month_in_range(posted.month, lo, hi):
            return True   # 開催時期から外れた月に書かれた「まとめ・振り返り」

    if not any(h in title for h in SALE_END_HINT):
        return False
    ends = SALE_DATE_RE.findall(title)
    if not ends:
        return False
    m, d = int(ends[-1][0]), int(ends[-1][1])   # 最後の日付を終了日とみなす
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return False
    try:
        end = datetime.datetime(posted.year, m, d, 23, 59, tzinfo=posted.tzinfo)
    except ValueError:
        return False
    if (end - posted).days < -60:      # 12月の記事に「1/3まで」とあれば翌年
        end = end.replace(year=posted.year + 1)
    return end < now


# 連載の回数を表す書き方。これが違えば、どれだけ見出しが似ていても別の記事。
# （実測：沢木耕太郎の「100冊の古書［４］」と「［６］」は見出しの類似度が0.75あり、
#   放っておくと片方が消える。グロービスのMBA講義レポート DAY2/DAY4 も同様）
SERIAL_RE = re.compile(
    r"[［\[（(#＃]\s*(\d{1,3})\s*[］\])）]?|第\s*(\d{1,3})\s*[回話弾]"
    r"|vol\.?\s*(\d{1,3})|day\s*(\d{1,3})|その\s*(\d{1,3})", re.I)


def serial_no(title: str):
    """見出しに含まれる「第何回」にあたる数字を集める。"""
    t = unicodedata.normalize("NFKC", title or "")
    return {g for m in SERIAL_RE.findall(t) for g in m if g}


def curate(items, rule):
    """読みごたえのある記事だけに絞る（feeds.json の curate）。

    記事の文量は測れない（Googleニュースは中継URLで本文に届かない）ので、
    代わりに「媒体」と「見出しの型」で見分ける。
      long  … 長い記事を書く媒体、またはインタビュー・対談・論考の見出し → 残す
      news  … 移籍・就任などの大きな出来事 → 同じ時期（news_days 日以内）は1件だけ残す
      sns   … SNS投稿をなぞっただけの短い記事 → どちらでも外す
    蓄積（archive.json）からは消さず、画面に渡す分だけ絞る。後から緩められるように。
    """
    def has(words, text):
        return any(w in text for w in words or [])
    sns_re = re.compile(r"\d+\s*文字|[０-９]+\s*文字")
    kept, news_days = [], []
    span = float(rule.get("news_days", 3))
    for a in items:
        t, via = a.get("title") or "", a.get("via") or ""
        if has(rule.get("sns"), t) or sns_re.search(t):
            continue
        if has(rule.get("long_sources"), via) or has(rule.get("long_marks"), t):
            kept.append(a)
            continue
        if has(rule.get("news_marks"), t):
            day = a.get("dt") or ""
            if all(days_apart(day, d2) > span for d2 in news_days):
                news_days.append(day)
                kept.append(a)
    return kept


def section_of(title: str, sections, blog: bool = False):
    """見出しを見て、テーマの中のどの小分類に入るかを決める。

    feeds.json の sections に上から順に当て、最初に当たったものを採る。
    どれにも当たらなければ None（画面では「その他」に置き、消しはしない）。
    見出しだけで判断するので、2〜3割は狙いどおりに入らない。
    それでも「500件がひと塊」よりは探しやすい。
    """
    hay = (title or "").lower()
    # check の小さい分類から先に判定する（並び順とは別。例：「公式・新機能」→「企業・業界」→ 残り）
    ordered = sorted(sections or [], key=lambda x: x.get("check", 10))
    for sec in ordered:
        if sec.get("news_only") and blog:
            continue   # 企業の発表を見分ける分類は、個人の記事には当てない
        if any((title or "").startswith(w) for w in sec.get("unless_prefix") or []):
            continue   # 例：「Anthropic、…」はAIを作る会社の公式発表なので、企業の発表には入れない
        if any(w.lower() in hay for w in sec.get("words") or []):
            return sec.get("name")
        # 語だけでなく形でも見分けられる（例：企業の発表は「社名、…」で始まることが多い）
        if sec.get("pattern") and re.search(sec["pattern"], title or ""):
            return sec.get("name")
    return None


# ---- 会社のテーマ（ウォッチ銘柄のニュース）------------------------------------
# フィード1本が会社1社の検索になっているテーマ（feeds.json の per_company）。
# 記事にどの会社の話かを付け（co）、画面で「別の会社の記事は同じ話題にまとめない」
# 「同じ会社の決算の記事はまとめる」に使う（CODE_TASK_06 ①）。
# 会社名は公開している stocks と同じ一覧なので、保有に関わる情報は増えない。

def company_terms(feed):
    """会社のフィードから、見出しでその会社を見分ける語を取り出す。

    require（見出しに必須の語）があればそれを使う。無ければ検索語（topic）から
    引用符と「-除外語」を外した残り（OR で並べた語）を使う。
    """
    if feed.get("require"):
        return list(feed["require"])
    t = re.sub(r"\s-\S+", "", feed.get("topic") or "").replace('"', "")
    return [w.strip() for w in t.split(" OR ") if w.strip()] or [feed.get("name") or ""]


def company_of(title: str, companies) -> str:
    """見出しに出てくる会社を、feeds.json の並び順で最初に当たった1社だけ返す（無ければ空）。"""
    for name, words in companies:
        if any(w and w in (title or "") for w in words):
            return name
    return ""


def is_aside(a, rule) -> bool:
    """朝刊（新着）に出さない記事か（feeds.json の aside。CODE_TASK_06 ②）。

    書庫には残す（判定を誤っても後から読めるように）。見出しと発信元だけで判断する。
      always   … 必ず出さない（掲示板・株価チャートなど、記事でないページ）
      always_patterns … always の正規表現版（Yahoo!ファイナンスの銘柄ページ「(株)○○【1234】：…」）
      words    … 見出しにあれば出さない（買い物情報・レビュー・製品紹介・同じ名前の別物など）
      patterns … words の正規表現版（地域の店舗の話「【川口市】…」など）
      via      … 発信元。Yahoo!ニュース経由は見出しの末尾の「（媒体名）」でも見る
      keep     … 見出しにあれば words・patterns・via に当たっても出す（決算・配当・提携など）
    言葉で一律に外すと中身のある記事まで落ちるので、keep を優先する。
    """
    t = a.get("title") or ""
    if any(w in t for w in rule.get("always") or []):
        return True
    if any(re.search(p, t) for p in rule.get("always_patterns") or []):
        return True
    if any(w in t for w in rule.get("keep") or []):
        return False
    if any(w in t for w in rule.get("words") or []):
        return True
    if any(re.search(p, t) for p in rule.get("patterns") or []):
        return True
    via = a.get("via") or ""
    return any(v in via or ("（" + v) in t or ("(" + v) in t for v in rule.get("via") or [])


# ---- 同じ記事の付属ページ ----------------------------------------------------
# 1本の記事が「画像だけのページ」や「2ページ目」として別々に入ってくる
# （実測：電ファミの1本の記事が、本体＋画像ページ3つ＋記事一覧の5件になっていた）。
# 目印を外した見出しで、本体や同じ記事のほかのページと突き合わせてまとめる。
# 目印の数字が「連載の回」と取り違えられ、これまでは別記事として残っていた。
# 「記事一覧」は記事ではないが入口として役立つこともあるので、ここでは扱わない。
# ※ 比べる前に全角を半角へそろえる（「（」→「(」、「－」→「-」）。
SUBPAGE_RULES = [
    re.compile(r"^画像ページ\s*\[\d+\s*/\s*\d+\]\s*"),          # 「画像ページ[3/9] 見出し」
    re.compile(r"\s*\d+\s*枚目の写真・画像\s*$"),                 # 「見出し 1枚目の写真・画像」
    # 「見出し（2ページ目）」「(3ページ目)見出し」。1ページ目は本体なので対象にしない
    re.compile(r"\s*\(\s*[2-9]\d?\s*ページ目\s*\)\s*$"),
    re.compile(r"^\s*\(\s*[2-9]\d?\s*ページ目\s*\)\s*"),
]
# 「写真の説明 - 見出し - 写真・画像(1/1)」（西日本新聞）は、見出しの部分だけを残す
PHOTO_PAGE_RE = re.compile(r"^(?:.*\s-\s)?(.+?)\s-\s写真・画像\s*\(\d+\s*/\s*\d+\)\s*$")


def subpage_base(title: str):
    """付属ページなら目印を外した見出しを、そうでなければ None を返す。"""
    t = unicodedata.normalize("NFKC", title or "")
    m = PHOTO_PAGE_RE.match(t)
    if m:
        return m.group(1).strip()
    for rule in SUBPAGE_RULES:
        base = rule.sub("", t)
        if base != t:
            return base.strip()
    return None


def days_apart(a: str, b: str) -> float:
    """2つの配信日時（ISO文字列）が何日離れているか。分からなければ大きな値。"""
    try:
        da = datetime.datetime.fromisoformat(a)
        db = datetime.datetime.fromisoformat(b)
        return abs((da - db).total_seconds()) / 86400.0
    except Exception:
        return 9999.0


def dedupe_by_title(items, news_theme=True):
    """似た見出しの記事を1件にまとめる。

    完全一致だけでなく、先頭一致と「重なり具合」も見る。
    同じ催しを複数の媒体が書くと見出しが少しずつ違い、完全一致では残ってしまうため
    （実測：同じ「すみっコぐらし」の催しが別媒体で二重に貯まっていた）。

    初めて見つけた日時は古いほうを引き継ぐ。
    新しいほうに合わせると、まとめた瞬間にNEWが再点灯してしまう。
    """
    common = common_words(items)
    keys = []    # [(正規化した見出し, 2文字ずつの集合, 目印になる語, 配信日, 連載番号, ブログか, 付属ページか)]
    kept = []    # keys と同じ並びの記事
    loose = []   # 見出しが取れないものはそのまま残す
    for a in items:
        # 付属ページ（画像ページ・2ページ目など）は、目印を外した見出しで比べる
        base = subpage_base(a.get("title"))
        sub = base is not None
        title = base if sub else (a.get("title") or "")
        norm = normalize_title(title)
        if not norm:
            loose.append(a)
            continue
        grams = title_bigrams(norm)
        marks = title_words(title) - common
        day = a.get("dt") or ""
        ser = serial_no(title)
        blog = bool(a.get("blog"))
        hit = -1
        for i, (n2, g2, m2, d2, s2, b2, sub2) in enumerate(keys):
            if ser != s2:
                continue   # 連載の回が違うので別の記事
            same = (norm == n2)
            prefix = (min(len(norm), len(n2)) >= DUP_PREFIX_MIN
                      and (norm.startswith(n2) or n2.startswith(norm)))
            close = (len(norm) >= DUP_PREFIX_MIN and len(n2) >= DUP_PREFIX_MIN
                     and similarity(grams, g2) >= DUP_SIMILARITY)
            if sub or sub2:
                # 付属ページは「同じ記事のページどうし」だけをまとめる。
                # 話題が近いだけの別記事とはまとめない（本体が無ければ、その記事への唯一の入口）
                if same or prefix or close:
                    hit = i
                    break
                continue
            # 固有名詞の重なりでも見る（言い回しが違う同じ出来事を拾う）
            event = (len(marks) >= SAME_NEWS_MIN_WORDS and len(m2) >= SAME_NEWS_MIN_WORDS
                     and len(marks & m2) / len(marks | m2) >= SAME_NEWS_OVERLAP)
            # 割合が届かなくても、珍しい語が何個も一致していて日が近ければ同じ話
            shared = len(marks & m2)
            gap = days_apart(day, d2)
            if not event and shared >= SAME_NEWS_MIN_SHARED:
                event = gap <= SAME_NEWS_DAYS
            # 報道のテーマでは、もう一段ゆるくまとめる
            if not event and news_theme:
                sim = similarity(grams, g2)
                if blog or b2:
                    event = (shared >= BLOG_MIN_SHARED and sim >= BLOG_SIMILARITY
                             and gap <= NEWS_DAYS)
                else:
                    event = (shared >= NEWS_MIN_SHARED and sim >= NEWS_SIMILARITY
                             and gap <= NEWS_DAYS)
            if same or prefix or close or event:
                hit = i
                break
        if hit < 0:
            keys.append((norm, grams, marks, day, ser, blog, sub))
            kept.append(a)
        else:
            cur = kept[hit]
            seen = [x.get("first_seen") for x in (cur, a) if x.get("first_seen")]
            # 先に見つけていたほうが「テーマを足した日の分」なら、その印も引き継ぐ
            # （中継URLが日ごとに変わり、同じ記事が別物として入り直すため）
            older = min((cur, a), key=lambda x: x.get("first_seen") or "9999")
            if sub != keys[hit][6]:
                # 本体と付属ページなら、本体を残す
                keep = cur if sub else a
                gone = a if sub else cur
                print(f"付属ページをまとめた: {(gone.get('title') or '')[:60]}")
                if keep is a:
                    keys[hit] = (norm, grams, marks, day, ser, blog, sub)
            else:
                keep = better_record(cur, a)
                if sub:
                    gone = cur if keep is a else a
                    print(f"付属ページをまとめた: {(gone.get('title') or '')[:60]}")
            if seen:
                keep["first_seen"] = min(seen)
            if older.get("seed"):
                keep["seed"] = True
            kept[hit] = keep
    return kept + loose


def load_paywall(path: Path):
    """有料媒体リストを読む。無ければ空（判定しない）。

    返り値: {"paid": [語句...], "partial": [語句...]}
    """
    if not path.exists():
        return {"paid": [], "member": [], "partial": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        "paid": [s.lower() for s in data.get("paid", [])],
        "member": [s.lower() for s in data.get("member", [])],
        "partial": [s.lower() for s in data.get("partial", [])],
    }


PAYWALL = load_paywall(PAYWALL_FILE)


# 記事ページを実際に見て有料か確かめる設定（直リンクの記事のみ）
VERIFY_PAYWALL = True     # False にすると媒体リストだけの判定に戻る
VERIFY_TIMEOUT = 8        # 1記事あたりの待ち時間（秒）
VERIFY_WORKERS = 8        # 同時に確かめる数
VERIFY_MAX_BYTES = 400_000  # 読み込む最大バイト数（重いページ対策）

# 「お金を払わないと読めない」と断定できる文言（誤検出を避けるため強い表現だけ）
PAID_TEXT_MARKERS = [
    "有料会員限定", "有料記事です", "この記事は有料", "有料会員になると",
    "続きは有料", "有料プラン", "定期購読", "購読者限定",
    "プレミアム会員限定", "有料版",
]

# 「登録・ログインすれば読める」もの。無料だが、そのままでは本文が読めない。
MEMBER_TEXT_MARKERS = [
    "会員限定記事", "この記事は会員限定", "会員限定コンテンツ",
    "無料会員登録", "会員登録が必要", "会員登録すると", "会員登録して",
    "続きは会員登録", "続きを読むには会員", "続きを読むにはログイン",
    "ログインが必要です", "登録して続きを読む", "ログインしてください",
    "読者会員", "登録会員限定", "メンバーシップ限定",
]


# 有料判定の決まりの版。数え方を変えたら上げる。上げると、書庫で有料・会員としてある
# 直リンクの記事を1回だけ確かめ直す（記事の pwr にこの版を書く）。
# 2 … 画面に見える本文の文字だけで文言を探すようにした（v1.42.0）
PAYWALL_RULE = 2

# 文言を探さない部分。メニュー・リンク・ボタン・隠れた部分・プログラムの中の文字は、
# その記事が有料かどうかとは関係がない。以前はページ全体から探していたので、
#   はてなブログ … ふだん隠れている「引用するにはまずログインしてください」→ 会員限定
#   産経 … メニューのリンク「会員限定記事」→ 会員限定
#   ナショジオ・日刊SPA! … メニューやボタンの「（雑誌）定期購読」→ 有料
# と、無料の記事に札を付けていた（2026-10-22 に226ページで確かめ、24ページの誤りが直った。
# 日経・朝日・ナショジオの本当に有料の記事は、本文の中の案内で有料のまま判定される）。
NOT_TEXT_TAGS = {"script", "style", "noscript", "template", "svg", "nav", "button",
                 "select", "textarea", "iframe", "a"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}   # 閉じタグの無い要素
HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


class VisibleText(HTMLParser):
    """画面に見える本文の文字だけを集める。

    数えない部分に入ったら、同じタグが閉じるまで読み飛ばす（入れ子は深さで数える）。
    ページの上下の帯（header・footer）は、記事（article・main）の外にあるときだけ飛ばす。
    記事の中の header には見出しや「有料会員限定」の札が入ることがあるため。
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = []      # 読み飛ばし中の [タグ名, 入れ子の深さ]
        self.content = 0    # article・main の中にいる深さ
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in VOID_TAGS:
            return
        if self.skip:
            if tag == self.skip[-1][0]:
                self.skip[-1][1] += 1
            return
        if tag in ("article", "main"):
            self.content += 1
        d = dict(attrs)
        hidden = ("hidden" in d or (d.get("aria-hidden") or "").lower() == "true"
                  or HIDDEN_STYLE_RE.search(d.get("style") or ""))
        page_band = tag in ("header", "footer") and not self.content
        if tag in NOT_TEXT_TAGS or hidden or page_band:
            self.skip.append([tag, 1])

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1][0]:
                self.skip[-1][1] -= 1
                if self.skip[-1][1] == 0:
                    self.skip.pop()
            return
        if tag in ("article", "main") and self.content:
            self.content -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def visible_text(html_text: str) -> str:
    p = VisibleText()
    try:
        p.feed(html_text)
        p.close()
    except Exception:
        pass   # 壊れたHTMLでも、そこまでに読めた分で判定する
    return "".join(p.parts)


def fetch_page(link: str):
    """記事のページを取る（先頭 VERIFY_MAX_BYTES まで）。取れなければ None。"""
    try:
        req = urllib.request.Request(link, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=VERIFY_TIMEOUT) as r:
            return r.read(VERIFY_MAX_BYTES).decode("utf-8", "ignore")
    except Exception:
        return None


def judge_paywall(html_text: str):
    """取ってきたページから、本文が読めるかを判定する（返り値は verify_paywall と同じ）。

    ※以前は isAccessibleForFree が true なら即「無料」と決めていたが、
      申告は true のまま本文を隠す媒体があり、会員限定の取りこぼしが出ていた。
      そこで文言の検査を先に行い、そちらを優先する。
    """
    text = visible_text(html_text)
    # 1) 断定できる文言を最優先（サイトの申告より、実際に出ている表示を信じる）
    if any(k in text for k in PAID_TEXT_MARKERS):
        return "paid"
    if any(k in text for k in MEMBER_TEXT_MARKERS):
        return "member"
    # 2) 文言が無ければ schema.org の申告を使う（これはページの作りの情報なので、ページ全体から探す）
    m = re.search(r'isAccessibleForFree"?\s*:\s*"?(\w+)', html_text)
    if m:
        return "" if m.group(1).lower() == "true" else "paid"
    return None


def verify_paywall(link: str):
    """記事ページを実際に取得して、本文が読めるかを判定する。

    返り値: "paid"（有料）/ "member"（登録すれば読める）/ ""（無料と確認）
            / None（判定できず＝媒体リストに任せる）

    Googleニュースの中継URLは実記事に解決できないので対象外。
    """
    if not link:
        return None
    host = urlparse(link).netloc.lower()
    # 中継URL・動画は確かめても意味がないので飛ばす
    if "news.google.com" in host or "youtube.com" in host or "youtu.be" in host:
        return None
    html_text = fetch_page(link)
    if html_text is None:
        return None  # 取れなければ判定せず、媒体リストの推測に任せる
    return judge_paywall(html_text)


def classify_paywall(via: str, link: str, via_host: str = "") -> str:
    """記事が読めない媒体かを判定して "paid" / "member" / "partial" / "" を返す。

    Googleニュース経由の記事はリンクが中継URLで実サイトが分からない。
    ただしRSSの source タグには発信元サイト（例: https://mainichi.jp）が入っているので、
    そのドメイン（via_host）も判定材料に加える。
    配信元名だけに頼ると「日経」と「日本経済新聞」のような表記違いで取りこぼすため。
    """
    hay = " ".join([via or "", link or "", via_host or ""]).lower()
    if not hay.strip():
        return ""
    for key in ("paid", "member", "partial"):  # 重い順に見る
        for word in PAYWALL[key]:
            if word and word in hay:
                return key
    return ""


# YouTube 以外の動画配信サイト（利用者の希望 2026-10-17：TVer などはスマホでは基本見ないので、順番を下げる）。
# 消さずに、有料・会員限定の記事と同じ「いちばん後ろ」の組へ回す。サイトの住所（via_host・リンク）で見分ける。
# 文字の記事のサイト（ABEMA TIMES＝times.abema.tv、ニコニコニュース＝news.nicovideo.jp）と、
# 音声の radiko は対象外（動画サイトではないため）。YouTube（「動画」の行）は変えない。
VIDEO_SITE_HOSTS = (
    "tver.jp", "abema.tv", "plus.nhk.jp", "video.unext.jp", "unext.jp", "netflix.com", "hulu.jp",
    "lemino.docomo.ne.jp", "fod.fujitv.co.jp", "telasa.jp", "primevideo.com", "dazn.com",
    "www.nicovideo.jp", "sp.nicovideo.jp", "video.tv-tokyo.co.jp", "cu.tbs.co.jp", "gyao.yahoo.co.jp",
)
TEXT_SITE_HOSTS = ("times.abema.tv", "news.nicovideo.jp")   # 上の住所に似ているが文字の記事のサイト


def is_video_site(a) -> bool:
    """YouTube 以外の動画配信サイトの記事か（Googleニュース経由はリンクが中継URLなので via_host で見る）。"""
    hosts = [(a.get("via_host") or "").lower(), urlparse(a.get("link") or "").netloc.lower()]
    for h in hosts:
        if not h or any(h == t or h.endswith("." + t) for t in TEXT_SITE_HOSTS):
            continue
        if any(h == v or h.endswith("." + v) for v in VIDEO_SITE_HOSTS):
            return True
    return False


# ----------------------------------------------------------------------------
# テーマ・エンジン
#   feeds.json に「検索語(topic)」を書くだけで、複数の検索型ソースへ自動展開する。
#   1テーマ=1フィードでは拾えない「深く・広く」を、無料の検索RSSの束で実現する。
# ----------------------------------------------------------------------------

SOURCE_TEMPLATES = {
    # Googleニュース検索（日本語）。検索エンジンが関連度を担保するので require は不要。
    "gnews_ja": {
        "url": "https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja",
        "label": "Googleニュース",
        "backfill": True,   # after:/before: で過去に遡れる
        "opts": {"gnews": True, "ng_only": True},
    },
    # Googleニュース検索（インド英語版）。海外テーマの現地報道用。
    # 英語見出しに日本語NGワードは無意味＆"Amazon"(Prime配信ニュース等)を誤爆するため無フィルタ。
    "gnews_in": {
        "url": "https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en",
        "label": "海外報道",
        "english": True,
        "backfill": True,
        "opts": {"gnews": True},
    },
    # はてなブックマーク「タイトル」検索（新着順）。個人ブログ/note の深掘り層。
    # 本文検索(text)は「本文で一言触れただけ」の無関係記事が大半だったため、
    # タイトルに含む記事だけに絞る（実測で精度が段違い）。
    # ブログの深掘り記事は古くても価値があるので、鮮度上限だけ1年に緩和。
    "hatebu": {
        "url": "https://b.hatena.ne.jp/search/title?q={q}&mode=rss&sort=recent",
        "label": "ブログ/はてブ",
        "opts": {"alert": True, "require_in": "text", "max_age_days": 365},
    },
}


def split_topic(raw: str):
    """検索語を「検索クエリ」と「必須語（素の語）」に分ける。

    - すでに "..." で囲まれている → そのまま完全一致検索に使う
    - 空白を含む（例: アクアワールド 大洗） → 複数語のAND検索とみなし、囲まない。
      この場合そのままでは必須語にできないので、必須語は空にする（自動補完しない）
    - それ以外（例: 吉村昭） → 完全一致検索にするため囲む

    戻り値: (検索クエリ, 必須語にできる素の語／できなければ空文字)
    """
    raw = str(raw).strip()
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return raw, raw[1:-1]
    if " " in raw or "　" in raw:
        return raw, ""
    return f'"{raw}"', raw


def require_words(raw: str):
    """検索語から「見出しに含むべき語」を作る。

    以前は空白を含む検索語（例: アクアワールド 大洗）だと必須語が空になり、
    見出しの判定が丸ごと効かなくなっていた（「小林氏、引き続き要職に」等が混入した原因）。
    "..." で囲んだ語はひとまとまりの語として、それ以外は単語ごとに必須語にする。
    """
    raw = str(raw).strip()
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return [raw[1:-1]]
    return [w for w in re.split(r"[\s　]+", raw) if w]


# テーマ型で sources を省略したときに使うソース
DEFAULT_SOURCES = ["gnews_ja", "hatebu"]


def expand_topic(entry):
    """テーマ型エントリを、ソースごとの仮想フィードのリストに展開する。

    最小の書き方は { "topic": "吉村昭" } だけ。
    name / sources / require は検索語から自動で補う（明示された値が優先）。
      → 「吉村昭（Googleニュース）」「吉村昭（ブログ/はてブ）」の2フィードになる
    """
    quoted, plain = split_topic(entry.get("topic", ""))
    name = entry.get("name") or plain
    # "sources": [] は「ニュース検索は使わず sites だけで探す」という意味。
    # （例: ロイターは jp.reuters.com の中だけを見れば十分）
    sources = entry["sources"] if entry.get("sources") is not None else DEFAULT_SOURCES

    feeds = []
    for key in sources:
        tpl = SOURCE_TEMPLATES.get(key)
        if tpl is None:
            # 未知のソース名：全体は止めず、診断に出るだけの空フィードにする
            feeds.append({"name": f"{name}（{key}）", "url": "",
                          "skip_reason": f"未知のソース: {key}"})
            continue
        # 英語系ソースは topic_en を優先。必須語も英語側に合わせないと全滅するため、
        # 検索語とセットで切り替える。
        if tpl.get("english") and entry.get("topic_en"):
            q, plain_for_require = split_topic(entry["topic_en"])
        else:
            q, plain_for_require = quoted, plain

        feed = {
            "name": f"{name}（{tpl['label']}）",
            # group（表示上のテーマ名）：複数ソースを1つの見出しに束ねるための鍵
            "group": entry.get("group", name),
            "url": tpl["url"].format(q=quote(q)),
            **tpl.get("opts", {}),
        }
        # require（必須語）は、書かれていなければ検索語から自動で補う。
        # Googleニュース検索は「関連記事」として検索語を含まない無関係な記事を
        # 混ぜてくることがあるため、既定で効かせて誤混入を防ぐ。
        # 意図的に無効化したいテーマは feeds.json で "require": [] と書く。
        if "require" in entry or "require_en" in entry:
            # 英語のソースには英語の必須語を使う。日本語の語をそのまま当てると
            # 英語の見出しには一つも当たらず、全滅してしまうため。
            explicit = (entry.get("require_en") if tpl.get("english") and entry.get("require_en")
                        else entry.get("require"))
            if explicit:
                feed["require"] = explicit
        else:
            source_raw = entry["topic_en"] if (tpl.get("english") and entry.get("topic_en"))                 else entry.get("topic", "")
            words = require_words(source_raw)
            if words:
                feed["require"] = words
        # もう一つの必須語も、英語のソースには英語側を渡す
        also_key = ("require_also_en" if (tpl.get("english") and entry.get("require_also_en"))
                    else "require_also")
        if entry.get(also_key):
            feed["require_also"] = entry[also_key]
        if entry.get("exclude"):
            feed["exclude"] = entry["exclude"]
        # 記事の重み付け（⑥）：優先したい語・後ろに回したい語
        for key in ("prefer", "demote", "blog_last", "keep", "no_ng",
                    "min_views", "views_exempt", "minor", "fresh_only",
                    "keep_if", "via_exclude", "daily_max", "foreign_ok",
                    "sale_check", "require_always", "exclude_in", "sections", "links", "deep", "curate", "allow_pr", "quiet_sections",
                    "related_also", "no_backfill", "top", "merge_top",
                    "aside", "per_company", "no_found"):
            if key in entry:
                feed[key] = entry[key]
        # 検索語に site: が入っているフィード（例: "生成AI" 使い方 site:note.com）は、
        # そのサイトの記事しか集めない。蓄積に必須語を当て直すときも、
        # その必須語はそのサイトの記事にだけ使う（ほかのサイトの記事まで通してしまわないため）。
        hosts = re.findall(r"site:(\S+)", str(entry.get("topic", "")))
        if hosts:
            feed["site_hosts"] = hosts
        # 蓄積が少ないときに過去へ遡るための材料（囲む前の検索語を持つ）
        if tpl.get("backfill"):
            feed["backfill"] = {"url": tpl["url"], "q": q}
        # 鮮度の上限。テーマ側の指定はソース既定より優先する
        # （例: 近藤紘一のように新着が少ない人物は長めにする）
        if "max_age_days" in entry:
            feed["max_age_days"] = entry["max_age_days"]
        elif entry.get("fresh_only"):
            feed["max_age_days"] = int(entry["fresh_only"])
        feeds.append(feed)

    # サイトを指定した検索（ニュース以外の情報源を名指しで探す）
    # 例: { "topic": "近藤紘一", "sites": ["1101.com", "note.com"] }
    news_tpl = SOURCE_TEMPLATES["gnews_ja"]
    for site in (entry.get("sites") or []):
        q_site = f"{quoted} site:{site}"
        site_feed = {
            "name": f"{name}（{site}）",
            "group": entry.get("group", name),
            "url": news_tpl["url"].format(q=quote(q_site)),
            # サイトで絞り込み済みなので、見出しに検索語があることまでは求めない。
            # 求めると「本文で語っているブログ記事」がすべて落ちてしまう。
            "site_search": True,
            **news_tpl.get("opts", {}),
            "backfill": {"url": news_tpl["url"], "q": q_site},
        }
        for key in ("exclude", "prefer", "demote", "blog_last", "keep",
                    "no_ng", "minor", "fresh_only",
                    "keep_if", "via_exclude", "daily_max", "foreign_ok",
                    "sale_check", "require_always", "exclude_in", "sections", "links", "deep", "curate", "allow_pr", "quiet_sections", "require_also",
                    "related_also"):
            if key in entry and entry[key] != []:
                site_feed[key] = entry[key]
        if entry.get("fresh_only"):
            site_feed["max_age_days"] = int(entry["fresh_only"])
        # 自動で作る必須語は使わないが、明示された必須語は効かせる
        # （「生成AI」のような広いテーマは、絞らないと何でも入ってしまうため）
        if entry.get("require"):
            site_feed["require"] = entry["require"]
        feeds.append(site_feed)
    return feeds


def theme_name_usable(name) -> bool:
    """テーマ名を「見出しに含まれるか」の判定に使ってよいか。
    2文字以下（今は「しま」だけ）は「〜します」「〜しました」のようなふつうの言葉に当たるので使わない。"""
    return bool(name) and len(name) > 2


def load_feeds(path: Path):
    """feeds.json を読み、{カテゴリ名: [feed, ...]} の形に整える。

    各 feed は次のいずれかの形:
      A) URL型   : name(必須) / url または url_env / type("video") / alert / require / exclude
      B) テーマ型: name(必須) / topic(検索語) / sources(ソース名の配列) / topic_en / require / exclude
         → SOURCE_TEMPLATES に従い複数の仮想フィードへ展開される
    url が無く url_env がある場合は、その名前の環境変数から実URLを解決する
    （秘密のアラートURLを公開ファイルに書かないため）。
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    feeds_by_cat = {}
    for cat in data.get("categories", []):
        items = []
        # カテゴリに "shared" を書くと、その中のフィード全部に同じ設定が乗る。
        # （例: 地元のニュースは情報源が3つあるが、除外語は1か所に書けば足りる）
        shared = cat.get("shared") or {}
        for f0 in cat.get("feeds", []):
            # 自分で別のテーマ名（group）を書いたフィードには乗せない。
            # 海外ニュースに移したアーミル・カーンに、海外ニュース用の「10日で書庫から消す」
            # 「1日10件まで」などが乗ってしまうため（CODE_TASK_05 ②）。
            mine = f0.get("group")
            if shared and (mine is None or mine == shared.get("group")):
                f = dict(shared, **f0)
            else:
                f = f0
            if f.get("topic"):
                items.extend(expand_topic(f))
                continue
            feed = dict(f)  # 元データを壊さないようコピー
            if not feed.get("url") and feed.get("url_env"):
                feed["url"] = os.environ.get(feed["url_env"], "")
            feed.setdefault("url", "")
            # URL型フィードは既定で自分自身が1つのテーマ（group）になる
            feed.setdefault("group", feed["name"])
            items.append(feed)
        feeds_by_cat[cat["name"]] = items

    # サイト指定検索は見出し一致を求めないぶん、他テーマの記事が紛れ込む
    # （例: note を「近藤紘一」で探すと、沢木耕太郎の記事が混じる）。
    # 「別のテーマ名が見出しにあり、自分のテーマ名は無い」ものは落とす。
    names = {f.get("group") or f.get("name")
             for items in feeds_by_cat.values() for f in items}
    names.discard(None)
    # 2文字以下のテーマ名は見出しのふつうの言葉に当たるので使わない（v1.61.0）。
    # 「しま」が「〜します」「〜しました」に当たり、ほかのテーマの記事を落としていた。
    # 2026-12-15 時点で当てはまるのは「しま」だけ。
    names = {n for n in names if theme_name_usable(n)}
    for items in feeds_by_cat.values():
        for f in items:
            mine = f.get("group") or f.get("name")
            f["other_topics"] = sorted(n for n in names if n != mine)
    return feeds_by_cat


# 取得・表示に関する調整値
TIMEOUT_SEC = 10        # 1フィードあたりの取得タイムアウト
MAX_ITEMS_PER_FEED = 60   # 1フィードから取り込む上限（重複除去の前に切らないため多めに）
# ※ 以前は1テーマ30件だけを data.js に載せていた。その結果、貯めた記事の
#    73%が画面に届かず、読み切っても「すべて読み終えました」と出ていた。
#    収集側は選ばず全件を渡し、出す量は表示側（既読を知っている側）が決める。
SUMMARY_MAX_LEN = 120   # リード文の最大文字数

# ----------------------------------------------------------------------------
# ノイズ対策（多層フィルタ）の設定
#   主に Googleアラート（"alert": true のフィード）に適用する。
#   ITmedia・茨城新聞・YouTube など信頼できるフィードには余計なフィルタをかけない。
# ----------------------------------------------------------------------------

# 除外する発信元サイト（実URLのドメインに含まれたら捨てる）。通販・SNS等のノイズ源。
BLOCK_DOMAINS = [
    "rakuten.co.jp", "rakuten.com", "books.rakuten",
    "amazon.co.jp", "amazon.com",
    "mercari.com", "auctions.yahoo", "shopping.yahoo",
    "x.com", "twitter.com",  # アラートが拾うSNS/リアルタイム検索
]

# NGワード（タイトル＋リード文のどこかに含まれたら捨てる）
NG_WORDS = [
    "電子書籍", "通販", "セール", "クーポン", "リアルタイム検索",
    "楽天ブックス", "Amazon", "最安", "ポイント還元",
    "＜画像",  # Googleニュースの画像ギャラリー別ページ（同一記事の分身）
    # 記事本体ではなく写真・プロフィールのページに飛ぶもの
    "の画像", "（写真・画像", "| 写真 |", "｜写真｜", "写真提供＝",
    "のプロフィール", "フォトギャラリー", "関連画像",
    "求人・転職情報", "の求人",  # 技術テーマに混じる求人広告
    "タグ記事一覧", "の記事まとめ",  # noteのタグ一覧など、記事本体でないページ
    # WordPress のタグ一覧ページ「沢木耕太郎 アーカイブ – 3ページ目」（v1.61.0。– は全角でないダッシュ）
    " アーカイブ – ",
]

# 配信元名（via）で除外する低品質なサイト。
# Googleニュース経由の記事は実URLが分からずドメイン判定が効かないため、名前で弾く。
BLOCK_SOURCES = [
    "mshale",              # 動画転載のスパム的サイト（無関係な語がタイトルに混じる）
    "pasquale pillitteri",
]

# プレスリリース配信・宣伝目的の発信元。見出しは「提供開始」「無料公開」ばかりで、
# 「個人が生成AIをうまく使う」という目的には役に立たない。
# 実測：Claude Code＋生成AIの906件のうち、この系統が約70件を占めていた。
# 発信元名（via）と発信元ドメイン（via_host）の両方に部分一致で当てる。
PR_SOURCES = [
    "pr times", "prtimes",
    "アットプレス", "@press", "atpress",
    "ニコニコニュース",            # 中身はPR TIMESの転載が大半
    "newscast", "ニュースキャスト",
    "valuepress", "バリュープレス", "dreamnews", "ドリームニュース",
    "digital pr", "pr wire", "prワイヤー",
    "aismiley", "shift ai", "dxマガジン", "voix",
]

# 日本語以外の文字。ハングル・キリル・アラビア・タイ・ヘブライ・デーヴァナーガリー。
# 読めない言語の記事は届いても仕方がないので、見出しに含まれていたら捨てる。
# 英語だけは落とさない（技術記事の見出しに普通に出てくるため）。
FOREIGN_SCRIPT_RE = re.compile(
    "[가-힣Ѐ-ӿ؀-ۿ฀-๿֐-׿ऀ-ॿ]")


# 発信元の名前と住所の対応。「YouTube」を外すと指定されたら、短縮した住所（youtu.be）も外す。
# （実測：井上陽水で via_exclude に YouTube を指定したのに、はてブ経由の youtu.be が9件残っていた）
SOURCE_ALIASES = {"youtube": ["youtube.com", "youtu.be"]}


def is_pr_source(via: str, via_host: str, extra=None, link: str = "", allow_pr=False) -> bool:
    """プレスリリース配信・宣伝サイトからの記事か（テーマごとの発信元除外も含む）。

    allow_pr … 会社のテーマ（実教出版など）では、発表そのものがニュースなので
               全体共通のプレスリリース除外を当てない（テーマごとの除外は当てる）。
    """
    hay = ((via or "") + " " + (via_host or "") + " " + urlparse(link or "").netloc).lower()
    for w in ([] if allow_pr else PR_SOURCES) + list(extra or []):
        for key in [w.lower()] + SOURCE_ALIASES.get(w.lower(), []):
            if key in hay:
                return True
    return False

# 話題性が低くなりがちな記事を「消さずに後ろへ回す」ための語。
# 例：楽曲がテレビ番組で流れただけの記事は、本人の出演やインタビューより価値が低い。
# 消すと拾い漏れが怖いので、順番を下げるだけにする（テーマごとに demote で追加できる）。
DEMOTE_WORDS = [
    "BGM", "挿入歌", "主題歌", "劇中歌", "使用曲", "テーマソング",
    "エンディングテーマ", "オープニングテーマ", "セットリスト",
    "流れた曲", "今日の一曲", "今日の1曲", "カラオケランキング", "着信音",
    # 本人ではなく、他人が演奏・歌唱しただけのもの
    "演奏してみた", "弾いてみた", "歌ってみた", "ものまね", "アマチュア",
    # 写真ページなど（今後は取り込まないが、既に貯まっている分を後ろへ回すため）
    "関連画像", "フォトギャラリー", "写真・画像",
]


def compute_rank(text: str, prefer, demote) -> int:
    """記事の並び順の重みを返す（-1 前へ / 0 普通 / 1 後ろへ）。

    後回しの語を優先の語より強くしている。
    「コンサート」のような語は本人の出演でも他人の演奏会でも当たってしまい、
    優先を強くすると『アマチュア音楽家が名曲を披露』のような記事が先頭に来るため。
    """
    if any(w in text for w in demote):
        return 1
    if prefer and any(w in text for w in prefer):
        return -1
    return 0

# タイトル末尾に「(英数字10文字前後)」が付くもの（転載サイト特有のID）
JUNK_TITLE_PATTERN = re.compile(r"\([0-9A-Za-z_-]{8,14}\)\s*$")

# これより古い記事は表示しない。既読管理を入れたので、時間での足切りは緩めにする
# （未読なら古くても読みたいため）。テーマ個別に max_age_days で上書きできる。
MAX_AGE_DAYS = 365

# 記事が少ないテーマは、期間を広げてもう一度探す
# （例：故人の作家など新着が出ない相手でも、未読なら古い記事を読みたいため）
THIN_THRESHOLD = 3       # これ未満しか取れなかったら「少ない」とみなす
THIN_MAX_AGE_DAYS = 3650  # そのとき遡る日数（約10年）

# ---- 過去へ遡って補充する（バックフィル）----
# 検索は「最近のもの」しか返さないため、期間を区切って何度も聞き直さないと
# 昔の記事は出てこない。Googleニュース検索は after:/before: に対応している
# （実測：「沢木耕太郎 after:2010-01-01 before:2013-01-01」で2010〜2012年の記事を取得）。
# 蓄積が少ないテーマだけを対象にするので、毎朝の取得が重くなりすぎることはない。
# 記事の少ないテーマで、ニュース以外にも自動で当たる情報源。
# Googleニュース検索は site: 指定に対応しており、報道以外のページも索引にある
# （実測：「"近藤紘一" site:note.com」で54件。ニュース検索だけでは5件だった）。
DEFAULT_DEEP_SITES = ["note.com", "hatenablog.com", "1101.com"]

# 1テーマが1日に「新着」として名乗れる上限。
# 実測で1日142〜175件が入ってくるが、その6〜7割をClaude Codeと生成AIが占め、
# 沢木耕太郎の1件がその中に埋もれていた。
# 超えた分は捨てない。蓄積には入り、掘れば読める。新着として数えないだけ。
DAILY_LOUD_MAX = 20

BACKFILL_TARGET = 40   # 蓄積がこの件数に届かないテーマは過去を掘る
OLD_ARTICLE_DAYS = 30  # 新旧の境目。画面の区切り線（app.js の OLD_DAYS）とそろえる
BACKFILL_YEARS = 20    # 何年前まで遡るか
BACKFILL_SLICE = 4     # 何年ずつ区切って聞くか


def backfill_ranges(now_year: int):
    """過去へ遡るための期間（新しい区間から順）を作る。"""
    ranges = []
    end = now_year
    oldest = now_year - BACKFILL_YEARS
    while end > oldest:
        start = max(end - BACKFILL_SLICE, oldest)
        ranges.append((f"{start}-01-01", f"{end}-01-01"))
        end = start
    return ranges

# 一部サーバ対策のためブラウザ風 User-Agent を名乗る
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


# ----------------------------------------------------------------------------
# ユーティリティ
# ----------------------------------------------------------------------------

def strip_html(text: str) -> str:
    """RSSのリード文に混じるHTMLタグを除去して整形する。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", "", text)      # タグを除去
    text = html.unescape(text)               # &amp; などを元の文字へ
    text = re.sub(r"\s+", " ", text).strip()  # 連続する空白を1つに
    return text


def truncate(text: str, limit: int) -> str:
    """長すぎるリード文を limit 文字で省略する。"""
    return text if len(text) <= limit else text[:limit] + "…"


# 表示に使う時刻はすべて日本時間で揃える（実行環境の時計に左右されないため）
JST = datetime.timezone(datetime.timedelta(hours=9))

# 日時不明な記事を末尾に回すための比較用の最小値（aware）
DT_MIN = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def entry_datetime(entry):
    """記事の公開日時を UTC aware の datetime で返す（取れなければ None）。"""
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            # time.struct_time（UTC）→ aware datetime
            return datetime.datetime(*t[:6], tzinfo=datetime.timezone.utc)
    return None


def extract_views(entry):
    """YouTubeエントリから再生回数を取り出す（取れなければ None）。

    YouTubeのRSSには media:community/media:statistics に views が入っている。
    追加のAPIを呼ばずに済む。
    """
    st = entry.get("media_statistics")
    if isinstance(st, dict):
        try:
            return int(st.get("views"))
        except (TypeError, ValueError):
            return None
    return None


def extract_thumbnail(entry) -> str:
    """YouTubeエントリからサムネイル画像URLを取り出す（なければ空文字）。"""
    thumbs = entry.get("media_thumbnail")  # [{'url': ...}, ...]
    if thumbs and isinstance(thumbs, list):
        return thumbs[0].get("url", "")
    return ""


# ---- ノイズ対策（多層フィルタ）のための補助関数 ----

def clean_link(url: str) -> str:
    """Googleアラートの中継URL（google.com/url?...）を実URLに復元する。

    それ以外のURLはそのまま返す。リンクが綺麗になり、発信元ドメイン判定も可能になる。
    """
    if not url:
        return url
    p = urlparse(url)
    if "google.com" in p.netloc and p.path.startswith("/url"):
        qs = parse_qs(p.query)
        for key in ("url", "q"):  # 実URLは url= か q= に入っている
            if qs.get(key):
                url = qs[key][0]
                break
    return strip_page_number(url)


def strip_page_number(url: str) -> str:
    """記事の「9ページ目」等へのリンクを1ページ目に直す。

    分割記事の途中から始まると読みにくいうえ、同じ記事が別ページとして
    重複してしまうため、ページ指定を取り除いてから扱う。
    """
    if not url:
        return url
    # ?page=9 / &p=3 のような指定だけを消す（他の条件は壊さない）
    parts = urlparse(url)
    if parts.query:
        keep = [kv for kv in parts.query.split("&")
                if kv.split("=")[0].lower() not in ("page", "p", "pagenum", "page_num")]
        url = parts._replace(query="&".join(keep)).geturl()
    # /article/12345/3 のように末尾がページ番号のもの（2〜99）も落とす
    url = re.sub(r"/([2-9]|[1-9]\d)/?$", "/", url)
    return url


def is_blocked_domain(url: str) -> bool:
    """実URLのドメインが除外リストに該当するか。"""
    net = urlparse(url).netloc.lower()
    return any(b in net for b in BLOCK_DOMAINS)


# 個人が書いている場（報道機関ではない）と判断するドメイン
BLOG_DOMAINS = [
    "hatenablog", "hatenadiary", "note.com", "ameblo.jp", "livedoor.blog",
    "fc2.com", "blogspot", "wordpress.com", "qiita.com", "zenn.dev",
    "medium.com", "substack.com", "seesaa.net", "exblog.jp", "goo.ne.jp",
]


# 会社が運営しているブログ。個人の書き物と読み方が違うので分けて印を付ける。
# （並び順は変えない。技術テーマでは企業のテックブログも十分に役立つため）
CORP_BLOG_PATTERN = re.compile(
    r"株式会社|有限会社|Tech\s?Blog|テックブログ|開発者ブログ|Engineering|Engineer\s?Blog|"
    r"公式|Developers|Developer\s?Blog|Corp|Inc\.")


def looks_like_corp(via: str, title: str) -> bool:
    return bool(CORP_BLOG_PATTERN.search((via or "") + " " + (title or "")))


# Googleニュースが出す配信元の名前。中継URLしか無くても、これで書き手の場が分かる。
BLOG_SOURCE_NAMES = ["note", "zenn", "qiita", "はてなブログ", "はてなダイアリー",
                     "アメブロ", "medium", "ブクログ", "livedoor blog", "fc2"]


def looks_like_blog(link: str, via_host: str = "", via: str = "") -> bool:
    """リンク・発信元ドメイン・配信元名のどれかが、個人が書く場のものか。"""
    hay = urlparse(link or "").netloc.lower() + " " + (via_host or "").lower()
    if any(d in hay for d in BLOG_DOMAINS):
        return True
    name = (via or "").strip().lower()
    return any(name == w or name.startswith(w + " ") for w in BLOG_SOURCE_NAMES)


def is_personal_blog(feed, link: str, via_host: str = "", via: str = "") -> bool:
    """個人ブログ・note などの「素人記事」かどうか。

    はてブ検索から来たものと、ブログ系ドメインを個人発信とみなす。
    報道と区別して印を付けるためのもので、除外はしない。

    ※Googleニュース経由の記事はリンクが中継URLなので、リンクだけ見ても
      note やはてなブログだと分からない。発信元ドメイン（via_host）も見る。
    """
    if "b.hatena.ne.jp" in (feed.get("url") or ""):
        return True
    return looks_like_blog(link, via_host, via)


# 見出しの文字種を見分けるための判定
HANGUL_RE = re.compile(r"[가-힯ᄀ-ᇿ]")          # ハングル
JAPANESE_RE = re.compile(r"[぀-ヿ一-鿿]")        # ひらがな・カタカナ・漢字


def is_foreign_title(title: str) -> bool:
    """日本語で書かれていない見出しか。

    サイト指定検索は見出し一致を求めないぶん、同じ書き手が多言語で出している
    記事まで拾ってしまう（近藤紘一に韓国語版・英語版が混じっていた）。
    ハングルを含むもの、または冒頭に日本語が1文字も無いものを外す。
    """
    title = title or ""
    if HANGUL_RE.search(title):
        return True
    return not JAPANESE_RE.search(title[:30])


def is_blocked_source(via: str, title: str) -> bool:
    """配信元名や、転載サイト特有のタイトルの型で低品質な記事を弾く。

    Googleニュース経由の記事は実URLが分からないため、ドメインではなく
    配信元名（via）で判定する必要がある。
    """
    v = (via or "").lower()
    if any(w in v for w in BLOCK_SOURCES):
        return True
    if JUNK_TITLE_PATTERN.search(title or ""):
        return True
    return False


def passes_keywords(require_hay: str, text: str, require, exclude,
                    keep_if=None, also=None) -> bool:
    """必須語/NG語による判定。

    - require（必須語）は require_hay に対して判定。
      通常はタイトルのみ（本文まで見ると関連リンク等で拾いすぎる）。
      ブログ系ソースは require_in:"text" によりタイトル＋リード文が渡ってくる。
    - exclude（NG語）は タイトル＋リード文（text）で判定
    """
    if require and not any(r in require_hay for r in require):
        return False  # 必須語が無ければ捨てる
    # also（もう一つの必須語）：require とは「両方」必要。
    # 名前だけを条件にすると、その人の名前が出てくるだけの雑談記事が全部入る。
    # 「アーミル・カーン」かつ「映画・続編・出演…」のように、話題でもう一段絞る。
    if also:
        low = require_hay.lower()
        if not any(w.lower() in low for w in also):
            return False
    # NG語は大文字小文字を区別しない（英語の見出しに当てるため）
    low_text = text.lower()
    if exclude and any(ng.lower() in low_text for ng in exclude):
        # keep_if（救済語）があれば残す。
        # 「事故」「火災」は普段は要らないが、"連続""爆発" のような重大な報せは読みたい。
        if not (keep_if and any(k.lower() in low_text for k in keep_if)):
            return False  # NG語が含まれていれば捨てる
    return True


def normalize_title(title: str) -> str:
    """重複判定用にタイトルを正規化する。

    1) 末尾の「 - サイト名」「｜サイト名」を落とす（同一記事が別媒体で出る対策）
    2) 空白・記号を除去し、英字は小文字化（\\W は Unicode では日本語を残す）
    """
    base = re.sub(r"\s*[|｜\-–—]\s*[^|｜\-–—]*$", "", title)  # 末尾の媒体名を除去
    base = base or title
    # 全角と半角を揃える（「２０２６年」と「2026年」を同じ記事とみなすため）
    base = unicodedata.normalize("NFKC", base)
    return re.sub(r"[\s\W_]+", "", base, flags=re.UNICODE).lower()


# 重複とみなす「先頭一致」の最小文字数。これ以上共通なら同一記事とみなす。
DUP_PREFIX_MIN = 14


# 見出しの似ている度合いがこの値以上なら同一記事とみなす
# （実データで検証：0.75 で言い換え記事だけを拾い、別ニュースの誤マージは0件）
DUP_SIMILARITY = 0.75


# 同じ出来事を各社が書くと、見出しの言い回しが大きく違って文字の並びでは一致しない
# （実測：井上陽水＆安全地帯の4K放送が11媒体で重複していた）。
# そこで固有名詞の重なりでも見る。ただし「井上陽水」のようにそのテーマで
# 毎回出る語は目印にならないので、よく出る語は除いてから比べる。
WORD_RE = re.compile(r"[一-龠]{2,}|[ァ-ヶー]{2,}|[A-Za-z]{3,}|[0-9]{2,}")
SAME_NEWS_COMMON = 0.25    # テーマの見出しのこの割合を超えて出る語は目印にしない
SAME_NEWS_MIN_WORDS = 3    # 残った語がこれ未満なら判定しない（短い見出しの誤判定を防ぐ）
SAME_NEWS_OVERLAP = 0.45   # 残った語の重なりがこれ以上なら同じ出来事とみなす
# 割合だけでは取りこぼす。実測：同じ「メシドラ」の放送を4媒体が書いたとき、
# 共通語は4つ（メシドラ・三浦友和・松村北斗・茨城県牛久市）もあったのに、
# 媒体ごとの味つけ（SixTONES／忌野清志郎／兼近大樹）で割合が0.29まで下がっていた。
# そこで「珍しい語がいくつ共通か」も見る。ただし日が離れた記事は別物として扱う
# （同じ人物の記事は、年が違っても語が重なるため）。
SAME_NEWS_MIN_SHARED = 3   # 珍しい語がこれだけ共通なら同じ出来事とみなす
SAME_NEWS_DAYS = 7         # ただし配信日がこれ以内のものに限る
# 報道は同じ出来事を各社が書くので、もう少し緩くまとめてよい。
# 逆に個人ブログは「同じ話題で別の論考」を書くのが普通で、まとめると読み物が消える
#（実測：「GPT-6 Astraの所感」と「GPT-6 Astra × Claude Code の検証」は別物）。
NEWS_MIN_SHARED = 2        # 報道どうし：珍しい語がこれだけ共通で
NEWS_SIMILARITY = 0.35     #             見出しの重なりがこれ以上、かつ
NEWS_DAYS = 3              #             配信がこれ以内なら同じ出来事
BLOG_MIN_SHARED = 3        # ブログが混じるとき：語はこれだけ、
BLOG_SIMILARITY = 0.50     #                     重なりはこれ以上を求める


def title_words(title: str):
    return set(WORD_RE.findall(unicodedata.normalize("NFKC", title or "")))


def common_words(items):
    """そのテーマの見出しによく出る語（目印にならない語）を集める。"""
    df = collections.Counter()
    for a in items:
        df.update(title_words(a.get("title")))
    n = len(items) or 1
    return {w for w, c in df.items() if c / n > SAME_NEWS_COMMON}


def title_bigrams(norm: str):
    """正規化済みの見出しを2文字ずつに刻んだ集合にする（類似度の計算用）。"""
    return set(norm[i:i + 2] for i in range(len(norm) - 1))


def similarity(a_grams, b_grams) -> float:
    """2つの見出しの重なり具合（0〜1）。共通部分 ÷ 全体で求める。"""
    if not a_grams or not b_grams:
        return 0.0
    return len(a_grams & b_grams) / len(a_grams | b_grams)


def is_duplicate_title(norm: str, seen_titles) -> bool:
    """既出タイトルとの重複判定。

    完全一致に加え、**一方が他方の先頭部分**なら同一記事とみなす
    （例：「…沢木耕太郎著」と「…沢木耕太郎著（写真・画像 1/1）」＝配信社違いの同じ書評）。
    短いタイトルの誤マージを避けるため、共通部分が DUP_PREFIX_MIN 文字以上のときだけ適用。
    """
    if not norm:
        return False
    grams = title_bigrams(norm)
    for s in seen_titles:
        if norm == s:
            return True
        # 一方が他方の先頭部分（末尾に装飾が付いただけの同一記事）
        if min(len(norm), len(s)) >= DUP_PREFIX_MIN and (norm.startswith(s) or s.startswith(norm)):
            return True
        # 言い換えられた見出しでも、重なり具合が高ければ同一記事とみなす
        if len(norm) >= DUP_PREFIX_MIN and len(s) >= DUP_PREFIX_MIN:
            if similarity(grams, title_bigrams(s)) >= DUP_SIMILARITY:
                return True
    return False


# ----------------------------------------------------------------------------
# 天気と株価
#   どちらも「取れなければ黙って消える」。ニュースの取得を止めない。
# ----------------------------------------------------------------------------

JMA_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast/{area}.json"
# 11年分の日足と配当・分割を1回で取る。前日比・1年の高値と安値・過去1年の配当も、この中から切り出す
# （3年・5年・10年の位置を画面で切り替えて見るため。CODE_TASK_05 ③。問い合わせは1銘柄1回のまま。
#   月足でも高値・安値は同じだったが、前日比に日足が要る）。
# 10年ではなく11年なのは、10年分の配当利回り（CODE_TASK_05 ⑥）の最初の月にも、その前の1年の配当が要るため
# （1銘柄 0.5秒ほど＝10/14 実測。10年のときより量が1割ほど増える）。
# 分割（splits）は、分割の日の配当が分割前の額のまま記録されたときに直すのに使う（dividend_events）
STOCK_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{code}"
             "?period1={p1}&period2={p2}&interval=1d&events=div,splits")
STOCK_FETCH_DAYS = int(11 * 365.25) + 20   # 11年と少し（11年前の同じ月の配当まで入るように）
# 11年分が取れなかったときの取り直し（v1.35.0 までの1年分の取り方。株価ごと消えないように）
STOCK_URL_1Y = "https://query1.finance.yahoo.com/v8/finance/chart/{code}?range=1y&interval=1d&events=div,splits"
STOCK_SPANS = (3, 5, 10)   # 1年のほかに、画面で切り替えて見られる期間（年）
YIELD_YEARS = 10           # 配当利回りの幅と1年ごとの配当を見る期間（年。CODE_TASK_05 ⑥）
SPLIT_DIV_DAYS = 7         # 分割の日と、その前の何日までの配当を「分割前の額のまま」か点検するか


def get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def weather_icon(text: str) -> str:
    """天気の文章から絵文字を選ぶ。

    気象庁は時間帯別の天気を出していないので、アイコンは1日単位。
    文の最初に出てくる天気（その日の主な天気）で選ぶ（v1.53.0、CODE_TASK_16 ⑥）。
    v1.52.0 までは「雨」が1字でもあれば☔にしていて、「くもり時々晴れ所により夜遅く雨」
    （降水確率20%）でも☔と「傘はいらない」が並んでいた。「所により」より後ろは
    狭い範囲の話なので見ない。雨の心配は、降水確率から決める傘の札が受け持つ。
    """
    t = (text or "").split("所により")[0]
    icons = [("雪", "❄️"), ("雷", "⛈"), ("雨", "☔"), ("くもり", "☁️"), ("曇", "☁️"), ("晴", "☀️")]
    found = [(t.find(w), icon) for w, icon in icons if w in t]
    if not found:
        return "🌤"
    return min(found)[1]   # いちばん前に出てくる天気


def fetch_weather(cfg):
    """気象庁の公開データから、今日と明日の天気を取る。

    公式が出しているJSONで、APIキーも登録も要らない（継続コストゼロの条件を満たす）。
    形が変わることもあるので、取れたところだけ返して残りは空にする。
    """
    if not cfg or not cfg.get("area"):
        return None
    try:
        data = get_json(JMA_URL.format(area=cfg["area"]))
    except Exception as e:
        print(f"天気: 取得できず（{type(e).__name__}）")
        return None

    out = {"place": cfg.get("point") or "", "days": []}
    try:
        series = data[0]["timeSeries"]
        # 天気の文章（今日・明日・明後日）
        wx = next(t for t in series if "weathers" in t["areas"][0])
        w_times = wx["timeDefines"]
        w_texts = wx["areas"][0]["weathers"]
        out["office"] = data[0].get("publishingOffice", "")
        w_codes = wx["areas"][0].get("weatherCodes") or []
        # 降水確率は6時間ごと（00-06 / 06-12 / 12-18 / 18-24）。
        # 時間帯別の天気は公開されていないので、通勤・退勤の目安はこれで補う。
        pops = {}
        for t in series:
            if "pops" not in t["areas"][0]:
                continue
            for when, val in zip(t["timeDefines"], t["areas"][0]["pops"]):
                pops.setdefault(when[:10], {})[when[11:13]] = val
        # 気温。地点名（水戸など）が一致するものを選ぶ
        temps_by_time = {}
        for t in series:
            if "temps" not in t["areas"][0]:
                continue
            area = next((a for a in t["areas"]
                         if a["area"]["name"] == out["place"]), t["areas"][0])
            for when, val in zip(t["timeDefines"], area["temps"]):
                temps_by_time.setdefault(when[:10], []).append(val)
        for when, text in list(zip(w_times, w_texts))[:2]:
            day = when[:10]
            vals = [int(v) for v in temps_by_time.get(day, []) if str(v).lstrip("-").isdigit()]
            # 気象庁の文章は区切りに空白が入る（「くもり　時々　雨　所により…」）。
            # 詰めて1行にし、一目で分かる前半だけ short に持たせる。
            full = re.sub(r"[\s　]+", "", text)
            short = re.split(r"所により|ところにより", full)[0] or full
            hi = max(vals) if vals else None
            lo = min(vals) if vals else None
            out["days"].append({
                "date": day,
                "text": full,
                "short": short[:14],
                "icon": weather_icon(full),
                "max": hi,
                "min": lo if (lo is not None and hi is not None and lo != hi) else None,
                "pops": pops.get(day, {}),   # {"06": "60", "12": "70", ...}
            })
    except Exception as e:
        print(f"天気: 形が読めず（{type(e).__name__}）")
        return out if out["days"] else None
    # 平年の気温（2つ目＝週間予報にある。地点名が一致するもの）。画面で「平年より ○℃ 高い」に使う（CODE_TASK_14 ③）。
    # 取れなければ持たせないだけ（2026-11-02 に水戸の分があるのを確かめた）
    try:
        avg = data[1]["tempAverage"]["areas"]
        a = next((x for x in avg if x["area"]["name"] == out["place"]), avg[0])
        out["normal"] = {"max": float(a["max"]), "min": float(a["min"])}
    except Exception:
        pass
    print(f"天気: {out['place']} {len(out['days'])}日分")
    return out


HATENA_COUNT_URL = "https://bookmark.hatenaapis.com/count/entries"
HATENA_BATCH = 50


def fetch_bookmarks(links):
    """はてなブックマークの件数をまとめて取る（登録もキーも不要の公開API）。

    個人ブログの質を機械で見分ける手がかりがこれしか無かった。
    ただし使えるのは直リンクの記事だけ。Googleニュース経由の記事は
    中継URLしか分からないので引けない（全体の約9割がこちら）。
    """
    out = {}
    for i in range(0, len(links), HATENA_BATCH):
        chunk = links[i:i + HATENA_BATCH]
        q = "&".join("url=" + quote(u, safe="") for u in chunk)
        try:
            out.update(get_json(HATENA_COUNT_URL + "?" + q, timeout=15))
        except Exception as e:
            print(f"はてブ件数: 取得できず（{type(e).__name__}）")
            break
    return out


def prev_close(result):
    """最新の値の「前の取引日」の終値を返す（無ければ None）。

    以前は chartPreviousClose を使っていたが、これは「取ってきた期間の直前」の終値で、
    5日分を取ると約5営業日前との差になっていた（10/7 実測：本当の前日比 +49 が +17 と出ていた）。
    そこで日足を並べ、最新の値の日付より前の、いちばん新しい終値を使う。
    """
    m = result["meta"]
    off = int(m.get("gmtoffset") or 0)          # 取引所の時差（東証は +9時間）
    last_t = m.get("regularMarketTime")
    stamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    if not last_t or not stamps:
        return None
    last_day = (int(last_t) + off) // 86400
    prev = None
    for t, c in zip(stamps, closes):
        if c is not None and (int(t) + off) // 86400 < last_day:
            prev = c
    return prev


def local_day(t, off: int) -> datetime.date:
    """時刻（秒）に取引所の時差を足した日付（東証なら日本の日付）。"""
    return datetime.datetime.fromtimestamp(int(t) + off, datetime.timezone.utc).date()


def span_since(result, years: int):
    """最新の日足の日付から years 年前の同じ日付。この日以降を「years 年分」として数える。

    Yahoo の range=1y も同じ数え方（10/13 実測：最後が 2026-10-09 なら最初は 2025-10-09。
    range=10y も最初は 2016-10-09 以降の最初の取引日）。そろえておくと、10年分から切り出した
    1年分の高値・安値・配当が、以前の1年分の取り方と同じになる。
    """
    stamps = result.get("timestamp") or []
    if not stamps:
        return None
    last = local_day(stamps[-1], int(result["meta"].get("gmtoffset") or 0))
    try:
        return last.replace(year=last.year - years)
    except ValueError:            # 2/29 の n 年前が無いとき
        return last.replace(year=last.year - years, day=28)


def span_range(result, since):
    """since の日付以降の日足から、高値・安値・それぞれの日付・日足の本数・最初の日付を返す。取れなければ None。

    高値・安値はその日の値幅（high・low）から取る。欠けていれば終値で代える（v1.35.0 までの year_range と同じ）。
    上場して間もない銘柄は本数が少なくなるので、画面で「○か月分」「○年分」と添えるのに使う。
    """
    off = int(result["meta"].get("gmtoffset") or 0)
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    days = [local_day(t, off) for t in stamps]
    keep = [i for i, d in enumerate(days) if since is None or d >= since]

    def col(key):   # (値, 日付) の並び。値の欠けた日は除く
        vals = q.get(key) or []
        return [(vals[i], days[i]) for i in keep if i < len(vals) and vals[i] is not None]

    closes = col("close")
    highs = col("high") or closes
    lows = col("low") or closes
    if not highs or not lows:
        return None
    hi = max(highs, key=lambda x: x[0])
    lo = min(lows, key=lambda x: x[0])
    return {"hi": hi[0], "hi_day": hi[1], "lo": lo[0], "lo_day": lo[1],
            "days": len(closes), "first": days[keep[0]]}


def dividend_events(result, fixes=None):
    """1株配当を1回ずつ [日付, 額, 記録の額] で古い順に返す。日付は Yahoo の記録の日＝権利落ち日。
    記録の額は、直したときだけ入る（直していなければ None）。

    fixes は feeds.json の銘柄の行の div_fix＝{"権利落ち日": [Yahoo の額, 正しい額]}。
    Yahoo の過去の配当には、権利落ち日の時点の「予想の額」のまま、会社があとで額を変えても直っていないものがある
    （10/14 に IR BANK と突き合わせ：2020〜2021年を中心に約10件。タマホーム 2021年5月期 60円→実際は100円など）。
    Yahoo の額が今も表と同じときだけ直す（Yahoo が自分で直したときや、あとの分割で額が変わったときに、
    古い表のまま誤った数字を出さないため。合わなければ直さずに知らせる）。点検の道具は tools/check_dividends.py。

    Yahoo は昔の配当を株式分割のぶん今の物差しに割り戻して返すが、分割の日（権利落ち日が同じ日）の配当だけ
    分割前の額のまま残ることがある（2026-09-29 の三井住友FG：1→2分割と同じ日の中間配当が 90円。
    IR BANK の予想は「中間 90円」で分割前の株数の額＝分割後の物差しでは45円）。
    そこで分割の日とその前1週間の配当を、分割の比で割ったほうが前の回の配当に近ければ直す。
    （10/14 の試算：29銘柄・分割13回のうち、直ったのは三井住友FG の1件だけ。同じ日に配当がある
      富士フイルム・住友林業・花王などは、割ると前の回から遠くなるので直さない）
    """
    off = int(result["meta"].get("gmtoffset") or 0)
    ev = result.get("events") or {}
    divs = sorted([local_day(d.get("date") or key, off), d.get("amount"), None]
                  for key, d in (ev.get("dividends") or {}).items()
                  if isinstance(d.get("amount"), (int, float)))
    symbol = result["meta"].get("symbol")
    for day_s, pair in (fixes or {}).items():
        hit = [d for d in divs if d[0].isoformat() == day_s]
        if hit and len(pair) == 2 and abs(hit[0][1] - pair[0]) < 0.01:
            hit[0][1], hit[0][2] = pair[1], hit[0][1]
        else:
            print(f"配当 {symbol}: 直す表の {day_s}（{pair}）が Yahoo の記録と合わない"
                  f"（Yahoo は {hit[0][1] if hit else 'その日の記録なし'}）。直さずに使う")
    for key, sp in (ev.get("splits") or {}).items():
        num, den = sp.get("numerator"), sp.get("denominator")
        if not num or not den or num <= den:     # 併合（株が減る）は見ない
            continue
        ratio = num / den
        split_day = local_day(sp.get("date") or key, off)
        for i, (day, amt, orig) in enumerate(divs):
            if i == 0 or orig is not None or not 0 <= (split_day - day).days <= SPLIT_DIV_DAYS:
                continue
            prev = divs[i - 1][1]
            if amt > 0 and prev > 0 and abs(math.log(amt / ratio / prev)) < abs(math.log(amt / prev)):
                print(f"配当 {result['meta'].get('symbol')}: {day} の {amt} を分割（{num}:{den}）のぶん直して {amt / ratio:g}")
                divs[i] = [day, amt / ratio, amt]
    return divs


def span_dividend_list(events, since):
    """since の日付以降の1株配当を1回ずつ [日付, 額, 記録の額] で古い順に返す（dividend_events の結果を絞る）。"""
    return [d for d in events if since is None or d[0] >= since]


def span_dividend(events, since):
    """since の日付以降に支払われた1株配当の合計。記録が無ければ None（無配か、取れなかったか区別できないため）。"""
    amounts = [d[1] for d in span_dividend_list(events, since)]
    return round(sum(amounts), 2) if amounts else None


def month_no(day):
    """月の通し番号（年×12＋月）。12か月さかのぼる計算を引き算でするため。"""
    return day.year * 12 + day.month - 1


def month_label(no):
    return f"{no // 12}-{no % 12 + 1:02d}"


def yield_history(result, events, years=YIELD_YEARS):
    """過去 years 年の配当利回りの幅と、1年ごとの配当の合計を返す（CODE_TASK_05 ⑥）。

    高配当株の買い時は、株価そのものより「いまの利回りが過去と比べて高いか」で見るほうが目的に合う
    （配当を増やしてきた銘柄は、株価が10年の高値でも配当に比べて割安なことがある）。
    ・利回り＝毎月の最後の終値と、その月までの12か月（配当の権利落ちの月で数える）の1株配当の合計。
      日付で365日を数えると、権利落ち日が年で数日ずれたときに1回分多く・少なく数えて跳ねるので、月で数える。
      配当の記録が無い月（無配か取れなかったか）は除き、その月数を zero に入れる。
    ・1年ごとの配当＝今の月で区切った12か月ずつの合計を years+1 個（いちばん新しいのが過去1年。
      前の年と比べて years 回）。会社の決算の年とはずれる（画面で断る）。
    ・最高の利回りの月の1年の配当が、その前後の1年（どちらも配当あり）より3割以上多ければ hi_bump（特別配当・記念配当かもしれない）。
    """
    off = int(result["meta"].get("gmtoffset") or 0)
    stamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    if not stamps:
        return {}
    last = local_day(stamps[-1], off)
    since = span_since(result, years)
    paid = collections.Counter()
    for day, amt, _ in events:
        paid[month_no(day)] += amt

    def year_sum(no):   # その月までの12か月の配当
        return sum(paid.get(no - j, 0) for j in range(12))

    month_close = {}    # 月ごとの最後の終値（日足は古い順なので、上書きすれば最後の日が残る）
    first = None
    for t, c in zip(stamps, closes):
        day = local_day(t, off)
        if c is not None and c > 0 and day >= since:
            month_close[month_no(day)] = c
            first = first or day
    out = {}
    yields = [(no, year_sum(no) / c * 100) for no, c in sorted(month_close.items()) if year_sum(no) > 0]
    if yields:
        lo = min(yields, key=lambda x: x[1])
        hi = max(yields, key=lambda x: x[1])
        dy = {"lo": round(lo[1], 2), "lo_at": month_label(lo[0]),
              "hi": round(hi[1], 2), "hi_at": month_label(hi[0]),
              "yrs": round((last - first).days / 365.25, 1)}
        if len(yields) < len(month_close):
            dy["zero"] = len(month_close) - len(yields)
        # 前後の1年がそろっていて、どちらも配当があるときだけ見る（0 からの再開や無配の前を、特別配当らしいとは言わない）
        if hi[0] + 12 <= month_no(last):
            around = [year_sum(hi[0] - 12), year_sum(hi[0] + 12)]
            if min(around) > 0 and year_sum(hi[0]) > 1.3 * max(around):
                dy["hi_bump"] = True
        out["dy"] = dy
    end = month_no(last)
    if paid:
        out["dyears"] = [[month_label(end - 12 * y), round(year_sum(end - 12 * y), 2)]
                         for y in range(years, -1, -1)]
    # この期間の計算に使った配当のうち、Yahoo の記録を直した回の数（画面で「○回分を直した」と断るため）
    fixed = [d for d in events if d[2] is not None and month_no(d[0]) > end - 12 * (years + 1)]
    if fixed:
        out["dfix"] = len(fixed)
    return out


def get_chart(code):
    """11年分の日足を取る。取れなければ1年分で取り直す。(result, 長い期間が取れたか) を返す。"""
    try:
        p2 = int(time.time())
        data = get_json(STOCK_URL.format(code=quote(code), p1=p2 - STOCK_FETCH_DAYS * 86400, p2=p2), timeout=20)
        return data["chart"]["result"][0], True
    except Exception as e:
        print(f"株価 {code}: 11年分が取れず（{type(e).__name__}）、1年分で取り直し")
        data = get_json(STOCK_URL_1Y.format(code=quote(code)))
        return data["chart"]["result"][0], False


def fetch_stocks(items):
    """ウォッチ銘柄の値段・前日比・過去1年の1株配当と、1・3・5・10年の高値・安値を取る。

    ※取得先は公式に開放されたものではない。使えなくなったら黙って消える作りにする
      （1つ落ちても全体を止めない、という既存の方針と同じ）。
    ※配当だけ取れないときは、値段は出して配当を空にする（利回りの欄が空くだけ）。
    ※昔の株価は、株式分割のぶんを今の物差しに割り戻した値で届く（10/12 に分割13銘柄で確認）。
    """
    if not items:
        return []
    out = []
    for it in items:
        code = it.get("code")
        if not code:
            continue
        try:
            result, long = get_chart(code)
            m = result["meta"]
            price = m.get("regularMarketPrice")
            prev = prev_close(result)
            if price is None or prev in (None, 0):
                continue
            row = {
                "name": it.get("name") or m.get("shortName") or code,
                "code": code,
                "price": price,
                "diff": round(price - prev, 2),
                "pct": round((price - prev) / prev * 100, 2),
                "currency": m.get("currency", ""),
            }
            since1 = span_since(result, 1)
            # 誤りを直したあとの配当（直す表 div_fix と分割の日の直し。1銘柄につき1回だけ作る）
            events = dividend_events(result, it.get("div_fix"))
            div = span_dividend(events, since1)
            if div is not None:
                row["div"] = div
                # 合計の内訳（1回ずつの権利落ち日と額）。銘柄を押して開く詳細に出す（CODE_TASK_05 ④）。
                # 特別配当などを自分で見分けられるように。分割の日の額を直した回は、3つ目に記録の額を入れる
                row["divs"] = [[day.isoformat(), round(amt, 2)] + ([round(orig, 2)] if orig is not None else [])
                               for day, amt, orig in span_dividend_list(events, since1)]
            stamps = result.get("timestamp") or []
            last = local_day(stamps[-1], int(m.get("gmtoffset") or 0)) if stamps else None
            # 値段の日付（最後の取引日）。天気の下の株価のカードに「10/31 終値」と出す（CODE_TASK_14 ①）
            if last:
                row["at"] = last.isoformat()
            # 1年の高値・安値（買い増しの目安に、いまがその間のどのあたりかを画面で示す。CODE_TASK_04 ②）。
            # 今の値が日足の範囲の外にあれば（取引中の値など）、範囲を広げて合わせる
            r1 = span_range(result, since1)
            if r1:
                row["hi"] = round(max(r1["hi"], price), 2)
                row["lo"] = round(min(r1["lo"], price), 2)
                row["days"] = r1["days"]
                # 付けた年月（詳細に出す。CODE_TASK_05 ④。3・5・10年と同じ決め方）
                if last:
                    row["hi_at"] = (r1["hi_day"] if price <= r1["hi"] else last).strftime("%Y-%m")
                    row["lo_at"] = (r1["lo_day"] if price >= r1["lo"] else last).strftime("%Y-%m")
            # 3・5・10年の高値・安値（CODE_TASK_05 ③。1年は短すぎて買い時の目安にならないため）。
            # 画面の期間の切り替えで使う。10年分の値動きそのものは出さない（判断に要る数字だけ）
            if long:
                span = {}
                for y in STOCK_SPANS:
                    r = span_range(result, span_since(result, y))
                    if not r or not last:
                        continue
                    span[str(y)] = {
                        "hi": round(max(r["hi"], price), 2),
                        "lo": round(min(r["lo"], price), 2),
                        # 高値・安値を付けた年月（10年の安値はコロナの暴落＝2020年3月の銘柄が多い。
                        # 今の値で範囲を広げたときは、今月）
                        "hi_at": (r["hi_day"] if price <= r["hi"] else last).strftime("%Y-%m"),
                        "lo_at": (r["lo_day"] if price >= r["lo"] else last).strftime("%Y-%m"),
                        # 実際に何年分あるか（上場して間もない銘柄は期間より短い。画面で「○年分」と添える）
                        "yrs": round((last - r["first"]).days / 365.25, 1),
                    }
                if span:
                    row["span"] = span
                # 10年の配当利回りの幅と、1年ごとの配当（CODE_TASK_05 ⑥。銘柄を押して開く詳細に出す）
                row.update(yield_history(result, events))
            out.append(row)
        except Exception as e:
            print(f"株価 {code}: 取得できず（{type(e).__name__}）")
        time.sleep(0.2)   # 銘柄が増えたので、続けざまに聞かない（止められないための間）
    if out:
        print(f"株価: {len(out)}/{len(items)}銘柄を取得（配当あり {sum(1 for r in out if 'div' in r)}銘柄・"
              f"10年分まで {sum(1 for r in out if 'span' in r)}銘柄・"
              f"10年の利回りあり {sum(1 for r in out if 'dy' in r)}銘柄）")
    return out


# ----------------------------------------------------------------------------
# 取得
# ----------------------------------------------------------------------------

def fetch_feed(feed):
    """1フィードを取得して記事リストと取得結果(status)を返す。

    例外が起きても呼び出し側を止めないよう、ここで全部受け止める。
    返り値: (articles: list[dict], status: str)
    各 article は内部用に "dt"（datetime）を持つ。JSON化は呼び出し側で行う。
    """
    name, url = feed["name"], feed["url"]
    kind = feed.get("type", "article")  # "article"（既定）or "video"
    # テーマ展開時に問題があったフィード（未知のソース名など）
    if feed.get("skip_reason"):
        return [], f"SKIP（{feed['skip_reason']}）"
    # 環境変数（.env / Secrets）未設定でURLが空のときは取得せずスキップ
    if not url:
        return [], "SKIP（URL未設定）"
    try:
        parsed = feedparser.parse(url, agent=USER_AGENT)
    except Exception as e:  # ネットワーク/パース以前の予期せぬ失敗
        return [], f"ERROR ({type(e).__name__}: {e})"

    # feedparser はネットワーク例外を bozo_exception に格納することがある
    if parsed.get("bozo") and not parsed.get("entries"):
        err = parsed.get("bozo_exception", "不明なエラー")
        return [], f"ERROR ({err})"

    entries = parsed.get("entries", [])
    if not entries:
        return [], "0件（取得できず or 配信なし）"

    # フィルタ設定
    #   alert   : 強フィルタ（ドメイン除外＋NGワード）… Googleアラート・はてブ等
    #   ng_only : NGワードだけ適用 … Googleニュース検索（関連度は検索側が担保済み）
    #   require : テーマに指定されていれば、ソース種別によらず常に適用する
    #             （Googleニュース検索も無関係な関連記事を混ぜてくることがあるため）
    is_alert = feed.get("alert", False)
    is_gnews = feed.get("gnews", False)
    require = feed.get("require")
    use_ng = is_alert or feed.get("ng_only", False)
    # テーマ自体が「Amazon」「セール」のようにNGワードと重なるときは、
    # 全体のNGワードを外し、そのテーマ固有の除外語だけを使う。
    # テーマに書いた exclude は、ソースの種類によらず必ず効かせる。
    # （以前はNGワードを使うフィードでしか見ておらず、RSSで読む新聞社の
    #   フィードに除外語を書いても、まったく効いていなかった）
    own_exclude = feed.get("exclude") or []
    if feed.get("no_ng"):
        exclude = own_exclude or None
    else:
        exclude = ((NG_WORDS if use_ng else []) + own_exclude) or None
    # require の判定対象："title"（既定）/ "text"（タイトル＋リード文。ブログ向け）
    require_in = feed.get("require_in", "title")
    # ショート動画を除くか。既定で除外する（本編と内容が重なりやすく、一覧も長くなるため）。
    # 特定チャンネルだけ残したい場合は feeds.json で "skip_shorts": false と書く。
    skip_shorts = feed.get("skip_shorts", True)
    # 記事の重み付け（消さずに並び順だけ変える）
    #   prefer … 読みたい種類の記事（例: 出演・インタビュー）→ 前へ
    #   demote … 話題性の低い記事（例: BGMに使われただけ）→ 後ろへ
    prefer = feed.get("prefer") or []
    demote = DEMOTE_WORDS + (feed.get("demote") or [])
    min_views = feed.get("min_views")
    views_exempt = feed.get("views_exempt") or []
    # サイト指定検索での「別テーマの紛れ込み」を防ぐための材料
    # 実際に使うのはサイト指定検索のときだけ。
    # 通常の検索は見出し一致（require）で守られているため、ここまで絞ると取りこぼす。
    other_topics = (feed.get("other_topics") or []) if feed.get("site_search") else []
    keep_if = feed.get("keep_if") or []          # NG語に当たっても残す救済語
    via_extra = feed.get("via_exclude") or []    # このテーマだけの発信元除外
    foreign_ok = bool(feed.get("foreign_ok") or feed.get("english"))
    sale_check = bool(feed.get("sale_check"))   # 終わったセールを落とすか
    also = feed.get("require_also") or None      # 話題でもう一段絞る語
    # NG語をどこで判定するか。既定はタイトル＋リード文だが、リード文には
    # サイト共通の宣伝文（「GLOBIS 学び放題」等）が入ることがあり、
    # それだけでそのサイトの記事が全滅する。"title" なら見出しだけで判定する。
    ng_in_title = (feed.get("exclude_in") == "title")
    my_topic = feed.get("group") or name
    # 日本語のテーマかどうか。英語圏のソース（海外報道）には効かせない。
    japanese_topic = bool(feed.get("site_search")) and bool(JAPANESE_RE.search(my_topic))
    # 鮮度上限はフィード個別に上書き可（ブログ層は古い深掘り記事にも価値があるため）
    max_age = feed.get("max_age_days", MAX_AGE_DAYS)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=max_age)

    articles = []
    for e in entries:
        dt = entry_datetime(e)
        link = clean_link(e.get("link", ""))  # 中継URLを実URLへ（全フィード共通・無害）
        title = strip_html(e.get("title", "(無題)"))
        summary_raw = strip_html(e.get("summary", ""))

        # Googleニュース：真の配信元（朝日新聞等）を via に取り、タイトル末尾の「 - 配信元」を除去
        via = ""
        via_host = ""
        if is_gnews:
            src = e.get("source") or {}
            if hasattr(src, "get"):
                via = src.get("title") or ""
                # source の href は発信元サイト（例: https://mainichi.jp）。
                # 中継URLからは分からない「本当の媒体」を知る唯一の手がかり。
                via_host = urlparse(src.get("href") or "").netloc.lower()
            if via and title.endswith(" - " + via):
                title = title[: -(len(via) + 3)].rstrip()
        elif feed.get("via"):
            # 公式の配信（茨城新聞・BBC など）は記事に媒体名が付いてこない。
            # feeds.json の via に書いた名前を使う（無いとカードに発信元が出ない）
            via = feed["via"]

        # --- 多層フィルタ ---
        if is_alert and link and is_blocked_domain(link):
            continue  # 通販・SNS等の発信元を除外
        if is_blocked_source(via, title):
            continue  # 低品質な転載サイト・スパム的なタイトルを除外
        if skip_shorts and "/shorts/" in link:
            continue  # ショート版は本編と内容が重なるので落とす
        if other_topics and my_topic not in title and any(n in title for n in other_topics):
            continue  # 別テーマの記事の紛れ込み（サイト指定検索のみ）
        if japanese_topic and is_foreign_title(title):
            continue  # 日本語のテーマに混じった外国語の記事（サイト指定検索のみ）
        if not foreign_ok and FOREIGN_SCRIPT_RE.search(title):
            continue  # 読めない言語（韓国語・ロシア語など）の記事
        if is_pr_source(via, via_host, via_extra, link, bool(feed.get("allow_pr"))):
            continue  # プレスリリース配信・宣伝記事
        if sale_check and dt and sale_expired(title, dt.isoformat()):
            continue  # 終わったセールの告知
        text = title + " " + summary_raw
        ng_hay = title if ng_in_title else text
        require_hay = text if require_in == "text" else title
        if not passes_keywords(require_hay, ng_hay, require, exclude, keep_if, also):
            continue  # 必須語なし or NG語ありを除外
        if dt and dt < cutoff:
            continue  # 古すぎる記事を除外（日時不明は残す）

        # 動画の説明文には「フリーBGM DOVA-SYNDROME」のような決まり文句が入り、
        # 後回しの語「BGM」に当たって新しい動画ほど後ろに回っていた（リュウジで8本）。
        # 動画は見出しだけで判断する。
        rank = compute_rank(title if kind == "video" else text, prefer, demote)

        # 再生回数の下限。伸びなかった動画を並べても仕方がないため。
        # ただし指定した名前（出演者など）が見出しにあれば、回数によらず残す。
        if min_views and kind == "video":
            v = extract_views(e)
            if v is not None and v < min_views and not any(w in title for w in views_exempt):
                continue

        # 動画はリード文を出さない（見出し＋サムネイル＋リンクで見せる）
        summary = "" if kind == "video" else truncate(summary_raw, SUMMARY_MAX_LEN)
        articles.append({
            "title": title,
            "link": link,
            "summary": summary,
            "thumb": extract_thumbnail(e) if kind == "video" else "",
            "views": extract_views(e) if kind == "video" else None,
            "blog": is_personal_blog(feed, link, via_host, via),
            "rank": rank,   # 並び順の重み（-1 優先 / 0 普通 / 1 後回し）
            "kind": kind,
            "via": via,
            "via_host": via_host,  # 発信元サイトのドメイン（Googleニュース経由のみ）
            "paywall": classify_paywall(via, link, via_host),  # paid / member / partial / ""
            "dt": dt,
            "group": feed.get("group") or name,  # 表示上のテーマ見出し
        })

    # 新しい順に並べ、上位だけ残す（日時不明は末尾へ）
    articles.sort(key=lambda a: a["dt"] or DT_MIN, reverse=True)
    articles = articles[:MAX_ITEMS_PER_FEED]
    if not articles:
        # 取得はできたがフィルタで全部落ちた場合
        return [], "0件（フィルタ後）"
    return articles, f"OK {len(articles)}件"


def to_json_item(a):
    """内部の記事dictを data.json 用に整える（datetime→ISO文字列）。"""
    out = {
        "title": a["title"],
        "link": a["link"],
        "summary": a["summary"],
        "thumb": a["thumb"],
        "views": a.get("views"),   # 動画の再生回数（記事は None）
        "blog": a.get("blog", False),  # 個人ブログ・note等（報道と区別する印）
        "rank": a.get("rank", 0),  # 並び順の重み（-1 優先 / 0 普通 / 1 後回し）
        "hb": a.get("hb"),                   # はてなブックマーク件数（直リンクのみ）
        "quiet": a.get("quiet", False),      # 1日の上限を超えた分（新着として数えない）
        "seed": a.get("seed", False),        # テーマを足した日に入った過去の分（新着に数えない）
        "related": a.get("related", False),  # 見出しにテーマ名が無い＝本文で触れただけ
        "corp": a.get("corp", False),        # 会社が運営するブログ
        "first_seen": a.get("first_seen"),  # アプリに初めて入ってきた日時（NEW判定用）
        "kind": a["kind"],
        "via": a.get("via", ""),  # 実際の配信元（Googleニュース経由の記事のみ）
        "via_host": a.get("via_host", ""),  # 発信元サイトのドメイン（判定の見直しに使う）
        "pwv": a.get("pwv", False),  # 実ページで確かめた判定か（Trueなら推測で上書きしない）
        "paywall": a.get("paywall", ""),  # paid / member（登録で読める）/ partial / ""
        "dt": a["dt"].isoformat() if a["dt"] else None,  # 例: 2026-06-04T10:12:35+00:00（UTC）
    }
    # 一部の記事にだけ付く項目は、あるときだけ書く（全記事に空の項目を並べると data.js が膨らむ）
    #   pwr … 有料判定の決まりの版（PAYWALL_RULE）。field・pick_day … ほかの分野から（pick_outside）
    for k in ("pwr", "field", "pick_day"):
        if a.get(k):
            out[k] = a[k]
    return out


# ----------------------------------------------------------------------------
# ほかの分野から（v1.42.0）
# ----------------------------------------------------------------------------
# 自分で選んだテーマの記事ばかり読んでいると、ほかの分野の出来事に触れなくなる。
# そこで1日3本だけ、テーマの外から「多くの人が保存した記事」を出す（利用者の決定 2026-10-22）。
#   情報源 … はてなブックマークの分野別の人気記事（無料・登録不要）
#   分野   … feeds.json の rounds に書いた組を1日ごとに入れ替え、各分野の1位を1本ずつ選ぶ
#            （1分野から3本取ると、2本目・3本目に短い速報が混ざった。1位どうしなら質がそろう）
#   順位   … はてブ数。文字量・小見出し・出典の数はサイトの作り（ページの組み方・有料で途中まで
#            しか見えないか）で決まり、サイトをまたいだ質の比べ方には使えなかった（10/22 に150ページで確かめた）
#   外す   … 記事の形でないページ・まとめページなど（skip_hosts）・有料と会員限定・
#            もうアプリに入っている記事・外国語の記事・プレスリリース・同じサイトの2本目
# 1日の中では選び直さない。選んだ記事に pick_day（日本時間の日付）を付けて書庫に残し、
# その日の分があれば、2回目以降の更新では何もしない（人気記事は1日の中でも入れ替わるため）。
HATENA_HOT_URL = "https://b.hatena.ne.jp/hotentry/{field}.rss"
PICK_LOOK_MAX = 10   # 1分野で、ページを開いて確かめる候補の数（はてブ数の多い順に）
OG_ARTICLE_RE = re.compile(
    r'<meta[^>]+(?:property=["\']og:type["\'][^>]*content=["\']article["\']'
    r'|content=["\']article["\'][^>]*property=["\']og:type["\'])', re.I)
PUBLISHED_RE = re.compile(
    r'article:published_time["\'][^>]*content=["\']([^"\']+)'
    r'|"datePublished"\s*:\s*"([^"]+)"'
    r'|itemprop=["\']datePublished["\'][^>]*(?:content|datetime)=["\']([^"\']+)', re.I)
SITE_NAME_RE = re.compile(
    r'property=["\']og:site_name["\'][^>]*content=["\']([^"\']{1,40})["\']'
    r'|content=["\']([^"\']{1,40})["\'][^>]*property=["\']og:site_name["\']', re.I)
NOT_UTF8_RE = re.compile(r'charset=["\']?(shift_jis|sjis|x-sjis|windows-31j|euc-jp)', re.I)


def page_published(html_text: str):
    """ページに書かれた公開日時（UTC の datetime）。無ければ None。"""
    m = PUBLISHED_RE.search(html_text)
    if not m:
        return None
    s = next(x for x in m.groups() if x)
    try:
        d = datetime.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=JST)   # 時差の書いていない日時は、日本のサイトなので日本時間とみなす
    return d.astimezone(datetime.timezone.utc)


def looks_like_article(html_text: str) -> bool:
    """ページに「記事」の印（og:type=article）か公開日があるか。

    道具のページ・個人のホームページ・パロディのサイト・壊れたリンク先の案内などを外すため。
    10/22 の候補180本では、英単語のゲーム・阿部寛さんのホームページ・アンサイクロペディア・
    研究室のグルメ一覧・メンテナンスの案内などが外れた。読み物でも外れたのは、
    オモコロの2本と会社のサイトの読み物2本（どちらも記事の印も公開日も書いていない）。
    """
    return bool(OG_ARTICLE_RE.search(html_text) or PUBLISHED_RE.search(html_text))


def page_site_name(html_text: str) -> str:
    """ページの og:site_name（発信元の名前）。UTF-8 でないページは文字化けするので使わない。"""
    if NOT_UTF8_RE.search(html_text[:3000]):
        return ""
    m = SITE_NAME_RE.search(html_text)
    return html.unescape(next(x for x in m.groups() if x)).strip() if m else ""


def pick_outside(feed, archive, now, seen_links, seen_titles):
    """ほかの分野から、きょうの分を選ぶ。返り値は fetch_feed と同じ（記事のリスト, 状況の文字）。"""
    cfg = feed.get("pick") or {}
    g = feed.get("group") or feed["name"]
    # 試し運転で日付を変えられるように、環境変数 PICK_TODAY（例 2026-10-23）があればそれを使う
    today = os.environ.get("PICK_TODAY") or now.strftime("%Y-%m-%d")
    if any(a.get("pick_day") == today for a in archive.get(g, [])):
        return [], "今日の分は選び済み"
    rounds = cfg.get("rounds") or []
    if not rounds:
        return [], "設定に分野の組（rounds）がありません"
    fields = rounds[datetime.date.fromisoformat(today).toordinal() % len(rounds)]
    labels = cfg.get("labels") or {}
    skip_hosts = set(cfg.get("skip_hosts") or [])
    have_links = {a.get("link") for v in archive.values() for a in v}
    used_hosts = set()
    picks, notes = [], []
    for field in fields:
        label = labels.get(field, field)
        try:
            req = urllib.request.Request(HATENA_HOT_URL.format(field=field), headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
                entries = feedparser.parse(r.read()).entries
        except Exception as e:
            notes.append(f"{label}は取得できず（{type(e).__name__}）")
            continue
        cands = []
        for e in entries:
            title = strip_html(e.get("title") or "").strip()
            link = clean_link(e.get("link") or "")
            host = urlparse(link).netloc.lower()
            if not title or not link or host in skip_hosts or is_blocked_domain(link):
                continue
            if link in have_links or link in seen_links or SEEN.get(seen_key(title)) \
                    or is_duplicate_title(normalize_title(title), seen_titles):
                continue   # もうアプリに入っている記事（自分のテーマの記事・前に選んだ記事）
            if is_foreign_title(title) or FOREIGN_SCRIPT_RE.search(title):
                continue
            if is_pr_source("", host, None, link):
                continue
            try:
                n = int(e.get("hatena_bookmarkcount") or 0)
            except ValueError:
                n = 0
            cands.append((n, title, link, host, e))
        cands.sort(key=lambda x: -x[0])
        looked, why = 0, collections.Counter()
        for n, title, link, host, e in cands:
            if host in used_hosts:
                continue
            if looked >= PICK_LOOK_MAX:
                break
            looked += 1
            page = fetch_page(link)
            if page is None:
                # 取れないページ（機械からの取得を断るサイトなど）は中身を確かめられない。
                # 媒体リストで有料と分かるものだけ外し、ほかは出す（利用者の決定 2026-10-22）
                pw = classify_paywall("", link)
                if pw in ("paid", "member"):
                    why["有料（媒体リスト）"] += 1
                    continue
                site, published = "", None
            else:
                pw = judge_paywall(page) or ""
                if pw in ("paid", "member"):
                    why["有料・会員限定"] += 1
                    continue
                if not looks_like_article(page):
                    why["記事の形でない"] += 1
                    continue
                site, published = page_site_name(page), page_published(page)
            a = {
                "title": title,
                "link": link,
                "summary": truncate(strip_html(e.get("summary") or ""), SUMMARY_MAX_LEN),  # サイト自身の説明文
                "thumb": "",
                "views": None,
                "blog": looks_like_blog(link, "", site),
                "rank": 0,
                "kind": "article",
                "via": site,
                "via_host": "",
                "paywall": pw,
                "dt": published or entry_datetime(e),
                "group": g,
                "hb": n,
                "field": label,
                "pick_day": today,
            }
            if page is not None:
                a["pwv"] = True   # 実ページで確かめた（有料判定の上書きをしない）
                a["pwr"] = PAYWALL_RULE
            picks.append(a)
            used_hosts.add(host)
            print(f"ほかの分野から: {label} はてブ{n} {title[:40]}（{host}）"
                  + (f" ※外した候補: {dict(why)}" if why else ""))
            break
        else:
            notes.append(f"{label}は候補なし（{dict(why) or '外す条件で全部落ちた'}）")
    status = f"OK {len(picks)}件（{today}・{'・'.join(labels.get(f, f) for f in fields)}）"
    if notes:
        status += " " + " / ".join(notes)
    return picks, status


# ----------------------------------------------------------------------------
# メイン
# ----------------------------------------------------------------------------

def main():
    socket.setdefaulttimeout(TIMEOUT_SEC)  # 遅いサーバでハングしないように
    # 日本時間で記録する。GitHub Actions の時計はUTCなので、そのまま使うと
    # 画面の「更新」が9時間前に見えてしまう（実際にずれていた）。
    now = datetime.datetime.now(JST)
    generated_at = now.strftime("%Y-%m-%d %H:%M")

    feeds_by_cat = load_feeds(FEEDS_FILE)
    # 新着（朝刊・新着画面）でテーマを1行にまとめるカテゴリ（feeds.json のカテゴリに "fresh_merge": true）。
    # 1〜2件しかないテーマが1行ずつ並び、開く・片づけるの操作が増えていたため（CODE_TASK_03）。
    fresh_merge_cats = {c.get("name") for c in json.loads(FEEDS_FILE.read_text(encoding="utf-8")).get("categories", [])
                        if c.get("fresh_merge")}

    categories_out = []   # 出力用：[{name, groups:[...]}, ...]
    cat_items = []        # [(カテゴリ名, 記事リスト), ...] 有料判定の後にまとめる
    summary_rows = []     # [{name, status}, ...] 診断＆ログ用
    log_lines = [f"===== {now.strftime('%Y-%m-%d %H:%M:%S')} ====="]

    # 重複除去：ページ全体で、同じURL／似た見出しは1つだけ残す
    seen_links = set()
    seen_titles = []  # 先頭一致の判定に使うため list

    # これまでに見つけた記事の蓄積。どのテーマが手薄かを知るため、取得の前に読む。
    archive = load_archive(ARCHIVE_FILE)
    SEEN.update(load_seen(SEEN_FILE))
    if not SEEN:
        save_seen(SEEN_FILE, archive)   # 初回は、いまの蓄積から控えを作る
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # テーマごとの並べ替え規則（feeds.json の prefer / demote）を集める。
    # 同じテーマに複数のフィードがぶら下がることがあるので、すべて足し合わせる。
    rank_rules = {}
    blog_last = {}
    keep_rules = {}       # テーマごとの蓄積上限（feeds.json の keep）
    topic_words = {}      # テーマごとの検索語（「関連」判定に使う）
    site_groups = set()   # サイト指定検索を使うテーマ
    view_rules = {}       # テーマごとの再生回数の下限
    daily_rules = {}      # テーマごとの「1日に新着として名乗れる数」
    minor_rules = set()   # ときどき見れば良いテーマ
    top_rules = set()     # 朝刊で一番上に出すテーマ
    merge_top_rules = set()  # 新着でまとめた行の中で先頭に出すテーマ
    fresh_rules = {}      # 期限つき情報のテーマ（何日で捨てるか）
    exclude_rules = {}    # テーマごとのNG語（貯めてある分にも当て直す）
    keepif_rules = {}     # NG語に当たっても残す救済語
    via_rules = {}        # テーマごとの発信元除外
    foreign_groups = set()  # 外国語の記事を許すテーマ（海外報道）
    sale_groups = set()   # 終わったセールを落とすテーマ
    pr_ok_groups = set()  # プレスリリースを残すテーマ（会社のテーマ）
    section_rules = {}    # テーマごとの小分類
    link_rules = {}       # テーマの見出しに置く入口リンク（X・TVer など）
    curate_rules = {}     # 読みごたえのある記事だけに絞るテーマ
    quiet_sec_rules = {}  # 朝刊（新着）に出さない小分類（企業の発表など。書庫には残す）
    related_rules = {}    # 「関連」（見出しにテーマ名が無い記事）に求める語
    ng_title_groups = set()  # NG語を見出しだけで判定するテーマ
    video_groups = set()  # 動画フィードを持つテーマ
    aside_rules = {}      # 朝刊（新着）に出さない記事の決まり（書庫には残す）
    company_groups = set()   # フィード1本＝会社1社のテーマ（記事に会社名を付ける）
    no_found_groups = set()  # 古い記事を「発掘」に出さないテーマ
    pick_groups = set()   # ほかの分野から（検索ではなく、人気記事から1日3本を選ぶテーマ）
    for feeds in feeds_by_cat.values():
        for f in feeds:
            g = f.get("group") or f.get("name")
            if not g:
                continue
            if f.get("pick"):
                pick_groups.add(g)
            pr, dm = rank_rules.get(g, ([], []))
            rank_rules[g] = (pr + (f.get("prefer") or []), dm + (f.get("demote") or []))
            # 個人ブログを末尾に回すか。既定は回す（報道と素人記事を区別するため）。
            # ただしAIの使いこなしのように、ブログこそが本命のテーマもある。
            if f.get("blog_last") is False:
                blog_last[g] = False
            if f.get("keep"):
                keep_rules[g] = int(f["keep"])
            if f.get("exclude"):
                exclude_rules.setdefault(g, []).extend(f["exclude"])
            if f.get("keep_if"):
                keepif_rules.setdefault(g, []).extend(f["keep_if"])
            if f.get("via_exclude"):
                via_rules.setdefault(g, []).extend(f["via_exclude"])
            if f.get("foreign_ok") or f.get("english"):
                foreign_groups.add(g)
            if f.get("sale_check"):
                sale_groups.add(g)
            if f.get("allow_pr"):
                pr_ok_groups.add(g)
            if f.get("sections"):
                section_rules[g] = f["sections"]
            if f.get("curate"):
                curate_rules[g] = f["curate"]
            if f.get("quiet_sections"):
                quiet_sec_rules[g] = f["quiet_sections"]
            if f.get("related_also"):
                related_rules[g] = f["related_also"]
            for x in f.get("links") or []:
                have_urls = {y["url"] for y in link_rules.get(g, [])}
                if x.get("url") and x["url"] not in have_urls:
                    link_rules.setdefault(g, []).append(x)
            if f.get("exclude_in") == "title":
                ng_title_groups.add(g)
            if f.get("type") == "video":
                video_groups.add(g)
            if f.get("min_views"):
                view_rules[g] = (int(f["min_views"]), f.get("views_exempt") or [])
            if f.get("daily_max"):
                daily_rules[g] = int(f["daily_max"])
            # 「ときどき見る」テーマ。新着に数えず、画面では畳んでおく。
            if f.get("minor"):
                minor_rules.add(g)
            # 朝刊の最初の並びで一番上に出すテーマ（ウォッチ銘柄のニュース）。
            # v1.37.0 から固定ではない（画面の［↕ 並べ替え］で動かせる）。
            if f.get("top"):
                top_rules.add(g)
            # まとめた行（地元・海外ニュースなど）の中で、件数に関係なく先頭に出すテーマ。
            # 件数の少ない大洗・アーミル・カーンが「残り◯件」の奥に沈まないように（CODE_TASK_05 ①②）。
            if f.get("merge_top"):
                merge_top_rules.add(g)
            # ウォッチ銘柄のニュースで、買い物情報・掲示板などを朝刊に出さない（CODE_TASK_06 ②）
            if f.get("aside"):
                aside_rules[g] = f["aside"]
            if f.get("per_company"):
                company_groups.add(g)
            # AIの使い方の記事は数か月で古くなるので、古い記事を発掘に出さない（CODE_TASK_06 ③）
            if f.get("no_found"):
                no_found_groups.add(g)
            # 期限つきの情報（セール等）は、古くなったら蓄積からも消す。
            # 「消さずに貯める」の例外。終わったセールは読んでも仕方がないため。
            if f.get("fresh_only"):
                fresh_rules[g] = int(f["fresh_only"])
            # 「関連」判定に使う語。サイト指定検索は見出し一致を求めないぶん、
            # 本文で触れているだけの記事が混ざる。それを見分けるための手がかり。
            if f.get("require"):
                topic_words.setdefault(g, []).extend(f["require"])
            if f.get("site_search"):
                site_groups.add(g)

    # 会社のテーマは、フィード（会社）ごとに見出しで見分ける語を持つ。feeds.json の並び順のまま
    company_words = {}
    for feeds in feeds_by_cat.values():
        for f in feeds:
            g = f.get("group") or f.get("name")
            if g in company_groups:
                # フィード名は「タマホーム（Googleニュース）」の形なので、後ろの（情報源）を外して会社名にする
                co_name = re.sub(r"（[^（）]*）$", "", f.get("name") or "")
                company_words.setdefault(g, []).append((co_name, company_terms(f)))

    # 既に貯めてある記事にも、今の基準を当て直す。
    # 設定を直しても過去分が古いままだと、ラベル漏れや変な並びが残り続けるため。
    relabeled = 0
    reranked = 0
    reblogged = 0
    for g, items in archive.items():
        prefer, demote_extra = rank_rules.get(g, ([], []))
        demote = DEMOTE_WORDS + demote_extra
        for a in items:
            if not a.get("pwv"):  # 実ページで確かめた結果は動かさない
                new_pw = classify_paywall(a.get("via", ""), a.get("link", ""), a.get("via_host", ""))
                if new_pw != a.get("paywall", ""):
                    a["paywall"] = new_pw
                    relabeled += 1
            text = (a.get("title") or "") + " " + (a.get("summary") or "")
            if a.get("kind") == "video":
                text = a.get("title") or ""   # 説明文の決まり文句に当てない（上と同じ理由）
            new_rank = compute_rank(text, prefer, demote)
            if new_rank != a.get("rank", 0):
                a["rank"] = new_rank
                reranked += 1
            # 発信元ドメインで個人ブログを判定し直す
            # （中継URLしか見ていなかった頃の記事は note でも印が付いていない）
            if not a.get("blog") and looks_like_blog(a.get("link", ""), a.get("via_host", ""),
                                                     a.get("via", "")):
                a["blog"] = True
                reblogged += 1
    # 設定から外したテーマの蓄積を捨てる（残しても表示されず、保存だけが膨らむ）
    live_groups = {f.get("group") or f.get("name")
                   for feeds in feeds_by_cat.values() for f in feeds}
    gone = [g for g in archive if g not in live_groups]
    if gone:
        n = sum(len(archive[g]) for g in gone)
        for g in gone:
            del archive[g]
        line = f"整理: 設定から外したテーマ {', '.join(gone)} の{n}件を削除"
        log_lines.append(line)
        print(line)

    # NG語（exclude）を貯めてある記事にも当て直す。設定を直しても過去分が残るため。
    # あわせて、動画フィードを持たないテーマに紛れ込んだ動画も外す。
    ng_removed = 0
    pr_removed = 0
    foreign_removed = 0
    for g, items in archive.items():
        ng = exclude_rules.get(g) or []
        rescue = keepif_rules.get(g) or []
        keep = []
        for a in items:
            text = ((a.get("title") or "") if g in ng_title_groups
                    else (a.get("title") or "") + " " + (a.get("summary") or ""))
            if ng and any(w in text for w in ng) and not (
                    rescue and any(k in text for k in rescue)):
                ng_removed += 1
                continue
            if is_pr_source(a.get("via", ""), a.get("via_host", ""), via_rules.get(g), a.get("link", ""),
                            g in pr_ok_groups):
                pr_removed += 1
                continue
            if g not in foreign_groups and FOREIGN_SCRIPT_RE.search(a.get("title") or ""):
                foreign_removed += 1
                continue
            if g in sale_groups and sale_expired(a.get("title") or "", a.get("dt") or ""):
                ng_removed += 1
                continue
            if a.get("kind") == "video" and g not in video_groups:
                ng_removed += 1
                continue
            limit = fresh_rules.get(g)
            if limit:
                try:
                    old = (datetime.datetime.now(datetime.timezone.utc)
                           - datetime.datetime.fromisoformat(a.get("dt") or "")).days
                    if old > limit:
                        ng_removed += 1
                        continue
                except Exception:
                    pass
            low, exempt = view_rules.get(g, (0, []))
            if low and a.get("views") is not None and a["views"] < low                     and not any(w in (a.get("title") or "") for w in exempt):
                ng_removed += 1
                continue
            keep.append(a)
        archive[g] = keep
    if ng_removed:
        line = f"整理: NG語・場違いな動画 {ng_removed}件を削除"
        log_lines.append(line)
        print(line)
    if pr_removed:
        line = f"整理: プレスリリース・宣伝記事 {pr_removed}件を削除"
        log_lines.append(line)
        print(line)
    if foreign_removed:
        line = f"整理: 読めない言語の記事 {foreign_removed}件を削除"
        log_lines.append(line)
        print(line)

    # 見出しに含むべき語（require）を、貯めてある記事にも当て直す。
    # 設定を直しても過去分が残っていては、無関係な記事が消えないため。
    # ただしサイト指定検索を使うテーマは対象外。あちらは「見出しに名前が無くても
    # 本文で語っている記事」を意図して拾っているので、当てると正しい記事まで消える。
    # 必須語はフィードごとに持つ。site: 付きの検索のフィードは、そのサイトの記事にだけ当てる。
    # （以前は全フィードの必須語を合わせて当てていたため、「生成AI」を note・Zenn だけで
    #   探しているのに、報道サイトの「○○社が生成AIを導入」まで蓄積に残り続けていた）
    require_rules = {}
    for feeds in feeds_by_cat.values():
        for f in feeds:
            g = f.get("group") or f.get("name")
            if not g:
                continue
            word_rules, also, has_site = require_rules.get(g, ([], [], False))
            # require_always: サイト指定の情報源があっても必須語を当てる。
            # （Amazonのセールに、昔まぎれ込んだ競馬予想のnote記事が残っていたため）
            # 直接登録した配信（会社の公式RSSなど）は、見出しにテーマ名が無いのが普通。
            # 必須語を蓄積に当て直すと毎回消され、次の取得で「初めて見た記事」として
            # 入り直して毎日「新着」に出てしまう（実教出版の公式お知らせで起きた）。
            direct = bool(f.get("url")) and not f.get("gnews") and not f.get("site_search")
            site = (bool(f.get("site_search")) or direct) and not f.get("require_always")
            if f.get("require"):
                word_rules = word_rules + [(f["require"], f.get("site_hosts") or [])]
            require_rules[g] = (word_rules,
                                also + (f.get("require_also") or []),
                                has_site or site)

    def host_of(a):
        h = (a.get("via_host") or urlparse(a.get("link") or "").netloc or "").lower()
        return h[4:] if h.startswith("www.") else h

    off_topic = 0
    for g, items in archive.items():
        word_rules, also, has_site = require_rules.get(g, ([], [], True))
        if has_site or not word_rules:
            continue

        def ok(a):
            t = a.get("title") or ""
            h = host_of(a)
            # どれか1つのフィードの条件（必須語、site: があればそのサイト）を満たせば残す
            if not any(any(w in t for w in words)
                       and (not hosts or any(h == s or h.endswith("." + s) for s in hosts))
                       for words, hosts in word_rules):
                return False
            if also:
                low = (t + " " + (a.get("summary") or "")).lower()
                return any(w.lower() in low for w in also)
            return True

        keep = [a for a in items if ok(a)]
        off_topic += len(items) - len(keep)
        archive[g] = keep
    if off_topic:
        line = f"整理: 見出しが条件に合わない{off_topic}件を削除"
        log_lines.append(line)
        print(line)

    # 記事ではないページと、日本語テーマに混じった韓国語の記事を取り除く。
    # （サイト指定検索を入れる前に貯めた分の手当て。ここだけは移動ではなく削除する）
    # 貯めてある分にも当てる「記事ではないもの」の語。
    # NG_WORDS 全部を当てると "Amazon"（Bedrock等）のような語で正当な記事まで
    # 消してしまうため、誤解の余地がないものだけに絞る。
    JUNK_TITLE_WORDS = ["タグ記事一覧", "関連画像", "フォトギャラリー",
                        "求人・転職情報", "の求人",
                        " アーカイブ – "]   # WordPress のタグ一覧ページ（v1.61.0）
    # 質問サイトは「質問」であって記事ではない。見出しに社名が出ないこともあるので、
    # リンク先の住所で見分ける（実測：沢木耕太郎に「本を探しています」の質問が混入）。
    JUNK_LINK_PARTS = ["chiebukuro.yahoo.co.jp", "oshiete.goo.ne.jp", "okwave.jp",
                       "komachi.yomiuri.co.jp"]
    dropped = 0
    for g in list(archive):
        items = archive[g]
        # そのテーマが「日本語で読むテーマ」かどうか。
        # アーミル・カーンのように英語の現地報道を集めるテーマまで巻き込まないため、
        # テーマ名が日本語で、かつ実際に日本語の記事が大半のときだけ外国語を外す。
        ja = sum(1 for x in items if JAPANESE_RE.search((x.get("title") or "")[:30]))
        # 以前は「テーマ名が日本語なら」という条件も付けていたが、それだと
        # Claude Code のような英語名のテーマで韓国語・ロシア語の記事が残り続けた。
        # 実際に日本語の記事が大半かどうかだけで判断する。
        ja_theme = bool(items) and g not in foreign_groups and ja / len(items) >= 0.8
        keep = []
        for a in items:
            t = a.get("title") or ""
            link = (a.get("link") or "") + " " + (a.get("via_host") or "")
            if (any(w in t for w in JUNK_TITLE_WORDS) or any(w in link for w in JUNK_LINK_PARTS)
                    or "知恵袋" in (a.get("via") or "") or (ja_theme and is_foreign_title(t))):
                dropped += 1
                continue
            keep.append(a)
        archive[g] = keep
    if dropped:
        line = f"整理: 記事でないページ等 {dropped}件を削除"
        log_lines.append(line)
        print(line)

    # 別テーマの記事が紛れ込んでいたら、消さずに本来のテーマへ移す。
    # （サイト指定検索を入れる前に貯めた分の手当て。記事自体には読む価値がある）
    # 2文字以下のテーマ名（今は「しま」だけ）は見出しの「します」等に当たるので使わない（v1.61.0）
    theme_names = {n for n in archive if theme_name_usable(n)}
    moved = 0
    for g in list(archive):
        keep = []
        for a in archive[g]:
            title = a.get("title") or ""
            if g not in title:
                owners = [n for n in theme_names if n != g and n in title]
                if len(owners) == 1:
                    dest = owners[0]
                    links = {x.get("link") for x in archive.get(dest, [])}
                    if a.get("link") not in links:
                        archive.setdefault(dest, []).append(a)
                    moved += 1
                    continue   # 元のテーマからは外す（移動であって削除ではない）
            keep.append(a)
        archive[g] = keep
    if moved:
        line = f"整理: 別テーマに紛れていた{moved}件を本来のテーマへ移動"
        log_lines.append(line)
        print(line)

    # 名前が2文字以下のテーマ（今は「しま」だけ）に、上の移動で紛れ込んでいた記事を消す（v1.61.0）。
    # 「しま」が「〜します」に当たり、Claude・茨城などの記事が「しま」へ移されていた。
    # 元のテーマはもう分からないので、戻さずに削除する。
    # 残すのは「どれかのフィードの必須語が見出しにある」か「直接登録した配信（離島経済新聞）の記事」。
    # （上の必須語の当て直しは、直接登録した配信があるテーマを丸ごと飛ばすので、ここで別に当てる）
    short_dropped = 0
    for feeds in feeds_by_cat.values():
        for g in {f.get("group") or f.get("name") for f in feeds}:
            if not g or theme_name_usable(g) or g not in archive:
                continue
            mine = [f for f in feeds if (f.get("group") or f.get("name")) == g]
            words = [w for f in mine for w in (f.get("require") or [])]
            direct_hosts = {urlparse(f["url"]).netloc.lower().removeprefix("www.")
                            for f in mine
                            if f.get("url") and not f.get("gnews") and not f.get("site_search")}
            if not words:
                continue   # 必須語が無いテーマは判断できないので触らない
            keep = []
            for a in archive[g]:
                t = a.get("title") or ""
                h = host_of(a)
                if any(w in t for w in words) or any(h == s or h.endswith("." + s) for s in direct_hosts):
                    keep.append(a)
                else:
                    short_dropped += 1
            archive[g] = keep
    if short_dropped:
        line = f"整理: 短いテーマ名で紛れ込んでいた{short_dropped}件を削除"
        log_lines.append(line)
        print(line)

    if relabeled or reranked or reblogged:
        line = (f"蓄積分の見直し: ラベル{relabeled}件 / 並び順{reranked}件 / "
                f"個人ブログ{reblogged}件を更新")
        log_lines.append(line)
        print(line)

    def take(articles, collected):
        """重複を除いて採用する。同じURL・似た見出しは1つだけ残す。"""
        added = 0
        for a in articles:
            norm = normalize_title(a["title"])
            if (a["link"] and a["link"] in seen_links) or is_duplicate_title(norm, seen_titles):
                continue
            seen_links.add(a["link"])
            if norm:
                seen_titles.append(norm)
            collected.append(a)
            added += 1
        return added

    for cat, feeds in feeds_by_cat.items():
        collected = []
        for feed in feeds:
            if feed.get("pick"):
                # ほかの分野から：検索ではなく、人気記事から1日3本を選ぶ（pick_outside）。
                # 期間を広げた取り直しや過去への補充はしない
                articles, status = pick_outside(feed, archive, now, seen_links, seen_titles)
                take(articles, collected)
                summary_rows.append({"name": feed["name"], "status": status})
                line = f"[{cat}] {feed['name']}: {status}"
                log_lines.append(line)
                print(line)
                continue
            articles, status = fetch_feed(feed)
            if feed.get("via"):
                # 公式配信の記事が載っているサイト（BBC なら www.bbc.com）を覚え、
                # 蓄積済みの古い記事にも同じ名前を付け直すのに使う
                for a in articles:
                    host = urlparse(a.get("link") or "").netloc.lower()
                    if host:
                        VIA_BY_HOST[host] = feed["via"]
            # 取れた件数が少ないテーマは、期間を大きく広げて取り直す
            # （既読管理があるので、古い記事が混ざっても未読なら読む価値がある）
            # 取れた数が少なければ期間を10年に広げて引き直す。
            # 古い記事にも価値があるので、蓄積が足りていても掘り続ける。
            # 掘り出した古い記事は画面側で「発掘」として分けて出すため、
            # 新着の邪魔にはならない。
            if len(articles) < THIN_THRESHOLD and not feed.get("max_age_days"):
                wide = dict(feed)
                wide["max_age_days"] = THIN_MAX_AGE_DAYS
                more, more_status = fetch_feed(wide)
                if len(more) > len(articles):
                    articles, status = more, more_status + "（期間を拡大）"
            take(articles, collected)
            summary_rows.append({"name": feed["name"], "status": status})
            line = f"[{cat}] {feed['name']}: {status}"
            log_lines.append(line)
            print(line)  # コンソールにも進捗を出す
        # --- 蓄積が手薄なテーマは、期間を区切って過去へ遡り補充する ---
        # 検索は既定では最近の記事しか返さない。「何十年前でも読みたい」を叶えるには、
        # 年で区切って何度も聞き直す必要がある。手薄なテーマだけが対象なので負荷は小さい。
        deep_done = set()   # サイト指定の深掘りはテーマごとに1回だけ
        for feed in feeds:
            bf = feed.get("backfill")
            if not bf or feed.get("site_search"):
                continue   # 既にサイト指定のフィードは、そこからさらに掘らない
            g = feed.get("group") or feed["name"]
            if fresh_rules.get(g):
                continue   # 期限つきの情報は、過去へ遡っても意味がない
            # 会社のニュース（ウォッチ銘柄）は、20年前の記事まで掘っても読まない。
            # 1社ずつ掘ると初回だけで100回以上問い合わせることにもなるので、掘らない。
            if feed.get("no_backfill"):
                continue
            # 「実際に貯まっている件数」だけで判断する。
            # 今回取得した分を足すと、その大半は蓄積済みの記事と重複しているため、
            # 二重に数えて「足りている」と誤判定してしまう（沢木耕太郎が補充されなかった原因）。
            have = len(archive.get(g, []))
            if have >= BACKFILL_TARGET:
                continue
            gained = 0
            # (a) まずニュース以外の情報源へ。報道が少ない相手でも、
            #     ブログや媒体サイトには書かれていることがある。
            # 報道が十分あるテーマ（本田圭佑など）では、ブログへの深掘りはしない。
            # 深掘りは見出しに名前が無くても拾うため、無関係な記事（学校だより等）が混ざる。
            if g not in deep_done and feed.get("deep", True):
                deep_done.add(g)
                for site in DEFAULT_DEEP_SITES:
                    if have + gained >= BACKFILL_TARGET:
                        break
                    sub = dict(feed)
                    sub.pop("backfill", None)
                    sub.pop("require", None)   # サイトで絞るので見出し一致までは求めない
                    sub["site_search"] = True
                    sub["url"] = bf["url"].format(q=quote(f'{bf["q"]} site:{site}'))
                    sub["max_age_days"] = 36500
                    arts, _ = fetch_feed(sub)
                    got = take(arts, collected)
                    if got:
                        line = f"[{cat}] {g}: {site} から{got}件"
                        summary_rows.append({"name": f"{g}（{site}）", "status": f"OK {got}件"})
                        log_lines.append(line)
                        print(line)
                    gained += got

            # (b) それでも足りなければ、期間を区切って過去へ遡る
            for start, end in backfill_ranges(now.year):
                if have + gained >= BACKFILL_TARGET:
                    break
                past = dict(feed)
                past.pop("backfill", None)
                past["url"] = bf["url"].format(q=quote(f'{bf["q"]} after:{start} before:{end}'))
                past["max_age_days"] = 36500  # 期間は検索側で絞るので、こちらでは切らない
                arts, _ = fetch_feed(past)
                gained += take(arts, collected)
            if gained:
                line = f"[{cat}] {g}: 情報源を広げて{gained}件を補充（{have}件 → {have + gained}件）"
                log_lines.append(line)
                print(line)

        cat_items.append((cat, collected))

    # --- 有料かどうかを実際に確かめる（直リンクの記事だけ・並行処理） ---
    # 媒体リストは「推測」なので、実ページで分かった事実があればそれで上書きする。
    if VERIFY_PAYWALL:
        # ほかの分野からの記事は、選ぶときにページを確かめ済み（pwr あり）なので、もう一度は取らない
        targets = [a for _, items in cat_items for a in items
                   if a["kind"] != "video" and a["link"] and not (a.get("pick_day") and a.get("pwr"))]
        if targets:
            with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
                results = list(ex.map(lambda a: verify_paywall(a["link"]), targets))
            checked = sum(1 for r in results if r is not None)
            for a, r in zip(targets, results):
                if r is not None:
                    a["paywall"] = r   # paid / member / ""（無料と確認できた）
                    a["pwv"] = True    # 実ページで確かめた事実。以後、推測で上書きしない
                    a["pwr"] = PAYWALL_RULE
            line = f"有料判定: {checked}/{len(targets)}件を実ページで確認"
            log_lines.append(line)
            print(line)

        # 有料判定の決まりを直したとき（PAYWALL_RULE を上げたとき）は、書庫で有料・会員としてある
        # 直リンクの記事を1回だけ確かめ直す。「実ページで確かめた結果は動かさない」（pwv）の例外は、この1回だけ。
        # 確かめ直した記事には、取れなくても pwr を書く（取れないページを毎回取りに行かないように）
        recheck = [a for items in archive.values() for a in items
                   if a.get("paywall") in ("paid", "member") and a.get("pwr") != PAYWALL_RULE
                   and a.get("kind") != "video" and a.get("link")
                   and "news.google.com" not in a["link"] and "youtube.com" not in a["link"]]
        if recheck:
            def recheck_one(a):
                page = fetch_page(a["link"])
                return False if page is None else judge_paywall(page)   # False＝ページが取れなかった
            with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
                results = list(ex.map(recheck_one, recheck))
            flipped = 0
            for a, r in zip(recheck, results):
                a["pwr"] = PAYWALL_RULE
                if r is False:
                    continue   # 取れなかったので、今の札のまま
                if r is None:
                    # ページは取れたが、有料の案内も申告も無い。前の札はメニューなどの文字によるものだったので、
                    # 媒体リストの推測に戻す（ほとんどは無料。推測なので pwv は外す）
                    r = classify_paywall(a.get("via", ""), a["link"], a.get("via_host", ""))
                    a.pop("pwv", None)
                else:
                    a["pwv"] = True
                if r != a.get("paywall"):
                    flipped += 1
                    print(f"有料判定の見直し: {a.get('paywall')} → {r or '無料'}  {(a.get('title') or '')[:40]}"
                          f"（{urlparse(a['link']).netloc}）")
                a["paywall"] = r
            line = (f"有料判定の見直し（決まり{PAYWALL_RULE}）: 書庫の{len(recheck)}件を確かめ直し、"
                    f"{flipped}件の札が変わった")
            log_lines.append(line)
            print(line)

    # これまでに見つけた記事の蓄積を読み込む（未読のまま消えないようにするため）
    # カテゴリごとにテーマ(group)へ束ねる。group の初出順を保つ。
    for cat, collected in cat_items:
        buckets = {}
        for a in collected:
            buckets.setdefault(a.get("group") or "その他", []).append(a)

        # テーマの並びは feeds.json の定義順にする。
        # 以前は「今回取れた記事」からテーマを組み立てていたため、
        # 配信側が一時的に落ちるとテーマごと画面から消えていた
        #（実測：YouTubeが4本エラーになり、蓄積9〜14件があるのに0件表示）。
        # 貯めてある以上は出す。それがストック型にした意味だから。
        order = []
        for f in feeds_by_cat.get(cat, []):
            g = f.get("group") or f.get("name")
            if g and g not in order:
                order.append(g)
        for g in buckets:
            if g not in order:
                order.append(g)

        groups_out = []
        for g in order:
            # 今回の取得分を蓄積へ統合し、過去に見つけた記事も一緒に扱う
            fresh = [to_json_item(a) for a in buckets.get(g, [])]
            if not fresh and not archive.get(g):
                continue   # 取れず、蓄積も無いテーマは出さない
            # テーマを足した日の分は「過去の分」として新着に数えない（seed）。
            # ほかの分野からは、最初の日の3本もその日に選んだ新着なので数える
            first_time = not archive.get(g) and g not in pick_groups
            merged = merge_into_archive(archive, g, fresh, now_iso, keep_rules.get(g), seed=first_time)
            # 媒体名の無い蓄積済み記事に、公式配信の名前を付け直す（feeds.json の via）
            for a in merged:
                if not a.get("via"):
                    v = VIA_BY_HOST.get(urlparse(a.get("link") or "").netloc.lower())
                    if v:
                        a["via"] = v

            # 「関連」＝ 見出しにテーマの語が無い記事。本文で触れているだけのものが多い。
            # 消さずに後ろへ回す（当たりの読み物も混じっているため）。
            words = topic_words.get(g) or ([g] if g in site_groups else [])
            for a in merged:
                if g in site_groups and words:
                    a["related"] = not any(w in (a.get("title") or "") for w in words)
                elif "related" in a:
                    del a["related"]
                if a.get("blog"):
                    a["corp"] = looks_like_corp(a.get("via", ""), a.get("title", ""))

            # 「関連」の記事は、related_also の語が見出しにあるときだけ残す（蓄積済みの分にも当てる）。
            # サイト指定検索は見出しにテーマ名が無くても拾うので、Claude Code の検索に
            # 鉄道の運休や動画編集ソフトの記事が混ざっていた。媒体まるごとは外さず、
            # AIの話かどうかを見出しで見分ける（大文字小文字は区別する。"AI" が "mail" に当たらないように）。
            ra = related_rules.get(g)
            if ra:
                n0 = len(merged)
                merged[:] = [a for a in merged
                             if not a.get("related") or any(w in (a.get("title") or "") for w in ra)]
                if len(merged) < n0:
                    line = f"整理: {g} の「関連」のうちAIの話でない{n0 - len(merged)}件を削除"
                    log_lines.append(line)
                    print(line)

            # 会社のテーマは、記事にどの会社の話かを付ける（co。上の company_of の説明）。
            # 朝刊に出さない記事には印を付ける（aside。書庫には残す）。どちらも毎回付け直す
            comp = company_words.get(g)
            rule = aside_rules.get(g)
            n_aside = 0
            for a in merged:
                if comp:
                    co = company_of(a.get("title") or "", comp)
                    if co:
                        a["co"] = co
                    else:
                        a.pop("co", None)
                if rule and is_aside(a, rule):
                    a["aside"] = True
                    n_aside += 1
                else:
                    a.pop("aside", None)
            if n_aside:
                print(f"朝刊に出さない: {g} {n_aside}件（買い物情報・掲示板など。書庫には残す）")

            # 並べ替え：新しい順 →「読めないもの・個人ブログは後ろ」の順に安定ソート。
            # 先に読める報道を持ってくることで、冒頭が有料記事だらけになるのを防ぐ。
            items = sorted(merged, key=lambda a: a.get("dt") or "", reverse=True)
            # 安定ソートを重ねる。あとに書いたものほど強く効く。
            items.sort(key=lambda a: a.get("rank", 0))       # 話題性の低いものを後ろへ
            if blog_last.get(g, True):
                items.sort(key=lambda a: bool(a.get("blog")))
            # 「関連」はブログかどうかより強く後ろへ回す。
            # 本人について書かれた個人ブログのほうが、名前に触れただけの報道より読みたいため。
            items.sort(key=lambda a: bool(a.get("related")))
            # YouTube 以外の動画サイト（TVer など）は、スマホでは見ないので読めない記事と同じ組へ（利用者の希望 2026-10-17）。
            # 印 vsite は画面の「同じ話題の代表」選びでも使う（app.js の topicRank）
            for a in items:
                if is_video_site(a):
                    a["vsite"] = True
                else:
                    a.pop("vsite", None)
            items.sort(key=lambda a: a.get("paywall") in ("paid", "member", "partial") or bool(a.get("vsite")))
            if curate_rules.get(g):
                before_n = len(items)
                items = curate(items, curate_rules[g])
                print(f"厳選: {g} {before_n}件 → {len(items)}件（読みごたえのある記事と大きな出来事だけ）")
            # 1日に新着として名乗れる数を超えた分に印を付ける。
            # 並べ替えた後なので、読みたい順に上から数える。
            cap = daily_rules.get(g, DAILY_LOUD_MAX)
            loud = 0
            if g in pick_groups:
                # ほかの分野からは、いちばん新しい日（pick_day）の分だけを新着にし、前の日の分は朝刊から外す（書庫には残る）。
                # ほかのテーマと同じく「24時間以内に入った記事」を上限の3本で数えると、前の日の3本がまだ24時間以内のとき
                # 6本から3本を選ぶことになり、その日の記事が隠れていた（10/23 の朝、世の中の1本が外れ、前の日の1本が出た）
                latest = max((a.get("pick_day") or "" for a in items), default="")
                for a in items:
                    if latest and a.get("pick_day") == latest:
                        a.pop("quiet", None)
                    else:
                        a["quiet"] = True
            for a in (items if g not in pick_groups else []):   # ほかの分野からは上で決めた
                fresh = False
                try:
                    seen = datetime.datetime.fromisoformat(a.get("first_seen") or "")
                    fresh = (datetime.datetime.now(datetime.timezone.utc) - seen).total_seconds() <= 86400
                except Exception:
                    pass
                if fresh and a.get("seed"):
                    a["quiet"] = True   # テーマを足した日の分は新着に数えない（書庫には入る）
                    continue
                if fresh and quiet_sec_rules.get(g) and section_rules.get(g) and \
                        section_of(a.get("title"), section_rules[g], bool(a.get("blog"))) in quiet_sec_rules[g]:
                    a["quiet"] = True   # 企業の発表などは新着に数えない（書庫の小分類には入る）
                    continue
                if fresh and a.get("aside"):
                    # 朝刊に出さない記事は、1日の上限の枠を使わない（画面は aside の印で新着から外す）
                    a.pop("quiet", None)
                    continue
                if not fresh:
                    a.pop("quiet", None)
                    continue
                loud += 1
                if loud > cap:
                    a["quiet"] = True
                else:
                    a.pop("quiet", None)

            # 新旧の境目（1か月）より古い記事は、優先語が当たっていても新しい記事の後ろへ。
            # 画面の「ここから1か月以上前の記事」の区切り線は日付順を前提にしており、
            # 古い記事が前に出ると、線より後ろに「2日前」の記事が並んでしまっていた。
            # 並べ替えは安定なので、それぞれの塊の中では優先語・有料後回しの順が保たれる。
            limit_old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=OLD_ARTICLE_DAYS)

            def is_old(a):
                try:
                    return datetime.datetime.fromisoformat(a.get("dt") or "") < limit_old
                except Exception:
                    return False
            items.sort(key=is_old)
            secs = section_rules.get(g)
            if secs:
                order = {x.get("name"): i for i, x in enumerate(secs)}
                # 「その他」は分類できなかった分。最後に置く（消しはしない）。
                tail = len(order) + 1
                for a in items:
                    sec = section_of(a.get("title"), secs, bool(a.get("blog")))
                    if sec:
                        a["sec"] = sec
                    else:
                        a.pop("sec", None)
                # 小分類の順に並べ替える。企業・業界は sections の最後に置いてあるので、
                # 自然と後ろへ回る（ご要望：消さずに後ろへ）。
                items.sort(key=lambda a: order.get(a.get("sec"), tail))
            groups_out.append({"name": g, "items": items,
                               "minor": g in minor_rules,
                               "top": g in top_rules,
                               "merge_top": g in merge_top_rules,
                               "no_found": g in no_found_groups,
                               "sections": [x.get("name") for x in secs] if secs else None,
                               "links": link_rules.get(g) or None})
        cat_out = {"name": cat, "groups": groups_out}
        if cat in fresh_merge_cats:
            cat_out["fresh_merge"] = True
        categories_out.append(cat_out)

    # 蓄積を保存（次回以降、未読の記事が消えないようにするため）
    save_archive(ARCHIVE_FILE, archive)
    save_seen(SEEN_FILE, archive)
    total_archived = sum(len(v) for v in archive.values())
    line = f"蓄積: {total_archived}件（{len(archive)}テーマ）を archive.json に保存"
    log_lines.append(line)
    print(line)

    # data.js 書き出し（UTF-8・日本語そのまま）
    #   window.NEWS_DATA にデータを入れる形にすると、<script src> で読めるため
    #   ローカルサーバ無しの file:// でも動く（fetch はブロックされるため使わない）。
    # 個人ブログにはてなブックマークの件数を付ける（直リンクの記事だけ）
    targets = []
    for v in archive.values():
        for a in v:
            link = a.get("link") or ""
            if a.get("blog") and link and "news.google.com" not in link:
                targets.append(link)
    if targets:
        counts = fetch_bookmarks(sorted(set(targets)))
        got = 0
        for v in archive.values():
            for a in v:
                n = counts.get(a.get("link"))
                if n is not None:
                    a["hb"] = int(n)
                    got += 1
        line = f"はてブ件数: {got}/{len(set(targets))}件に付与（直リンクのみ）"
        log_lines.append(line)
        print(line)

    # 天気と株価（どちらも失敗したら黙って消える）
    conf = json.loads(FEEDS_FILE.read_text(encoding="utf-8"))
    weather = fetch_weather(conf.get("weather"))
    stocks = fetch_stocks(conf.get("stocks"))

    data = {
        "generated_at": generated_at,
        "weather": weather,
        "stocks": stocks,
        "categories": categories_out,
        # 朝刊でカテゴリをまたいで1行にまとめるテーマ（feeds.json の fresh_rows。CODE_TASK_08 ③）
        "fresh_rows": conf.get("fresh_rows") or [],
        "sources": summary_rows,
    }
    payload = "window.NEWS_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";\n"
    OUTPUT_DATA.write_text(payload, encoding="utf-8")

    # ログ追記
    total = sum(len(g["items"]) for c in categories_out for g in c["groups"])
    log_lines.append(f"合計記事数: {total} / 出力: {OUTPUT_DATA.name}")
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write("\n".join(log_lines) + "\n\n")

    print(f"\n完了: {OUTPUT_DATA} に {total} 件を出力しました。")
    print(f"ログ: {LOG_FILE}")


if __name__ == "__main__":
    main()
