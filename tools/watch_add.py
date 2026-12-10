"""Issue の本文から銘柄コードを読み、feeds.json の stocks の末尾に足す（CODE_TASK_20 ③）。

GitHub Actions（.github/workflows/watch_add.yml）から呼ぶ。手元でも試せる:
  ISSUE_BODY="1234 ダミー" python tools/watch_add.py [feeds.json]

- 本文の行のうち「1234 銘柄名」「285A 銘柄名」の形だけを読む（英字を含むコードもある）
- 既に stocks にあるコードは足さない
- feeds.json は人が手で整えた書き方（div_fix を1行に書くなど）なので、JSON として書き直さず、
  stocks の閉じかっこの手前に文字として足す（ほかの行は1文字も変えない）
- 足したあと JSON として読み直し、stocks が「前＋足した分」になっているかを確かめてから保存する
- 結果は watch_add_result.txt（Issue に書くコメント）と、画面の1行目「状態 足した数」に出す
  状態: ok（足した）／none（足すものが無い＝全部ある）／error（読めるコードが無い・feeds.json が読めない）
"""
import json
import os
import re
import sys
import unicodedata

FEEDS = sys.argv[1] if len(sys.argv) > 1 else "feeds.json"
RESULT = "watch_add_result.txt"
LINE = re.compile(r"^\s*([0-9][0-9A-Za-z]{3})\s+(\S.*?)\s*$")
NAME_MAX = 40   # 銘柄名の長さの上限（変な本文で feeds.json がふくらまないように）


def finish(status, added, msg):
    """結果を書いて終える。Actions はこの1行目を見て、コメント・閉じる・公開を決める"""
    with open(RESULT, "w", encoding="utf-8") as f:
        f.write(msg + "\n")
    print(status, added)
    print(msg)
    sys.exit(0)


def read_codes(body):
    """本文から（コード, 名前）を順に取り出す。同じコードは最初の1つだけ"""
    seen, out = set(), []
    for line in (body or "").splitlines():
        m = LINE.match(line)
        if not m:
            continue
        code = m.group(1).upper()
        # 全角の英数字（ＨＤ など）を半角に。制御文字は外す
        name = unicodedata.normalize("NFKC", m.group(2))
        name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()[:NAME_MAX]
        if code in seen or not name:
            continue
        seen.add(code)
        out.append((code, name))
    return out


def stocks_close(text):
    """"stocks": [ の配列の閉じかっこの位置を、文字列の中のかっこを数えずに探す"""
    m = re.search(r'"stocks"\s*:\s*\[', text)
    if not m:
        return -1
    depth, i, in_str = 1, m.end(), False
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def main():
    wanted = read_codes(os.environ.get("ISSUE_BODY", ""))
    if not wanted:
        finish("error", 0, "本文に銘柄コード（「1234 銘柄名」の形の行）が見つからなかったので、何も変えていません。")

    try:
        text = open(FEEDS, encoding="utf-8", newline="").read()   # 改行の形（LF・CRLF）を変えない
        before = json.loads(text)
        stocks = before["stocks"]
        assert isinstance(stocks, list)
    except Exception as e:  # 読めなければ触らない
        finish("error", 0, f"feeds.json が読めなかったので、何も変えていません（{type(e).__name__}）。")

    have = {str(s.get("code", "")).upper().replace(".T", "") for s in stocks if isinstance(s, dict)}
    new = [(c, n) for c, n in wanted if c not in have]
    skipped = [c for c, n in wanted if c in have]
    if not new:
        finish("none", 0, "足すものはありませんでした（" + "、".join(skipped) + " はすでにウォッチ銘柄にあります）。")

    close = stocks_close(text)
    if close < 0:
        finish("error", 0, "feeds.json の stocks の場所が分からなかったので、何も変えていません。")
    # 閉じかっこの行の字下げから、1銘柄の字下げを決める（今は "  ]" → 銘柄は4つ、中身は6つ）
    line_start = text.rfind("\n", 0, close) + 1
    base = text[line_start:close]
    if base.strip():   # 閉じかっこの前に文字がある書き方には対応しない
        finish("error", 0, "feeds.json の stocks の書き方が想定と違うので、何も変えていません。")
    ind, ind2 = base + "  ", base + "    "
    nl = "\r\n" if "\r\n" in text else "\n"
    body = ""
    for c, n in new:
        body += (f",{nl}{ind}{{{nl}{ind2}\"code\": {json.dumps(c + '.T')},{nl}"
                 f"{ind2}\"name\": {json.dumps(n, ensure_ascii=False)}{nl}{ind}}}")
    # 最後の銘柄の「}」の直後に足す（空の配列なら最初の要素として足す）
    head = text[:line_start].rstrip()
    if head.endswith("["):
        body = body[1:]
    after = head + body + nl + text[line_start:]

    check = json.loads(after)
    want = stocks + [{"code": c + ".T", "name": n} for c, n in new]
    if check.get("stocks") != want or {k: v for k, v in check.items() if k != "stocks"} != \
            {k: v for k, v in before.items() if k != "stocks"}:
        finish("error", 0, "feeds.json に足した結果が想定と合わなかったので、何も変えていません。")
    with open(FEEDS, "w", encoding="utf-8", newline="") as f:
        f.write(after)

    msg = "ウォッチ銘柄に足しました（" + str(len(new)) + "銘柄：" + "、".join(f"{c} {n}" for c, n in new) + "）。"
    if skipped:
        msg += "（" + "、".join(skipped) + " はすでにあったので足していません）"
    msg += "数分後の更新で、株価と配当が出ます。"
    finish("ok", len(new), msg)


if __name__ == "__main__":
    main()
