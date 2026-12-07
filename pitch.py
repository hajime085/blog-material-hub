#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""親投稿のもとになる「商品理解」を作って、products.json に貯める。

投稿するときに考えるのではなく、先に考えておく。
threads.py は貯めたものを組み立てるだけにする。
判断を投稿時にやると、毎回ぶれるし、確かめる機会もない。

流れ:
    商品データ → 商品理解 → pitch → 決まりに照らして自己チェック
    → products.json へ保存 → threads.py が使う

状態:
    pending      … まだ作っていない
    ready        … 作って、チェックも通った
    needs_review … 根拠が足りない、または決まりに触れている疑いがある

使い方:
    python3 pitch.py --pending           投稿の窓に入っている商品を出す（Threads用）
    python3 pitch.py --site              掲載中で未作成のものを出す（サイトの「どんな商品？」用）
    python3 pitch.py --apply out.json    作ったものを取り込む（チェック付き）
    python3 pitch.py --check             貯めたもの全部を検査し直す
    python3 pitch.py --stats             状態と入口の型の内訳
"""

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))

# 入口の型（2026-11-13 の標準形）。pitch_rules.md と対応している。
#
# 2026-11-10 の標準形は「事実への第一声」だった。だが実物の投稿を
# 並べて確かめた結果、テキストだけの商品紹介という型そのものが
# 届いておらず、第一声は「スペックの朗読」になっていた。
# 2026-11-13、furu の決定で声を作り直した。1行目は、値段を見たときの
# 生の反応（口語・柔らかい驚き）。数字は文に書かず、組み立て側が
# feed の実測で価格の行を作る。型は「何への反応か」の分類だけに使う。
#   price … 価格を見た反応
#   look  … 見た目・仕様への反応
#   scene … 利用場面への反応
# 件数への第一声（count）は廃止した。レビュー件数・星は
# 選ぶときの物差しとしては裏で使うが、文面には載せない。
HOOK_TYPES = {
    "price": "価格への反応",
    "look":  "見た目・仕様への反応",
    "scene": "場面への反応",
}

# 人が書く部分。hook（反応）→ 組み立て側が name＋価格の行を挟む →
# note（短い一言）。body はサイトの「どんな商品？」に使う説明文で、
# 投稿には出ない。target / problem / features は根拠の置き場。
REQUIRED = ("hook_type", "target", "problem", "hook", "name", "body", "note")

# 判定は3階層で見る。「〜そう」が付いているかどうかでは決めない。
#
#   レベル1 直接事実          … 商品データに書いてあること。そのまま使える
#   レベル2 直接導ける説明     … 物理的な比較、算術、仕様の言い換え。使える
#   レベル3 性能・効果・未来   … 禁止
#
# レベル2とレベル3の境目は「第三者が同じ結論に達するか」。
#   30枚1,360円 → 1枚45円            算術なので誰が計算しても同じ。レベル2
#   バスタオルより小さい → 場所を取らない  大きさの比較。レベル2
#   ワイヤー入り → 形が崩れにくい        持ちの話。人と条件による。レベル3
#
# レベル3の目印になる述語を並べておく。ここに当たったら見直しに回す。
LEVEL3_WORDS = [
    # 性能が続くこと
    "崩れにく", "へたりにく", "落ちにく", "壊れにく", "長持ち", "劣化しにく",
    "型崩れ", "色落ちしにく", "毛玉になりにく",
    # 体や体調
    "疲れが", "眠", "効き", "整う", "痩せ", "肌が", "髪が", "体調",
    # 未来のふるまい
    "時間が減", "手間が減", "楽になる", "続けやす", "起きにく", "迷わなくな",
    "快適になる", "便利になる", "習慣にな", "面倒がなくな", "失敗しにく",
]

# 効果効能に触れる語。サプリと化粧品では書けない。
EFFECT_WORDS = [
    "効く", "効果", "改善", "治", "痩せ", "痩身", "美白", "シミが", "シワが",
    "たるみが", "毛穴が消", "若返", "解消", "予防", "回復", "軽減", "疲れが取れ",
    "眠れる", "ぐっすり", "代謝が", "免疫", "血圧が", "血糖", "デトックス",
]
# 体型が変わる、という言い方。ファッションでは書けない。
BODY_WORDS = ["痩せて見え", "細く見え", "脚が長く", "小顔"]

# 外部評価。根拠がはっきりしないまま書けない。
AWARD_WORDS = ["MVP", "1位", "No.1", "ナンバーワン", "受賞", "ランキング", "殿堂"]

# レビュー件数を人数に言い換えたもの。
PEOPLE_RE = re.compile(r"[\d,]+\s*人が(買|購入|使)")


def load(name, default=None):
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(name, obj):
    with open(os.path.join(ROOT, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def text_of(m):
    # 反応（hook）と一言（note）も外に出る文なので調べる。
    return "\n".join([str(m.get("hook") or ""), str(m.get("body") or ""),
                      str(m.get("note") or "")])


def validate(m, p):
    """決まりに照らして調べる。触れていそうなものを挙げて返す。

    機械で調べられるのはここまで。
    「その悩みが商品特徴から自然に導けるか」は人が見るしかない。
    """
    issues = []
    for k in REQUIRED:
        if not (m.get(k) or "").strip():
            issues.append("%s が空" % k)
    # 何を根拠にしたかが残っていないと、あとから確かめられない。
    if not (m.get("features") or []):
        issues.append("features が空（何を根拠にしたか残らない）")
    if m.get("hook_type") not in HOOK_TYPES:
        issues.append("入口の型が不明: %s" % m.get("hook_type"))
    # 締めの問い（ask）は 2026-11-13 に廃止した。締めは短い一言（note）。
    # 「〜な人、いますか？」の所有確認は、答えても話が続かず、
    # 返信ゼロの実績とも一致していた。note が必須なのは REQUIRED で見る。

    t = text_of(m)
    cat = p.get("category", "")

    if PEOPLE_RE.search(t):
        issues.append("レビュー件数を人数に言い換えている")

    for w in AWARD_WORDS:
        if w in t:
            issues.append("外部評価「%s」。根拠が商品データから分かるか確認が要る" % w)
            break

    if cat == "beauty":
        for w in EFFECT_WORDS:
            if w in t:
                issues.append("効果効能に触れる語「%s」" % w)
                break
    if cat == "fashion":
        for w in BODY_WORDS:
            if w in t:
                issues.append("体型が変わる言い方「%s」" % w)
                break

    # 値段の置き場所（2026-11-13 の標準形）。
    # 投稿文の数字は、組み立て側が feed の実測で作る価格の行だけ。
    # 人が書く文（hook・body・note）に金額を書くと、値段が動いたときに
    # 古い金額がそのまま外へ出る。算術で出る単価も、文には書かない。
    voice = "\n".join([str(m.get("hook") or ""), str(m.get("body") or ""),
                       str(m.get("note") or "")])
    if re.search(r"[\d,]+\s*円", voice):
        issues.append("文に金額が入っている（金額は組み立て側が feed の実測で付ける）")
    # 証拠数字（レビュー件数・星）は締めの一言（note）には入れない。
    # 親（hook）への数字入りは、2026-12-07 の furu 判断でテスト中：
    # 「1行目＝感情のフック、2行目＝観測日数・件数・星・%引き」の形を
    # 商品枠で試し、中央値の動きで判定する。テストが終わったら戻すか
    # 継続かを furu の判断で決める。
    for w in ("レビュー", "星", "★"):
        if w in str(m.get("note") or ""):
            issues.append("一言に証拠数字（%s）が入っている" % w)
            break

    # レベル3に当たる述語が入っていないか。
    # 「〜そう」が付いているかどうかでは判定しない。
    # 「選びやすそう」は仕様の言い換え（レベル2）なので通す。
    for w in LEVEL3_WORDS:
        if w in t:
            mt = re.search(r".{0,16}%s.{0,10}" % re.escape(w), t)
            issues.append("レベル3（性能・効果・未来の推測）: 「%s」"
                          % (mt.group(0).strip() if mt else w))
            break

    if len(t) > 200:
        issues.append("本文が長い（%d字）。親投稿は短く" % len(t))
    return issues


def material(p):
    """商品理解を作るための材料。ここに無いことは書けない。"""
    return {
        "id": p["id"],
        "category": p.get("category"),
        "title": p.get("title"),
        "rawTitle": p.get("rawTitle"),
        "description": p.get("description"),
        "points": p.get("points"),
        "caption": p.get("caption"),
        "price": p.get("price"),
        "listPrice": p.get("listPrice"),
        "freeShipping": "送料無料" in (p.get("tags") or []),
        "reviewCount": p.get("reviewCount"),
        "reviewAverage": p.get("reviewAverage"),
        "unitNote": p.get("unitNote"),
    }


def main():
    args = sys.argv[1:]
    doc = load("products.json") or {}
    products = doc.get("products", [])
    by_id = {p["id"]: p for p in products}

    if "--pending" in args or "--site" in args:
        n = 40
        for a in args:
            if a.isdigit():
                n = int(a)
        # 出す対象は2通りある。
        #
        #   既定（--pending）      投稿の窓に入っている商品。Threads用。
        #                          窓の外に作っても出番が来ないまま終わる。
        #                          実際、25件ぶん無駄に作ったことがある。
        #   --site                 掲載中で商品理解が無いものすべて。サイト用。
        #                          「どんな商品？」はサイトに載っている全部に要る。
        #                          窓で絞ると、そこが埋まらないまま残る。
        #
        # 商品理解はどちらにも使える。分けているのは「どれから作るか」だけ。
        from datetime import datetime, timedelta, timezone
        JST = timezone(timedelta(hours=9))
        cfg = load("config.json") or {}
        days = cfg.get("threads", {}).get("freshDays", 3)
        limit = (datetime.now(JST) - timedelta(days=days)).strftime("%Y-%m-%d")
        site_mode = "--site" in args

        feed = {x["id"]: x for x in (load("assets/data/feed.json", []) or [])}
        todo = []
        for p in products:
            if (p.get("pitch_status") or "pending") != "pending":
                continue
            if site_mode:
                # 掲載していないものは、ページも無いので後回し。
                if p.get("id") not in feed and not p.get("startTime"):
                    continue
            else:
                f = feed.get(p["id"])
                if not f:
                    continue
                if (f.get("at") or "")[:10] < limit:
                    continue
            todo.append(p)

        def off(p):
            lp = p.get("listPrice") or 0
            return round((lp - p["price"]) / lp * 100) if lp > p.get("price", 0) else 0

        if site_mode:
            # 割引の大きいものから。目立つ商品のページから埋まる。
            todo.sort(key=off, reverse=True)
        else:
            todo.sort(key=lambda p: p.get("bumpedAt") or "", reverse=True)

        out = [material(p) for p in todo[:n]]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        if site_mode:
            print("\n// 掲載中で未作成 %d件（うち %d件を出しました）"
                  % (len(todo), len(out)), file=sys.stderr)
            print("// 割引の大きい順。「どんな商品？」はサイトの全商品に要ります。",
                  file=sys.stderr)
        else:
            print("\n// 窓の中で未作成 %d件（うち %d件を出しました）"
                  % (len(todo), len(out)), file=sys.stderr)
            print("// 窓は「載せてから%d日以内」。これより古いものは出番が来ないので出しません。"
                  % days, file=sys.stderr)
        return

    if "--apply" in args:
        i = args.index("--apply")
        if i + 1 >= len(args):
            sys.exit("取り込むファイルを指定してください。")
        made = load(args[i + 1])
        if not made:
            sys.exit("読み込めませんでした: %s" % args[i + 1])
        ok = ng = miss = 0
        report = []
        for m in made:
            pid = m.get("id")
            p = by_id.get(pid)
            if not p:
                miss += 1
                continue
            issues = validate(m, p)
            # 旧形式の締め（cta／cta_text）は取り込まない。
            # 残すと「組み立てが2つある」状態がデータ側に残る。
            body = {k: v for k, v in m.items()
                    if k not in ("id", "cta", "cta_text")}
            p["marketing"] = body
            p["pitch_status"] = "needs_review" if issues else "ready"
            if issues:
                ng += 1
                report.append((pid, p.get("title", "")[:28], issues))
            else:
                ok += 1
        save("products.json", doc)
        print("取り込み: ready %d件 / needs_review %d件 / 見つからず %d件" % (ok, ng, miss))
        if report:
            print("\n見直しが要るもの:")
            for pid, t, issues in report:
                print("  %s %s" % (pid, t))
                for x in issues:
                    print("      - %s" % x)
        return

    if "--check" in args:
        ok = ng = 0
        report = []
        for p in products:
            m = p.get("marketing")
            if not m:
                continue
            issues = validate(m, p)
            p["pitch_status"] = "needs_review" if issues else "ready"
            if issues:
                ng += 1
                report.append((p["id"], p.get("title", "")[:28], issues))
            else:
                ok += 1
        save("products.json", doc)
        print("検査: ready %d件 / needs_review %d件" % (ok, ng))
        for pid, t, issues in report:
            print("  %s %s" % (pid, t))
            for x in issues:
                print("      - %s" % x)
        return

    # 既定は状態の一覧
    import collections
    st = collections.Counter((p.get("pitch_status") or "pending") for p in products)
    print("商品 %d件" % len(products))
    for k in ("ready", "needs_review", "pending"):
        print("  %-13s %d件" % (k, st.get(k, 0)))
    hooks = collections.Counter(
        (p.get("marketing") or {}).get("hook_type")
        for p in products if p.get("marketing"))
    if hooks:
        print("\n入口の型:")
        for k, v in hooks.most_common():
            print("  %-14s %-8s %d件" % (k, HOOK_TYPES.get(k, "?"), v))
    cats = collections.Counter(
        p.get("category") for p in products
        if (p.get("pitch_status") or "pending") == "pending")
    if cats:
        print("\nまだ作っていない売場:")
        for k, v in cats.most_common():
            print("  %-10s %d件" % (k, v))


if __name__ == "__main__":
    main()
