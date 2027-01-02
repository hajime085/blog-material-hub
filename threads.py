#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Threadsへの自動投稿。

XのAPIは2026年2月から従量課金だけになり、URLを含む投稿は1件$0.20。
一方でThreadsのAPIは無料で、1日250投稿まで出せる。
自分のアカウントに出すだけなら、Metaの審査（App Review）も要らない。
開発モードのまま、自分をテスターにして使い続けられる。

貼るのは楽天のアフィリエイトURLではなく、このサイトのページ。
・アフィリエイトリンクは登録済みの自サイト側にあり、
  投稿そのものにはアフィリエイトリンクが含まれない形になる
・サイトに来てもらえれば、他のものも見てもらえる
・楽天はThreadsを認定SNSに入れているので、貼ること自体は問題ない

PR表記は、親投稿の文頭には置かず、リンクを貼る返信に置く
（2026-11-24、furu の指示）。文頭の【PR】で広告と分かる形は
反応が鈍く、@hiyoko_web の形（親は反応だけ、PRはリンク側の
返信で示す）に寄せる。リンクと並べて示すので、隠す形にはしない。

使い方:
    python3 threads.py --dry-run     出すものと文面を見るだけ
    python3 threads.py               実際に投稿する
    python3 threads.py --limit       いまの残り投稿数を見る
"""

import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
JST = timezone(timedelta(hours=9))
API = "https://graph.threads.net/v1.0"
STATE = "threads_posted.json"


def load(name, default=None):
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(name, obj):
    with open(os.path.join(ROOT, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def load_dotenv():
    """.env があれば環境変数として読み込む。
    トークンをコードにもチャットにも残さないための入り口。"""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def credentials():
    load_dotenv()
    uid = os.environ.get("THREADS_USER_ID") or ""
    token = os.environ.get("THREADS_ACCESS_TOKEN") or ""
    if not uid or not token:
        sys.exit(
            "Threadsのトークンが見つかりません。\n\n"
            "  1. https://developers.facebook.com/ でアプリを作る（用途は Threads）\n"
            "  2. Threads API を追加し、自分のアカウントをテスターにする\n"
            "  3. 長期トークン（60日）と、あなたのユーザーIDを取る\n"
            "  4. .env に次の2行を書き込む\n"
            "       THREADS_USER_ID=...\n"
            "       THREADS_ACCESS_TOKEN=...\n\n"
            ".env は .gitignore に入っているのでコミットされません。\n"
            "自動実行に使うときは、GitHubのSecretsにも同じ名前で入れてください。"
        )
    return uid, token


def api(method, path, params, token, retry=0):
    """Threads へ問い合わせる。

    retry を渡すと、向こう側の一時的な不調（5xx）と通信のつまずきだけ
    やり直す。設定の間違い（4xx）はやり直さない。待っても直らない。

    2026-09-12 23:21: 投稿が HTTP 500 で1本落ちた。
    楽天側は 9/8 に「一時的な不調は待つ」を入れたのに、
    Threads 側には何も無かった。同じ形の穴を片側だけ塞いでいた。

    ただし「公開」だけは、ここでやり直してはいけない。
    向こうに届いたあとで返事が失われた場合、やり直すと二重に出る。
    2026-09-04 に一度やっている。publish() で別に面倒を見る。
    """
    params = dict(params or {})
    params["access_token"] = token
    url = "%s/%s" % (API, path.lstrip("/"))
    data = urllib.parse.urlencode(params).encode()
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode(), method="GET")
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("User-Agent", "yasumiru/1.0")
    for attempt in range(retry + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as ex:
            if ex.code < 500 or attempt >= retry:
                raise
            wait = 5 * (attempt + 1)
            print("     （Threadsが %d を返しました。%d秒待ちます）"
                  % (ex.code, wait), file=sys.stderr)
            time.sleep(wait)
        except (urllib.error.URLError, OSError) as ex:
            if attempt >= retry:
                raise
            wait = 5 * (attempt + 1)
            print("     （つながりませんでした: %s。%d秒待ちます）"
                  % (type(ex).__name__, wait), file=sys.stderr)
            time.sleep(wait)


def yen(n):
    return "{:,}".format(int(n))


def recent_posts(uid, token, n=25):
    """アカウントに実際に載っている、直近の投稿。

    手元の記録ではなくアカウントを見る。記録は押せないことがある。
    8/29 は 14:00 に出した記録が push できず、次の回が
    「まだ出していない」と読んで同じ知識投稿をもう一度出した。
    記録が欠けても、アカウントを見ていれば気づける。
    """
    # 一度の失敗で None を返すと、呼び出し側の重複よけが丸ごと止まる。
    # 「見えなかった」と「重複が無かった」が同じ扱いになり、
    # 通信が1回つまずいただけで同じ投稿がもう一度出る。
    # 2026-09-04 の重複は、これが引き金だった可能性が高い。
    # 数回やり直してから、それでも駄目なときだけ None を返す。
    for attempt in range(3):
        try:
            d = api("GET", "%s/threads" % uid,
                    {"fields": "id,timestamp,text", "limit": n}, token,
                    retry=1)
            return d.get("data") or []
        except Exception as ex:                               # noqa: BLE001
            if attempt == 2:
                print("  自分の投稿を見に行けませんでした: %s" % ex,
                      file=sys.stderr)
                return None
            time.sleep(3 * (attempt + 1))


def head_of(text):
    """見比べ用に、投稿の頭のほうをならして取り出す。

    1行目だけで比べると、毎回同じ見出しを使う投稿を
    「重複」と誤って弾く。「楽天のイベント予定」がそれで、
    中身は毎回違うのに1行目は必ず同じになる。
    改行をつめた先頭100字で比べる。ここまで一致していれば、
    同じ知識・同じ商品と見てよい。
    """
    t = (text or "").replace("【PR】", "")
    t = " ".join(t.split())          # 改行と連続する空白をつめる
    return t[:100]


def publishing_limit(uid, token):
    """いま何件出せるか。上限は1日250件だが、無駄に近づかない。"""
    try:
        d = api("GET", "%s/threads_publishing_limit" % uid,
                {"fields": "quota_usage,config"}, token)
        row = (d.get("data") or [{}])[0]
        used = row.get("quota_usage", 0)
        total = (row.get("config") or {}).get("quota_total", 250)
        return used, total
    except Exception as ex:                               # noqa: BLE001
        print("  残り投稿数を取れませんでした: %s" % ex, file=sys.stderr)
        return None, None


# ---------------------------------------------------------------- 文面

# 商品投稿の組み立て（2026-11-13 全面作り直し。旧形は 2026-11-10）。
#
# 2026-11-10 の形（第一声→本文→事実ブロック→締めの問い）で
# 実物の投稿を並べて確かめた結果（threads-copy-reaudit-20261113.md）：
# いいねは全件0で、テキストだけの商品紹介という型そのものが
# 規模を問わず届いていなかった。勝ち側は「写真＋本人の出来事＋
# 損得判定」で、1行目は書き手の反応、事実は後ろに添えるだけ。
# furu の決定で、文面は「生の反応＋商品名と価格＋短い一言」に変えた。
#
#   入口 … 価格を見たときの生の反応（mk2.hook）。口語で短く。
#          観測者然とした言い回し（「観測60日の最安値」等）は出さない。
#   価格 … 組み立て側が feed の実測で作る。いつもの値段（比較価格）との
#          差が一言で言えるときだけ添える。
#   締め … 短い一言（mk2.note）。問いは付けない。
#
# 事実ブロック（送料・レビュー件数・星・締切）は付けない。
# 数字は、組み立て側が feed の実測から作る価格の行にだけ置く。
# 商品理解の文（hook・note）には金額も件数も書かない（pitch.py で検査）。
#
# 入口の型（pitch.py の HOOK_TYPES と対応）。何への反応かの分類だけに使う。
# 件数への第一声（count）は、件数を文面に出さない形になったので廃止した。
NEW_HOOK_TYPES = ("price", "look", "scene")


# セールの間だけ、商品リンクを楽天へ直接つなぐ。
#
# 2026-09-04: サイトの実訪問は1日9アクセスしかなかった。
# 「投稿 → 返信のリンク → サイトの商品ページ → 楽天ボタン」の4段で、
# 楽天まで届いたのは1日1件。サイトを1枚はさむ意味が薄い。
# セール中は鮮度がすべてなので、間を抜いて直接つなぐ。
#
# 期間が過ぎたら自動でサイト経由に戻る。
# 手で戻す作りにすると、戻し忘れてそのままになる。


def sale_now(now=None):
    """いま、楽天のセール（スーパーSALE・お買い物マラソン）の期間か。

    2026-09-20: 期間を「2026-09-11 01:59」と直書きしていたため、
    9/11に終わったあと、9/19 20:00 からのお買い物マラソンでも
    速報（安い順・楽天へ直接リンク・山場の10分おき）が働かなかった。
    利用者から「セール時のように商品を速報的に流す作業を継続させて」と指示。

    events.json に「確定」で書いたセール・マラソンの期間を見る。
    次のセールを events.json に足せば、コードを触らずに速報が働く。
    """
    return active_event(now) is not None


def link_policy():
    """返信のリンクを、いまどう決めるか。learnings.json の試しに従う。

      "split"  試しが走っている。商品ごとに半分ずつ振り分ける
      "direct" / "site"  決着した。勝ったほうに揃える

    2026-09-28: 直接リンクはセールの時だけ入れていたので、
    効いたのかセールが効いたのか分からなかった。
    同じ期間の中で半分ずつ出して、クリック数で決める（exp-010）。
    決着したら、コードを触らずに勝ったほうへ揃う。
    """
    return ab_policy("link_arm", "direct")


def ab_policy(field, default):
    """learnings.json の、field を振り分ける試しの状態。

    走っていれば "split"、決着していれば勝った側、無ければ default。
    """
    led = load("learnings.json", {}) or {}
    for e in led.get("experiments", []):
        ab = e.get("ab") or {}
        if ab.get("field") != field:
            continue
        if e.get("status") == "running":
            return "split"
        if e.get("winner") in (ab.get("arms") or []):
            return e["winner"]
    return default


def link_arm(p, policy=None):
    """この商品を、楽天へ直接つなぐか（direct）、サイトへ送るか（site）。

    振り分けは商品IDで決める。同じ商品はいつも同じ側に出るので、
    リンクごとのクリック数を、そのまま側ごとに足せる。
    投稿の順で交互にすると、同じ商品が両側に出て数が混ざる。
    """
    policy = policy or link_policy()
    if policy != "split":
        return policy
    h = int(hashlib.md5(p["id"].encode("utf-8")).hexdigest(), 16)
    return "direct" if h % 2 == 0 else "site"



def afid(url):
    """楽天アフィリリンクに計測ID（yasumiru）を差し込む（2026-12-03 導入）。

    チャネル帰属のため。既に付いている場合と hb.afl 形式でない場合は
    そのまま返す。
    """
    if not url or "_RTLink162012" in url:
        return url
    return re.sub(r"(hb\.afl\.rakuten\.co\.jp/hgc/[^/?]+)/?(\?pc=)",
                  r"\1/_RTLink162012\2", url, count=1)

def link_for(p, site, policy=None):
    """返信に貼るリンク。楽天へ直接か、サイトの商品ページか。

    2026-09-28: セール中だけ楽天へ直接、それ以外はサイトへ、という作りで、
    どちらが良いのかを一度も比べていなかった。
    いまは link_arm() が決める。楽天の転送URLが無い商品はサイトへ送る。
    """
    url = (p.get("url") or "").strip()
    if (link_arm(p, policy) == "direct"
            and url.startswith("https://hb.afl.rakuten.co.jp/")):
        return "※PR\n" + afid(url)
    # PR表記はリンクを貼る返信に置く（2026-11-24、furu の指示）。
    # 親投稿の文頭には置かない。サイト経由のリンクでも同じ。
    return "※PR\n%s/p/%s/" % (site, p["id"])


def _price_line(p, mk):
    """価格の行。商品名＋現在価格に、必要なら比較価格（いつもの値段）を添える。

    pattern_v4 とツリー型（exp-012）の両方がここを使う。
    別々に書くと、どちらかだけ直して片方が古いままになる。
    """
    line = "%s%s円だって。" % (mk["name"].strip(), yen(p["pr"]))
    if p.get("lp") and p["lp"] > p["pr"]:
        line += "いつもは%s円くらいするやつ。" % yen(p["lp"])
    return line


def compose_product(p, site, pr, reply_link=False, ev=None, seq=0, fact=None):
    """商品の投稿文（2026-11-13 の標準形）。

    組み立ては1つだけに決める。形を投稿ごとに変えると、
    何が効いたのか分からなくなる。変えるのは中身（反応と一言）で、
    骨格は固定する。全体で3〜4行に収める。

        反応（hook）             … 価格を見たときの生の反応。口語で短く
                                  （PR表記は文頭に置かず、リンク側の返信に置く）
        商品名＋現在価格         … 組み立て側が feed の実測で作る。
                                   いつもの値段（比較価格）との差が
                                   一言で言えるときだけ添える
        一言（note）             … 特徴や良さを、口語で一言

    締めの問いと、事実ブロック（送料・レビュー件数・星・締切）は付けない。
    数字は、組み立て側が feed の実測から作る価格の行にだけ置く。

    fact は再掲のときの「前回と違う事実」（値下げ・最安値への復帰・
    セール開始）。案Aの決まりで、再掲では必ず1行目に置く。
    その場合は反応を2行目に回す。
    """
    mk = p.get("mk2") or None
    if mk and mk.get("hook") and (mk.get("name") or "").strip() \
            and (mk.get("note") or "").strip():
        # 事前に作って、決まりに照らして通した商品理解を使う。
        # 声の調子は、ここで決めてある。
        # 投稿するときに考えると毎回ぶれるし、確かめる機会もない。
        if fact:
            lines = [fact, mk["hook"]]
        else:
            lines = [mk["hook"]]

        # 価格の行は、組み立て側が feed の実測で作る。
        # 商品理解の文に金額を書かせないのは、値段が動いたときに
        # 古い金額がそのまま外へ出る事故を防ぐため（2026-08-31）。
        lines.append(_price_line(p, mk))

        lines.append(mk["note"].strip())
        body = "\n".join(lines)
        url = link_for(p, site)
        if reply_link:
            return body, url
        return body + "\n\n" + url, None

    # 商品理解の無い商品、反応・一言の無い商品は、pick() が候補から外している。
    # ここへは来ない。来たら、それは決まりが壊れている合図なので、
    # 黙って別の形で出さずに、出さないことを選ぶ。
    #
    # 以前はここに「キャプション＋商品名」の古い道や、
    # 締めのローテーションに落ちる道が残っていた。
    # 使わない道を残すと、条件が外れた拍子にそこへ落ちて
    # 旧い形の投稿が出る（2026-08-31 に実際に起きた）。
    # 使わなくなった道は残さない。残せば、いつか落ちる。
    return None, None


# ---------------------------------------------------- ツリー型の試し（exp-012）
#
# 2026-11-18: 別アカウント @hiyoko_web で、親投稿で宿の名前を伏せ、
# 自分のリプで名前とリンクを明かす形が、通常形より表示が伸びた（親1,455表示）。
# 同じ骨組みを商品投稿でも確かめる。
#
# 材料は pattern_v4 と同じ（hook・name・note・リンク）。
# 新しい文は作らない。親とリプのどちらに置くかだけを変える。
#
#     親  … hook だけ（商品名は出さない。PR表記も置かない）
#     リプ … 価格の行（_price_line） ＋ 特徴を短く1行ずつ（最大3行）
#            ＋ note ＋ 「▼商品ページはここ」 ＋ ※PR ＋ リンク
#            （ひよこ・楽天トラベルの型Bの実物の並び。2026-11-20 見直し）
#
# config.json の threads.treeTest が false のときは一切さわらない
# （即時停止スイッチ）。


def tree_eligible(p):
    """この商品を、ツリー型で出してよいか。

    手当たり次第には試さない。伏せる意味が無い商品は外す。
    再掲でもよい。事実の行は親ではなくリプに置くので、
    親の「反応だけ」という骨組みと両立する（2026-11-22 見直し。
    以前は再掲を全部外していて、セール期は再掲ばかりになり
    テストが1本も出なかった）。
    """
    mk = p.get("mk2") or {}
    name = (mk.get("name") or "").strip()
    hook = (mk.get("hook") or "").strip()
    if not hook or not name:
        return False
    if name in hook:
        # 反応の文に商品名がそのまま入っていると、伏せる意味が無い。
        return False
    return True


def compose_product_tree(p, site, pr, fact=None):
    """ツリー型の組み立て。親で名前を伏せ、リプで明かす。

    tree_eligible() で通った商品にだけ使う。
    リプの並びは、ひよこ（楽天トラベル）の型Bの実物に寄せる
    （2026-11-20、furu の指示）：名前と価格を明かし、特徴を
    短く1行ずつ置いて、一言で締め、案内の一行を置いてから
    リンクを貼る。特徴は最大3行まで。送料無料は文面に出さない
    決まり（証拠数字と同じ扱い）なので特徴からも除く。
    再掲の事実（fact）があるときは、価格の行の次に置く。
    親は反応だけに保ち、事実はリプで明かす側に回す。
    """
    mk = p.get("mk2") or {}
    parent = mk["hook"].strip()
    lines = [_price_line(p, mk)]
    if fact:
        lines.append(fact.strip())
    feats = [f.strip() for f in (mk.get("features") or [])
             if f and f.strip() and "送料無料" not in f]
    lines += feats[:3]
    lines.append(mk["note"].strip())
    lines += ["▼商品ページはここ", link_for(p, site)]
    return parent, "\n".join(lines)


def apply_tree_test(pools, items, trigs, posted, hour, kind, site, pr, th):
    """商品投稿はツリー型を主形にする（2026-11-23、furu 指示）。

    親で商品名を伏せて強い反応だけを置き、リプで名前・価格・
    リンクを明かす形。サイトへ送るよりツリー型のほうが
    クリックを稼げるという判断で、1日1枠のテストから
    主形に切り替えた。
    候補を先頭から順に見て、最初に適格（商品理解がある／
    反応の文に商品名が入っていない）な商品を、商品プールの
    先頭に据えてツリー型で出す。商品が埋め合わせで出る枠でも
    同じにする。適格な商品が無いときは通常形のまま。
    treeTest が false なら完全に無効（即時停止スイッチ）。
    """
    if not th.get("treeTest"):
        return
    state = posted.setdefault("tree_test", {})
    # この pick でツリー型にしたかどうかは、毎回ここで決め直す。
    # 前の回の記録が残っていると、通常形で出した投稿を
    # ツリー型と誤って記録してしまう。
    state["date"] = datetime.now(JST).strftime("%Y-%m-%d")
    state["done"] = False
    state["form_key"] = None
    if not items:
        return
    for p in items:
        if not tree_eligible(p):
            continue
        key = "product:" + p["id"]
        body, reply = compose_product_tree(p, site, pr,
                                           fact=trigs.get(p["id"]))
        for j, (k2, _pair) in enumerate(pools["product"]):
            if k2 == key:
                pools["product"].pop(j)
                break
        pools["product"].insert(0, (key, (body, reply)))
        state["done"] = True
        state["form_key"] = key
        return


def compose_guide(g, site, pr, reply_link=False):
    """攻略ガイドの案内。

    ここに【PR】は付けない。
    この投稿にアフィリエイトリンクは含まれておらず、
    リンク先は自分のサイトの記事で、特定の商品を勧めてもいない。
    仕組みの解説に広告の印を付けると、実態より広告寄りに見せることになる。
    それはそれで正確でない。

    ステマ規制の名宛人は「商品・サービスを供給する事業者」であって、
    紹介する側ではない。楽天のガイドラインが求めているのも
    「アフィリエイトリンクを掲載する投稿」へのPR表示。

    商品の投稿には付ける。あちらは値段を出して買いに誘導するので、
    実質的に広告そのものになる。
    """
    url = "%s%s" % (site, g["path"])
    body = "\n".join([g["title"], "", g["lead"]])
    if reply_link:
        return body, url
    return body + "\n\n" + url, None


def compose_page(page, site, pr, reply_link=False):
    """セールの案内。理由は compose_guide と同じで、PRは付けない。"""
    url = page.get("url") or "%s%s" % (site, page["path"])
    body = "\n".join([page["title"], "", page["lead"]])
    if reply_link:
        return body, url
    return body + "\n\n" + url, None


# ---------------------------------------------------------------- 何を出すか

def guide_posts(site):
    """攻略ガイドの記事。商品より読み物として届きやすい。

    リード文は記事ごとに手で書く。description をそのまま使うと
    検索向けの文章になり、読ませる文にならない。
    """
    return [
        {"key": "guide:price-trick",
         "title": "その「◯%OFF」、本当ですか。",
         "lead": "安く見えて安くない商品には、はっきりした型があります。\n"
                 "毎日800件ほど見て弾いていると、5つに絞れました。\n\n"
                 "だいたい、商品名を読むだけで見抜けます。\n\n"
                 "引っかかったこと、ないですか？",
         "path": "/guide/price-trick/"},
        {"key": "guide:marathon",
         "title": "10店舗、目指さなくていいです。",
         "lead": "買いまわりは1ショップ税込1,000円以上で1カウント。\n"
                 "でも「あと1店舗」に意味があるかは、その人の総額しだい。\n\n"
                 "足したせいで損することも、普通にあります。\n\n"
                 "計算しないで足してませんか？",
         "path": "/guide/rakuten-marathon/"},
        {"key": "guide:super-sale",
         "title": "スーパーSALE、行き当たりばったりで買ってません？",
         "lead": "買いまわりの条件、クーポンの併用、ポイントの上限。\n"
                 "つまずくところは、だいたい決まっています。\n\n"
                 "そのまま真似できる手順にしました。",
         "path": "/guide/rakuten-super-sale/"},
    ]


def event_posts(site, ev, n_kaimawari):
    """開催中のセール向け。イベントの外では出さない。

    ただし速報（flash）だけは例外：セール開始前の告知
    （事前エントリー開始など）も意味があるので、開催中に
    かかわらず events.json 全体から拾う（2026-11-28 追加。
    それまでは開催中イベントの flash しか読めず、開始前の
    告知が出せなかった）。"""
    out = []
    if ev:
        out.append({
        "key": "page:kaimawari:%s" % ev["start"][:10],
        "title": "買いまわりに使えるもの",
        "lead": "1ショップ税込1,000円以上で1カウント。送料は判定に入りません。\n"
                "1,000円＋送料590円より、1,200円の送料無料のほうが安くて同じ1カウントです。\n"
                "1,000円以上かつ送料無料のものだけ%d件集めました。"
                "別々の店から1つずつ選ぶ組み方も出しています。" % n_kaimawari,
        "path": "/kaimawari/"})
    # 期限つきの速報（flash）。先着順のクーポンのように、
    # 始まった直後に知らせる意味があるものだけを入れる。
    # 条件は楽天公式で確認できた範囲だけを書く（events.json の
    # flash に _source で出どころを残す）。期間の外では出さない。
    # 置き場所は events.json のトップレベルでも、各イベントの
    # flash でもよい（両方を見る）。
    now = datetime.now(JST).replace(tzinfo=None)
    doc = load("events.json", {}) or {}
    flashes = list(doc.get("flash") or [])
    for e in doc.get("events", []):
        flashes += e.get("flash") or []
    for f in flashes:
        try:
            a = datetime.strptime(f["from"][:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime(f["until"][:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError, TypeError):
            continue
        if a <= now <= b:
            out.append({"key": "flash:%s" % f["id"],
                        "title": f["title"], "lead": f["lead"],
                        "url": f.get("url", ""),
                        # 文面指定つきの速報（2026-11-29、ヒオリエの
                        # 値上げ告知が初例）。parent / reply があれば、
                        # compose_page の「title＋lead／返信はURLだけ」
                        # では作れない形（親は一言だけ、返信に商品情報と
                        # ※PR を入れるツリー型）をそのまま出す。
                        "parent": f.get("parent"),
                        "reply": f.get("reply")})
    return out


def event_notice_posts(site, reply_link=False, now=None):
    """開催中・開始直前の確定イベントの告知。日替わりで1本。

    予定の投稿（schedule_post）は日程の一覧で、間隔の門があるため
    実質1日1本まで。イベント週に19時・14時枠を告知へ振り替えても、
    候補が空では商品に落ちる（2027-01-01 夜に実証：14時台が予定を
    使い切り、振り替えた19:20は商品になった）。催しそのものの中身
    （events.json の note。裏取り済みの事実だけ）を日替わりキーで
    候補に足し、告知の材料を確保する。

    窓は開始48時間前〜終了までの全期間。開始後3日で切ると、長い
    催しの中盤（初売りなら1/5〜1/12）に告知材料が空になり、19時
    振替が再び空振りする（2027-01-02 実測で判明）。

    note の鮮度で切る：エントリー受付（entryEnd）を過ぎたら、note
    には終了済みの企画（新春ポイントアップ祭など）が現在形で残る
    ため出さず、残り日数の短い文面に差し替える。締切（deadline）
    は特集のカウントダウン側で扱うので入れない。
    """
    if now is None:
        now = datetime.now(JST).replace(tzinfo=None)
    out = []
    for a, b, ev in _confirmed_events():
        if ev.get("kind") == "deadline":
            continue
        if not (a - timedelta(hours=48) <= now <= b):
            continue
        name = ev.get("name") or ""
        note = (ev.get("note") or "").strip()
        if not name or not note:
            continue
        if now < a:
            title = "%sは、%d月%d日 %02d:%02dからです。" % (
                name, a.month, a.day, a.hour, a.minute)
            lead = note
        else:
            title = "%s、開催中です（%d月%d日 %02d:%02dまで）。" % (
                name, b.month, b.day, b.hour, b.minute)
            entry_end = _ev_dt(ev.get("entryEnd"), end=True)
            if entry_end and now > entry_end:
                days = (b.date() - now.date()).days
                lead = "終了まであと%d日です。" % days if days > 0 \
                    else "今日が最終日です。"
            else:
                lead = note
        x = {"key": "notice:%s:%s" % (name, now.strftime("%Y-%m-%d")),
             "title": title, "lead": lead,
             "path": schedule_link([(a, b, ev)])}
        out.append((x["key"], compose_page(x, site, "", reply_link)))
    return out


def active_event(now=None):
    doc = load("events.json", {}) or {}
    if now is None:
        now = datetime.now(JST)
    now = now.replace(tzinfo=None)
    for ev in doc.get("events", []):
        if ev.get("status") != "確定" or ev.get("kind") not in ("marathon", "sale"):
            continue
        try:
            a = datetime.strptime(ev["start"][:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime((ev.get("end") or ev["start"])[:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        if a <= now <= b:
            return ev
    return None



# ---------------------------------------------------------------- リンクなしの投稿

def _tip_stale_by_text(t, today=None):
    """本文に書かれた日付が過ぎていたら、期限切れとして扱う。

    until の付け忘れで、終わったセールの豆知識が何か月も
    出続けた事故（2026-11、8月27日の文面が11月に出た）の安全網。
    日付は「その出来事の日」として読む。2日までは余韻として許す。
    """
    if today is None:
        today = datetime.now(JST).date()
    text = (t.get("title") or "") + (t.get("body") or "")
    for m in re.finditer(r"(\d{1,2})月(\d{1,2})日", text):
        mo, da = int(m.group(1)), int(m.group(2))
        try:
            d = datetime(today.year, mo, da).date()
        except ValueError:
            continue
        if (d - today).days > 60:
            # 年明けに去年の日付を読む場合（12月の文面を1月に読む等）。
            try:
                d = datetime(today.year - 1, mo, da).date()
            except ValueError:
                continue
        if (today - d).days >= 2:
            return True
    return False


def tip_posts():
    """リンクなしの知識。tips.json から読む。

    コードの中に持たないのは、書き足すのが仕事だから。
    ファイルを開いて1つ足すだけで済むようにしておく。

    書いてよいのは、自分の記事で確かめた事実だけ。
    使っていない商品の感想や、根拠のない数字は書かない。
    """
    doc = load("tips.json", {}) or {}
    rows = doc.get("tips") or []
    return [{"key": "tip:%02d" % i, "title": t.get("title", ""),
             "lead": t.get("body", ""), "cat": t.get("cat", ""),
             "to": t.get("to", "")}
            for i, t in enumerate(rows) if t.get("title")
            # 日付を書いたものは、その日を過ぎたら出さない（tips.json の until）。
            and (t.get("until") or "9999") >= datetime.now(JST).strftime("%Y-%m-%d")
            # until の付け忘れ対策。本文の日付が過ぎていたら出さない。
            and not _tip_stale_by_text(t)]


# 予定の投稿を、次に出すまで何日あけるか。
#
# 2026-09-07: 予定の投稿は中央値110、ほかの型は11だった。
# ただし n=5 で、自分たちで決めた「8件に満たない差は分からない」に届かない。
# 同じ7時に出している豆知識と比べると3.1倍で、10倍ではない。
# 判断するには件数が要る。件数を増やす唯一の方法が、頻度を上げること。
# 3日 → 2日（exp-006）→ 9/21、表示の中央値16で目標40に届かず3日へ戻した。
SCHEDULE_GAP_DAYS = 3


def _window_active(b, day=None):
    """{from, to} の期間設定が、その日を含んでいれば True。

    日付が読めない設定は「効いていない」として扱う。
    壊れた設定で告知が止まったり、逆に増量が暴走したりしないように。
    """
    if day is None:
        day = datetime.now(JST).date()
    try:
        a = datetime.strptime(b["from"], "%Y-%m-%d").date()
        z = datetime.strptime(b["to"], "%Y-%m-%d").date()
    except (KeyError, ValueError, TypeError):
        return False
    return a <= day <= z


def sale_boost(th, day=None):
    """セール期の告知増量（config の threads.saleBoost）が効いていればそれを返す。

    期間の外では None。通常運転には何も足さない。
    期間が終われば、放っておいても通常に戻る。
    """
    b = (th or {}).get("saleBoost") or {}
    if not b.get("slots"):
        return None
    return b if _window_active(b, day) else None


def pre_boost(th, day=None):
    """増量の直前（config の threads.preBoost）が効いていればそれを返す。

    saleBoost と同形の窓だが、こちらは枠を変えない。
    予定の投稿の間隔だけを、通常より少し詰める。
    """
    b = (th or {}).get("preBoost") or {}
    if not b.get("scheduleGapDays"):
        return None
    return b if _window_active(b, day) else None


def schedule_gap_days(th, day=None):
    """その日の、予定の投稿の間隔（日）。

    増量中は saleBoost の値、直前は preBoost の値、それ以外は既定の3日。
    2026-11-12: ブラックフライデーが近づくにつれ残り日数の情報価値が
    上がるので、増量の開始（11/20）を待たずに間隔を詰める（furu 承認）。
    """
    b = sale_boost(th, day)
    if b:
        return int(b.get("scheduleGapDays", SCHEDULE_GAP_DAYS))
    p = pre_boost(th, day)
    if p:
        return int(p.get("scheduleGapDays", SCHEDULE_GAP_DAYS))
    # 確定イベントのある週は、予定の投稿を1日間隔まで詰める
    # （2027-01-01 furu 委任の枠振替とセット。19時・14時枠を告知に
    # 振り替えても、間隔の門で告知の候補自体が空では意味がない。
    # 残り日数が日替わりで変わるので、毎日出す価値がある）。
    if event_week():
        return 1
    return SCHEDULE_GAP_DAYS


def _confirmed_events():
    """events.json の確定イベント（開始・終了つき）だけを返す。

    枠の振替判定用（2027-01-01 furu 委任）。「予想」の日程では
    振り替えない。発表されていない日程を前提に編成を変えるのは、
    告知文で予想を確定のように書くのと同じことになる。
    kind=campaign（初売りのような買いまわりでない催し）も数える。
    買いまわり案内（active_event）は従来どおり sale/marathon だけ。
    """
    doc = load("events.json", {}) or {}
    out = []
    for ev in doc.get("events", []):
        if ev.get("status") != "確定":
            continue
        if ev.get("kind") not in ("sale", "marathon", "deadline", "campaign"):
            continue
        try:
            a = datetime.strptime(ev["start"][:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime((ev.get("end") or ev["start"])[:16],
                                  "%Y-%m-%d %H:%M")
        except (ValueError, KeyError, TypeError):
            continue
        out.append((a, b, ev))
    return out


def event_week(now=None):
    """確定イベントのある週か。開催中か、7日以内に始まるものがあるか。"""
    now = (now or datetime.now(JST)).replace(tzinfo=None)
    horizon = now + timedelta(days=7)
    return any(a <= horizon and b >= now for a, b, _ev in _confirmed_events())


def milestone_within(hours=48, now=None):
    """確定イベントの開始が hours 時間以内に迫っているか。"""
    now = (now or datetime.now(JST)).replace(tzinfo=None)
    return any(now < a <= now + timedelta(hours=hours)
               for a, _b, _ev in _confirmed_events())


def report_recent(posted, days=6):
    """直近 days 日以内に観測報告を出したか（週1回に絞る判定用）。"""
    now = datetime.now(JST).replace(tzinfo=None)
    for x in reversed(posted.get("log") or []):
        if x.get("failed") or x.get("kind") != "report":
            continue
        try:
            t = datetime.strptime(x["at"], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        return (now - t).total_seconds() < days * 86400
    return False


def schedule_recent(posted, days=SCHEDULE_GAP_DAYS):
    """最近この型を出したか。予定の投稿が続けざまに並ぶのを避ける。"""
    now = datetime.now(JST).replace(tzinfo=None)
    for x in reversed(posted.get("log") or []):
        if x.get("failed"):
            continue          # 出せなかったものは「出した」に数えない
        if not str(x.get("key", "")).startswith("schedule:"):
            continue
        try:
            t = datetime.strptime(x["at"], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        return (now - t).total_seconds() < days * 86400
    return False


def schedule_link(rows):
    """予定の投稿の返信に付ける行き先。いちばん近いイベントに合わせる。

    2026-11-11: それまで予定の投稿はリンク無しで出ていた。
    いちばん見られている型（表示の中央値60回）に受け皿が無く、
    クリックが週9件に留まっていた。行き先は「その回の買い方」が
    読める場所にする。合う読み物が無いときは、安く見える仕組みを
    暴くガイド（既存の文面で「買い方はこちら」と案内している先）。
    """
    if not rows:
        return "/guide/price-trick/"
    _a, _b, ev = rows[0]
    name = ev.get("name", "")
    if "スーパーSALE" in name:
        return "/guide/rakuten-super-sale/"
    if "ブラックフライデー" in name:
        return "/event/blackfriday/"
    if ev.get("kind") == "marathon" or "マラソン" in name or "大感謝祭" in name:
        return "/guide/rakuten-marathon/"
    return "/guide/price-trick/"


WEEKDAYS = "月火水木金土日"


def sale_memo(rows):
    """セール日程だけの短いメモ。告知の末尾に付ける（2026-11-14 の型）。

    型の学習（threads-format-learning 台帳 2026-11-14）で、伸びている
    投稿は「日程メモ」のような一覧で締めていて、保存されやすいことが
    分かった。詳しい予定（上の本文）は締切（ケーキ早割など）も混ざる
    ので、セールとマラソンだけを、日付と名前だけの短い形で別に添える。
    furu の指示で、その日のうちに型へ入れた。

    確定／予想の区別は1件ごとに付ける。本文側の断り書きと同じ扱い。
    """
    picked = [(a, b, ev) for a, b, ev in rows
              if ev.get("kind") in ("sale", "marathon")][:3]
    if not picked:
        return ""
    lines = ["セール日程メモ"]
    for a, b, ev in picked:
        name = ev["name"]
        if name.startswith("楽天"):
            name = name[2:]
        lines.append("・%d月%d日（%s）〜%d月%d日（%s） %s（%s）" % (
            a.month, a.day, WEEKDAYS[a.weekday()],
            b.month, b.day, WEEKDAYS[b.weekday()],
            name, ev.get("status") or "予想"))
    return "\n".join(lines)


# Threads の投稿上限。本文はこれに収める。
# 向こうの数え方とこちらの len() がずれる場合に備え、少し余して使う。
POST_LIMIT = 500
POST_MARGIN = 5


def campaign_digest(rows, base_len=0, now=None):
    """公式キャンペーンの要点まとめ。告知の本文と日程メモのあいだに添える。

    2026-11-14: furu の指示で、楽天公式が発表したキャンペーン情報は
    先取りして発信することになった。材料は events.json の campaignDigest
    に持ち、ここは「有効な材料があれば、収まる分だけ付ける」だけをする。

    載せるのは公式発表済みの事実だけ。未発表の詳細（クーポンの対象店舗や
    条件など）は書かない。「最大47.5倍」のような合算の最大値も使わない
    （材料側で入れない決まり。_source に理由を残してある）。

    期限と範囲:
    - until（日付）を過ぎたら付けない。イベントが始まったら、
      「開始前のまとめ」は役目を終えたので付けない。
    - 対象は、告知の本文に出ている先頭3件のイベントだけ。

    文字数:
    - 投稿の上限 POST_LIMIT に収まるよう、優先度順に詰めていき、
      収まらなくなった行のところで打ち切る（それより優先度の低い行は
      短くても入れない。優先度の意味を崩さないため）。
      行を途中まで入れるようなこともしない。
    - 優先度1の行（エントリー受付中と、後からでも対象になる話）だけは
      必ず残す。これが入らないほど本文が長い場合は、材料を見直すこと。
    base_len は、呼び出し側が「このブロックの前後に来る分の長さ」を渡す。
    """
    if now is None:
        now = datetime.now(JST).replace(tzinfo=None)
    today = now.strftime("%Y-%m-%d")
    for a, _b, ev in rows[:3]:
        d = ev.get("campaignDigest") or {}
        raw = d.get("lines") or []
        if not raw:
            continue
        if (d.get("until") or "") and today > str(d["until"])[:10]:
            continue
        if now >= a:
            continue
        texts = []
        for x in sorted(raw, key=lambda y: y.get("priority", 999)
                        if isinstance(y, dict) else 999):
            t = (x.get("text") if isinstance(x, dict) else x) or ""
            t = str(t).strip()
            if t:
                texts.append(t)
        if not texts:
            continue
        title = d.get("title") or "公式情報まとめ"
        room = POST_LIMIT - POST_MARGIN - base_len - len("\n\n") - len(title)
        picked = []
        for i, t in enumerate(texts):
            cost = len("\n・") + len(t)
            if i and cost > room:
                break
            picked.append(t)
            room -= cost
        return "\n".join([title] + ["・" + t for t in picked])
    return ""


def schedule_post():
    """次に来るイベントの予定。本文にはリンクを入れず、返信で案内する。

    「予想」の日程は予想と明記する。
    発表前の日程を確定のように書くのは、
    このサイトが批判している「安く見えて安くない」と同じことになる。
    """
    doc = load("events.json", {}) or {}
    now = datetime.now(JST).replace(tzinfo=None)
    rows = []
    for ev in doc.get("events", []):
        try:
            a = datetime.strptime(ev["start"][:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime((ev.get("end") or ev["start"])[:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        if b < now:
            continue
        rows.append((a, b, ev))
    if not rows:
        # 予定が1つも無いときに黙るのは、いちばん見られている型を
        # 自分で止めることになる。
        #
        # 2026-09-11: スーパーSALEが終わった時点で events.json の予定が
        # 空になり、予定の投稿（中央値110、いちばん強い型）が沈黙した。
        # 翌日まで誰も気づかなかった。
        #
        # 楽天がまだ次を出していないなら、それをそのまま言う。
        # 無い日程を予想で埋めるより、「まだ出ていない」ほうが正しい。
        return [{
            "key": "schedule:%s" % now.strftime("%Y-W%W-%w"),
            "to": "/guide/price-trick/",
            "title": "楽天のイベント予定",
            "lead": ("いま開催中のセールはありません。\n"
                     "次の日程は、楽天からまだ発表されていません。\n\n"
                     "発表されたらここに載せます。\n"
                     "セールを待つあいだの買い方は、こちらにまとめてあります。"),
        }]
    rows.sort()

    def fmt(d):
        return "%d月%d日 %02d:%02d" % (d.month, d.day, d.hour, d.minute)

    lines = []
    guess = False
    for a, b, ev in rows[:3]:
        mark = ""
        if ev.get("status") != "確定":
            mark = "（予想）"
            guess = True
        state = ("開催中" if a <= now <= b
                 else "あと%d日" % max(0, (a.date() - now.date()).days))
        lines.append("・%s%s\n  %s 〜 %s（%s）" % (ev["name"], mark, fmt(a), fmt(b), state))

    # エントリーが先に始まるイベントは、始まるのを待つ必要がない。
    # ここを言わないと「まだ先の話」に見えて、当日まで何もしないことになる。
    entry = None
    for a, b, ev in rows[:3]:
        try:
            es = datetime.strptime(ev["entryStart"][:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError, TypeError):
            continue
        if es <= now < a:
            entry = ev
            break

    tail = []
    if entry:
        tail.append("%sのエントリーは、もう始まっています。" % entry["name"])
        cap = entry.get("pointCap")
        if cap:
            tail.append("押すだけ、無料、10秒。")
            tail.append("ちなみに買いまわりの上限は%s。" % ("%s,%03dポイント" % (cap // 1000, cap % 1000)
                                                if cap >= 1000 else "%dポイント" % cap))
        tail.append("")
        tail.append("開始してから慌てる人、多いんですよね。")
    if guess:
        tail.append("予想と書いたものは、まだ楽天が発表していない日程です。"
                    "過去の傾向からの見込みなので、変わることがあります。")

    # 日付ごとに鍵を作ると、日をまたいだ直後にほぼ同じ内容がもう一度出る。
    # 予定はそう頻繁に変わらないので、間隔を空ける。
    key = "schedule:%s" % now.strftime("%Y-W%W-%w")
    body = "\n".join(lines)
    if tail:
        body += "\n\n" + "\n".join(tail)
    memo = sale_memo(rows)
    # 公式情報まとめは日程メモより前に置く（新しい公式情報のほうが、
    # 日程の言い直しより読む価値がある）。文字数の予算は、メモの分まで
    # 含めた最終形で数える。
    digest = campaign_digest(
        rows, base_len=len(body) + (len("\n\n" + memo) if memo else 0))
    if digest:
        body += "\n\n" + digest
    if memo:
        body += "\n\n" + memo
    return [{"key": key, "title": "楽天のイベント予定", "lead": body,
             "to": schedule_link(rows)}]


# 観測報告の締めの問い。体験談を装うものは入れない。
# 「狙っているものはありますか」のような、読む人の話を聞く問いだけ。
REPORT_ASKS = [
    "値下がり待ちで狙っているもの、ありますか？",
    "最近、買ってよかったものはありますか？",
    "セールまで待つ派ですか、必要なときに買う派ですか？",
    "この時期、買い足しておきたい日用品はありますか？",
]


def report_post(feed, hist, today=None):
    """今日の観測報告（19時の枠）。材料は全部、その時点の実データだけ。

    形は商品の投稿（pattern_v3）と同じ骨格にする。
        1行目 … 具体的な観測事実（掲載件数と、いま期間最安の件数）
        本文   … 今日の新顔・最安値への復帰・いちばん大きい値下がり。
                 ある事実だけを書く。無い事実は並べない
        締め   … 読む人への問い（固定プールから日替わり）

    材料が薄い日（いま期間最安のものが無く、新顔も無い日）は出さない。
    空のリストを返し、呼び出し側が豆知識で枠を埋める。
    盛った数字を1行目に置くくらいなら、黙るほうがまし、という判断。

    【PR】は付けない。理由は compose_guide / compose_page と同じで、
    この投稿そのものにはアフィリエイトリンクが含まれず、
    行き先は自サイトの「値下がり順」のページだから。
    特集の案内が同じ扱いなのも、同じ理由。
    """
    if today is None:
        today = datetime.now(JST).strftime("%Y-%m-%d")
    rows = (load("listings.json", {}) or {}).get("listings") or []
    if not rows:
        return []

    # 観測期間の最安値にいるもの。履歴が無いものは数に入れない
    # （確かめていないことを、確かめたように数えない）。
    at_low, returned = [], []
    for p in feed or []:
        h = sorted(hist.get(p["id"]) or [])
        prices = [pr for _d, pr in h if pr]
        if not prices or (p.get("pr") or 0) > min(prices):
            continue
        at_low.append(p)
        prev = [pr for d, pr in h if d < today and pr]
        if prev and prev[-1] > p["pr"]:
            returned.append(p)
    new = [x for x in rows if x.get("listed_on") == today]
    if not at_low and not new:
        return []

    def fact_line(p):
        # 商品の事実は、サイト側で実測から作った文（cap）をそのまま使う。
        # 無いときだけ、商品名の頭と値段で作る。
        cap = (p.get("cap") or "").strip()
        if cap:
            return cap
        return "%s（%s円）" % ((p.get("t") or "")[:40], yen(p.get("pr") or 0))

    if at_low:
        title = "今日の観測、掲載%d件のうち、観測期間の最安値は%d件。" \
                % (len(rows), len(at_low))
    else:
        title = "今日の観測、掲載%d件。新しく載せたものが%d件あります。" \
                % (len(rows), len(new))

    lines, used = [], set()
    for x in new[:2]:
        cap = ((x.get("snapshot") or {}).get("caption") or "").strip()
        if cap:
            lines.append("新規：%s" % cap)
            used.add(x["id"])
    rest = [p for p in returned if p["id"] not in used]
    if rest and len(lines) < 3:
        p = max(rest, key=lambda q: q.get("d") or 0)
        lines.append("最安値に復帰：%s" % fact_line(p))
        used.add(p["id"])
    rest = [p for p in at_low if p["id"] not in used]
    if rest and len(lines) < 3:
        p = max(rest, key=lambda q: q.get("d") or 0)
        if (p.get("d") or 0) > 0:
            lines.append("いちばん大きい値下がり：%s" % fact_line(p))
            used.add(p["id"])

    day = datetime.strptime(today, "%Y-%m-%d").date()
    ask = REPORT_ASKS[day.toordinal() % len(REPORT_ASKS)]
    lead = "\n".join(lines)
    if lead:
        lead += "\n\n"
    lead += ask
    return [{"key": "report:%s" % today, "title": title, "lead": lead,
             "to": "/off/"}]


# 返信で案内するときの一言。行き先ごとに変える。
# どこへ送るのかと噛み合っていないと、押した人が肩透かしを食う。
# 同じ文が毎回続くと機械が貼っているのが見えるので、数を用意しておく。
FOLLOW = {
    "/guide/rakuten-marathon/": [
        "同じ取りこぼしをしないように、数え方をまとめました。",
        "買いまわりの数え方、最初から書いてあります。",
        "「あと1店舗」が得かどうかの計算も、記事に置いてます。",
        "買ってから後悔しないように、条件は先に確かめておきましょう。",
        "こういう見落としやすいところ、ヤスミルでまとめています。",
        "ポイントの上限と期限の話も、あわせて書きました。",
        "同じところでつまずかないように、手順にしてあります。",
    ],
    # 分類ごとに分ける。同じ記事へ送る話でも、
    # 送料の話に「商品名を読むだけで見抜ける」と返すのは噛み合わない。
    "shipping": [
        "送料の見落とし、記事のほうにまとめてあります。",
        "あとで損しないように、合計で比べる癖をつけておきましょう。",
        "ヤスミルは送料も楽天のデータを見て、別なら別と書いてます。",
        "「送料無料」の4つの型、記事で全部ばらしました。",
    ],
    "choose": [
        "選び方、まとめてあります。",
        "買う前に確かめる7つ、チェックリストにしました。",
        "ヤスミルはレビューの数と評価を条件にして選んでます。",
    ],
    "/guide/price-trick/": [
        "同じ見せ方を5つの型に分けて、記事にまとめました。",
        "ほかの落とし穴も、実例つきで置いてます。",
        "買う前に確かめる7つ、チェックリストにしました。",
        "同じ思いをしないように、先に見ておくと安全です。",
        "ヤスミルは毎日800件ほど見て、こういう表記を弾いてます。",
        "商品名を読むだけで見抜けるもの、けっこう多いです。",
        "「安く見えて安くない」の型、まとめて解説しました。",
    ],
    "/guide/rakuten-super-sale/": [
        "セールの買い方、そのまま真似できる手順にしました。",
        "買いまわりの条件もクーポンの併用も、書いてあります。",
        "次のセールで迷わないように、先に読んでおくと楽です。",
        "こういう仕組みの話も、ヤスミルでまとめています。",
    ],
    "/off/": [
        "値下がり幅の大きい順に、全部並べてあります。",
        "いま安い順に並べ替えてあります。数字は今日の観測です。",
        "掲載中のもの全部、値下がり順で見られます。",
    ],
    "/kaimawari/": [
        "条件に合う商品、集めてあります。",
        "1,000円以上・送料無料のものだけ並べてます。",
        "別々の店から1つずつ選ぶ組み方も出してます。",
        "探す手間が省けるように、こっちでまとめました。",
    ],
}
FOLLOW_DEFAULT = ["くわしくはこちらです。"]


def compose_plain(x, site="", i=0):
    """知識や予定の投稿。本文にはリンクを入れない。

    リンクは投稿したあとに、自分への返信として貼る。
    本文が読みやすいままリーチを保てるし、
    読んだ人が「もっと知りたい」と思ったときに続きがある。

    行き先が無いものは、本文だけで終える。
    案内する先が無いのに一言だけ足しても、押すところがない。
    """
    body = x["title"] + "\n\n" + x["lead"]
    to = x.get("to")
    if not to or not site:
        return body, None
    lines = FOLLOW.get(x.get("cat")) or FOLLOW.get(to) or FOLLOW_DEFAULT
    return body, lines[i % len(lines)] + "\n" + site + to


# ---------------------------------------------------------------- 再掲と特集

def price_on(history, day):
    """価格の履歴から、その日に効いていた値段。

    履歴は [日付, 値段] の並び。その日以前の最後の値段が、
    その日に効いていた値段。履歴が始まる前は None。
    """
    cur = None
    for d, pr in sorted(history or []):
        if d <= day:
            cur = pr
        else:
            break
    return cur


def last_product_post(posted, pid):
    """その商品を最後に出した記録。

    記録（log）に残っていれば {"at": 時刻}。
    記録の窓から落ちたが投稿済みの印（keys）だけある場合は {"at": None}
    （窓のいちばん古い記録より前＝間隔は十分に空いている）。
    一度も出していなければ None。
    """
    key = "product:" + pid
    for x in reversed(posted.get("log") or []):
        if x.get("failed"):
            continue
        if x.get("key") != key:
            continue
        try:
            return {"at": datetime.strptime(x["at"], "%Y-%m-%d %H:%M")}
        except (ValueError, KeyError):
            return {"at": None}
    if key in set(posted.get("keys") or []):
        return {"at": None}
    return None


def repost_trigger(p, posted, hist=None, ev="unset", now=None):
    """再掲のきっかけ。新しい事実があるときだけ (種別, 1行目の文) を返す。

    判定できるのは、手元の実データで確かめられる3つだけ。
      low … 一度上がって、観測期間の最安値に戻った
      drop … 前回出したときより値段が下がった
      sale … 前回出したあとに、確定したセール・マラソンが始まった
    hist / ev は、机上で確かめるときに差し替えられるようにしてある。
    """
    if now is None:
        now = datetime.now(JST).replace(tzinfo=None)
    info = last_product_post(posted, p["id"])
    if not info or info["at"] is None:
        return None
    last = info["at"]
    if hist is None:
        hist = (load("price_history.json", {}) or {}).get(p["id"]) or []
    cur = p.get("pr") or 0
    prev = price_on(hist, last.strftime("%Y-%m-%d"))
    if hist and cur:
        prices = [pr for _d, pr in hist]
        after = [pr for d, pr in hist if d > last.strftime("%Y-%m-%d")]
        if (cur == min(prices) and after and max(after) > cur
                and prev is not None and prev >= cur):
            if prev > cur:
                return ("low", "一度上がっていましたが、最安値に戻りました。"
                        "（前回は%s円、いまは%s円）" % (yen(prev), yen(cur)))
            return ("low", "一度上がっていましたが、最安値に戻りました。")
        if prev is not None and cur < prev:
            return ("drop", "前回（%d月%d日）に出したときは%s円でした。"
                    "いまは%s円です。" % (last.month, last.day,
                                          yen(prev), yen(cur)))
    if ev == "unset":
        ev = active_event(now)
    if ev and p.get("d"):
        try:
            start = datetime.strptime(ev["start"][:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            start = None
        if start and start > last:
            return ("sale", "%sが始まっています。" % ev["name"])
    return None


def _ev_dt(s, end=False):
    """events.json の日時。日付だけのものは、開始なら 0:00、終了なら 23:59。"""
    s = (s or "").strip()
    try:
        if len(s) <= 10:
            return datetime.strptime(s + (" 23:59" if end else " 00:00"),
                                     "%Y-%m-%d %H:%M")
        return datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return None


# 特集の案内。締切までの日数を数えて出す。
#
# 特集は季節ものなので、締切が遠いうちは出さない。
# 近づいてから（45日以内）数え始め、同じ特集は間隔を空ける。
# 中身は events.json の締切の事実だけ。予約の埋まり具合や人気は
# 確かめる材料が無いので書かない。
FEATURE_THEMES = (
    # (キー, 締切名に含まれる語, 行き先, 特集の名)
    ("cake", "ケーキ", "/event/cake/", "クリスマスケーキ"),
    ("osechi", "おせち", "/event/osechi/", "おせち"),
)
FEATURE_LEAD_DAYS = 45


def feature_posts(site, posted, reply_link=False, now=None, gap_days=3):
    """公開中の特集（ケーキ／おせち）の案内。締切のカウントダウン。"""
    if now is None:
        now = datetime.now(JST).replace(tzinfo=None)
    doc = load("events.json", {}) or {}
    deadlines = [e for e in doc.get("events", []) if e.get("kind") == "deadline"]
    recent = {}
    for x in posted.get("log") or []:
        if x.get("failed"):
            continue
        k = x.get("key") or ""
        if not k.startswith("feature:"):
            continue
        try:
            t = datetime.strptime(x["at"], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        theme = k.split(":")[1]
        if theme not in recent or t > recent[theme]:
            recent[theme] = t
    out = []
    for theme, word, path, label in FEATURE_THEMES:
        rows = []
        for e in deadlines:
            if word not in (e.get("name") or ""):
                continue
            a = _ev_dt(e.get("start"))
            b = _ev_dt(e.get("end") or e.get("start"), end=True)
            if a and b:
                rows.append((a, b, e))
        if not rows:
            continue
        if theme in recent and (now - recent[theme]).days < gap_days:
            continue
        future = [r for r in rows if r[1] >= now]
        if not future:
            continue
        a, _b, e = min(future)
        days = (a.date() - now.date()).days
        if days > FEATURE_LEAD_DAYS:
            continue
        if days <= 0:
            title = "%sは、今日 %d月%d日です。" % (e["name"], a.month, a.day)
        else:
            title = "%s（%d月%d日）まで、あと%d日です。" % (
                e["name"], a.month, a.day, days)
        if theme == "cake":
            lead = "%sの候補と締切を、特集にまとめました。" % label
        else:
            lead = "%sの締切は、店ごとに段階的に来ます。\n" \
                   "残りの締切を特集にまとめました。" % label
            for a2, b2, e2 in rows:
                if "お届け" in (e2.get("name") or ""):
                    lead += "\nお届けは%d月%d日〜%d月%d日です。" % (
                        a2.month, a2.day, b2.month, b2.day)
                    break
        x = {"key": "feature:%s:%s" % (theme, a.strftime("%Y-%m-%d")),
             "title": title, "lead": lead, "path": path}
        out.append((x["key"], compose_page(x, site, "", reply_link)))
    return out


# ---------------------------------------------------------------- 選ぶ

def pick(cfg, posted, want, slot_hour=None, live_heads=None, burst=False):
    """今回出すものを選ぶ。

    リンクのある投稿とない投稿を交互に出す。
    全部にリンクが入っていると、読む側から見れば宣伝の列にしかならない。
    間に知識や予定を挟むことで、読んで終わりでいい投稿が混ざる。

    商品はローテーションで回す（案A）。
    一度出したら間隔（rotationDays、既定7日）を空ける。ただし
    前回と違う事実（値下げ・最安値への復帰・セール開始）があれば、
    その事実を1行目に置いて間隔の内側でも再掲する。
    知識（tip）は、出し切ったら古いものから回す。
    種類が有限で、時間が経てば読む人も変わるため。
    """
    site = cfg["site"]["url"].rstrip("/")
    th = cfg.get("threads", {})
    # リンクを本文に入れるか、自分の投稿への返信として貼るか。
    # どちらが伸びるかは測るまで分からないので、切り替えられるようにしてある。
    placement = th.get("linkPlacement", "body")
    on = th.get("prOn") or ["product"]
    pr = (cfg["site"].get("prLabel") or "") if "product" in on else ""

    feed = load("assets/data/feed.json", []) or []
    done = set(posted.get("keys") or [])
    ev = active_event()
    n_km = sum(1 for p in feed
               if p["pr"] >= 1000 and "送料無料" in (p.get("tags") or []))

    # ---- リンクのある投稿 ----
    reply_link = placement == "reply"
    # 商品。ここが主役。
    linked = []
    # 鮮度は feed.json の側で担保する。
    #
    # feed.json は見張りのたびに作り直され、「いま掲載基準を
    # 満たしている商品」だけが入る。値段が戻れば次の巡回で
    # 候補から落ちる。だから、ここで見つけた日（at）や
    # 確かめた日（ls）をもう一度門にすると、二重の門になって
    # 供給が枯れるだけになる。
    #
    # 2026-09-28 に同じ失敗をした（商品の枠が豆知識で埋まった）。
    # そのとき「確かめた日で見る」ことにしたが、ls は掲載の
    # 控えの日付で止まる商品があり、2026-11-22 に再発した
    # （候補ゼロ、商品の枠に豆知識）。ここに残す門は、
    # セールの終了（et）の確認だけにする。
    now_s = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    now_dt = datetime.now(JST).replace(tzinfo=None)
    rotation_days = int(th.get("rotationDays", 7))
    hist_all = load("price_history.json", {}) or {}

    items = []
    last_posts = {}
    trigs = {}
    for p in feed:
        info = last_product_post(posted, p["id"])
        if info is not None and info["at"] is not None:
            last_posts[p["id"]] = info["at"]
            if (now_dt - info["at"]).days < rotation_days:
                # 間隔が空いていない。再掲は、新しい事実があるときだけ。
                trig = repost_trigger(p, posted,
                                      hist=hist_all.get(p["id"]) or [],
                                      now=now_dt)
                if not trig:
                    continue
                trigs[p["id"]] = trig[1]
        # 商品理解のあるものだけを出す。
        #
        # 以前は、商品理解が無ければキャプションと商品名を並べる
        # 古い型に落としていた。だが楽天の商品名は検索語の羅列なので、
        # 貼るとそこで文章が途切れたようにしか見えない。
        # 「誰に・どんな悩みに・どの特徴が効くか」を先に考える、という
        # 作り直しの趣旨そのものからも外れている。
        # 出せるものが無い枠は、知識や記事で埋める。そちらのほうがましだ。
        #
        # 2026-11-13 の標準形では、反応（hook）・短い商品名（name）・
        # 一言（note）の3つを必須にした。締めの問い（ask）は廃止した。
        # 欠けた商品理解は、旧い形のまま残っているもの。
        # 混ぜて出すと組み立てが2つあることになるので、候補から外す。
        mk = p.get("mk2") or {}
        if not mk.get("hook") or not (mk.get("name") or "").strip() or not (mk.get("note") or "").strip():
            continue
        # キャプションが無くても、言えることがあるなら出す。
        # 値引きが取れているか、期限が分かっていること。
        # どちらも無い商品は、値段を並べるだけになるので出さない。
        if not p.get("cap") and not (p.get("d") or p.get("et")):
            continue
        # 終わったセールは出さない。
        # サイトの作り直しから投稿までに終わることがあるので、ここでも見る。
        et = (p.get("et") or "").strip()
        if et and et[:16].replace("T", " ") < now_s:
            continue
        items.append(p)
    # 並べ方。
    #
    # ふだんはローテーションの順。出していないもの → 前回が古いもの。
    # 安定ソートなので、同じ区分の中では新しい順（見つけた順）が保たれる。
    #
    # セールの間はそうしない。セール中は「安い順に見たい」人が来る。
    # 新しい順に出すと、たまたま今朝拾った20%OFFが先に出て、
    # 昨日拾った70%OFFが後ろに回る。目玉が埋もれる。
    # 2026-09-04: 利用者から「通常の投稿じゃない。とっておきを出せ」と指摘。
    if sale_now():
        items.sort(key=lambda p: (p.get("d") or 0, p.get("at") or ""), reverse=True)
    else:
        items.sort(key=lambda p: p.get("at") or "", reverse=True)
        items.sort(key=lambda p: last_posts.get(p["id"]) or datetime.min)

    # 売場を回す。
    #
    # 新しい順に取るだけだと、そのとき多く見つかった売場に偏る。
    # いま出せる56件のうち30件がサプリなので、放っておくと
    # オルニチン、マカ、すっぽん黒酢…と続く。
    # 流れてくる人の大半はサプリを探していないので、
    # どれだけ安くても、どれだけ文章を練っても押されない。
    #
    # 直近3件と違う売場のものを先に出す。
    # 同じものが続くと、読む人にとっては同じ投稿が並んでいるのと変わらない。
    recent_cats = []
    for k in reversed(posted.get("keys") or []):
        if not k.startswith("product:"):
            continue
        hit = next((q for q in feed if q["id"] == k[8:]), None)
        if hit:
            recent_cats.append(hit.get("c"))
        if len(recent_cats) >= 3:
            break
    if recent_cats:
        fresh_cat = [q for q in items if q.get("c") not in recent_cats]
        if fresh_cat:
            # 2026-09-16の気づき（exp-009, 2026-09-24開始）: food は fashion の
            # 1.9倍見られている（中央値17 対 9、n=16対36）。9/23時点でも
            # 食品20・ファッション10と同じ向き。選べるときは食品を先に出す。
            # 値引き・新しさの順は保ったまま、同じ優先度の中でだけ並べ替える。
            fresh_cat.sort(key=lambda q: q.get("c") != "food")
            items = fresh_cat + [q for q in items if q not in fresh_cat]

    n_done = len([k for k in (posted.get("keys") or []) if k.startswith("product:")])
    for n, p in enumerate(items):
        linked.append(("product:" + p["id"],
                       compose_product(p, site, pr, reply_link, ev, n_done + n,
                                       fact=trigs.get(p["id"]))))

    # ---- 種類ごとの候補 ----
    # 枠は4種類（商品・知識・イベント告知・特集）。種類ごとに候補を持ち、
    # 枠の種類から取る。空だったら、決めた順でほかの種類から埋める。
    pools = {"product": linked, "tip": [], "event": [], "feature": [],
             "report": []}
    # イベント告知。予定（events.json）と、開催中セールの買いまわり案内。
    # 増量中とその直前は、予定の投稿の間隔を詰める
    # （日替わりで残り日数が変わるため）。間隔の決め方は schedule_gap_days。
    boost = sale_boost(th)
    gap = schedule_gap_days(th)
    for x in (schedule_post() if not schedule_recent(posted, days=gap) else []):
        if x["key"] not in done:
            pools["event"].append((x["key"], compose_plain(x, site)))
    for k, v in event_notice_posts(site, reply_link):
        if k not in done:
            pools["event"].append((k, v))
    for e in event_posts(site, ev, n_km):
        if e["key"] not in done:
            if e.get("parent") is not None:
                # 文面指定つきの速報は、親と返信を指定どおりに出す。
                # リンク（url）は返信の最後の行に足す。
                rep = e.get("reply") or ""
                if e.get("url"):
                    rep = (rep + "\n" + e["url"]) if rep else e["url"]
                pools["event"].append((e["key"], (e["parent"], rep)))
            else:
                pools["event"].append(
                    (e["key"], compose_page(e, site, pr, reply_link)))
    # 特集とガイド。リンクは付くが、中身は読み物。
    pools["feature"] = feature_posts(
        site, posted, reply_link,
        gap_days=int(th.get("featureGapDays", 3)))
    for g in guide_posts(site):
        if g["key"] not in done:
            pools["feature"].append(
                (g["key"], compose_guide(g, site, pr, reply_link)))
    # 知識。
    tips = tip_posts()
    fresh = [t for t in tips if t["key"] not in done]
    # 豆知識の1日上限（2026-11-22、furu の根本見直し）。
    # 豆知識は出し切らない限り無限に回る唯一の種類で、
    # 上限が無いと、ほかの種類が枯れた日に全部これで埋まる
    # （11/20・11/21 は17本中16本が豆知識だった）。
    # 上限に達した日と、セールの山場（burst）では候補にしない。
    tip_max = int(th.get("tipDailyMax", 2))
    today_s = datetime.now(JST).strftime("%Y-%m-%d")
    tips_today = sum(1 for e in (posted.get("log") or [])
                     if e.get("kind") == "tip"
                     and str(e.get("at") or "").startswith(today_s))
    tip_capped = burst or tips_today >= tip_max
    if tip_capped:
        fresh = []
    if not fresh and not tip_capped:
        # 出し切ったので、いちばん前に出したものから回す
        order = {k: i for i, k in enumerate(posted.get("keys") or [])}
        fresh = sorted(tips, key=lambda t: order.get(t["key"], 0))
    elif fresh:
        # 同じ分野が続かないようにする。買いまわりの話ばかり4本続くと、
        # 読む側からは同じことを言われているようにしか見えない。
        recent = [k for k in (posted.get("keys") or []) if k.startswith("tip:")][-3:]
        cats = {t["key"]: t.get("cat", "") for t in tips}
        seen = {cats.get(k) for k in recent}
        other = [t for t in fresh if t.get("cat") not in seen]
        if other:
            fresh = other + [t for t in fresh if t not in other]
    for n, t in enumerate(fresh):
        # 一言は順番に入れ替える。同じ文が毎回続くと機械が貼っているのが見える。
        seq = len([k for k in (posted.get("keys") or []) if k.startswith("tip:")]) + n
        pools["tip"].append((t["key"], compose_plain(t, site, seq)))
    # 観測報告（19時枠の主役）。材料が薄い日は候補が空になり、
    # 埋め合わせの順で告知・特集・商品に落ちる（豆知識では埋めない）。
    for x in report_post(feed, hist_all):
        if x["key"] not in done:
            pools["report"].append((x["key"], compose_plain(x, site)))

    # ---- どちらの枠か ----
    #
    # 時刻ごとに、どの種類を出す枠かを決めてある。
    # 動的に決めていたころは、足りない日に商品が偏って比率が揺れた。
    # 枠で固定すれば、1日の内訳が毎日同じになる。
    # 検証のあいだは、この安定のほうが要る。
    #
    # 夜8時以降を厚くしているのは、通販がその時間に動くから。
    # 楽天のセールが20時開始なのも同じ理由。
    # 落ちた枠をあとから埋めるときは、いまの時刻ではなく
    # 「本来その投稿が出るはずだった時刻」の枠に従う。
    # そうしないと、朝の枠を昼に埋めた瞬間に中身が昼のものに変わる。
    hour = datetime.now(JST).hour if slot_hour is None else int(slot_hour)
    if boost:
        print("  セール期の告知増量中（%s〜%s）: 告知系の枠を厚くしています"
              % (boost["from"], boost["to"]))
    elif pre_boost(th):
        print("  増量の直前（〜%s）: 予定の投稿の間隔を%d日に詰めています"
              % (pre_boost(th)["to"], gap))
    slots = (boost.get("slots") if boost else None) or th.get("slots") or {}
    kind = slots.get(str(hour))
    if kind is None:
        # 枠から外れた時刻に走ったとき（手で実行した場合など）は、
        # いちばん近い枠の指定に従う。
        if slots:
            near = min(slots, key=lambda k: min(abs(int(k) - hour),
                                                24 - abs(int(k) - hour)))
            kind = slots[near]
        else:
            kind = "product"
    if kind == "plain":
        kind = "tip"           # 旧設定（plain）の読み替え
    # 19時の枠は、増量の期間を除いて観測報告にする（2026-11-12 furu 承認）。
    # 設定のほうの種類は tip のままにしておき、差し替えはここに閉じる。
    # 候補が空の日は、埋め合わせの順で告知・特集・商品に落ちる。
    if not boost and str(hour) == "19" and kind == "tip":
        kind = "report"
    # 枠の振替（2027-01-01 furu 委任）。告知型の表示中央値95.5が
    # いちばん強く、報告9.0・豆知識4.0は1桁のままのため。
    # ①確定イベントのある週は19時枠を告知に振り替え、報告は週1回まで
    #   （直近6日に報告が出ていなければ、その日が週の1回）。
    # ②節目（確定イベントの開始）の48時間以内は14時枠を告知に固定する。
    #   エントリー前に買った分は対象外になる催しが多く、開始前日の
    #   告知でないと間に合わない（2026-12-31 初売りで実証）。
    # 告知の候補が空の日は、埋め合わせの順で特集・商品に落ちる。
    if not boost and kind == "report" and event_week() \
            and report_recent(posted):
        kind = "event"
    if not boost and str(hour) == "14" and kind == "feature" \
            and milestone_within(48):
        kind = "event"
    if kind not in pools:
        kind = "product"

    # ツリー型の試し（exp-012）。items[0]（この枠で本来出すはずの商品）
    # だけを見て、不適格ならこの枠はさわらずに通常形のまま出す。
    apply_tree_test(pools, items, trigs, posted, hour, kind, site, pr, th)

    # すでにアカウントに載っているものは、候補の段階で外す。
    #
    # 記録は押せないことがある。押せなければ「まだ出していない」と読んで
    # 同じものをまた選ぶ。出す直前に止めるだけだと、その枠は空振りになる。
    # 候補から外しておけば、次の候補が出る。枠を落とさない。
    if live_heads:
        def not_live(pair):
            _k, (body, _l) = pair
            return head_of(body) not in live_heads
        before = sum(len(v) for v in pools.values())
        for name in pools:
            pools[name] = [x for x in pools[name] if not_live(x)]
        gone = before - sum(len(v) for v in pools.values())
        if gone:
            print("すでに載っているものを%d件、候補から外しました。" % gone)

    # 期間限定の重点モード（config の focusUntil / focusKinds）。
    # セールの山場は、出す種類を絞る。プールを空にすれば、
    # 埋め合わせの順で残った種類に落ちる。期限を過ぎれば
    # 自動で通常に戻る（2026-11-23、furu 指示：BF期間は
    # サイト紹介系を止め、お買い得・クーポン系に集中する）。
    focus_until = th.get("focusUntil") or ""
    focus_kinds = th.get("focusKinds") or []
    if focus_kinds and focus_until >= datetime.now(JST).strftime("%Y-%m-%d %H:%M"):
        for name in ("tip", "feature", "report"):
            if name not in focus_kinds:
                pools[name] = []

    # 期限つきの速報（flash）は、枠の種類より優先して出す。
    # 先着順のクーポンは、枠の順番を待っていると上限に達してしまう。
    # 記録に残るので、出るのは1回だけ（キーが done に入る）。
    for k, v in pools["event"]:
        if k.startswith("flash:"):
            body, link = v
            return [(k, body, link)]

    # 出すものが無い枠は、ほかの種類で埋める。ただし豆知識では
    # 埋めない（2026-11-22、furu の根本見直し）。
    # 「枠を落とさない」ためにいちばん弱い種類で埋め続けると、
    # アカウント全体が豆知識の列になる。埋める先が無ければ、
    # その枠は落とすほうがまし（serve が skip として記録する）。
    # 豆知識は、自分の枠と1日上限の中だけで出す。
    ORDER = {
        # 商品枠の最後の埋め合わせに観測報告を足した（2026-12-13、furu 承認）。
        # 供給が細く商品・特集・告知が全部空の日が続き、枠が落ちたため。
        # 観測報告は日付つきで1日1本きり（キーで done 管理）なので、
        # 先に使われた日は19時枠が通常の順で落ちる。材料が薄い日は
        # report_post 自体が空を返すので、その日は従来どおり落ちる。
        "product": ["product", "feature", "event", "report"],
        "tip": ["tip", "event", "feature", "product"],
        "event": ["event", "feature", "product"],
        "feature": ["feature", "event", "product"],
        "report": ["report", "event", "feature", "product"],
    }
    out = []
    while len(out) < want:
        for name in ORDER[kind]:
            if pools[name]:
                key, (body, link) = pools[name].pop(0)
                out.append((key, body, link))
                break
        else:
            break
    return out


# ---------------------------------------------------------------- 出す

def publish(uid, token, text, reply_to=None):
    """2段階。まず入れ物を作り、それから公開する。

    reply_to を渡すと、その投稿への返信として出す。
    自分の投稿への返信なので、楽天が禁じている
    「他人の投稿への返信やコメント欄への掲載」には当たらない。
    """
    params = {"media_type": "TEXT", "text": text}
    if reply_to:
        params["reply_to_id"] = reply_to
    # 入れ物づくりは、やり直しても害がない。使わなかった入れ物は
    # 向こうで期限切れになるだけで、投稿にはならない。
    c = api("POST", "%s/threads" % uid, params, token, retry=2)
    cid = c.get("id")
    if not cid:
        raise RuntimeError("入れ物を作れませんでした: %s" % c)
    # 作ってすぐ公開すると失敗することがあるので、少し待つ
    time.sleep(3)
    # 公開は、ここで黙ってやり直してはいけない。
    # 向こうに届いたあとで返事が失われた場合、二重に出る（2026-09-04）。
    # 5xx のときだけ、本当に出ていないかをアカウントで確かめてから、
    # 出ていなければ一度だけやり直す。
    try:
        r = api("POST", "%s/threads_publish" % uid, {"creation_id": cid}, token)
        return r.get("id")
    except urllib.error.HTTPError as ex:
        if ex.code < 500:
            raise
        print("     （公開で %d。出ていないか確かめます）" % ex.code,
              file=sys.stderr)
        time.sleep(10)
        live = recent_posts(uid, token, n=5) or []
        head = head_of(text)
        if any(head_of(x.get("text")) == head for x in live):
            print("     （もう出ていました。やり直しません）", file=sys.stderr)
            return next(x.get("id") for x in live
                        if head_of(x.get("text")) == head)
        r = api("POST", "%s/threads_publish" % uid, {"creation_id": cid}, token)
        return r.get("id")


def token_expiry(token):
    """トークンがいつ切れるかを見る。中身は表示しない。"""
    try:
        url = ("https://graph.threads.net/v1.0/me?fields=id&access_token=%s"
               % urllib.parse.quote(token))
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=20) as r:
            json.loads(r.read().decode("utf-8"))
        return True, ""
    except urllib.error.HTTPError as ex:                  # noqa: BLE001
        try:
            body = json.loads(ex.read().decode("utf-8"))
            msg = (body.get("error") or {}).get("message", str(ex))
        except Exception:                                 # noqa: BLE001
            msg = str(ex)
        return False, msg
    except Exception as ex:                               # noqa: BLE001
        return False, str(ex)


def refresh_token():
    """長期トークンを取り直して .env に書き戻す。

    長期トークンは60日で切れる。切れると投稿が止まる。
    取り直したトークンは画面に出さず、.env に直接書く。
    トークンを画面やログに出すと、そこから漏れる。
    """
    uid, token = credentials()
    url = ("https://graph.threads.net/refresh_access_token"
           "?grant_type=th_refresh_token&access_token=%s" % urllib.parse.quote(token))
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.loads(r.read().decode("utf-8"))
    new = d.get("access_token")
    if not new:
        sys.exit("取り直せませんでした: %s" % d)
    days = int(d.get("expires_in", 0)) // 86400

    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        sys.exit(".env がありません。")
    lines = io_open_lines(path)
    out, done = [], False
    for line in lines:
        if line.strip().startswith("THREADS_ACCESS_TOKEN="):
            out.append("THREADS_ACCESS_TOKEN=%s\n" % new)
            done = True
        else:
            out.append(line)
    if not done:
        out.append("THREADS_ACCESS_TOKEN=%s\n" % new)
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(out)

    print("✅ .env のトークンを取り直しました。あと%d日もちます。" % days)
    print("   自動実行にも使うなら、GitHubのSecretsにも入れ直してください。")
    print("   値は画面に出していません。.env を開いてコピーしてください。")


def io_open_lines(path):
    with open(path, encoding="utf-8") as f:
        return f.readlines()


def setup():
    """トークンを受け取って .env に書く。

    ユーザーIDはトークンから引けるので、人が調べる必要はない。
    トークンは getpass で受け取る。画面にも履歴にも残さない。
    """
    import getpass

    print("Metaの「ユーザートークン生成ツール」で出したトークンを貼り付けてください。")
    print("入力中は画面に表示されません。貼り付けてEnterを押してください。\n")
    token = getpass.getpass("トークン: ").strip()
    if not token:
        sys.exit("何も入力されませんでした。")

    # トークンが誰のものかを確かめる。取り違えるとよそのアカウントに出てしまう。
    url = ("https://graph.threads.net/v1.0/me?fields=id,username&access_token=%s"
           % urllib.parse.quote(token))
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
            me = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", "replace")
        sys.exit("トークンが使えませんでした。\n%s" % body[:400])
    except Exception as ex:                               # noqa: BLE001
        sys.exit("確認できませんでした: %s" % ex)

    uid, name = me.get("id"), me.get("username")
    if not uid:
        sys.exit("ユーザーIDを取れませんでした: %s" % me)
    print("\n  アカウント: @%s" % name)
    print("  ユーザーID: %s" % uid)

    ans = input("\nこのアカウントで投稿します。よろしいですか？ [y/N] ").strip().lower()
    if ans != "y":
        print("やめました。.env は変えていません。")
        return

    path = os.path.join(ROOT, ".env")
    lines = io_open_lines(path) if os.path.exists(path) else []
    keep = [l for l in lines
            if not l.strip().startswith(("THREADS_USER_ID=", "THREADS_ACCESS_TOKEN="))]
    if keep and not keep[-1].endswith("\n"):
        keep[-1] += "\n"
    keep.append("THREADS_USER_ID=%s\n" % uid)
    keep.append("THREADS_ACCESS_TOKEN=%s\n" % token)
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(keep)

    print("\n✅ .env に書きました。")
    print("   次にこれで確かめてください:  python3 threads.py --check")
    print("   自動実行にも使うなら、GitHubのSecretsにも同じ2つを入れてください。")
    print("   値は画面に出していないので、.env を開いてコピーしてください。")



def report():
    """出した投稿の成績を集める。

    どの型が効いたか、リンクを本文と返信のどちらに置いたほうが良いかを、
    推測ではなく数字で見るためのもの。

    threads_manage_insights の権限が要る。
    無いときは、その旨だけ言って終わる。黙って空の表を出さない。
    """
    uid, token = credentials()
    posted = load(STATE, {}) or {}
    log = [x for x in (posted.get("log") or []) if x.get("id")]
    if not log:
        print("まだ出した記録がありません。")
        return

    rows, missing = [], 0
    for x in log:
        try:
            d = api("GET", "%s/insights" % x["id"],
                    {"metric": "views,likes,replies,reposts,quotes,shares"}, token)
        except Exception as ex:                           # noqa: BLE001
            if "insights" in str(ex).lower() or "permission" in str(ex).lower():
                print("成績を取れませんでした。")
                print("Metaのアプリに threads_manage_insights を足して、")
                print("トークンを取り直してから、もう一度実行してください。")
                print("  1. ユースケース → Threads APIにアクセス → アクセス許可と機能")
                print("  2. threads_manage_insights を「＋追加」")
                print("  3. アクセストークンを生成し直す")
                print("  4. python3 threads.py --setup")
                return
            missing += 1
            continue
        got = {}
        for m in d.get("data", []):
            got[m.get("name")] = (m.get("values") or [{}])[0].get("value", 0)
        # 返信方式で出したときは、リンクを貼るために自分で返信している。
        # それを「反応があった」と数えると、数字が水増しになる。
        if x.get("link") == "reply" and got.get("replies"):
            got["replies"] = max(0, got["replies"] - 1)
        rows.append((x, got))

    if not rows:
        print("成績を取れた投稿がありませんでした。")
        return

    now_dt = datetime.now(JST).replace(tzinfo=None)

    def age_h(x):
        try:
            return (now_dt - datetime.strptime(x["at"], "%Y-%m-%d %H:%M")).total_seconds() / 3600
        except (ValueError, KeyError):
            return 0.0

    print("=== 1件ずつ ===")
    print("  %-22s %-8s %-6s %6s %6s %6s %7s"
          % ("投稿", "型", "リンク", "表示", "いいね", "返信", "経過"))
    for x, g in rows:
        # 落ちた枠をあとから埋めたものは印を付ける。
        # 予定と違う時刻に出ているので、時間帯の比較には使えない。
        mark = "*" if x.get("catchup") else ""
        print("  %-22s %-8s %-6s %6s %6s %6s %6.1fh %s" % (
            x["key"][:22], x.get("kind", "?"), x.get("link", "?"),
            g.get("views", 0), g.get("likes", 0), g.get("replies", 0),
            age_h(x), mark))
    if any(x.get("catchup") for x, _ in rows):
        print("  * 落ちた枠を遅れて埋めたもの。時間帯べつの比較からは外しています。")

    def median(xs):
        """中央値。表示回数はたまに大きく跳ねるので、平均だけだと1件に引きずられる。"""
        if not xs:
            return 0.0
        xs = sorted(xs)
        n = len(xs)
        return float(xs[n // 2]) if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0

    def summarize(title, keyfn, only_product=False):
        buckets = {}
        for x, g in rows:
            if only_product and x.get("kind") != "product":
                continue
            k = keyfn(x)
            if k is None:
                continue
            b = buckets.setdefault(k, {"views": [], "likes": [], "replies": [],
                                       "age": 0.0})
            b["views"].append(g.get("views", 0) or 0)
            b["likes"].append(g.get("likes", 0) or 0)
            b["replies"].append(g.get("replies", 0) or 0)
            b["age"] += age_h(x)
        if not buckets:
            return
        print("\n=== %s ===" % title)
        print("  %-14s %4s %9s %9s %8s %8s %8s"
              % ("", "件数", "表示 平均", "表示 中央", "いいね", "返信", "平均経過"))
        for k, b in sorted(buckets.items(),
                           key=lambda kv: -median(kv[1]["views"])):
            n = len(b["views"])
            print("  %-14s %4d %9.1f %9.1f %8.1f %8.1f %7.1fh"
                  % (str(k), n,
                     sum(b["views"]) / n, median(b["views"]),
                     sum(b["likes"]) / n, sum(b["replies"]) / n,
                     b["age"] / n))

    def slot_of(x):
        """出した時刻を、午前・昼・夕方・夜に振り分ける。

        記録の時刻から出すので、あとから足した項目でも過去の分を数えられる。
        """
        try:
            h = int(str(x.get("at", ""))[11:13])
        except ValueError:
            return "?"
        # 0時台を先に見る。h < 11 から先に判定すると、
        # 深夜0時の投稿が「午前」に入ってしまう。実際に入っていた。
        if h < 5:
            return "深夜"
        if h < 11:
            return "午前"
        if h < 15:
            return "昼"
        if h < 19:
            return "夕方"
        if h < 22:
            return "夜"
        return "夜遅く"

    summarize("型べつ", lambda x: x.get("kind", "?"))
    summarize("リンクの置き方べつ", lambda x: x.get("link", "?"))
    # 遅れて埋めたものは、予定と違う時刻に出ている。時間帯の比較から外す。
    _all = rows
    rows = [(x, g) for x, g in rows if not x.get("catchup")]
    summarize("時間帯べつ", slot_of)
    rows = _all

    # ここから下は商品の投稿だけ。知識や予定と混ぜると比べられない。
    summarize("組み立てべつ（旧 vs 新）",
              lambda x: x.get("logic_version"), only_product=True)
    summarize("入口の型べつ",
              lambda x: x.get("hook_type") or "（型なし）", only_product=True)
    summarize("問いの型べつ",
              lambda x: x.get("ask_type") or x.get("cta_type")
              or "（型なし）", only_product=True)
    summarize("売場べつ",
              lambda x: x.get("category"), only_product=True)

    if missing:
        print("\n（%d件は取れませんでした）" % missing)
    print("\n表示回数は時間とともに増えます。出した直後の投稿は不利に見えるので、")
    print("比べるときは、どちらの型も同じくらい時間が経ってから見てください。")



def run_once(cfg, posted, slot_hour=None, dry=False, late=False, burst=False):
    """1件出す。slot_hour を渡すと、その枠の決まりで中身を選ぶ。

    (出した数, 理由) を返す。理由は ok / empty / blocked。
    「出すものが無い」と「出せなかった」を区別しないと、
    上限に当たっただけの枠まで消化済みにしてしまう。
    """
    want = int(cfg.get("threads", {}).get("postsPerRun", 2))

    # 候補を作る前にアカウントを見る。記録が欠けていても、
    # 実際に載っているものは候補から外せる。
    live = None
    heads = None
    if not dry:
        try:
            uid0, tok0 = credentials()
            live = recent_posts(uid0, tok0)
            if live:
                heads = {head_of(x.get("text")) for x in live}
        except SystemExit as ex:
            # 黙って進むと、重複よけの材料が無いまま選ぶことになる。
            print("  自分の投稿を見に行けませんでした: %s" % ex,
                  file=sys.stderr)
    picks = pick(cfg, posted, want, slot_hour, heads, burst=burst)
    if not picks:
        print("出せるものがありません。")
        return 0, "empty"

    print("▼ %d件を出します%s\n" % (len(picks), "（--dry-run なので出しません）" if dry else ""))
    for key, text, link in picks:
        print("── %s（%d文字）" % (key, len(text)))
        print(text)
        if link:
            print("   ↳ 返信として貼るリンク: %s" % link)
        print()

    if dry:
        return 0, "dry"

    uid, token = credentials()

    # 直前に誰かが出していないか。別の機械から重なって走っていた場合、
    # ここでしか気づけない。
    gap = int((cfg.get("threads") or {}).get("minGapMin", 10))
    if live is None:
        live = recent_posts(uid, token)
    # アカウントを見られないまま出すと、重複よけが働かない。
    # 枠を1つ落とすより、同じ投稿を二度出すほうが痛い。
    # 見えないときは出さない。
    if live is None:
        print("  自分の投稿を確認できないので、この枠は出しません。",
              file=sys.stderr)
        return 0, "blind"
    if live:
        t0 = live[0].get("timestamp") or ""
        try:
            last = (datetime.strptime(t0[:19], "%Y-%m-%dT%H:%M:%S")
                    + timedelta(hours=9))
            since = (datetime.now(JST).replace(tzinfo=None)
                     - last).total_seconds() / 60
        except ValueError:
            since = None
        if since is not None and since < gap:
            print("%.0f分前に投稿があります（%d分は空けます）。今回は出しません。"
                  % (since, gap), file=sys.stderr)
            print("別の場所からも動いている可能性があります。", file=sys.stderr)
            return 0, "blocked"

        # 時間が空いていても、同じ中身なら出さない。
        # 間隔だけ見ていた版は、21分空いた重複を通してしまった。
        heads = {head_of(x.get("text")) for x in live}
        for key, text, _link in picks:
            h = head_of(text)
            if h and h in heads:
                print("同じ内容がすでに載っています。今回は出しません。",
                      file=sys.stderr)
                print("  %s" % h, file=sys.stderr)
                return 0, "blocked"

    used, total = publishing_limit(uid, token)
    if used is not None and used + len(picks) > total:
        print("24時間の上限に近いので止めます（%s/%s）" % (used, total),
              file=sys.stderr)
        return 0, "blocked"

    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    # どの商品に人の書いた文があったかを控えておく
    _feed = load("assets/data/feed.json", []) or []
    caps = {("product:" + x["id"]): bool(x.get("cap")) for x in _feed}
    hooks = {("product:" + x["id"]): (x.get("mk2") or {}).get("hook_type")
             for x in _feed}
    ask_types = {("product:" + x["id"]): (x.get("mk2") or {}).get("ask_type")
                 for x in _feed}
    cats = {("product:" + x["id"]): x.get("c") for x in _feed}
    # 返信のリンクを楽天へ直接にしたか、サイトへ送ったか。クリック数を側ごとに足すため。
    _pol = link_policy()
    arms = {("product:" + x["id"]):
            (link_arm(x, _pol) if (x.get("url") or "").startswith(
                "https://hb.afl.rakuten.co.jp/") else "site")
            for x in _feed}
    # どちらの組み立てで出したか。あとで旧と新を比べるため。
    # 商品理解を持っているものだけが新しいほうを通る。
    # 2026-11-13 の標準形（反応＋価格＋一言）で書かれた商品理解は pattern_v4、
    # それ以前の形は marketing_v2 として残す。
    vers = {("product:" + x["id"]):
            ("pattern_v4" if (x.get("mk2") or {}).get("note")
             and (x.get("mk2") or {}).get("hook_type") in NEW_HOOK_TYPES else
             "marketing_v2" if x.get("mk2") else "legacy_v1")
            for x in _feed}
    # ツリー型の試し（exp-012）で出した1件だけ "tree"。pick() の中の
    # apply_tree_test が、決着したらここに書き残しておく。
    _tree_state = posted.get("tree_test") or {}
    tree_form_key = _tree_state.get("form_key") if _tree_state.get("done") else None
    ok = 0
    for key, text, link in picks:
        try:
            pid = publish(uid, token, text)
            if link:
                # 本文に入れず、自分の投稿への返信としてリンクを貼る。
                # 続けて叩くと弾かれることがあるので少し待つ。
                time.sleep(5)
                publish(uid, token, link, reply_to=pid)
        except Exception as ex:                           # noqa: BLE001
            print("  × %s の投稿に失敗: %s" % (key, ex), file=sys.stderr)
            # 失敗したことを記録に残す。
            #
            # 2026-09-07: 20:41 の1本が出なかった。起動はしていたのに、
            # なぜ出なかったのかを調べる材料が何も残っていなかった。
            # 失敗は stderr に出るだけで、手順は緑のまま終わる。
            # 価格ずれと同じで、誰も読まないところに置いても直らない。
            posted.setdefault("log", []).append({
                "key": key,
                "at": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
                "failed": True,
                "error": str(ex)[:200],
            })
            if "OAuth" in str(ex) or "190" in str(ex) or "401" in str(ex):
                print("     トークンが切れている可能性があります。"
                      "手元で python3 threads.py --refresh を実行してください。",
                      file=sys.stderr)
                break
            continue
        posted["keys"].append(key)
        kind = ("tip" if key.startswith("tip:") else
                "schedule" if key.startswith("schedule:") else
                "report" if key.startswith("report:") else
                "product" if key.startswith("product:") else
                "feature" if key.startswith("feature:") else
                "guide" if key.startswith("guide:") else "page")
        posted["log"].append({
            "key": key, "id": pid, "at": now, "kind": kind,
            # どの枠のぶんか。落ちた枠をあとから埋めたときも、
            # 本来の枠が分かるようにしておく。
            "slot": slot_hour,
            # 予定より1時間以上あとに出したものは、時間帯の比較から外せるようにする。
            "catchup": late,
            # 人が書いた文があったかどうか。
            # データだけの投稿と読み比べたときに、差が出るのかを見るため。
            "cap": caps.get(key, None),
            # どの入口の型で出したか。あとでどれが伸びたかを見るため。
            "hook_type": hooks.get(key),
            # 締めの問いの種類。問いどうしで反応の差を見るため。
            "ask_type": ask_types.get(key),
            # 売場。売場によって伸び方が違うかもしれない。
            "category": cats.get(key),
            # 旧い組み立てか、新しい組み立てか。
            "logic_version": vers.get(key,
                                      "legacy_v1" if kind == "product" else None),
            # あとで比べるために、どの出し方で出したかを残す。
            # 記録が無いと、伸びた理由が本文か返信かを言えなくなる。
            #
            # 2026-11-12: 豆知識は種類だけで "none" と決め打ちしていたが、
            # 実際は全件、案内文つきの返信リンクを持って出ている。
            # そのせいで「リンクの位置」の切り口が実態とずれ、
            # リンク無しの投稿が157件もあるように見えていた。
            # 種類で決めず、実際に出た形（返信に貼った／本文の中／無し）で書く。
            "link": ("reply" if link else
                     ("body" if "http" in (text or "") else "none")),
            "link_arm": arms.get(key) if kind == "product" else None,
            # 親で名前を伏せてリプで明かした1件だけ "tree"、ほかは全部 "flat"。
            "form": "tree" if key == tree_form_key else "flat",
            # セールの山場（burst）で出したもの。1日の上限を数えるため。
            "burst": bool(burst),
        })
        ok += 1
        print("  ✅ %s → %s" % (key, pid))
        # 続けて出すときは間を空ける。まとめて出すとスパムに見える。
        if ok < len(picks):
            time.sleep(30)

    posted["keys"] = posted["keys"][-2000:]
    posted["log"] = posted["log"][-400:]
    save(STATE, posted)
    print("\n%d件を出しました。" % ok)
    return ok, ("ok" if ok else "blocked")


# ------------------------------------------------- 落ちた枠を埋めながら走る
#
# GitHub の予定実行は、時刻どおりには動かない。
# 8/21〜8/28 の実行記録40回を数えたところ、
# 定刻に動いた回は 0回、遅れは平均48分・最大77分だった。
# さらに 1日の予定回数を増やすと、実行そのものが配信されなくなる。
#
#     5〜7回/日 … 配信率 100%（6日間）
#     11回/日  … 91%
#     14回/日  … 21%
#     17回/日  … 0%
#
# だから「予定した回数だけ起動する」ことに頼らない作りにする。
# 起動回数を1日4回まで減らし、そのかわり1回の起動が長く生き、
# その日の落ちた枠を見つけて埋める。
# 4回のうち1回でも動けば、その日の投稿は最後まで出る。


def slot_hours(cfg):
    return sorted(int(h) for h in ((cfg.get("threads") or {}).get("slots") or {}))


def done_slots(posted, day):
    """その日、すでに出した枠。"""
    ds = day.strftime("%Y-%m-%d")
    out = set()
    for x in posted.get("log") or []:
        if x.get("failed"):
            continue          # 失敗した枠は埋まっていない。次の起動に拾わせる
        at = x.get("at") or ""
        if at[:10] != ds:
            continue
        s = x.get("slot")
        if s is None:
            # 枠を記録する前の古い記録。出した時刻をその枠とみなす。
            try:
                s = int(at[11:13])
            except ValueError:
                continue
        out.add(int(s))
    return out


def next_action(hours, done, t, until, last, gap_min, max_late_h=3):
    """いま何をすべきか決める。時計に触らないので、机上で確かめられる。

    ("stop",) / ("post", 枠) / ("wait", 秒) のどれかを返す。
    """
    if t >= until:
        return ("stop",)
    # 遅れすぎた枠は捨てる。何時間も前の枠を夜にまとめて出すと、
    # 時間帯ごとの反応を比べる材料にならないうえ、まとめ出しに見える。
    due = []
    for h in hours:
        s = t.replace(hour=h, minute=0, second=0, microsecond=0)
        if s <= t and h not in done:
            if (t - s).total_seconds() <= max_late_h * 3600:
                due.append(h)
    if due:
        if last is None or (t - last).total_seconds() >= gap_min * 60:
            return ("post", due[0])
        nxt = min(until, last + timedelta(minutes=gap_min))
    else:
        nxt = until
        for h in hours:
            s = t.replace(hour=h, minute=0, second=0, microsecond=0)
            if s > t and h not in done:
                nxt = min(nxt, s)
                break
    return ("wait", max(60, min((nxt - t).total_seconds(), 300)))


def burst_now(t):
    """セールの山場（JST 20時台・21時台）かどうか。

    2026-09-04: 10分おきに起こしたのに、1時間に1本しか出なかった。
    枠を「時」で管理しているので、その時の枠が埋まると
    次の時が来るまで next_action が「待て」を返す。
    起こす回数だけ増やしても、この作りのままでは本数は増えない。

    山場だけは枠を見ない。間隔（minGapMin）は run_once が
    アカウントの最後の投稿と突き合わせて守るので、そちらに任せる。
    """
    if not sale_now(t):
        return False
    return t.hour in (20, 21)


def serve(cfg, until_s=None, window_h=4.0, gap_min=25, max_late_h=3,
          dry=False, push=False):
    """終わりの時刻まで生き続け、来た枠を出し、落ちた枠を埋める。"""
    hours = slot_hours(cfg)
    if not hours:
        print("枠が決まっていません。")
        return

    def now():
        return datetime.now(JST).replace(tzinfo=None)

    if until_s:
        hh, mm = (int(x) for x in until_s.split(":"))
        until = now().replace(hour=hh, minute=mm, second=0, microsecond=0)
        if until <= now():
            until += timedelta(days=1)
    else:
        # 起動そのものが平均48分遅れるので、終わりは時刻で決めず、
        # 「動き出してから何時間」で決める。そうすれば遅れて始まっても
        # 受け持ちの枠を最後まで見届けられる。
        until = now() + timedelta(hours=window_h)

    print("いまは %s、%s まで見張ります。枠: %s"
          % (now().strftime("%H:%M"), until.strftime("%m/%d %H:%M"),
             "、".join("%d時" % h for h in hours)))

    last = None
    made = 0
    while True:
        t = now()
        posted = load(STATE, {"keys": [], "log": []}) or {"keys": [], "log": []}
        done = done_slots(posted, t.date())
        if burst_now(t):
            # 山場でも無制限には出さない。1日の上限（burstDailyMax）を
            # 数え、達していたら出さずに終わる（2026-11-22）。
            # 上限が無いころは、候補が枯れたあとも10分ごとに
            # 豆知識が出続け、1日17本・うち豆知識16本になった。
            bmax = int((cfg.get("threads") or {}).get("burstDailyMax", 6))
            btoday = sum(1 for e in (posted.get("log") or [])
                         if e.get("burst")
                         and str(e.get("at") or "").startswith(
                             t.strftime("%Y-%m-%d")))
            if btoday >= bmax:
                print("\n── 山場の上限（1日%d本）に達しています。"
                      "出さずに終わります" % bmax)
                return
            # 枠を見ずに1本出して終わる。間隔は run_once が守る。
            print("\n── 山場の1本を出します（いま %s）" % t.strftime("%H:%M"))
            n, why = run_once(cfg, posted, slot_hour=t.hour, dry=dry,
                              late=False, burst=True)
            if dry:
                print("（--dry-run なので記録は残しません）")
                return
            if n and push and not push_state():
                print("記録を送れませんでした。ここで止めます。", file=sys.stderr)
            return
        act = next_action(hours, done, t, until, last, gap_min,
                           max_late_h)

        if act[0] == "stop":
            print("%s になりました。終わります（%d件）。"
                  % (t.strftime("%H:%M"), made))
            return
        if act[0] == "wait":
            if dry:
                print("待ちに入るところなので、--dry-run はここで終わります。")
                return
            time.sleep(act[1])
            continue

        h = act[1]
        late = (t - t.replace(hour=h, minute=0)).total_seconds() > 3600
        print("\n── %d時の枠を出します（いま %s%s）"
              % (h, t.strftime("%H:%M"), "、遅れて埋めます" if late else ""))
        try:
            n, why = run_once(cfg, posted, slot_hour=h, dry=dry, late=late)
        except Exception as ex:                               # noqa: BLE001
            # ここで落ちると、その日の残りの枠が全部消える。
            # 1枠ぶんの失敗で1日を落とさない。
            print("  × %d時の枠で例外: %s" % (h, ex), file=sys.stderr)
            n, why = 0, "blocked"
        if dry:
            print("（--dry-run なので記録は残しません）")
            return
        if n:
            made += n
            last = t
            if push and not push_state():
                # 記録を送れないまま出し続けると、次の回が同じものを出す。
                # 8/29 の重複はこれで起きた。押せなかったら、そこで止める。
                print("記録を送れませんでした。ここで止めます。"
                      "出したぶんは載っていますが、記録はこの回に残りません。",
                      file=sys.stderr)
                return
        elif why == "blocked":
            # 上限やトークンで出せなかっただけ。枠は使っていない。
            # ここを消化済みにすると、直ったあとも二度と出せなくなる。
            print("  出せなかったので、この枠は残したまま少し待ちます。")
            last = t
        else:
            # 出すものが無い枠で止まると、そこから先に進めなくなる。
            # 出せなかったことを記録して次の枠へ送る。
            entry = {
                "key": "skip:%d" % h, "id": None,
                "at": t.strftime("%Y-%m-%d %H:%M"), "kind": "skip",
                "slot": h, "catchup": False, "link": "none",
                "why": why,
            }
            if why == "empty":
                # 候補ゼロの内訳を残す（2026-12-04 furu承認の改善）。
                # 「材料なし」が何件あるかで、供給の問題か間隔の問題か
                # 朝の点検で切り分けられるようにする。
                try:
                    _feed = load("assets/data/feed.json", []) or []
                    _nomk2 = sum(
                        1 for _it in _feed
                        if not ((_it.get("mk2") or {}).get("hook")
                                and (_it.get("mk2") or {}).get("name")
                                and (_it.get("mk2") or {}).get("note")))
                    entry["supply"] = {
                        "feed": len(_feed),
                        "mk2_ready": len(_feed) - _nomk2,
                        "mk2_missing": _nomk2,
                    }
                except Exception:                            # noqa: BLE001
                    pass
            if why == "blind":
                # 自分の投稿を確認できないままの枠（トークン死に等）。
                # 従来の skip と区別し、ops/failed_posts.py が
                # workflow の要約で警告を出すよう failed を付ける。
                entry["failed"] = True
                entry["error"] = "blind: 自分の投稿を確認できない（トークン期限切れの可能性）"
            posted.setdefault("log", []).append(entry)
            save(STATE, posted)


LOCK = ".threads.lock"


def take_lock(what):
    """二重に走らせない。

    これまで、手元の見張り・GitHubの予定実行・手で叩いた素の実行が
    同時に走れる状態だった。どれも threads_posted.json を
    「読む→足す→書く」ので、重なると片方の記録が消える。
    記録が消えると、次の起動が同じものをもう一度出す。

    実際、8/28 17:02 に出た1件は素の実行から出たもので、
    記録は残ったが push されず、19時のコミットに紛れて入った。
    どこから出たのかを、あとから説明できない状態になっていた。
    """
    path = os.path.join(ROOT, LOCK)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:                                     # noqa: BLE001
            old = {}
        pid = old.get("pid")
        alive = False
        if pid:
            try:
                os.kill(int(pid), 0)
                alive = True
            except (OSError, ValueError):
                alive = False
        if alive:
            print("すでに走っています（%s / PID %s、%s に開始）。"
                  % (old.get("what", "?"), pid, old.get("at", "?")),
                  file=sys.stderr)
            print("重なると記録が壊れるので、こちらは何もせずに終わります。",
                  file=sys.stderr)
            return False
        print("前回の錠が残っていました（PID %s はもういません）。外して進みます。"
              % pid, file=sys.stderr)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "what": what,
                   "at": datetime.now(JST).strftime("%Y-%m-%d %H:%M")}, f)
    return True


def drop_lock():
    try:
        os.remove(os.path.join(ROOT, LOCK))
    except OSError:
        pass


def push_state():
    """出したそばから記録を送る。

    1回の起動が数時間続くので、最後にまとめて送ると、
    途中で止まったときに「出したのに記録が無い」状態になり、
    次の起動が同じものをもう一度出してしまう。

    ついでに、TOPの「Threadsの最近の投稿」欄の材料
    （threads_recent.json）も取り込み直して一緒に送る。
    鍵があるのはこの実行（投稿）だけなので、ここに相乗りする。
    材料の取り込みは失敗しても記録の送信を止めない
    （fetch_threads.refresh は例外を出さない）。
    """
    import subprocess
    try:
        import fetch_threads
        fetch_threads.refresh()
    except Exception:                                        # noqa: BLE001
        pass
    recent = "threads_recent.json"
    # 材料がまだ無いうちは、add の対象に入れない（pathspec が合わずに
    # 記録の送信ごと落ちるのを避ける）。
    targets = [STATE]
    if os.path.exists(os.path.join(ROOT, recent)):
        targets.append(recent)
    cmds = [
        ["git", "add"] + targets,
        ["git", "-c", "user.name=yasumiru-bot",
         "-c", "user.email=bot@users.noreply.github.com",
         "commit", "-m", "auto: Threadsへ投稿"],
    ]
    try:
        # 新規ファイル（未追跡）は git diff に出ないので、status で見る。
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--"] + targets,
            capture_output=True, text=True).stdout.strip()
        if not dirty:
            return True
        for c in cmds:
            subprocess.run(c, check=True)
        for _ in range(3):
            # --autostash が要る。手元で走らせると index.html などが
            # 生成し直されて汚れていることがあり、素の --rebase は
            # 「unstaged changes」で止まる。止まると記録が送られないまま
            # 残り、次の起動が同じものをもう一度出す。
            subprocess.run(["git", "pull", "--rebase", "--autostash",
                            "origin", "main"])
            if subprocess.run(["git", "push", "origin", "main"]).returncode == 0:
                return True
            time.sleep(5)
        print("  記録を送れませんでした。次の起動が同じものを出す恐れがあります。",
              file=sys.stderr)
        return False
    except Exception as ex:                                   # noqa: BLE001
        print("  記録の送信に失敗: %s" % ex, file=sys.stderr)
        return False


# ------------------------------------------------- 予定実行が届いているか

def check_duplicates():
    """アカウントに同じ投稿が並んでいないか。

    重複は表示を絞られる要因になるし、機械が回しているのも見える。
    出す前に止める仕掛けは入れたが、それが効かなかったときに
    気づけないのがいちばん困る。だから後からも数えられるようにしておく。
    """
    try:
        uid, token = credentials()
    except SystemExit:
        return
    live = recent_posts(uid, token, n=25)
    if not live:
        print("アカウントの投稿を取れませんでした。")
        return
    seen = {}
    dup = []
    for x in live:
        h = head_of(x.get("text"))
        if not h:
            continue
        if h in seen:
            dup.append((h, seen[h], x.get("timestamp", "")))
        else:
            seen[h] = x.get("timestamp", "")
    if dup:
        print("")
        print("⚠️  同じ内容が並んでいます（直近%d件のうち %d組）:" % (len(live), len(dup)))
        for h, a, b in dup:
            print("     %s" % h)
            print("       %s と %s" % (b[:16], a[:16]))
        print("   Threadsのアプリから片方を消してください。")
    else:
        print("直近%d件に重複はありません。" % len(live))


def doctor(days=7):
    """GitHub が予定実行をちゃんと配信しているかを数える。

    落ちていることに気づかないまま何日も投稿が止まる、というのが
    いちばん困る。だから配信率そのものを見られるようにしておく。
    """
    import urllib.request
    import subprocess
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"],
                             capture_output=True, text=True).stdout.strip()
        repo = re.sub(r"\.git$", "", re.split(r"github\.com[:/]", url)[-1])
    except Exception:                                         # noqa: BLE001
        print("リポジトリが分かりません。")
        return
    runs = []
    for p in (1, 2, 3):
        u = ("https://api.github.com/repos/%s/actions/runs?per_page=100&page=%d"
             % (repo, p))
        try:
            with urllib.request.urlopen(u, timeout=30) as r:
                runs += json.load(r).get("workflow_runs", [])
        except Exception as ex:                               # noqa: BLE001
            print("実行記録が取れません: %s" % ex)
            return
    since = datetime.now(JST).replace(tzinfo=None) - timedelta(days=days)
    rows = []
    for r in runs:
        # Cloudflare から起こすようになったので workflow_dispatch が本筋。
        # schedule だけを数えていたころの名残で、動いているのに
        # 「届いていません」と誤報していた。
        if r["event"] not in ("schedule", "workflow_dispatch"):
            continue
        t = (datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ")
             + timedelta(hours=9))
        if t < since:
            continue
        rows.append((t, r["name"], r["conclusion"], r["event"]))
    rows.sort()
    if not rows:
        print("この%d日、予定実行は一度も動いていません。" % days)
        return
    import collections
    per = collections.Counter()
    for t, name, _c, _e in rows:
        per[(t.strftime("%m/%d"), name)] += 1
    names = sorted(set(n for _, n, _c, _e in rows))
    print("予定実行が動いた回数（JST・%d日ぶん）" % days)
    print("  %-8s %s" % ("日", "  ".join("%-14s" % n[:14] for n in names)))
    for d in sorted(set(k[0] for k in per)):
        print("  %-8s %s"
              % (d, "  ".join("%-14s" % ("%d回" % per[(d, n)]) for n in names)))
    print("\n最後に動いたのは %s（%s）。"
          % (rows[-1][0].strftime("%m/%d %H:%M"),
             "Cloudflare" if rows[-1][3] == "workflow_dispatch" else "GitHubのschedule"))
    stale = [r for r in rows if r[3] == "schedule"]
    if stale and (rows[-1][0] - stale[-1][0]).total_seconds() < 0:
        print("⚠️  GitHubのscheduleが動いています。二重に起こすと記録が壊れます。")
    gap = (datetime.now(JST).replace(tzinfo=None) - rows[-1][0]).total_seconds() / 3600
    if gap > 8:
        print("⚠️  それから %.1f時間 空いています。予定実行が届いていません。" % gap)
        print("   Actions タブから手で動かすか、"
              "python3 threads.py --serve --until HH:MM を手元で走らせてください。")
    else:
        print("直近 %.1f時間以内に動いています。" % gap)
    # 予定実行そのものが落ちていないか。
    #
    # 2026-09-12: 利用者から「GitHubがエラーを出しているが大丈夫か」と
    # 聞かれた。実際に3回落ちていたのに、私は「失敗の記録はありません」と
    # 報告していた。
    #   report_failures() … 投稿しようとして失敗した記録しか見ない
    #   ops/failures.md  … 見張りの1つの段にしか掛かっていない
    # どちらも「gitを送り返す段で落ちた」を見られない。
    # 回数はこうして数えているのに、結果は見ていなかった。
    ng = [r for r in rows if r[2] == "failure"]
    if ng:
        print("\n⚠️  この%d日で %d回、予定実行そのものが落ちています:" % (days, len(ng)))
        for t, name, _c, _e in ng[-8:]:
            print("   %s %s" % (t.strftime("%m/%d %H:%M"), name))
        print("   理由は ops/failures.md か、Actions の実行の要約にあります。")
    else:
        print("この%d日、予定実行はすべて成功しています。" % days)
    check_duplicates()
    report_failures()


def report_failures(days=7):
    """出そうとして出せなかった投稿を数える。

    2026-09-07: 20:41 の1本が出なかった。起動はしていたのに、
    なぜ出なかったのかを調べる材料が何も残っていなかった。
    失敗は stderr に流れるだけで、手順は緑のまま終わる。
    数が残らないと、たまたまなのか続いているのかも分からない。
    """
    posted = load("threads_posted.json", {}) or {}
    since = (datetime.now(JST).replace(tzinfo=None)
             - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    bad = [x for x in (posted.get("log") or [])
           if x.get("failed") and (x.get("at") or "") >= since]
    if not bad:
        print("この%d日、投稿に失敗した記録はありません。" % days)
        return
    print("\n⚠️  この%d日で %d件、投稿に失敗しています:" % (days, len(bad)))
    for x in bad[-10:]:
        print("   %s %s — %s" % (x.get("at"), x.get("key"),
                                 (x.get("error") or "")[:80]))


def main():
    args = sys.argv[1:]

    # 知らない指定は、黙って無視せず止まる。
    #
    # 2026-09-07: 中身を見るつもりで --dry と打った。正しくは --dry-run。
    # 知らない指定は素通りし、下見のつもりが本当に投稿された。
    # 「効かなかった」より「打ち間違いに気づかない」ほうが高くつく。
    known = {"--report", "--doctor", "--setup", "--refresh", "--check",
             "--limit", "--dry-run", "--serve", "--until", "--hours",
             "--push", "--late", "--slot", "--now"}
    unknown = [a for i, a in enumerate(args)
               if a.startswith("--") and a not in known]
    if unknown:
        sys.exit("知らない指定です: %s\n使えるのは: %s"
                 % (" ".join(unknown), " ".join(sorted(known))))

    if "--report" in args:
        report()
        return
    if "--doctor" in args:
        doctor()
        return
    if "--setup" in args:
        setup()
        return
    if "--refresh" in args:
        refresh_token()
        return
    if "--check" in args:
        uid, token = credentials()
        ok, msg = token_expiry(token)
        print("トークン: %s" % ("使えます" if ok else "使えません — %s" % msg))
        if not ok:
            # 死んだトークンで緑のまま通すと、投稿が止まったまま
            # 誰も気づけない（2026-10-24〜11-09 の16日間の空転がそれ）。
            # workflow の最初の段で赤く落として、ここで止める。
            sys.exit(1)
        if ok:
            used, total = publishing_limit(uid, token)
            print("24時間の投稿数: %s / %s" % (used, total))
        return

    cfg = load("config.json")

    if "--limit" in args:
        uid, token = credentials()
        used, total = publishing_limit(uid, token)
        print("24時間の投稿数: %s / %s" % (used, total))
        return

    dry = "--dry-run" in args

    if "--serve" in args:
        if not dry and not take_lock("serve"):
            sys.exit(1)
        until = None
        if "--until" in args:
            until = args[args.index("--until") + 1]
        window = 4.0
        if "--hours" in args:
            window = float(args[args.index("--hours") + 1])
        th = cfg.get("threads") or {}
        try:
            serve(cfg, until, window_h=window,
                  gap_min=int(th.get("catchupGapMin", 25)),
                  max_late_h=float(th.get("maxLateHours", 3)),
                  dry=dry, push=("--push" in args))
        finally:
            if not dry:
                drop_lock()
        return

    # 素で叩いたときも枠は記録する。空のまま残すと、
    # 見張り側が「投稿した時刻」を枠とみなしてしまい、
    # 実際には出していない枠まで消化済みになる。
    if not dry and not take_lock("single"):
        sys.exit(1)
    posted = load(STATE, {"keys": [], "log": []}) or {"keys": [], "log": []}
    now_h = datetime.now(JST).hour
    try:
        n, _why = run_once(cfg, posted, slot_hour=now_h, dry=dry)
    finally:
        if not dry:
            drop_lock()
    if n and not dry:
        print("\n※ この実行は記録を送っていません（--push なし）。")
        print("   git add %s して push しないと、次の起動が同じものを出す恐れがあります。"
              % STATE)


if __name__ == "__main__":
    main()
