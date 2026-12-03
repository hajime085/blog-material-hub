#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
楽天市場APIから商品を取得して products.json を更新する。

  cp .env.example .env      # 初回だけ。.env に楽天のID・キーを書く
  python3 fetch_rakuten.py          # 値下がりした商品だけを取得（通常運転）
  python3 fetch_rakuten.py --seed   # 初回用。いま買える商品を「ウォッチ中」として掲載
  python3 fetch_rakuten.py --featured  # featured.txt のURLから「注目商品」を作る
  python3 fetch_rakuten.py food     # 特定カテゴリだけ

  そのあと  python3 build.py  でサイトを再生成する。


■ 割引率について（重要）

楽天の商品検索APIは「通常価格・定価」を返しません。返るのは現在価格だけです。
そのため当スクリプトは price_history.json に価格の観測履歴を持ち、
「過去60日で観測した最高値」を比較の基準にします。
これは定価ではなく当サイトが実際に見た価格なので、
サイト上の表記も「通常」ではなく「以前」になります（priceBasis: "history"）。

products.json の listPrice を手で書いた場合はそちらが優先され、
表記は「通常」になります（priceBasis: "manual"）。

初回は履歴が無いので、値下がりを1件も検知できません。
そのため初回だけ --seed を付けて実行します。これは値下がりを主張せず、
「ウォッチ中」のタグを付けて商品を並べ、同時に価格を記録します。
翌日以降に通常運転で回すと、値下がりを検知したものから %OFF が付いていきます。

--watch では「観測枠」も効きます。値引きの裏付けが取れない新規でも、
実績のある商品（レビュー100件以上・評価3.8以上）は上限付きで
「ウォッチ中」として観測に入れ、価格履歴を積みます。掲載の選定には
混ざりません。あわせて更新順（-updateTimestamp）の検索を記録だけの
実測として足しています（ops/update_probe.md）。

ポイント倍率も、価格と同じ作法で観測します（2026-11-15〜）。
商品レコードの pointInfo と point_history.json に残すだけで、
掲載の判定にも表示にもまだ使いません（ポイント評価軸の第一段階）。
"""

import collections
import hashlib
import http.client
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
JST = timezone(timedelta(hours=9))

# 2026年のインフラ刷新で、エンドポイントとパラメータが変わっている。
#   旧: https://app.rakuten.co.jp/services/api/...      （applicationId のみ）
#   新: https://openapi.rakuten.co.jp/ichibams/api/...  （applicationId + accessKey）
# さらに Origin / Referer を見てアクセス元を検査しており、
# アプリ設定の「許可されたWebサイト」に無いところからは 403 になる。
API_BASE = "https://openapi.rakuten.co.jp/ichibams/api"

# バージョンは新ゲートウェイで振り直されている。旧仕様の 20220601 を投げると
# 「API Configuration not found」になるので注意（存在しないバージョンと同じ扱い）。
ITEM_API_VERSION = "20260401"
ITEM_API = API_BASE + "/IchibaItem/Search/" + ITEM_API_VERSION

# ジャンル検索は、いまのところこのゲートウェイ上に見当たらない（404）。
# 商品検索のレスポンスに GenreInformation が含まれるので、実用上は困らない。
GENRE_API = API_BASE + "/IchibaGenre/Search/" + ITEM_API_VERSION

HISTORY_DAYS = 60          # 比較基準にする観測期間
REQUEST_INTERVAL = 1.1     # 楽天APIは秒間1リクエストが目安

# 取得したデータで上書きしてよいフィールド。
# ここに無いもの（caption / points / description / tags / hidden など）は
# 手で書いた内容をそのまま残す。
API_FIELDS = ("title", "rawTitle", "price", "image", "affiliateUrl", "shop",
              "reviewAverage", "reviewCount", "itemCode", "genreId",
              "startTime", "endTime")


# 手で書いた内容の物置。
#
# 2026-09-05: 9/4に商品理解を書いた「とろろ昆布」が、
# セールがいったん終わって外され、翌日また拾われたときに
# 新規として入り直し、書いた内容が消えていた。
# API_FIELDS の仕組みは「更新」のときしか効かない。
# 消して入れ直す経路では守れていなかった。
#
# 消すときに預けておき、同じ商品がまた来たら戻す。
HAND_FIELDS = ("caption", "points", "description", "tags", "listPrice",
               "marketing", "pitch_status", "unitNote", "hidden",
               "hiddenReason")


# 人が書いたもの。自動実行が上書きしてはいけない。
# listPrice・tags・unitNote は毎回計算し直すので、ここには入れない。
WRITTEN_BY_HAND = ("caption", "points", "description", "marketing",
                   "hidden", "hiddenReason")


def stamp_keisoku(doc):
    """products.json の affiliateUrl 全件に計測ID（yasumiru）を差し込む。

    2026-12-03 導入。保存の直前に呼ぶ。既に付いているものはそのまま。
    """
    for p in doc.get("products", []):
        u = p.get("affiliateUrl")
        if u and "_RTLink162012" not in u:
            p["affiliateUrl"] = re.sub(
                r"(hb\.afl\.rakuten\.co\.jp/hgc/[^/?]+)/?(\?pc=)",
                r"\1/_RTLink162012\2", u, count=1)


def with_prev(prev, fields):
    """すでにある商品の上に、APIから取れた項目だけを重ねる。

    2026-09-10: 9/13開始の商品に書いたキャプションと商品理解が、
    同じ日の巡回で消えていた。開始前の商品を作るところが2箇所あり、
    どちらも既存を見ずに辞書をまるごと作り直していた。
    開始前の商品は始まるまで何度も拾い直されるので、
    書いても書いても、次の巡回で空に戻る。

    9/5に hand_attic.json を入れたが、あれは「消してから足し直す」経路
    にしか効かない。ここは消さずに上書きしていたので素通りしていた。

    手で書いた項目は、prev にあればそのまま残す。
    無いときだけ空の初期値を置く。
    """
    out = dict(prev or {})
    for k, v in fields.items():
        # 人が書いた項目だけを守る。
        #
        # HAND_FIELDS をそのまま使ってはいけない。あちらには listPrice や
        # tags のように「APIやタイトルから毎回計算し直すもの」が入っている。
        # それを守ると、参考価格が古いまま固定されてしまう。
        # 2026-09-07 に直したばかりの「安く見えて安くない」を、
        # 自分で作り直すことになる。
        if k in WRITTEN_BY_HAND and out.get(k):
            continue
        out[k] = v
    return out


def stash_hand(attic, p):
    """消す商品の手書きぶんを物置に預ける。"""
    code = p.get("itemCode")
    if not code:
        return
    body = {k: p[k] for k in HAND_FIELDS if p.get(k)}
    if p.get("captionAuto"):
        # 履歴プールからの復活（expand_from_history）が付けた機械生成の
        # キャプションは、人が書いたものではない。「手書きの物置」に
        # 混ぜると、次に拾ったとき手書きとして戻ってきてしまう。
        body.pop("caption", None)
    if body:
        body["_stashedAt"] = datetime.now(JST).strftime("%Y-%m-%d")
        attic[code] = body


def restore_hand(attic, p):
    """また拾った商品に、預けてあった手書きぶんを戻す。"""
    body = attic.get(p.get("itemCode"))
    if not body:
        return False
    for k, v in body.items():
        if k.startswith("_"):
            continue
        if not p.get(k):
            p[k] = v
    return True


# ------------------------------------------------------------------ helpers
def load_json(name, default=None):
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(name, obj):
    with open(os.path.join(ROOT, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def load_dotenv():
    """.env があれば環境変数として読み込む。
    IDをコードにもチャットにも残さないための入り口。"""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key.strip(), val)


def credentials(cfg):
    load_dotenv()
    app_id = os.environ.get("RAKUTEN_APP_ID") or cfg["rakuten"].get("appId") or ""
    access_key = os.environ.get("RAKUTEN_ACCESS_KEY") or cfg["rakuten"].get("accessKey") or ""
    aff_id = os.environ.get("RAKUTEN_AFFILIATE_ID") or cfg["rakuten"].get("affiliateId") or ""
    if not app_id:
        sys.exit(
            "アプリIDが見つかりません。\n\n"
            "  1. .env.example を .env にコピーする\n"
            "       cp .env.example .env\n"
            "  2. .env を開いて、あなたのIDを書き込む\n\n"
            ".env は .gitignore に入っているのでコミットされません。\n"
            "（アプリIDの取得: https://webservice.rakuten.co.jp/app/create ）"
        )
    if not access_key:
        sys.exit(
            "アクセスキー（accessKey）が見つかりません。\n\n"
            "2026年のAPI刷新で、アプリIDに加えて accessKey が必須になりました。\n"
            "楽天ウェブサービスのアプリ管理画面で確認して、.env の\n"
            "  RAKUTEN_ACCESS_KEY=...\n"
            "に書き込んでください。"
        )
    if not aff_id:
        print("[注意] アフィリエイトIDが未設定です。リンクは通常の商品URLになります。", file=sys.stderr)
    return app_id, access_key, aff_id


class UpstreamError(Exception):
    """楽天側の一時的な不調。こちらの設定は間違っていない。

    2026-09-08: 見張りが5日で7回落ちていた。api_get は 429 以外の
    HTTP エラーをすべて SystemExit で投げており、SystemExit は
    Exception ではないので、売場ごとの受け止めを素通りしていた。
    楽天が一度 500 系を返すだけで、11売場ぶんの実行が丸ごと死ぬ。

    設定の間違い（403・400）は SystemExit のまま止める。直すのは人。
    向こうの不調はこの型で投げる。1売場を諦めて、残りを続ける。
    """


def api_get(url, params, site_url):
    """新APIは Origin / Referer でアクセス元を見ている。
    アプリ設定の「許可されたWebサイト」と一致する値を必ず送る。"""
    origin = site_url.rstrip("/")
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    req = urllib.request.Request(url + "?" + query, headers={
        "User-Agent": "yasumiru-builder/1.0",
        "Origin": origin,
        "Referer": origin + "/",
        "Accept": "application/json",
    })
    # except を抜けると例外変数は消えるので、外の変数に控えておく。
    failure = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as ex:
            failure = ex
            # 流量制限。少し待てば通るので、間隔を空けて数回試す。
            if ex.code == 429 and attempt < 3:
                wait = 5 * (attempt + 1)
                print("     （混み合っています。%d秒待ちます）" % wait)
                time.sleep(wait)
                continue
            # 向こう側の一時的な不調。こちらの設定は間違っていないので、
            # 待てば通る。
            #
            # 2026-09-07: 見張りが10回に2回落ちていた。通信の切断を
            # 再試行するようにしたが、翌日も 00:20 に落ちた。
            # 原因はこちら。429 以外の HTTP エラーはすべて SystemExit で、
            # SystemExit は Exception ではないので、売場ごとの受け止めも
            # 素通りする。楽天が一度 500 を返すだけで実行全体が死んでいた。
            if ex.code in (500, 502, 503, 504) and attempt < 3:
                wait = 5 * (attempt + 1)
                print("     （楽天側が %d を返しました。%d秒待ちます）"
                      % (ex.code, wait))
                time.sleep(wait)
                continue
            break
        # 2026-09-07: 見張りが10回に2回落ちていた。落ちる場所は毎回ちがい、
        # 13分〜21分と時間もばらばらだった。ここで拾っていたのは HTTPError だけで、
        # 接続が切れた・応答が途中で終わった・返事が JSON でなかった、という
        # 一過性の失敗は再試行されずそのまま落ちていた。
        # 1回の見張りで数百回叩くので、1回でも起きれば全部が止まる。
        except (urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError, http.client.HTTPException) as ex:
            failure = None
            if attempt < 3:
                wait = 3 * (attempt + 1)
                print("     （つながりませんでした: %s。%d秒待ってやり直します）"
                      % (type(ex).__name__, wait))
                time.sleep(wait)
                continue
            raise UpstreamError("つながりませんでした: %s" % ex)

    if failure is not None:
        ex = failure
        body = ""
        try:
            body = ex.read().decode("utf-8", "replace")[:400]
        except Exception:                                   # noqa: BLE001
            pass
        if ex.code == 403:
            raise SystemExit(
                "\n403 Forbidden: アクセス元が許可されていません。\n\n"
                "確認するところ:\n"
                "  1. 楽天ウェブサービスのアプリ設定「許可されたWebサイト」に\n"
                "     %s が入っているか（https:// と末尾の / は付けない）\n"
                "  2. アプリケーションタイプが「Webアプリケーション」になっているか\n"
                "  3. config.json の site.url が実際のドメインと一致しているか\n"
                "     （いまスクリプトが名乗っているのは %s です）\n\n"
                "サーバーの返答: %s"
                % (origin.replace("https://", "").replace("http://", ""), origin, body)
            )
        if ex.code == 400 and "API Configuration not found" in body:
            raise SystemExit(
                "\n400: そのAPIバージョンが存在しません。\n\n"
                "楽天はゲートウェイ刷新にあわせてAPIのバージョン番号を振り直しています。\n"
                "いまスクリプトが使っているのは %s です。\n"
                "楽天側でまた更新された場合、このエラーが出ます。\n\n"
                "対処: fetch_rakuten.py の ITEM_API_VERSION を新しい番号に変えてください。\n"
                "（アプリIDやアクセスキーが原因なら、それぞれ別のエラーが返ります）\n\n"
                "サーバーの返答: %s" % (ITEM_API_VERSION, body)
            )
        if ex.code == 400:
            raise SystemExit(
                "\n400 Bad Request: パラメータに問題があります。\n\n"
                "サーバーの返答: %s" % body
            )
        if ex.code == 403 and "Invalid Access Key" in body:
            raise SystemExit(
                "\n403: accessKey が正しくありません。\n"
                ".env の RAKUTEN_ACCESS_KEY を確認してください。\n\n"
                "サーバーの返答: %s" % body
            )
        if ex.code == 429 or ex.code >= 500:
            raise UpstreamError("HTTP %s %s（楽天側の不調）: %s"
                                % (ex.code, ex.reason, body[:120]))
        raise SystemExit("\nHTTP %s エラー: %s\n%s" % (ex.code, ex.reason, body))

    raise SystemExit("\n楽天APIに接続できませんでした。ネットワークを確認してください。")


# 楽天の商品名は、店舗が付けた販促の飾りで埋まっていることが多い。
#   例: ＼送料無料／【あす楽】★店内最安値★ 商品名 まとめ買い
# そのまま並べるとカードが読めなくなるので、飾りは外して
# 意味のあるものはタグへ移す。
# 載せない売場。CD・DVD・音楽まわり。
# 101240（CD・DVD・楽器）は config の genres からも外してあるが、
# 子ジャンルは別の検索にも現れるので、IDでも弾く。
NG_GENRES = set()


PROMO_WORDS = ["送料無料", "あす楽", "ポイント", "最安", "在庫処分", "セール", "SALE",
               "訳あり", "アウトレット", "まとめ買い", "限定", "クーポン", "実質", "P5倍",
               "翌日配送", "即納", "新品", "正規品", "父の日", "母の日", "お中元", "お歳暮",
               "円以上", "注文可能", "エントリー", "倍", "ゆうパケット", "宅配便", "配送",
               "楽天1位", "楽天2位", "楽天3位", "位受賞", "ランキング", "高評価", "レビュー",
               "お届け", "出荷", "翌日", "当日", "発送", "在庫あり", "日以内",
               # 括弧の先頭に置かれる期間・値引きの煽り。
               # 【最大 半額 8/30(日)23:59マデ】が剥がせず商品名に残っていた。
               "半額", "タイムセール", "マデ", "まで", "時間限定", "本日", "今だけ",
               "特価", "均一", "OFF", "オフ", "%"]
TAGGABLE = {"送料無料": "送料無料", "あす楽": "あす楽", "まとめ買い": "まとめ買い",
            "訳あり": "訳あり", "アウトレット": "アウトレット", "在庫処分": "在庫処分"}


def clean_title(raw):
    """飾りを落として、商品名として読める形にする。

    先頭の飾りは何層にも重なっている:
      77%OFF!【期間限定：990円～1,390円！】【年間ランキング3位】 UVパーカー
    括弧を剥がすと裸の煽りが現れ、煽りを剥がすと括弧が現れる。
    そのため、変化しなくなるまで剥がし続ける。
    """
    # 括弧にも記号にも囲まれていない、先頭の売り文句
    LEAD2 = (r"(クーポン[^ 　]{0,4}で?[^ 　]{0,16}円[～〜]?|"
             r"ゆうパケット[^ 　]{0,10}|[^ 　]{0,6}送料\d+円|\d+円以上で注文可能|"
             r"\d+月限定\s*[（(]?要エントリー[）)]?|要エントリー|"
             r"エントリーで[^ 　]{0,10}|最大\d+倍|全品\d+%?[オフOFF]+|"
             r"店内?全品\d+\s*[%％]?\s*(?:OFF|off|オフ)?)")
    LEAD = (r"(\d+\s*[%％]\s*(?:OFF|オフ|off)[!！]?|店内最安値|最安値挑戦?中?|最安値|"
            r"期間限定|数量限定|タイムセール|超特価|激安|"
            r"[PpＰ]\s?\d+\s?(倍|限定)|ポイント\s?\d+倍|楽天ランキング\s?\d+位|"
            r"楽天\s?\d+位|ランキング\s?\d+位|\d+年間MVP|年間MVP|"
            r"まとめて購入がお得[♪！!]?|買うほどお得|お得♪|"
            r"[PpＰ]\s?\d+限定|\d+限定|1位|第\d+位|"
            r"本日限り|即日発送|翌日発送|新生活|大特価|お買い得|SALE|セール|"
            r"売り切れ次第終了|在庫限り|残りわずか|"
            # 「週末限定セール 南まぐろ」のように、括弧も記号も無い頭の煽り
            r"[^ 　]{0,4}限定セール|週末限定|本日限定|今だけ|\d+\s*時間限定)")
    # 【8月26日（水）00:00～23:59】のように、中身が日時だけの括弧。
    # 販促の語が1つも無いので、これまで剥がせず商品名の頭に残っていた。
    DATE_ONLY = re.compile(r"^[\s\d年月日（）()月火水木金土日曜:：～〜\-–—/.、,]+$")

    PRICE_PITCH = re.compile(r"\d\s*[円¥￥].{0,10}(価格|セット|購入|以上|ポッキリ|OFF|オフ|引|off)"
                             r"|(価格|ポッキリ|OFF|オフ|クーポン|セール).{0,8}\d\s*[円¥￥]"
                             r"|\d+\s*%\s*(OFF|オフ|off)|ポッキリ|提供価格"
                             r"|\d[\d,]*\s*円\s*[～〜→]")

    t = raw
    for _ in range(10):
        before = t
        # ＼…／ の中身。日付の「8/29」で切れないよう、閉じ記号は開き記号に
        # 合わせる。以前は [^／/] だったので ＼24時間タイムセール☆8/29 10:00～／
        # が「8/」で切れ、「29 10:00～／」が商品名の頭に残っていた。
        t = re.sub(r"＼[^／]{0,44}／", " ", t)
        t = re.sub(r"\\[^/]{0,44}/", " ", t)
        t = re.sub(r"[★☆◆◇■□●○▼▲！!]+", " ", t)              # 装飾記号
        t = re.sub(r"\s+", " ", t).strip()
        t = re.sub(r"^\d\.\d{1,2}\s*(?=[^\d\s])", "", t)     # 先頭に紛れた評価値
        # 先頭の「3,990円→2990円」。値段は価格欄に出すので商品名には要らない。
        t = re.sub(r"^\s*[\d,]{3,9}\s*円\s*[→⇒]\s*[\d,]{3,9}\s*円[！!]?\s*", "", t)

        # 先頭の括弧のうち、販促・値段の話・単価のものを剥がす。
        # 中身が販促だと分かっている場合だけ剥がすので、長さは緩めでよい。
        # 「8/21 10時〜24H限定：1枚1,290円 2枚購入クーポンで」のように長い。
        # 閉じ記号は開き記号に合わせる。以前はどの閉じ記号でも止まったので、
        # 【最大 半額 8/30(日)23:59マデ】が「(日)」の ) で切れて剥がせなかった。
        m = re.match(r"\s*(?:【([^】]{1,44})】|《([^》]{1,44})》|『([^』]{1,44})』"
                     r"|\[([^\]]{1,44})\]|（([^）]{1,44})）|\(([^)]{1,44})\))", t)
        if m:
            inner = next(g for g in m.groups() if g is not None)
            if (any(w in inner for w in PROMO_WORDS)
                    or PRICE_PITCH.search(inner) or UNIT_RE.search(inner)
                    or (DATE_ONLY.match(inner) and re.search(r"\d", inner))):
                t = t[m.end():]

        # 裸の売り文句を剥がす
        for pat in (LEAD2, LEAD):
            m = re.match(r"\s*" + pat + r"\s*[ 　/／|｜、,・:：]*", t)
            if m and m.end() > 0:
                t = t[m.end():]

        t = re.sub(r"\s+", " ", t).strip(" 　-–—/／|｜,、・:：")
        if t == before:
            break

    # 末尾によくある店舗の符牒（@zb など）を落とす
    t = re.sub(r"\s+[@＠][A-Za-z0-9_]{1,8}$", "", t)
    if len(t) > 52:
        cut = t[:52]
        sp = cut.rfind(" ")
        t = (cut[:sp] if sp > 30 else cut).rstrip(" 　") + "…"
    return t or raw[:52]


# 「1枚あたり1,528円」のような単価は、商品名から消すのではなく
# 値札の下段（unitNote）へ移す。このサイトで一番効く情報なので。
UNIT_RE = re.compile(r"(\d+\s*(?:枚|本|個|袋|食|包|回|杯|粒|着|足|セット|kg|g|ml|L)\s*"
                     r"あたり\s*[約]?\s*[¥￥]?\d[\d,]*\s*[円¥￥])")


ARROW_RE = re.compile(
    r"([\d,]{3,9})\s*円\s*(?:→|⇒|->|=>|▶)\s*([\d,]{3,9})\s*円")


def list_price_from_title(raw_title, price):
    """タイトルに書かれた「3,790円→1,999円」から、セール前の価格を読む。

    楽天APIは定価を返さない。一方で値引きの大きい商品ほど、
    ショップ自身がタイトルに「◯円→◯円」と書いている。
    これを使えば、価格履歴が溜まるのを待たずに %OFF を出せる。

    ただしタイトルはショップが自由に書ける宣伝文で、そのままでは信用できない。
    そこで「矢印の右側が、いま実際に売られている価格と一致すること」を条件にする。
    一致していれば、左側がセール前だという主張はその場で裏が取れる。

    「77%OFF!【990円〜1,390円】」のように右側が価格帯の形式は、
    どれがセール前か決められないので採用しない。
    「50円OFFクーポン」のような割引額だけの表記も、値下げではないので読まない。
    """
    if not raw_title or not price:
        return None
    for m in ARROW_RE.finditer(raw_title):
        try:
            before = int(m.group(1).replace(",", ""))
            after = int(m.group(2).replace(",", ""))
        except ValueError:
            continue
        # 右側が実売価格と一致しなければ、別の商品や別容量の話。読まない。
        if after != int(price):
            continue
        if before <= after:
            continue
        # 桁の打ち間違いや「1円→」のような釣りを弾く。
        if before > after * 20:
            continue
        if (before - after) / before < 0.05:
            continue
        return before
    return None


# 「クーポン利用で5kgあたり2250円」のように、条件付きの単価。
# 実際に払う額と違うので、そのまま単価として出すと嘘になる。
CONDITIONAL_UNIT = re.compile(
    r"(クーポン|エントリー|まとめ買い|\d+個以上|\d+点以上|セット購入|"
    r"最大|実質|ポイント|同梱|複数購入)[^。]{0,12}$")


CONDITIONAL_RE = re.compile(
    r"(クーポン[^0-9]{0,8}|エントリー[^0-9]{0,8}|実質[^0-9]{0,4}|"
    r"まとめ買い[^0-9]{0,8}|\d\s*点以上[^0-9]{0,8})"
    # 「最大1,000円OFF」は買える値段ではなく割引額なので、除く。
    r"([0-9,]{2,9})\s*円(?!\s*(?:OFF|off|オフ|引き|値引|以上))")


def conditional_price(raw_title, price):
    """「クーポンで1,000円」のような条件つきの値段を見つける。

    嘘ではないが、クーポンを取っていない人はその値段では買えない。
    実売と一致しないなら、安く見えるだけの表記なので載せない。
    一致しているなら、条件を満たさなくてもその値段なので問題ない。
    """
    for m in CONDITIONAL_RE.finditer(raw_title or ""):
        try:
            stated = int(m.group(2).replace(",", ""))
        except ValueError:
            continue
        if stated < 100 or stated == price:
            continue
        return stated
    return None


def unit_note_from_title(raw):
    """タイトルに書かれた単価を読む。ただし条件付きのものは読まない。

    「5kgあたり2250円」と書いてあっても、その手前に「クーポン利用で」が
    付いていれば、それはクーポンを使ったときの値段。
    実売価格の横にそのまま並べると、読者に嘘をつくことになる。
    """
    m = UNIT_RE.search(raw)
    if not m:
        return None
    # 単価の表記より前の部分に条件が書かれていないかを見る。
    if CONDITIONAL_UNIT.search(raw[:m.start()]):
        return None
    return re.sub(r"\s+", "", m.group(1))


def tags_from_title(raw):
    found = []
    for needle, tag in TAGGABLE.items():
        if needle in raw and tag not in found:
            found.append(tag)
    return found[:2]


def sale_status(raw, tolerance_hours=24):
    """いま買えるかどうか。

    在庫あり(availability=1)でも、販売期間がまだ始まっていない商品がある。
    「9月3日20時から」のようなものを今日載せても、読者は買えない。
    特価サイトで一番やってはいけないことなので、ここで弾く。

    ただし「今夜20時から数量限定」のような近い開始は、
    予告として載せる価値があるので許容する（既定は24時間先まで）。

    戻り値: (載せてよいか, 理由, 開始日時)
    """
    now = datetime.now(JST)

    def parse(v):
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
            try:
                d = datetime.strptime(v, fmt)
                return d if d.tzinfo else d.replace(tzinfo=JST)
            except ValueError:
                continue
        return None

    start = parse(raw.get("startTime") or "") if raw.get("startTime") else None
    end = parse(raw.get("endTime") or "") if raw.get("endTime") else None

    if end and end < now:
        return False, "販売期間が終了しています（%s まで）" % end.strftime("%-m月%-d日"), None
    if start and start > now:
        hours = (start - now).total_seconds() / 3600
        if hours > tolerance_hours:
            return False, "販売開始が%s（%.0f日先）" % (start.strftime("%-m月%-d日 %-H時"), hours / 24), start
        return True, "", start
    return True, "", None


def merge_shipping_tag(tags, free):
    """楽天が返した送料の事実を、タグに反映する。

    free が None のときは分からないということなので、何もしない。
    分からないものを「送料別」として出すと、事実でないことを言うことになる。
    """
    tags = list(tags or [])
    if free is True and "送料無料" not in tags:
        tags.append("送料無料")
    elif free is False and "送料無料" in tags:
        # 名前に「送料無料」と書いてあっても、条件つきのことがある。
        # 楽天のデータのほうを信じる。
        tags.remove("送料無料")
    return tags


def product_id(item_code):
    return "r" + hashlib.sha1(item_code.encode("utf-8")).hexdigest()[:9]


def big_image(urls):
    """楽天のサムネイルURLは _ex= でサイズを指定できる"""
    if not urls:
        return ""
    url = urls[0] if isinstance(urls[0], str) else urls[0].get("imageUrl", "")
    if "_ex=" in url:
        url = url.split("_ex=")[0] + "_ex=600x600"
    return url


# ------------------------------------------------------------------ history
def update_history(history, pid, price, today):
    """その日の観測値を記録する。1日1件。

    同じ日に何度も見に行く場合は、高いほうを残す。
    最新で上書きすると、昼にセールが始まった時点でその日の平常価格が消え、
    「何と比べて安いのか」が分からなくなる。
    比較の基準は過去の最高値なので、その日の最高値を残すのが正しい。
    """
    rec = history.setdefault(pid, [])
    if rec and rec[-1][0] == today:
        rec[-1] = [today, max(rec[-1][1], price)]
    else:
        rec.append([today, price])
    cutoff = (datetime.now(JST) - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    history[pid] = [r for r in rec if r[0] >= cutoff][-HISTORY_DAYS:]
    return history[pid]


# ------------------------------------------------------------------ points
# ポイント倍率の観測（2026-11-15、第一段階は取得・保存・履歴だけ）。
#
# 楽天の「安さ」の本体はポイント還元だが、サイトの物差しは本体価格の
# 値下がりだけを見てきた。評価軸は分けたまま（倍率を価格の安さの
# 証明にはしない）、倍率も価格と同じ作法で観測を始める。
# 掲載の判定と表示はまだ変えない。
#
# APIの仕様で気を付けることが2つある。
#   ・pointRate は通常ポイント1倍を含む総倍率（上乗せ分だけではない）
#   ・終了まで24時間を切った倍率は API に出なくなる。だから一度
#     取得した倍率は、保存した終了日時を正として扱う
#
# 取得の結果は3状態に分けて pointInfo の status に記録する。
#   ok       … 取得できて、倍率フィールドが返った
#   no_rate  … 取得できたが、倍率フィールドが返らなかった
#   failed   … 取得そのものが失敗した
# failed と no_rate では、保存済みの倍率データ（rate / start / end /
# fetchedAt）には触らない。取得失敗を「倍率が終わった」と誤認すると、
# 生きている倍率を消してしまう。checkedAt は「最後に取得を試みた
# 日時」で、3状態とも更新する。保存した終了日時を過ぎた倍率は
# 「有効な倍率」として扱わない（判定は後段。履歴には残す）。

_POINT_DT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                     "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
                     "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
                     "%Y-%m-%d")


def _fetched_stamp():
    """取得日時の記録（bumpedAt と同じ書式に揃える）。"""
    return datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_point_dt(value):
    """ポイント期間の日時文字列を読む。読めなければ None。

    APIが返す書式は揺れるので決め打ちにせず候補を総当たりする。
    「読めない＝終わった」と決めつけないための戻り値。
    """
    s = (value or "").strip() if isinstance(value, str) else ""
    if not s:
        return None
    for fmt in _POINT_DT_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def point_info_from_api(item, fetched_at):
    """APIの商品フィールドから、ポイントの観測を1件作る。

    formatVersion 2 の応答はフラットで、pointRate /
    pointRateStartTime / pointRateEndTime が商品フィールドに並ぶ。

    pointRate が無い・解釈できない応答は「観測できなかった」として
    None を返す。1倍（通常倍率）と偽って記録すると、あとから
    「見に行って1倍だった」のか「見ていない」のか区別できない。
    """
    raw = item.get("pointRate")
    if raw is None:
        return None
    try:
        rate = int(raw)
    except (TypeError, ValueError):
        try:
            rate = int(float(raw))
        except (TypeError, ValueError):
            return None
    if rate < 1:
        rate = 1

    def _s(v):
        return v if isinstance(v, str) else ("" if v is None else str(v))

    return {
        "rate": rate,
        "start": _s(item.get("pointRateStartTime")),
        "end": _s(item.get("pointRateEndTime")),
        "fetchedAt": fetched_at,
        "status": "ok",
        "checkedAt": fetched_at,
    }


def merge_point_info(prev, fresh):
    """保存済みのポイント情報に、新しい観測を重ねる。

    終了まで24時間を切ると倍率が API から消える仕様がある。
    そのため、保存済みの倍率（1倍超）の終了日時がまだ未来なら、
    「1倍に戻った」という観測が来ても保存側を正とし、終了日時は
    消さない。倍率データの取得日時（fetchedAt）も保存側のままにし、
    「見に行った」事実は checkedAt にだけ残す。終了日時が
    読めない・過ぎている場合は、新しい観測（1倍）をそのまま採用する。
    """
    if fresh is None:
        return prev
    if (fresh.get("rate") or 1) > 1:
        return fresh
    if prev and (prev.get("rate") or 1) > 1:
        end = _parse_point_dt(prev.get("end"))
        now = datetime.now(JST).replace(tzinfo=None)
        if end is not None and end > now:
            out = dict(prev)
            out["status"] = "ok"
            out["checkedAt"] = (fresh.get("checkedAt")
                                or fresh.get("fetchedAt")
                                or out.get("checkedAt"))
            return out
    return fresh


def point_check_no_rate(prev, stamp):
    """取得はできたが倍率フィールドが返らなかった、という記録。

    保存済みの倍率データには触らず、status と checkedAt だけ進める。
    まだ倍率を観測したことのない商品（prev が無い）には付ける
    先が無いので None のままにする（「倍率なしの記録」は、
    守るべき既存データがある場合にだけ意味を持つ）。
    """
    if not prev:
        return None
    out = dict(prev)
    out["status"] = "no_rate"
    out["checkedAt"] = stamp
    return out


def point_check_failed(prev, stamp):
    """取得そのものが失敗した、という記録。

    保存済みの倍率データには一切触らない。失敗を「倍率の終了」と
    誤認して消すのが一番まずい。守るべきデータが無い商品には
    付ける先が無いので None のままにする。
    """
    if not prev:
        return None
    out = dict(prev)
    out["status"] = "failed"
    out["checkedAt"] = stamp
    return out


def update_point_history(history, pid, rate, today):
    """その日のポイント倍率を記録する。価格履歴と同じ作法。

    同じ日に何度も見に行った場合は高いほうを残す。
    「その日に◯倍だった」という事実は、その日の最高倍率で
    代表させる。価格履歴が「その日の最高値」を残すのと同じ考え方。
    """
    rec = history.setdefault(pid, [])
    if rec and rec[-1][0] == today:
        rec[-1] = [today, max(rec[-1][1], rate)]
    else:
        rec.append([today, rate])
    cutoff = (datetime.now(JST) - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    history[pid] = [r for r in rec if r[0] >= cutoff][-HISTORY_DAYS:]
    return history[pid]


def price_returned(records, current, tolerance=0.02):
    """セールが終わって、値段が元に戻ったか。

    このサイトは値下がりした瞬間だけを載せる。
    値段が戻った商品は、もう載せる理由がない。
    直してまで、あとから買う人はいない。

    ゆらぎで消さないように、少しの上がりは見逃す。
    2,992円が2,998円になったのは「戻った」ではない。
    """
    vals = [p for _, p in records if p]
    if not vals:
        return False
    low = min(vals)
    return current > low * (1 + tolerance) and current > low + 50


def pre_start_candidate(raw, start_at, min_off, ahead_hours, min_reviews,
                        min_rating, records=()):
    """まだ始まっていない商品を、開始前の枠に入れてよいか。

    入れる条件は「まもなく始まる特価」の枠と同じにする。
    値引きの裏が取れていて、大きく下がっているものだけ。
    枠が違っても看板は同じなので、基準を分ける理由がない。
    """
    now = datetime.now(JST).replace(tzinfo=None)
    t = start_at.replace(tzinfo=None) if start_at.tzinfo else start_at
    if not (now < t <= now + timedelta(hours=ahead_hours)):
        return None
    if (raw.get("reviewCount") or 0) < min_reviews:
        return None
    if float(raw.get("reviewAverage") or 0) < min_rating:
        return None
    if conditional_price(raw["rawTitle"], raw["price"]):
        return None
    # 値引きの裏は2つの経路で取る。
    #   1. 題名の「◯円→◯円」（右側がいまの値段と一致することを確かめている）
    #   2. 自前の価格履歴（セール前に見ていた値段）
    # 題名だけを見ていたので、「半額」とだけ書いてある商品を
    # 全部落としていた。履歴を持っているなら、そちらのほうが確かな根拠になる。
    lp = raw.get("listPrice") or reference_price(records, raw["price"])
    if not lp or lp <= raw["price"]:
        return None
    if round((lp - raw["price"]) / lp * 100) < min_off:
        return None
    out = dict(raw)
    out["listPrice"] = lp
    out["_basis"] = "title" if raw.get("listPrice") else "history"
    return out


def reference_price(records, current):
    """過去に観測した最高値。現在価格より高いときだけ比較基準になる。"""
    highs = [p for _, p in records if p > current]
    return max(highs) if highs else None


# ------------------------------------------------------------------
# 履歴プールからの復活（2026-11-12）
#
# 選定（select_strict.evaluate）の母集団は products.json だけだった。
# いっぽう price_history.json には1万件超の観測が積もっていて、
# 履歴が30日以上ある商品だけでも5,000件を超える。その大半は
# 「検索の上位から外れて products.json を離れた」商品で、価格が
# 大きく下がっていても選定の土俵に二度と上がらなかった。
#
# ここでは、価格履歴だけで価格系ゲート（観測30日／期間最安／
# 中央値比-20%）を先に判定し、通ったものだけを楽天APIで引き直して
# products.json に戻す。残りのゲート（レビュー・評価・送料・
# キャプション要否）は従来どおり選定が判定する。
# APIを叩くのは価格ゲート通過分だけ（通常は数十件規模）。
#
# 商品IDは itemCode のハッシュで一方向のため、引き直しには
# item_codes.json（ID→itemCode の対応表）が要る。対応表は
# このスクリプトが商品を見るたびに育て、種は
# ops/build_item_codes.py が手元の材料（git履歴・物置・台帳）から作る。
# 対応表に無い商品は引き直せないので、その回は見送って数だけ出す。

ITEM_CODES_FILE = "item_codes.json"
EXPAND_MAX_PER_RUN = 30      # 1回で引き直す上限（= API呼び出しの上限）


def register_item_code(table, pid, code, category=None):
    """対応表に1件足す。カテゴリは分かったときにだけ埋める。"""
    if not pid or not code:
        return
    ent = table.setdefault(pid, {})
    if ent.get("code") != code:
        ent["code"] = code
    if category and not ent.get("category"):
        ent["category"] = category


def load_item_codes(existing, attic):
    """対応表を読み、products.json と物置から分かるぶんを先に埋める。"""
    table = load_json(ITEM_CODES_FILE, {}) or {}
    for pid, p in existing.items():
        register_item_code(table, pid, p.get("itemCode"), p.get("category"))
    for code in attic:
        register_item_code(table, product_id(code), code)
    listings = load_json("listings.json", {}) or {}
    for en in listings.get("listings") or []:
        snap = en.get("snapshot") or {}
        if snap.get("itemCode"):
            register_item_code(table, en.get("id") or product_id(snap["itemCode"]),
                               snap["itemCode"], snap.get("category"))
    return table


def expansion_sieve(history, known_ids):
    """価格履歴だけで価格系ゲートを判定する。

    既知（products.json に居る）商品は除く。「現在価格」は履歴の
    最終観測値で代用する。APIで引き直した実価格でゲート2が
    崩れることはあり得るが、その判定は選定（evaluate）が
    products.json の実価格に対して改めて行う。ここは安い篩。
    戻り値: [(下落率, pid, 指標)] 下落率の大きい順。
    """
    import statistics

    import select_strict  # ゲートの基準値は選定の正本から取る
    out = []
    for pid, entries in history.items():
        if pid in known_ids:
            continue
        days = len({d for d, _ in entries})
        if days < select_strict.MIN_OBS_DAYS:
            continue
        prices = [pr for _, pr in entries if pr]
        if not prices:
            continue
        latest_day = max(d for d, _ in entries)
        latest = [pr for d, pr in entries if d == latest_day][-1]
        if latest != min(prices):
            continue
        med = statistics.median(prices)
        if not med:
            continue
        drop = 1 - latest / med
        if drop < select_strict.MIN_DROP_VS_MEDIAN:
            continue
        out.append((drop, pid, {"obs_days": days, "median": med,
                                "latest": latest}))
    out.sort(key=lambda x: -x[0])
    return out


def auto_caption(metrics):
    """観測の事実だけで作るキャプション（当面の形）。

    選定のゲート6はキャプション必須だが、履歴から復活した商品には
    手書きのキャプションが無い（物置に残っていればそちらが付く）。
    体験談のような嘘は書けないので、中央値・最安値・観測日数という
    検証できる事実だけを1行にする。人が書き直したら captionAuto は
    残っていても実害はない（表示は caption の中身だけを使う）。
    """
    med = metrics.get("median_price")
    cur = metrics.get("current_price")
    days = metrics.get("obs_days")
    if med and cur and days:
        return (f"観測{days}日の中央値{med:,.0f}円のところ{cur:,}円。"
                f"いまが観測期間の最安値です。")
    return ""


def auto_point_caption(state):
    """ポイント軸の機械生成キャプション（auto_caption の対）。

    倍率・獲得目安・期間という、ポイントの事実だけを1行にする。
    価格が安いという主張は入れない（価格の安さとポイント還元を
    混同しない、という絶対ルール。2026-11-16）。
    state は select_strict.point_state() の戻り値。
    """
    rate = state.get("rate")
    pts = state.get("pts")
    if not rate or pts is None:
        return ""
    rate_s = "%g" % rate
    end = state.get("end")
    if state.get("permanent") or end is None:
        return (f"ショップポイント{rate_s}倍。"
                f"獲得目安は約{pts:,}ptです。")
    return (f"{end.month}月{end.day}日までの期間限定で"
            f"ショップポイント{rate_s}倍。獲得目安は約{pts:,}ptです。")


def fill_auto_captions(products, history):
    """ゲートを通ったのにキャプションが無くて掲載に回らない商品へ、
    実測の定型文を入れる（恒常対策・2026-12-02）。

    選定のゲート6（キャプション有り）は、品質ではなく文面の有無を
    見ている。文面が無いだけで、ゲート1〜5（価格軸）やポイント軸の
    条件を全部通った商品が caption_needed に滞留し、掲載にも
    投稿にも回らなかった（2026-11-25 に25件を手書きで解消したが、
    同じ滞留がまた起きた）。

    そこで巡回の保存前に、条件を通った商品の空キャプションを
    実測メトリクスからの定型文で埋める。価格軸は auto_caption、
    ポイント軸は auto_point_caption。数字はすべて観測の事実で、
    捏造は無い。人が書いたキャプションには触らない（空のものだけ）。

    投稿の材料（marketing / mk2）はここでは作らない。あちらは
    pitch.py の決まりで「誰に・どんな悩みに・どの特徴か」という
    根拠づけが要る書き手の仕事で、定型文で捏造すると検証可能性の
    原則に反する。キャプションが揃えば掲載には回る。商品理解は
    pitch.py --pending と日次の「書くもの」に出るので、そこで書く。

    除外の見方（サプリ・型番）は select_strict.evaluate() と揃える。
    観測枠（ウォッチ中）は価格軸の候補ではないので価格軸では埋めない
    （ポイント軸は evaluate() でも観測枠を対象にするので、そちらは埋める）。

    戻り値: {"price": [id...], "point": [id...]}
    """
    import select_strict

    filled = {"price": [], "point": []}
    for p in products:
        if (p.get("caption") or "").strip():
            continue
        text = p.get("title") or ""
        if select_strict.hit_keyword(text,
                                     select_strict.SUPPLEMENT_KEYWORDS):
            continue
        if select_strict.hit_keyword(text, select_strict.INK_KEYWORDS):
            continue
        cap = ""
        axis = None
        if "ウォッチ中" not in (p.get("tags") or []):
            m = select_strict.metrics_for(p, history)
            if (m["obs_days"] >= select_strict.MIN_OBS_DAYS
                    and m["min_price"] is not None
                    and m["current_price"] == m["min_price"]
                    and m["drop_vs_median"] is not None
                    and m["drop_vs_median"] >= select_strict.MIN_DROP_VS_MEDIAN
                    and m["review_count"] >= select_strict.MIN_REVIEWS
                    and m["review_average"] >= select_strict.MIN_RATING
                    and m["free_shipping"]):
                cap = auto_caption(m)
                axis = "price"
        if not cap:
            st = select_strict.point_qualifies(p)
            if st is not None:
                cap = auto_point_caption(st)
                axis = "point"
        if cap and axis:
            p["caption"] = cap
            p["captionAuto"] = True
            filled[axis].append(p["id"])
    return filled


def expand_from_history(cfg, history, point_history, result, existing,
                        attic, codes, app_id, access_key, aff_id, site_url,
                        today, sale_tolerance):
    """価格ゲートを通った履歴商品をAPIで引き直し、result に足す。

    戻り値: 足した件数。失敗しても見張り全体は止めない（呼び出し側で
    例外を受け止める前提だが、個別の失敗はここでも飲み込む）。
    """
    import select_strict

    genre_to_cat = {}
    for cat in cfg["categories"]:
        for g in cat.get("genres") or []:
            genre_to_cat.setdefault(str(g), cat["slug"])
    # 商品の genreId は末端のジャンルで、config の検索ジャンル（親）とは
    # 一致しないことが多い（実測: 現行310件中48件だけ一致）。いま載って
    # いる商品の「genreId → カテゴリ」の実績も対応表に足す。
    # 同じジャンルの商品は同じ棚、という推定で、config より実績を優先する。
    for p in existing.values():
        if p.get("genreId") and p.get("category"):
            genre_to_cat[str(p["genreId"])] = p["category"]

    cands = expansion_sieve(history, set(result) | set(existing))
    if not cands:
        return 0
    print("\n▼ 履歴プールからの復活（価格ゲート通過 %d件）" % len(cands))
    stats = collections.Counter()
    taken = 0
    for _drop, pid, _m in cands:
        if taken >= EXPAND_MAX_PER_RUN:
            stats["上限で打ち切り"] += 1
            continue
        ent = codes.get(pid) or {}
        code = ent.get("code")
        if not code:
            stats["itemCode不明"] += 1
            continue
        try:
            data = api_get(ITEM_API, {
                "applicationId": app_id, "accessKey": access_key,
                "affiliateId": aff_id, "itemCode": code,
                "format": "json", "formatVersion": 2,
            }, site_url)
        except Exception as ex:                      # noqa: BLE001
            print("  × 引き直しに失敗（%s）: %s" % (code, ex), file=sys.stderr)
            stats["API失敗"] += 1
            time.sleep(REQUEST_INTERVAL)
            continue
        time.sleep(REQUEST_INTERVAL)
        got = data.get("Items") or []
        if not got:
            stats["見つからない（販売終了）"] += 1
            continue
        it = got[0]
        if product_id(it.get("itemCode") or "") != pid:
            stats["別商品が返った"] += 1
            continue
        if str(it.get("genreId") or "") in NG_GENRES:
            stats["載せない売場"] += 1
            continue
        raw_name = (it.get("itemName") or "").strip()
        price = int(it.get("itemPrice") or 0)
        if not raw_name or not price:
            stats["情報不足"] += 1
            continue
        raw = {
            "itemCode": code,
            "title": clean_title(raw_name),
            "rawTitle": raw_name,
            "autoTags": tags_from_title(raw_name),
            "unitNote": unit_note_from_title(raw_name),
            "price": price,
            "image": big_image(it.get("mediumImageUrls")
                               or it.get("smallImageUrls")),
            "affiliateUrl": it.get("affiliateUrl") or it.get("itemUrl") or "",
            "shop": (it.get("shopName") or "").strip(),
            "reviewAverage": it.get("reviewAverage") or None,
            "reviewCount": it.get("reviewCount") or 0,
            "genreId": str(it.get("genreId") or ""),
            "startTime": it.get("startTime") or "",
            "endTime": it.get("endTime") or "",
            "freeShipping": it.get("postageFlag") == 0,
            "pointInfo": point_info_from_api(it, _fetched_stamp()),
        }
        # いま買えるか、条件つきの値段でないかは、通常の取得と同じ物差し。
        ok, _why, _start = sale_status(raw, sale_tolerance)
        if not ok:
            stats["いま買えない"] += 1
            continue
        if conditional_price(raw_name, price):
            stats["条件つきの値段"] += 1
            continue
        category = ent.get("category") or genre_to_cat.get(raw["genreId"])
        if not category:
            stats["カテゴリ不明"] += 1
            continue

        records = update_history(history, pid, price, today)
        if raw["pointInfo"] is not None:
            update_point_history(point_history, pid,
                                 raw["pointInfo"]["rate"], today)
        title_ref = list_price_from_title(raw_name, price)
        if title_ref:
            list_price, basis = title_ref, "title"
        else:
            ref = reference_price(records, price)
            list_price, basis = ref, ("history" if ref else None)
        item = {
            "id": pid, "category": category,
            "title": raw["title"], "rawTitle": raw_name,
            "price": price, "image": raw["image"],
            "affiliateUrl": raw["affiliateUrl"], "shop": raw["shop"],
            "reviewAverage": raw["reviewAverage"],
            "reviewCount": raw["reviewCount"],
            "itemCode": code, "genreId": raw["genreId"],
            "startTime": raw["startTime"], "endTime": raw["endTime"],
            "listPrice": list_price, "priceBasis": basis,
            "caption": "", "points": [], "description": "",
            "tags": list(raw["autoTags"]),
            "unitNote": raw["unitNote"],
            "postedAt": today, "bumpedAt": today + "T00:00:00",
            "lastSeen": today, "pitch_status": "pending",
        }
        if raw.get("pointInfo") is not None:
            item["pointInfo"] = raw["pointInfo"]
        # 前に載っていた商品なら、手で書いた内容（キャプション含む）を戻す。
        restore_hand(attic, item)
        # 送料はAPIのフラグを正とする。物置から戻った古いタグより優先する。
        item["tags"] = merge_shipping_tag(item.get("tags"),
                                          raw["freeShipping"])
        if not (item.get("caption") or "").strip():
            cap = auto_caption(select_strict.metrics_for(item, history))
            if cap:
                item["caption"] = cap
                item["captionAuto"] = True
        result[pid] = item
        taken += 1
        print("  ↩ 復活: %s ¥%s（中央値比 -%.0f%% / レビュー %s件）"
              % (item["title"][:30], "{:,}".format(price), _drop * 100,
                 "{:,}".format(raw["reviewCount"])))
    if stats:
        print("   復活は %d件 / 見送り内訳: %s"
              % (taken, " / ".join("%s %d" % kv
                                   for kv in stats.most_common())))
    return taken


# ------------------------------------------------------------------ fetching
def fetch_category(cat, app_id, access_key, aff_id, hits, site_url, ng_keyword="",
                   sort_by="-reviewCount", sale_keywords=()):
    """1カテゴリぶんの商品を取得して dict のリストで返す

    レビュー数の多い順に見るだけでは、値下がりした商品はほとんど拾えない。
    実測では4日間で値段が動いた商品は追跡3,089件のうち39件（1.3%）しかなく、
    上位に並ぶのは値段の動かない定番商品ばかりだった。

    そこで「OFF」「半額」のように、値引きを謳っている商品を
    直接探しにいく検索も足す。同じ300件を見ても、
    レビュー数順では0件、「半額」で探すと10件見つかる。
    """
    found = {}
    # ジャンルIDが分かっているカテゴリは、そのジャンルの中だけを見る。
    # キーワード検索はジャンルをまたいで散らばるため
    # （ベビーに大人用おむつ、ペットにゴミ箱が混ざるのはこれが原因）。
    genres = cat.get("genres") or []
    queries = [(g, "") for g in genres]
    if not queries:
        queries = [("", k) for k in (cat.get("keywords") or [cat["label"]])]
    # 値引きを謳っている商品を探す検索。ジャンルは絞ったまま。
    for g in genres:
        for kw in sale_keywords:
            queries.append((g, kw))
    # ジャンル内だけをレビュー数順に見ると、レビュー数は日々ほとんど
    # 動かないため、上位の顔ぶれが何日たっても変わらない
    # （2026-09-14: 利用者から「毎回同じ商品ばかり」との指摘）。
    # keywords はカテゴリ設定に元々あったが、genres が埋まっている
    # カテゴリでは使われずに死んでいた。ジャンルを絞ったまま
    # 商品タイプで絞り込む検索を足し、上位以外の顔ぶれにも出会えるようにする。
    if genres:
        for g in genres:
            for kw in (cat.get("keywords") or []):
                queries.append((g, kw))

    # APIは1回30件までしか返さない。hits がそれより多ければページを送る。
    # 見る母数が増えるほど、値下がりに出くわす機会も増える。
    pages = max(1, -(-hits // 30))

    for genre_id, keyword in queries:
      # 値引き検索はページを送らない。母数より、上位の鮮度のほうが効く。
      n_pages = 1 if (genre_id and keyword) else pages
      for page in range(1, n_pages + 1):
        params = {
            "applicationId": app_id,
            "accessKey": access_key,
            "affiliateId": aff_id,
            "keyword": keyword or None,
            "genreId": genre_id or None,
            "hits": min(hits, 30),
            "page": page if page > 1 else None,
            "minPrice": cat.get("minPrice") or None,
            "maxPrice": cat.get("maxPrice") or None,
            "NGKeyword": ng_keyword or None,
            "sort": sort_by,
            "imageFlag": 1,
            "availability": 1,
            "format": "json",
            "formatVersion": 2,
        }
        try:
            data = api_get(ITEM_API, params, site_url)
        except SystemExit:
            raise
        except Exception as ex:                       # noqa: BLE001
            print("  × %s%s の取得に失敗: %s" % (genre_id, keyword, ex), file=sys.stderr)
            time.sleep(REQUEST_INTERVAL)
            continue

        # そのジャンルにこれ以上ページが無ければ、次のジャンルへ。
        if page >= (data.get("pageCount") or 1):
            last_page = True
        else:
            last_page = False

        for item in data.get("Items", []):
            code = item.get("itemCode") or ""
            if not code:
                continue
            # 載せない売場。CD・DVD・音楽は扱わないと決めた。
            # 親ジャンルを外しても、子ジャンルの商品が別の検索で
            # 拾われることがあるので、ここでも見る。
            if str(item.get("genreId") or "") in NG_GENRES:
                continue
            raw_name = (item.get("itemName") or "").strip()
            found[code] = {
                "srcGenre": genre_id or keyword,
                "itemCode": code,
                "title": clean_title(raw_name),
                # 整形前の商品名。整形ルールを変えたとき、
                # APIを叩き直さずに作り直せるようにしておく。
                "rawTitle": raw_name,
                "autoTags": tags_from_title(raw_name),
                "unitNote": unit_note_from_title(raw_name),
                "price": int(item.get("itemPrice") or 0),
                "image": big_image(item.get("mediumImageUrls") or item.get("smallImageUrls")),
                "affiliateUrl": item.get("affiliateUrl") or item.get("itemUrl") or "",
                "shop": (item.get("shopName") or "").strip(),
                "reviewAverage": item.get("reviewAverage") or None,
                "reviewCount": item.get("reviewCount") or 0,
                "genreId": str(item.get("genreId") or ""),
                # 販売期間。availability=1（在庫あり）でも、
                # 販売開始前なら買えない。買えないものは載せない。
                "startTime": item.get("startTime") or "",
                "endTime": item.get("endTime") or "",
                # postageFlag: 0=送料込み, 1=送料別
                "freeShipping": item.get("postageFlag") == 0,
                # ポイント倍率の観測（生の観測値）。保存済みとの
                # 突き合わせは、取り込む側で merge_point_info がやる。
                "pointInfo": point_info_from_api(item, _fetched_stamp()),
            }
        print("  ・%-26s → %d件%s" % (
            ("ジャンル " + genre_id) if genre_id else ("「%s」" % keyword),
            len(data.get("Items", [])),
            "" if pages == 1 else "（%d/%dページ目）" % (page, pages)))
        time.sleep(REQUEST_INTERVAL)
        if last_page:
            break
    return list(found.values())


ITEM_URL_RE = re.compile(r"item\.rakuten\.co\.jp/([^/]+)/([^/?#]+)")


def item_code_from_page(item_url, shop, timeout=20):
    """商品ページのHTMLから、数字の商品コードを読み取る。

    楽天の商品URLの末尾はショップが自由に決めるもので、
    「ex-x01028」のような英字のこともある。一方APIの商品コードは数字で、
    英字のスラッグをそのまま渡しても itemCode is not valid になる。

    商品ページには数字のほうが埋まっているので、1枚読んで取り出す。
    ショップの商品を何百件も走査するより速く、確実。
    """
    url = item_url if item_url.startswith("http") else "https://" + item_url
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read(400000).decode("utf-8", "replace")
    except Exception:                                     # noqa: BLE001
        return None
    m = re.search(r'"itemId"\s*:\s*"?(\d+)', body)
    return "%s:%s" % (shop, m.group(1)) if m else None


def item_code_from_url(url, ctx=None, timeout=20):
    """貼られたURLから商品コード（ショップ名:番号）を取り出す。

    商品URLの末尾はショップが決めるもので、数字のこともあれば
    英字のスラッグのこともある。APIの商品コードは常に数字なので、
    スラッグの場合はショップの商品を走査して itemUrl で照合する。

    一度解けたものは .featured_cache.json に覚えるので、次からは即座に解決する。
    """
    cache_path = os.path.join(ROOT, ".featured_cache.json")
    cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cache = json.load(f)
        except ValueError:
            cache = {}
    if url in cache:
        return cache[url]

    def remember(code):
        if code:
            cache[url] = code
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=1)
        return code

    # 「ショップ名:番号」の形なら、そのまま商品コードとして使う。
    # ランキングページから拾うときはこの形が確実で、余計な問い合わせもいらない。
    if re.fullmatch(r"[A-Za-z0-9_-]+:[0-9]+", url.strip()):
        return url.strip()

    target = url
    m = ITEM_URL_RE.search(target)
    if not m:
        # pc= に元のURLが入っている形
        parsed = urllib.parse.urlparse(target)
        for key in ("pc", "url", "m"):
            vals = urllib.parse.parse_qs(parsed.query).get(key)
            if vals:
                m = ITEM_URL_RE.search(urllib.parse.unquote(vals[0]))
                if m:
                    break
    if not m:
        # 短縮URLをたどる。ただし自分のアフィリエイトリンクは踏まない。
        #
        # a.r10.to や hb.afl.rakuten.co.jp は成果計測を通る転送で、
        # こちらから叩くと自分の広告を自分で踏むことになる。
        # 楽天が禁じている不正クリックそのものなので、辿らない。
        host = (urllib.parse.urlparse(target).netloc or "").lower()
        if any(h in host for h in ("a.r10.to", "hb.afl.rakuten.co.jp",
                                   "af.moshimo.com")):
            print("  × アフィリエイトの短縮URLは辿りません（不正クリックになります）")
            print("    楽天市場の商品ページURL（item.rakuten.co.jp/…）を貼ってください")
            print("    %s" % target)
            return None
        try:
            req = urllib.request.Request(target, headers={"User-Agent": "yasumiru-builder/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                m = ITEM_URL_RE.search(res.geturl())
        except Exception:                                 # noqa: BLE001
            pass
    if not m:
        return None

    shop, slug = m.group(1), m.group(2)

    # 末尾が数字なら、それがそのまま商品コードであることが多い
    if slug.isdigit():
        return remember("%s:%s" % (shop, slug))

    if not ctx:
        return None
    app_id, access_key, aff_id, site_url = ctx
    needle = "/%s/" % slug

    def same_item(it):
        # itemUrl はアフィリエイトURLで返ることがあり、
        # 元の商品URLは pc= の中にURLエンコードされて入っている。
        # そのまま文字列で探すと一致しないので、必ず戻してから比べる。
        return needle in urllib.parse.unquote(it.get("itemUrl") or "")

    # 商品ページ自体に数字の商品コードが埋まっている。
    # 「ex-x01028」のような英字のスラッグでも、ページを1枚読めば
    # 「10000794」が分かるので、ショップ全体を走査せずに済む。
    code = item_code_from_page(m.group(0), shop, timeout)
    if code:
        try:
            data = api_get(ITEM_API, {
                "applicationId": app_id, "accessKey": access_key, "affiliateId": aff_id,
                "itemCode": code, "format": "json", "formatVersion": 2,
            }, site_url)
        except SystemExit as ex:
            # api_get は認証の取り違えを SystemExit で知らせる。
            # 黙って {} にすると、設定ミスが「商品が無い」に化ける。
            print("  商品コードを引けませんでした: %s"
                  % str(ex).splitlines()[0], file=sys.stderr)
            data = {}
        except Exception as ex:                           # noqa: BLE001
            print("  商品コードを引けませんでした: %s" % ex, file=sys.stderr)
            data = {}
        got = data.get("Items") or []
        # 貼られたURLと同じ商品かを確かめてから採用する。
        if got and same_item(got[0]):
            return remember(code)

    # 読み取れなければ、ショップの商品を順に見て itemUrl で照合する。
    for page in range(1, 11):
        try:
            data = api_get(ITEM_API, {
                "applicationId": app_id, "accessKey": access_key, "affiliateId": aff_id,
                "shopCode": shop, "page": page, "hits": 30,
                "format": "json", "formatVersion": 2,
            }, site_url)
        except Exception:                                 # noqa: BLE001
            return None
        items = data.get("Items") or []
        for it in items:
            if same_item(it):
                return remember(it.get("itemCode"))
        if page >= (data.get("pageCount") or 1):
            break
        time.sleep(REQUEST_INTERVAL)
    return None


def category_for_section(cfg, section):
    """featured.txt の「## 見出し」を、サイトのカテゴリに対応させる。

    手で貼った商品も、フィードとカテゴリページに出したい。
    そのためにはカテゴリが要るが、商品APIが返すジャンルIDは末端の細かいIDで、
    config.json が持つ大分類のIDとは繋がらない（ジャンル検索APIは使えない）。
    そこで、貼る側が見出しで示す形にする。
    スラッグでも、カテゴリ名でも、その一部でも通る。
    """
    if not section:
        return None
    s = section.strip()
    for c in cfg["categories"]:
        if s in (c["slug"], c["label"], c.get("short")):
            return c["slug"]
    for c in cfg["categories"]:
        if s and (s in c["label"] or s in (c.get("short") or "")):
            return c["slug"]
    return None


def build_featured(cfg, app_id, access_key, aff_id, site_url):
    """featured.txt に貼られたURLから「編集部が選んだもの」を作る。

    楽天アフィリエイトの売れ筋一覧は「実際に売れた商品」を
    発生報酬額の順に並べたもの。売れているのは事実だが、
    順位は売れた個数ではなく報酬額の順なので、高額・高料率の商品ほど上に来る。
    このサイトは安さを紹介する場所なので、リストは使うが順位は使わない。

    そのために、貼られた順番は捨てて安い順に並べ替え、
    サイトの基準（価格帯・レビュー）に合わないものは弾いて理由を伝える。
    料率は取り込まないし、どこにも表示しない。"""
    path = os.path.join(ROOT, "featured.txt")
    if not os.path.exists(path):
        print("featured.txt がありません。")
        return

    # 「## ジャンル名」で区切ると、ジャンルごとに均等に採る。
    urls, section = [], ""
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith("##"):
            # 「## fashion   # 服・靴・バッグ・時計」のように
            # 見出しの後ろに説明を書けるようにする。
            section = line.lstrip("#").split("#")[0].strip()
        elif line and not line.startswith("#"):
            # 行の後ろに書いたメモも落とす。
            line = line.split("#")[0].strip()
            if line:
                urls.append((line, section))
    if not urls:
        print("featured.txt にURLがありません。商品ページのURLを1行ずつ貼ってください。")
        return

    # サイトの基準は機械が一貫して適用する。
    # 売れ筋一覧は発生報酬額の順なので、高額・高料率の商品ほど上に来る。
    # そこに人の裁量が入ると基準がブレるため、ここで機械的に弾く。
    # 編集部の棚は人が選ぶ枠なので、値段の上限を掛けない。
    # 自動で拾う枠には基準が要るが、ここは「編集者が選んだ」ことが理由になる。
    # 0 を入れると上限なし。
    max_price = cfg["rakuten"].get("featuredMaxPrice", 5000) or 10 ** 9
    min_reviews = cfg["rakuten"].get("minReviewCount", 0)
    min_rating = cfg["rakuten"].get("minReviewAverage", 0)
    per_section = cfg["rakuten"].get("featuredPerSection", 4)
    total_max = cfg["rakuten"].get("featuredMax", 12)

    print("▼ 取り込みます（%d件）" % len(urls))
    items, seen, rejected = [], set(), []
    for url, section in urls:
        code = item_code_from_url(url, ctx=(app_id, access_key, aff_id, site_url))
        if not code:
            print("  × 商品コードを読み取れません: %s" % url[:56])
            print("      （ランキングページの「ショップ名:番号」を書くと確実です）")
            continue
        if code in seen:
            print("  ・重複のため飛ばします: %s" % code)
            continue
        seen.add(code)
        try:
            data = api_get(ITEM_API, {
                "applicationId": app_id, "accessKey": access_key, "affiliateId": aff_id,
                "itemCode": code, "format": "json", "formatVersion": 2,
            }, site_url)
        except SystemExit as ex:
            # URLの打ち間違いなど、その1件だけの問題なら飛ばして続ける。
            # 1件のせいで取り込み全体が止まると、原因も分かりにくい。
            if "itemCode is not valid" in str(ex) or "wrong_parameter" in str(ex):
                print("  × 商品コードが正しくありません: %s" % code)
                time.sleep(REQUEST_INTERVAL)
                continue
            raise
        except Exception as ex:                          # noqa: BLE001
            print("  × 取得に失敗: %s (%s)" % (code, ex))
            time.sleep(REQUEST_INTERVAL)
            continue

        got = data.get("Items") or []
        if not got:
            print("  × 見つかりません（売り切れ・掲載終了の可能性）: %s" % code)
            time.sleep(REQUEST_INTERVAL)
            continue

        it = got[0]
        raw_name = (it.get("itemName") or "").strip()
        price = int(it.get("itemPrice") or 0)
        rc = it.get("reviewCount") or 0
        ra = float(it.get("reviewAverage") or 0)

        ok, sale_why, _ = sale_status(it, cfg["rakuten"].get("saleStartToleranceHours", 24))
        if not ok:
            rejected.append((clean_title(raw_name), sale_why, section))
            print("  − %-38s %s" % (clean_title(raw_name)[:38], sale_why))
            time.sleep(REQUEST_INTERVAL)
            continue

        why = None
        if price > max_price:
            why = "¥%s（上限 ¥%s）" % ("{:,}".format(price), "{:,}".format(max_price))
        elif rc < min_reviews:
            why = "レビュー%d件（%d件以上）" % (rc, min_reviews)
        elif ra < min_rating:
            why = "評価★%.1f（★%.1f以上）" % (ra, min_rating)
        if why:
            rejected.append((clean_title(raw_name), why, section))
            print("  − %-38s %s" % (clean_title(raw_name)[:38], why))
            time.sleep(REQUEST_INTERVAL)
            continue

        items.append({
            "section": section,
            "id": "f" + product_id(code)[1:],
            "itemCode": code,
            "title": clean_title(raw_name),
            "rawTitle": raw_name,
            "price": price,
            "image": big_image(it.get("mediumImageUrls") or it.get("smallImageUrls")),
            "affiliateUrl": it.get("affiliateUrl") or it.get("itemUrl") or "",
            "shop": (it.get("shopName") or "").strip(),
            "reviewAverage": it.get("reviewAverage") or None,
            "reviewCount": rc,
            "unitNote": unit_note_from_title(raw_name),
            "freeShipping": it.get("postageFlag") == 0,
            "genreId": str(it.get("genreId") or ""),
            "startTime": (it.get("startTime") or "").strip(),
            "endTime": (it.get("endTime") or "").strip(),
            "pointInfo": point_info_from_api(it, _fetched_stamp()),
            "autoTags": tags_from_title(raw_name),
            "listPrice": list_price_from_title(raw_name, price),
            "lastSeen": datetime.now(JST).strftime("%Y-%m-%d"),
        })
        print("  ・¥%-8s %s" % ("{:,}".format(items[-1]["price"]), items[-1]["title"][:38]))
        time.sleep(REQUEST_INTERVAL)

    # 貼られた順番は捨てる。安い順に並べ替えるのが、このサイトの基準。
    items.sort(key=lambda x: x["price"])

    # 基準を通ったものは全部フィードに載せる。
    # このあとの上限は「トップの棚に何件並べるか」の話であって、
    # 載せるかどうかの話ではない。
    all_items = list(items)

    # ジャンルごとの上限。1つのジャンルが棚を占領しないように、
    # 安い順から順番に1件ずつ拾う。
    if per_section:
        buckets = {}
        for it in items:
            buckets.setdefault(it.get("section", ""), []).append(it)
        picked, taken = [], {k: 0 for k in buckets}
        # 1周して1件も採れなかったら終わり。
        # 「上限に達したジャンルに商品が残っている」状態で
        # 残数だけを見て回し続けると、無限ループになる。
        while len(picked) < total_max:
            progressed = False
            for k in list(buckets):
                if not buckets[k] or taken[k] >= per_section or len(picked) >= total_max:
                    continue
                picked.append(buckets[k].pop(0))
                taken[k] += 1
                progressed = True
            if not progressed:
                break
        dropped_over = len(items) - len(picked)
        items = sorted(picked, key=lambda x: x["price"])
        if dropped_over:
            print("\n  ・トップの棚には入りきらないぶん（%d件）は、"
                  "フィードとカテゴリにだけ載せます" % dropped_over)

    merged, no_section = merge_featured_into_products(cfg, all_items)

    save_json("featured.json", {
        "_readme": ("featured.txt から作った「編集部が選んだもの」。"
                    "直接編集せず、featured.txt を編集してください。"
                    "並びは貼った順ではなく安い順です（売れ筋の順位はサイトの基準ではないため）。"),
        "updatedAt": datetime.now(JST).strftime("%Y-%m-%d"),
        "items": items,
    })
    print("\n✅ featured.json を更新しました（%d件）" % len(items))
    if items:
        print("   並びは安い順です。貼った順（＝売れ筋の順位）は使っていません。")
        print("   ¥%s 〜 ¥%s" % ("{:,}".format(items[0]["price"]), "{:,}".format(items[-1]["price"])))
    if merged:
        print("   フィードとカテゴリにも入れました（%d件）" % merged)
    if no_section:
        print("\n   ※ 見出しからカテゴリを判定できず、棚にだけ置いた商品が %d件 あります。"
              % len(no_section))
        for title, sec in no_section:
            print("     − %-30s 見出し「%s」" % (title[:30], sec or "なし"))
        print("     featured.txt の「##」を次のどれかにすると、フィードにも流れます:")
        print("       " + " / ".join(c["slug"] for c in cfg["categories"]))
    if rejected:
        print("\n   基準に合わず見送り: %d件" % len(rejected))
        for title, why, sec in rejected:
            print("     − %-34s %s" % (title[:34], why))
    print("\n次: python3 build.py")


def merge_featured_into_products(cfg, items):
    """手で選んだ商品を、products.json にも入れる。

    これまで featured.json は独立していて、棚に出るだけだった。
    その結果、値引きの大きい商品を手で拾っても、フィードにも
    カテゴリページにも現れないという状態になっていた。

    貼ったものは「載せると決めたもの」なので、
    APIの検索結果に出てくるかどうかとは無関係に載せ続ける（pinned）。
    ただし売り切れや販売終了で消えたときは、次の --featured で落ちる。

    手で書いた caption / tags / points / description は必ず残す。
    """
    doc = load_json("products.json", {}) or {}
    existing = {p["id"]: p for p in doc.get("products", [])}
    today = datetime.now(JST).strftime("%Y-%m-%d")
    history = load_json("price_history.json", {}) or {}
    point_history = load_json("point_history.json", {}) or {}

    merged, no_section = 0, []
    keep_pinned = set()
    for it in items:
        slug = category_for_section(cfg, it.get("section"))
        if not slug:
            no_section.append((it["title"], it.get("section")))
            continue
        pid = product_id(it["itemCode"])
        keep_pinned.add(pid)
        prev = existing.get(pid, {})
        p = dict(prev)
        p["id"] = pid
        p["category"] = slug
        p["pinned"] = True
        for f in API_FIELDS:
            if f in it:
                p[f] = it[f]

        # ポイント倍率は API_FIELDS に混ぜない。終了間際の倍率が
        # APIから消える仕様があるので、保存済みとの突き合わせが要る。
        if it.get("pointInfo") is not None:
            pinfo = merge_point_info(prev.get("pointInfo"), it["pointInfo"])
            if pinfo is not None:
                p["pointInfo"] = pinfo
                update_point_history(point_history, pid, pinfo["rate"], today)
        elif prev.get("pointInfo"):
            # 取得はできたが倍率フィールドが返らなかった回。
            p["pointInfo"] = point_check_no_rate(prev["pointInfo"],
                                                  _fetched_stamp())

        records = update_history(history, pid, it["price"], today)
        if prev.get("priceBasis") == "manual" and prev.get("listPrice"):
            pass
        elif it.get("listPrice"):
            p["listPrice"] = it["listPrice"]
            p["priceBasis"] = "title"
        else:
            ref = reference_price(records, it["price"])
            p["listPrice"] = ref
            p["priceBasis"] = "history" if ref else None

        p.setdefault("caption", "")
        p.setdefault("points", [])
        p.setdefault("description", "")
        p.setdefault("tags", [])
        for t in it.get("autoTags", []):
            if t not in p["tags"]:
                p["tags"].append(t)
        if it.get("freeShipping") and "送料無料" not in p["tags"]:
            p["tags"].insert(0, "送料無料")
        elif not it.get("freeShipping") and "送料無料" in p["tags"]:
            p["tags"].remove("送料無料")
        if it.get("unitNote"):
            p["unitNote"] = it["unitNote"]
        p.setdefault("unitNote", None)
        p.setdefault("postedAt", today)
        p.setdefault("bumpedAt", datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S"))
        p["lastSeen"] = today
        existing[pid] = p
        if not prev:
            merged += 1

    # featured.txt から外した商品は、留め置きも解く。
    # 解いたあとは普通の商品として、30日の保持ルールに従う。
    for pid, p in existing.items():
        if p.get("pinned") and pid not in keep_pinned:
            p.pop("pinned", None)

    products = sorted(existing.values(),
                      key=lambda p: (p.get("postedAt", ""), -p.get("price", 0)),
                      reverse=True)
    doc["products"] = products
    doc["updatedAt"] = today
    stamp_keisoku(doc)
    save_json("products.json", doc)
    save_json("price_history.json", history)
    save_json("point_history.json", point_history)
    return merged, no_section


def report_genres(cfg, app_id, access_key, aff_id, site_url):
    """ジャンル検索APIが使えないので、実際の検索結果から
    そのカテゴリに何のジャンルが混ざっているかを調べる。
    ここで出たIDを config.json の genreId に入れると、
    カテゴリ違いの商品が入りにくくなる。"""
    from collections import Counter
    ng = cfg["rakuten"].get("ngKeyword", "")
    for cat in cfg["categories"]:
        print("\n▼ %s (%s)" % (cat["label"], cat["slug"]))
        items = fetch_category(cat, app_id, access_key, aff_id, 30, site_url, ng)
        counter = Counter(i.get("genreId", "") for i in items if i.get("genreId"))
        samples = {}
        for i in items:
            samples.setdefault(i.get("genreId", ""), i["title"])
        for gid, n in counter.most_common(6):
            print("   %-9s %2d件  例: %s" % (gid, n, samples.get(gid, "")[:40]))


def show_genres(app_id, access_key, site_url, genre_id="0"):
    try:
        data = api_get(GENRE_API, {"applicationId": app_id, "accessKey": access_key,
                                   "genreId": genre_id, "format": "json"}, site_url)
    except SystemExit as ex:
        if "404" in str(ex):
            raise SystemExit(
                "ジャンル検索APIは、現在のゲートウェイでは提供されていないようです。\n\n"
                "config.json の keywords（検索ワード）で絞り込んでください。\n"
                "商品検索の結果には各商品の genreId が含まれるので、\n"
                "取得後の products.json から実際のジャンルIDを拾うこともできます。"
            )
        raise
    cur = data.get("current") or {}
    if cur:
        print("現在: %s (%s)" % (cur.get("genreName"), cur.get("genreId")))
    print("--- 子ジャンル ---")
    for child in data.get("children", []):
        g = child.get("child", child)
        print("%-10s %s" % (g.get("genreId"), g.get("genreName")))
    print("\n掘り下げるには: python3 fetch_rakuten.py --genres <genreId>")
    print("使いたいIDを config.json の該当カテゴリに \"genreId\": \"12345\" として足してください。")


# ------------------------------------------------------------------ main
def event_window(hours_before=12):
    """いまイベントの最中か、その直前かを返す。

    events.json はカレンダー用に手で書いているものだが、
    「いつセールなのか」はそこにしか無いので、こちらでも使う。
    日程を二か所に書くと、必ず片方が古くなる。
    """
    doc = load_json("events.json", {}) or {}
    now = datetime.now(JST).replace(tzinfo=None)
    for ev in doc.get("events", []):
        # 予想の日程では回さない。まだ発表されていない日に
        # 商品を探しにいっても意味がないし、空振りするだけ。
        if ev.get("status") != "確定":
            continue
        try:
            a = datetime.strptime(ev["start"][:16], "%Y-%m-%d %H:%M")
            b = datetime.strptime((ev.get("end") or ev["start"])[:16], "%Y-%m-%d %H:%M")
        except (ValueError, KeyError):
            continue
        if a - timedelta(hours=hours_before) <= now <= b:
            return ev
    return None


def fetch_event(cfg, app_id, access_key, aff_id, site_url,
                dry_run=False, scheduled=False, force=False):
    """セール前夜の洗い出し。

    スーパーSALEやお買い物マラソンは、始まる数時間前から
    「◯月◯日20時開始」の商品が楽天のデータに現れる。
    普段の巡回は「いま買えるもの」を探すので、これを拾いにいかない。
    そこで、イベントの前だけこちらを回す。

    見つけたものは products.json に足すだけでよい。
    トップの「まもなく始まる特価」は開始時刻を見て勝手に並べ、
    始まれば枠から消えて通常のフィードへ流れる。
    枠を出したり消したりする作業は要らない。
    """
    r = cfg["rakuten"]

    # イベントの最中は多めに、それ以外の日も少しは拾う。
    #
    # 以前はイベントの外ではまったく回さなかった。
    # その結果、トップの「まもなく始まる特価」が月のほとんどの日で
    # 2〜3件しかない状態になっていた。いちばん上に置いている枠が
    # 空に近いのは、読み物として弱い。
    #
    # 楽天には「◯月◯日10時〜」のタイムセールが常時ある。
    # イベントでなくても拾えるものはあるので、毎日少しずつ足す。
    ev = None if force else event_window(r.get("eventLeadHours", 12))
    everyday = not force and ev is None
    if ev:
        print("▼ %s に合わせて回します（%s 〜 %s）"
              % (ev.get("name", "イベント"), ev.get("start"), ev.get("end")))
    elif everyday:
        print("▼ イベントの期間外です。開始前の特価を少しだけ足します。")

    kws = r.get("eventKeywords") or ["20時", "タイムセール", "半額", "数量限定"]
    hours = r.get("eventAheadHours", 36)
    max_shop = r.get("eventMaxPerShop", 2)
    max_cat = r.get("eventMaxPerCategory", 5)
    # 自動実行では控えめに足す。キャプションは人が書くので、
    # 一度に増えすぎると空欄のカードが並んでしまう。
    target = (r.get("eventMaxNewPerRun", 6) if scheduled
              else r.get("eventMaxNew", 22))
    max_total = r.get("eventMaxTotal", 40)
    if everyday:
        # 普段の日はイベントほど数が出ないし、キャプションも追いつかない。
        # 枠が寂しくならない程度に留める。
        target = min(target, r.get("everydayMaxNewPerRun", 4))
        max_total = r.get("everydayMaxTotal", 14)
    min_reviews = r.get("minReviewCount", 0)
    min_rating = r.get("minReviewAverage", 0)
    # セールの目玉として並べる以上、「いつもより少し安い」では意味がない。
    # このサイトの看板は「二度見する安さ」なので、値引きの裏が取れていて、
    # かつ大きく下がっているものだけを入れる。
    # 元値が取れない商品は、安いかどうか自分でも言えないので入れない。
    min_off = r.get("eventMinDiscountRate", 40)

    doc = load_json("products.json", {}) or {}
    products = doc.get("products", [])
    listed = {p["id"] for p in products}
    now = datetime.now(JST).replace(tzinfo=None)
    limit = now + timedelta(hours=hours)

    # すでに開始前の商品が十分あるなら、これ以上は足さない。
    # 何度回しても青天井に増えないようにしておく。
    waiting = 0
    for p in products:
        st = (p.get("startTime") or "").strip()
        if not st:
            continue
        try:
            if datetime.strptime(st[:16], "%Y-%m-%d %H:%M") > now:
                waiting += 1
        except ValueError:
            continue
    if waiting >= max_total:
        print("開始前の商品がすでに%d件あるので、今回は足しません（上限%d件）。"
              % (waiting, max_total))
        return
    target = min(target, max_total - waiting)

    print("▼ 開始前の商品を探します（%s以内・検索語 %s）"
          % (("%d時間" % hours), "／".join(kws)))

    found, scanned = {}, 0
    for cat in cfg["categories"]:
        for genre_id in (cat.get("genres") or []):
            for kw in kws:
                params = {
                    "applicationId": app_id, "accessKey": access_key,
                    "affiliateId": aff_id, "keyword": kw, "genreId": genre_id,
                    "hits": 30,
                    "minPrice": cat.get("minPrice") or None,
                    "maxPrice": cat.get("maxPrice") or None,
                    "sort": r.get("sort", "-reviewCount"),
                    "imageFlag": 1, "availability": 1,
                    "format": "json", "formatVersion": 2,
                }
                try:
                    data = api_get(ITEM_API, params, site_url)
                except SystemExit:
                    raise
                except Exception as ex:                       # noqa: BLE001
                    print("  × %s「%s」の取得に失敗: %s" % (genre_id, kw, ex),
                          file=sys.stderr)
                    time.sleep(REQUEST_INTERVAL)
                    continue

                for it in data.get("Items", []):
                    scanned += 1
                    # 載せない売場は、開始前の探索でも弾く
                    if str(it.get("genreId") or "") in NG_GENRES:
                        continue
                    start = (it.get("startTime") or "").strip()
                    if not start:
                        continue
                    try:
                        t = datetime.strptime(start, "%Y-%m-%d %H:%M")
                    except ValueError:
                        continue
                    # これから始まるもの。遠すぎる予告は載せない。
                    if not (now < t < limit):
                        continue
                    pid = product_id(it.get("itemCode") or "")
                    if pid in listed or pid in found:
                        continue
                    if (it.get("reviewCount") or 0) < min_reviews:
                        continue
                    if float(it.get("reviewAverage") or 0) < min_rating:
                        continue
                    raw_name = (it.get("itemName") or "").strip()
                    price = int(it.get("itemPrice") or 0)
                    if not price or not raw_name:
                        continue
                    # 条件つきの値段を掲げているものは載せない
                    if conditional_price(raw_name, price):
                        continue
                    # 値引きの裏が取れて、かつ大きく下がっているものだけ。
                    #
                    # 以前は割引を見ずに入れていたので、23件のうち10件は
                    # 元値が取れず（安いと言えない）、5件は1〜19%OFFだった。
                    # 「二度見する安さ」を掲げている枠に、いつもより少し安い
                    # ものを混ぜると、枠そのものが信用されなくなる。
                    lp = list_price_from_title(raw_name, price)
                    if not lp:
                        continue
                    if round((lp - price) / lp * 100) < min_off:
                        continue
                    found[pid] = {
                        "start": start, "price": price, "rawTitle": raw_name,
                        "listPrice": lp,
                        "itemCode": it.get("itemCode"), "category": cat["slug"],
                        "reviewCount": it.get("reviewCount") or 0,
                        "reviewAverage": it.get("reviewAverage") or None,
                        "endTime": (it.get("endTime") or "").strip(),
                        "image": big_image(it.get("mediumImageUrls")
                                           or it.get("smallImageUrls")),
                        "affiliateUrl": it.get("affiliateUrl") or it.get("itemUrl") or "",
                        "shop": (it.get("shopName") or "").strip(),
                        "genreId": str(it.get("genreId") or ""),
                        # 送料。postageFlag は 0 が送料込み。
                        # ここを保存していなかったので、開始前の商品は
                        # ぜんぶ「＋送料」と表示されていた。
                        # 実際には送料無料のものばかりで、事実と逆だった。
                        "freeShipping": it.get("postageFlag") == 0,
                        "pointInfo": point_info_from_api(it, _fetched_stamp()),
                    }
                time.sleep(REQUEST_INTERVAL)
        print("  ・%-22s → ここまで %d件" % (cat["label"], len(found)))

    print("\n  %d件を見て、開始前の未掲載品が %d件" % (scanned, len(found)))
    if not found:
        print("  いまは開始前の商品がありません。イベントの数時間前に回してください。")
        return

    # 値引きの裏が取れたもの、レビューの多いものを上に。
    # そのうえで同じ店・同じ売場に寄らないようにする。
    # 1店舗の商品ばかり並ぶと、特価まとめではなく宣伝になる。
    # 買いまわりに使えるものを先に取る。
    # 1ショップ税込1,000円以上で1カウントなので、
    # 1,000円に届かない商品は単体ではカウントされない。
    # そのうえで、値引きの裏が取れたもの、レビューの多いものを上に。
    def rank(kv):
        v = kv[1]
        usable = 0 if v["price"] >= 1000 else 1
        return (usable, 0 if v["listPrice"] else 1, -(v["reviewCount"] or 0))

    rows = sorted(found.items(), key=rank)
    by_shop, by_cat, picked = {}, {}, []
    for pid, v in rows:
        if by_shop.get(v["shop"], 0) >= max_shop:
            continue
        if by_cat.get(v["category"], 0) >= max_cat:
            continue
        by_shop[v["shop"]] = by_shop.get(v["shop"], 0) + 1
        by_cat[v["category"]] = by_cat.get(v["category"], 0) + 1
        picked.append((pid, v))
        if len(picked) >= target:
            break

    print("  同じ店は%d件まで、同じ売場は%d件までに絞って %d件\n"
          % (max_shop, max_cat, len(picked)))

    today = datetime.now(JST).strftime("%Y-%m-%d")
    stamp = datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S")
    for pid, v in sorted(picked, key=lambda kv: (kv[1]["start"], kv[1]["category"])):
        off = (round((v["listPrice"] - v["price"]) / v["listPrice"] * 100)
               if v["listPrice"] else 0)
        print("  %s %-8s %s開始 %7s円%s  %s"
              % (pid, v["category"], v["start"][5:], "{:,}".format(v["price"]),
                 (" %d%%OFF" % off) if off else "       ",
                 clean_title(v["rawTitle"])[:38]))
        if dry_run:
            continue
        _prod = {
            "id": pid, "category": v["category"],
            "title": clean_title(v["rawTitle"]), "rawTitle": v["rawTitle"],
            "price": v["price"], "image": v["image"],
            "affiliateUrl": v["affiliateUrl"], "shop": v["shop"],
            "reviewAverage": v["reviewAverage"], "reviewCount": v["reviewCount"],
            "itemCode": v["itemCode"], "genreId": v["genreId"],
            "startTime": v["start"], "endTime": v["endTime"],
            "listPrice": v["listPrice"],
            "priceBasis": "title" if v["listPrice"] else None,
            # キャプションは空で置く。ここは人が書く。
            "caption": "", "points": [], "description": "",
            # 商品名からのタグに、楽天が返した送料の事実を足す。
            # 名前に「送料無料」と書いていない送料込みの商品は多い。
            # 名前だけを見ていたので、送料込みなのに「＋送料」と
            # 出ていた（16件中14件がそうだった）。
            "tags": merge_shipping_tag(tags_from_title(v["rawTitle"]),
                                       v.get("freeShipping")),
            "unitNote": unit_note_from_title(v["rawTitle"]),
            "postedAt": today, "bumpedAt": stamp, "lastSeen": today,
            # 親投稿のもとはまだ無い。pitch.py で作る。
            "pitch_status": "pending",
        }
        if v.get("pointInfo") is not None:
            _prod["pointInfo"] = v["pointInfo"]
        products.append(_prod)

    if dry_run:
        print("\n  --dry-run なので products.json は書き換えていません。")
        return

    doc["products"] = products
    stamp_keisoku(doc)
    save_json("products.json", doc)
    print("\n  products.json に %d件足しました（合計 %d件）"
          % (len(picked), len(products)))
    print("  キャプションが空のままなので、書いてから python3 build.py してください。")


def load_ng_genres(cfg):
    NG_GENRES.clear()
    NG_GENRES.update(str(g) for g in (cfg.get("rakuten", {}).get("ngGenres") or []))


# ------------------------------------------------------------------
# 観測枠（ウォッチ枠）(2026-11-14)
#
# 新規の取り込みは「値引き率30%以上を証明できること」が必須だった。
# そのため定価で売られている人気品は products.json に入らず、
# 「観測して、値下がりを待つ」という本来の型が成立していなかった
# （監査 patrol-search-audit-20261113.md の問題1）。
#
# 観測枠は、値引きの裏付けが取れない新規でも、実績のある商品
# （レビュー100件以上・評価3.8以上＝選定のゲート4と同じ水準）を
# 「ウォッチ中」として products.json に入れ、価格履歴だけを積む。
# 選定（select_strict.evaluate）はウォッチ中を候補から外すので、
# 観測に入っただけでは掲載には混ざらない。あとで通常の取り込み
# 判定（off >= min_off）を通った回に、タグが外れて通常商品になる。
#
# 止めるときは環境変数 YASUMIRU_WATCH_FRAME=0（復活経路と同じ流儀）。

def watch_frame_eligible(raw, min_reviews, min_rating):
    """観測枠に入れてよいか。

    値引きの裏付けは問わない。代わりに実績だけを見る。
    サプリ・健康食品と型番系は通常の取り込みと同じく入れない。
    検索の NGKeyword では抜けきらないので、選定と同じ
    キーワード表（select_strict）で題名を見る。
    """
    if (raw.get("reviewCount") or 0) < min_reviews:
        return False
    if float(raw.get("reviewAverage") or 0) < min_rating:
        return False
    from select_strict import SUPPLEMENT_KEYWORDS, INK_KEYWORDS, hit_keyword
    text = raw.get("title") or ""
    if hit_keyword(text, SUPPLEMENT_KEYWORDS):
        return False
    if hit_keyword(text, INK_KEYWORDS):
        return False
    return True


def pick_capped_candidates(candidates, per_category, max_per_shop,
                           max_shop_total, room):
    """候補から、ジャンルを均しながらレビュー数の多い順に拾う。

    candidates は {カテゴリ: [(レビュー数, 店, ジャンル, id, 商品), ...]}。
    まとめてレビュー数順に取ると、母数の大きいジャンルが売場を
    まるごと占領してしまう（ベビーが全部おくるみになった）。
    ジャンルごとに分けて順番に1件ずつ拾う回し方を、seed の採用と
    観測枠で共用するために切り出した。

    room は全体を通しての上限（これ以上は拾わない）。
    戻り値: (拾った [(id, 商品), ...], 拾わなかった件数)
    """
    picked = []
    total = sum(len(v) for v in candidates.values())
    shop_total = {}
    for slug, items in candidates.items():
        buckets = {}
        for entry in items:
            buckets.setdefault(entry[2], []).append(entry)
        for b in buckets.values():
            b.sort(key=lambda x: -x[0])

        per_shop, taken = {}, 0
        order = list(buckets)
        while (taken < per_category and len(picked) < room
               and any(buckets[g] for g in order)):
            for g in order:
                if taken >= per_category or len(picked) >= room:
                    break
                while buckets[g]:
                    _, shop, _, pid, item = buckets[g].pop(0)
                    if per_shop.get(shop, 0) >= max_per_shop:
                        continue
                    if shop_total.get(shop, 0) >= max_shop_total:
                        continue
                    per_shop[shop] = per_shop.get(shop, 0) + 1
                    shop_total[shop] = shop_total.get(shop, 0) + 1
                    picked.append((pid, item))
                    taken += 1
                    break
    return picked, total - len(picked)


# ------------------------------------------------------------------
# 更新順プローブ (2026-11-14)
#
# sort=-updateTimestamp（更新順）の検索を、カテゴリのジャンルごとに
# 1ページだけ足す実測。価格変更が「更新」として現れるなら、
# 値下がりの初動を通常の巡回（レビュー数順）より早く拾えるはず、
# という推測を確かめるためのもの。取り込みは一切変えず、
# 動きのあった商品だけを ops/update_probe.md に記録する。
# 1週間ぶんの記録が溜まったら、プローブが拾った価格変化を
# 通常の巡回が価格履歴に記録した日と比べて判定する。
#
# 止めるときは環境変数 YASUMIRU_UPDATE_PROBE=0。

PROBE_LOG = os.path.join("ops", "update_probe.md")


def probe_category_updates(cat, app_id, access_key, aff_id, site_url,
                           ng_keyword, history, existing_ids, codes):
    """更新順で1ページだけ見て、価格履歴と突き合わせる。

    戻り値: (呼び出し回数, ヒット総数, 記録すべき行のリスト)
    記録するのは「初めて見る商品」と「前回の観測価格と違う商品」だけ。
    動きのない商品まで書くと、1日で数千行に膨れて読めなくなる。
    """
    rows = []
    calls = 0
    hits_total = 0
    genres = cat.get("genres") or []
    queries = [(g, None) for g in genres]
    if not queries:
        queries = [(None, k) for k in (cat.get("keywords") or [cat["label"]])]
    for genre_id, keyword in queries:
        params = {
            "applicationId": app_id,
            "accessKey": access_key,
            "affiliateId": aff_id,
            "keyword": keyword,
            "genreId": genre_id,
            "hits": 30,
            "page": None,
            "minPrice": cat.get("minPrice") or None,
            "maxPrice": cat.get("maxPrice") or None,
            "NGKeyword": ng_keyword or None,
            "sort": "-updateTimestamp",
            "imageFlag": 1,
            "availability": 1,
            "format": "json",
            "formatVersion": 2,
        }
        calls += 1
        try:
            data = api_get(ITEM_API, params, site_url)
        except SystemExit:
            raise
        except Exception as ex:                       # noqa: BLE001
            print("  × 更新順プローブ %s%s の取得に失敗: %s"
                  % (genre_id or "", keyword or "", ex), file=sys.stderr)
            time.sleep(REQUEST_INTERVAL)
            continue
        for item in data.get("Items", []):
            code = item.get("itemCode") or ""
            if not code:
                continue
            if str(item.get("genreId") or "") in NG_GENRES:
                continue
            price = int(item.get("itemPrice") or 0)
            if not price:
                continue
            hits_total += 1
            pid = product_id(code)
            register_item_code(codes, pid, code, cat["slug"])
            recs = history.get(pid) or []
            last_date, last_price = (recs[-1] if recs else (None, None))
            if recs and last_price == price:
                continue          # 前回と同じ値段。動きはない
            rows.append({
                "cat": cat["slug"], "pid": pid,
                "title": clean_title((item.get("itemName") or "").strip()),
                "price": price, "prev_price": last_price,
                "prev_date": last_date,
                "in_products": pid in existing_ids,
            })
        time.sleep(REQUEST_INTERVAL)
    return calls, hits_total, rows


def write_probe_log(rows, calls, hits_total):
    """更新順プローブの記録を ops/update_probe.md に追記する。"""
    path = os.path.join(ROOT, PROBE_LOG)
    lines = []
    if not os.path.exists(path):
        lines += [
            "# 更新順プローブの記録",
            "",
            "sort=-updateTimestamp の検索（ジャンルごとに1ページ）で見つけた、",
            "「初めて見る商品」と「前回の観測価格と違う商品」の記録。",
            "取り込みには使っていない。1週間ぶん溜まったら、ここに残った価格変化を",
            "通常の巡回が price_history.json に記録した日と比べて、",
            "「値下がりの初動を通常より早く拾えたか」を判定する。",
            "",
        ]
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    new_ids = sum(1 for r in rows if r["prev_price"] is None)
    lines.append("## %s（--watch）" % now)
    lines.append("- 呼び出し %d回 / ヒット %d件 / 初めて見る商品 %d件 / "
                 "価格が前回観測と違う商品 %d件"
                 % (calls, hits_total, new_ids, len(rows) - new_ids))
    if rows:
        lines.append("")
        lines.append("| カテゴリ | id | 価格 | 前回価格 | 前回観測日 | "
                     "products在籍 | 商品名 |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in rows:
            lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
                r["cat"], r["pid"], "{:,}".format(r["price"]),
                "{:,}".format(r["prev_price"]) if r["prev_price"] else "（なし）",
                r["prev_date"] or "（なし）",
                "いる" if r["in_products"] else "いない",
                r["title"][:40].replace("|", "｜")))
    lines.append("")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    args = [a for a in sys.argv[1:]]
    cfg = load_json("config.json")
    # 載せない売場は、どの経路（巡回・見張り・開始前の探索）でも効かせる。
    load_ng_genres(cfg)
    app_id, access_key, aff_id = credentials(cfg)
    site_url = cfg["site"]["url"]

    # 知らない指定は、黙って無視せず止まる。
    # 2026-09-07: threads.py で --dry と打ち間違え、下見のつもりが本当に投稿された。
    # ここも同じ形をしている。--wach と打てば見張りのつもりで巡回が走り、
    # products.json を書き換える。
    known = {"--featured", "--event", "--genres", "--seed", "--watch",
             "--dry-run", "--scheduled", "--force", "--daily", "--weekly"}
    unknown = [a for a in args if a.startswith("-") and a not in known]
    if unknown:
        sys.exit("知らない指定です: %s\n使えるのは: %s"
                 % (" ".join(unknown), " ".join(sorted(known))))

    if "--featured" in args:
        build_featured(cfg, app_id, access_key, aff_id, site_url)
        return

    if "--event" in args:
        fetch_event(cfg, app_id, access_key, aff_id, site_url,
                    dry_run="--dry-run" in args,
                    scheduled="--scheduled" in args,
                    force="--force" in args)
        return

    if "--genres" in args:
        report_genres(cfg, app_id, access_key, aff_id, site_url)
        return

    seed = "--seed" in args
    # 数時間おきの見張り。値段の追跡が主で、新規は控えめにしか足さない。
    # キャプションの無いカードが一気に増えるのを避けるため。
    watch = "--watch" in args
    args = [a for a in args if a not in ("--seed", "--watch")]
    only = set(a for a in args if not a.startswith("-"))
    cats = [c for c in cfg["categories"] if not only or c["slug"] in only]
    if only and not cats:
        sys.exit("該当するカテゴリがありません: %s" % ", ".join(sorted(only)))
    # 厳格版 config の cadence（daily/weekly）対応。--daily / --weekly を付けた
    # ときだけ、その cadence のカテゴリに絞る（cron 側で毎日/週次を呼び分ける）。
    # cadence 未指定のカテゴリは daily 扱い。指定が無ければ従来どおり全カテゴリ。
    if "--daily" in args or "--weekly" in args:
        want_cadence = "daily" if "--daily" in args else "weekly"
        cats = [c for c in cats if c.get("cadence", "daily") == want_cadence]
        if not cats:
            sys.exit("cadence=%s のカテゴリがありません" % want_cadence)

    existing_doc = load_json("products.json", {}) or {}
    existing = {p["id"]: p for p in existing_doc.get("products", [])}
    # 手で書いた内容の物置。消した商品のぶんを預けてある。
    attic = load_json("hand_attic.json", {}) or {}
    history = load_json("price_history.json", {}) or {}
    point_history = load_json("point_history.json", {}) or {}
    # 商品ID→itemCode の対応表。履歴だけが残った商品を引き直すために
    # 要る（expand_from_history）。見るたびに育てて、最後に保存する。
    codes = load_item_codes(existing, attic)
    today = datetime.now(JST).strftime("%Y-%m-%d")
    min_off = cfg["rakuten"].get("minDiscountRate", 15)
    ng_keyword = cfg["rakuten"].get("ngKeyword", "")
    sort_by = cfg["rakuten"].get("sort", "-reviewCount")
    sale_tolerance = cfg["rakuten"].get("saleStartToleranceHours", 24)
    min_reviews = cfg["rakuten"].get("minReviewCount", 0)
    min_rating = cfg["rakuten"].get("minReviewAverage", 0)
    retention_days = cfg["rakuten"].get("retentionDays", 30)
    max_new = (cfg["rakuten"].get("watchMaxNewPerRun", 3) if watch
               else cfg["rakuten"].get("maxNewPerRun", 20))
    hits = cfg["rakuten"].get("hits", 30)
    sale_keywords = cfg["rakuten"].get("saleKeywords") or []

    kept, added, dropped = 0, 0, 0
    # 見送りの理由ごとの数。2026-09-28: 1回で7,000件以上を見送り、新規が1件の日が
    # 続いたが、どこで落ちているかが出力に無く、原因を言えなかった。
    why_drop = collections.Counter()
    price_drops, fresh = [], []
    pinned_stale = []
    not_on_sale = []
    price_back = []
    excluded = set()          # 買えないと判断して外したもの。保持ルールの対象外。
    result = {}
    candidates = {}
    watch_candidates = {}
    watch_added = 0
    probe_rows = []
    probe_calls = 0
    probe_hits = 0
    # 巡回の途中で見つかる「まだ始まっていない特価」。
    # これまでは捨てていた。開始前の枠へ回すために貯めておく。
    pre_start = {}
    listed_ids = set(existing)
    pre_min_off = cfg["rakuten"].get("eventMinDiscountRate", 40)
    pre_hours = cfg["rakuten"].get("eventAheadHours", 120)
    pre_max_total = cfg["rakuten"].get("eventMaxTotal", 40)
    pre_max_shop = cfg["rakuten"].get("eventMaxPerShop", 2)
    pre_max_cat = cfg["rakuten"].get("eventMaxPerCategory", 5)
    seed_per_category = cfg["rakuten"].get("seedPerCategory", 12)
    max_per_shop = cfg["rakuten"].get("maxPerShop", 2)

    # 観測枠（ウォッチ枠）。--watch のときだけ、種まき以外で効く。
    # 止めるときは環境変数 YASUMIRU_WATCH_FRAME=0（復活経路と同じ流儀）。
    watch_frame = (watch and not seed
                   and os.environ.get("YASUMIRU_WATCH_FRAME") != "0")
    watch_min_reviews = cfg["rakuten"].get("watchFrameMinReviews", 100)
    watch_min_rating = cfg["rakuten"].get("watchFrameMinRating", 3.8)
    watch_per_category = cfg["rakuten"].get("watchFramePerCategory", 3)
    watch_max_new = cfg["rakuten"].get("watchFrameMaxNewPerRun", 10)
    watch_max_total = cfg["rakuten"].get("watchFrameMaxTotal", 400)
    watch_existing = sum(1 for p in existing.values()
                         if "ウォッチ中" in (p.get("tags") or []))

    # 更新順プローブ。--watch のときだけ、種まき以外で効く。
    # 止めるときは環境変数 YASUMIRU_UPDATE_PROBE=0。
    update_probe = (watch and not seed
                    and os.environ.get("YASUMIRU_UPDATE_PROBE") != "0")

    # 料率上位の巡回（2026-11-17、furu 指示）。--watch のときだけ、
    # 指定ジャンルを「料率の高い順」でも見に行く。楽天アフィリエイトの
    # 注目商品ランキング（発生報酬の上位）とほぼ同じ顔ぶれが、
    # API の sort=-affiliateRate で取れるのでブラウザは使わない。
    # 拾った商品は通常の取り込みと同じ検査を通り、新規は観測枠の
    # 候補になる（値引きの裏付けが無ければ掲載にはならない）。
    # 止めるときは環境変数 YASUMIRU_AFFI_PATROL=0。
    affi_patrol = (watch and not seed
                   and os.environ.get("YASUMIRU_AFFI_PATROL") != "0")
    if affi_patrol:
        affi_cfg = cfg["rakuten"].get("affiliatePatrol") or {}
        base_by_slug = {c["slug"]: c for c in cfg["categories"]}
        for target in affi_cfg.get("targets", []):
            slug = target.get("slug")
            base = base_by_slug.get(slug)
            if not base or (only and slug not in only):
                continue
            for g in target.get("genres", []):
                cats.append({
                    "slug": slug,
                    "label": "%s（料率上位）" % base["label"],
                    "genres": [g],
                    "keywords": [],
                    "minPrice": base.get("minPrice"),
                    "maxPrice": base.get("maxPrice"),
                    "sort": "-affiliateRate",
                    "saleKeywords": [],
                    "hits": affi_cfg.get("hits", 30),
                    "_affiliate_patrol": True,
                })

    def est_off(raw):
        """いまつかんでいる材料で、値引き率を見積もる。

        題名の「◯円→◯円」と、自前の価格履歴の両方を見る。
        どちらも無ければ0。
        """
        code = raw.get("itemCode") or ""
        if not code:
            return 0
        lp = raw.get("listPrice")
        if not lp:
            lp = reference_price(history.get(product_id(code), []), raw["price"])
        if not lp or lp <= raw["price"]:
            return 0
        return round((lp - raw["price"]) / lp * 100)

    failed_cats = []
    for cat in cats:
        print("▼ %s" % cat["label"])
        # 深く下がっているものから採る。
        #
        # 1回に載せる新規には上限がある。以前は見つけた順に採っていたので、
        # 79%OFFの商品が16%OFFの商品に押し出されて捨てられていた。
        # 実際、自前の追跡で見つけた40%以上の値下がり25件のうち、
        # 20件がサイトに載っていなかった。
        # 1つの売場で楽天が応えなくても、その回をまるごと落とさない。
        #
        # 2026-09-06: 10回に2回、ここで例外が出て見張りが失敗していた。
        # 11売場のうち1つが応えないだけで、価格の更新も掲載終了の反映も
        # 全部止まっていた。落ちた売場は次の回に回せばよい。
        if update_probe and not cat.get("_affiliate_patrol"):
            # 更新順プローブ。通常の取得が価格履歴を書き換える前に見る
            # （前回の観測価格と比べるため）。記録だけが目的なので、
            # ここが失敗しても巡回本体は止めない。
            try:
                c_, h_, r_ = probe_category_updates(
                    cat, app_id, access_key, aff_id, site_url, ng_keyword,
                    history, set(existing), codes)
                probe_calls += c_
                probe_hits += h_
                probe_rows.extend(r_)
            except Exception as ex:                      # noqa: BLE001
                print("  × 更新順プローブ（%s）が失敗しました: %s"
                      % (cat["label"], ex), file=sys.stderr)
        try:
            raws = sorted(fetch_category(
                cat, app_id, access_key, aff_id,
                cat.get("hits") or hits, site_url, ng_keyword,
                cat.get("sort") or sort_by,
                cat.get("saleKeywords", sale_keywords)),
                key=est_off, reverse=True)
        except Exception as ex:                              # noqa: BLE001
            print("  × %s は取れませんでした: %s" % (cat["label"], ex),
                  file=sys.stderr)
            failed_cats.append(cat["label"])
            continue
        for raw in raws:
            if not raw["price"] or not raw["title"]:
                continue

            pid = product_id(raw["itemCode"])
            register_item_code(codes, pid, raw["itemCode"], cat["slug"])

            # 「クーポンで◯円」のように、条件を満たさないと届かない値段を
            # 商品名に掲げているものは載せない。嘘ではないが、
            # クーポンを取っていない人はその値段では買えない。
            cond = conditional_price(raw["rawTitle"], raw["price"])
            if cond:
                not_on_sale.append((clean_title(raw["rawTitle"]),
                                    "条件つきの値段（%s円）を掲げている" % "{:,}".format(cond)))
                excluded.add(pid)
                why_drop["条件つきの値段"] += 1
                continue

            # いま買えるか。既存の商品にも適用する。
            # 在庫あり(availability=1)でも販売開始前の商品があり、
            # それを載せても読者は買えない。
            ok, why, start_at = sale_status(raw, sale_tolerance)
            if not ok:
                # まだ始まっていないだけの商品は、捨てずに開始前の枠へ回す。
                #
                # これまでは「いま買えない」の一言で全部捨てていた。
                # 8/31 の巡回では1,426件を捨てており、その大半が
                # 9月3日20時開始、つまりスーパーSALEの目玉だった。
                # 同じ巡回で見つけているのに、別処理だからという理由で
                # 握りつぶしていた。拾えば追加のAPI呼び出しは要らない。
                if start_at and pid not in listed_ids:
                    keep_pre = pre_start_candidate(
                        raw, start_at, pre_min_off, pre_hours,
                        min_reviews, min_rating, history.get(pid, []))
                    if keep_pre:
                        keep_pre = dict(keep_pre)
                        keep_pre["_cat"] = cat["slug"]
                        pre_start[pid] = keep_pre
                not_on_sale.append((clean_title(raw["rawTitle"]), why))
                # 「順位から落ちた」のではなく「買えないから外した」商品。
                # 30日の保持ルールで復活させてはいけない。
                excluded.add(pid)
                dropped += 1
                why_drop["いま買えない"] += 1
                continue

            # 実績のない商品は載せない。ランキングAPIが無い以上、
            # レビュー数と評価が「多くの人が実際に買った」ことの唯一の手がかりになる。
            if (raw.get("reviewCount") or 0) < min_reviews:
                dropped += 1
                why_drop["レビューが少ない"] += 1
                continue
            if float(raw.get("reviewAverage") or 0) < min_rating:
                dropped += 1
                why_drop["評価が低い"] += 1
                continue
            records = update_history(history, pid, raw["price"], today)

            # ポイント倍率も、価格と同じ作法で観測する（第一段階は
            # 記録だけ。掲載の判定にはまだ使わない）。API_FIELDS には
            # 混ぜない。終了間際の倍率が API から消える仕様があるので、
            # 保存済みとの突き合わせ（merge_point_info）が要る。
            prev_pi = (existing.get(pid) or {}).get("pointInfo")
            if raw.get("pointInfo") is not None:
                pinfo = merge_point_info(prev_pi, raw["pointInfo"])
                if pinfo is not None:
                    update_point_history(point_history, pid,
                                         pinfo["rate"], today)
            elif prev_pi:
                # 取得はできたが倍率フィールドが返らなかった回。
                # 保存済みの倍率データには触らず、結果だけ記録する。
                pinfo = point_check_no_rate(prev_pi, _fetched_stamp())
            else:
                pinfo = None

            # セールが終わって値段が戻った商品は落とす。
            # このサイトは値下がりした瞬間だけを載せるので、
            # 戻ったものを置いておく理由がない。
            # 直してまで、あとから買う人はいない。
            if price_returned(records, raw["price"]):
                price_back.append((clean_title(raw["rawTitle"]),
                                   min(v for _, v in records), raw["price"]))
                excluded.add(pid)
                dropped += 1
                why_drop["値段が戻った"] += 1
                continue

            prev = existing.get(pid, {})
            item = dict(prev)
            item["id"] = pid
            item["category"] = cat["slug"]
            for f in API_FIELDS:
                if f in raw:
                    item[f] = raw[f]
            if pinfo is not None:
                item["pointInfo"] = pinfo

            # 基準価格の優先順位。手で書いたもの > タイトルの表記 > 価格履歴。
            # タイトルを履歴より上に置くのは、ショップが「3,790円→1,999円」と
            # 書いている以上、それがこの商品の売りだから。履歴は当サイトが
            # 見はじめてからの最高値でしかなく、セール前を捉えられていない。
            title_ref = list_price_from_title(raw.get("rawTitle"), raw["price"])
            if prev.get("priceBasis") == "manual" and prev.get("listPrice"):
                item["listPrice"] = prev["listPrice"]
                item["priceBasis"] = "manual"
            elif title_ref:
                item["listPrice"] = title_ref
                item["priceBasis"] = "title"
            else:
                ref = reference_price(records, raw["price"])
                item["listPrice"] = ref
                item["priceBasis"] = "history" if ref else None

            item.setdefault("caption", "")
            item.setdefault("tags", [])
            for t in raw.get("autoTags", []):
                if t not in item["tags"]:
                    item["tags"].append(t)
            # 送料はタイトルの謳い文句ではなくAPIのフラグを正とする
            if raw.get("freeShipping") and "送料無料" not in item["tags"]:
                item["tags"].insert(0, "送料無料")
            elif not raw.get("freeShipping") and "送料無料" in item["tags"]:
                item["tags"].remove("送料無料")
            item.setdefault("points", [])
            item.setdefault("description", "")
            if raw.get("unitNote"):
                item["unitNote"] = raw["unitNote"]
            item.setdefault("unitNote", None)
            item.setdefault("postedAt", today)
            item.setdefault("bumpedAt", item["postedAt"] + "T00:00:00")
            # 今日もAPIの結果に入っていた、という記録。
            # 掲載を続けるか消すかの判断と、価格の鮮度の表示に使う。
            item["lastSeen"] = today

            off = 0
            if item.get("listPrice"):
                off = round((item["listPrice"] - item["price"]) / item["listPrice"] * 100)

            if off >= min_off:
                if not prev and added >= max_new:
                    # 1回で載せる新規の上限。一気に増やさず、じわじわ増やす。
                    dropped += 1
                    why_drop["新規の上限"] += 1
                    continue
                # 記録は上限を通ったあとで。弾いたものまで数えると、
                # 実際に載った件数と履歴の記述が食い違う。
                was = prev.get("price")
                if prev and was and was > item["price"]:
                    price_drops.append((item["title"], was, item["price"], off))
                elif not prev:
                    fresh.append((item["title"], item["price"], off))

                # 新着として浮上させるのは「新しく起きたこと」だけ。
                #   ・初めて載せる商品
                #   ・値下がりしていなかった商品が、値下がりした
                #   ・すでに安かった商品が、さらに下がった
                # 安いまま据え置きの商品まで毎回浮上させると、
                # 同じ顔ぶれが上に居座り、本当の新着が押し下げられる。
                had_off = 0
                if prev.get("listPrice"):
                    had_off = round((prev["listPrice"] - prev["price"])
                                    / prev["listPrice"] * 100)
                newsworthy = (not prev) or (had_off < min_off) or (was and was > item["price"])
                # 初めて載る商品は、親投稿のもとがまだ無い。pitch.py で作る。
                if not prev:
                    item.setdefault("pitch_status", "pending")
                if newsworthy:
                    item["postedAt"] = today
                    # 日付だけだと、同じ日に載ったものが全部同着になり、
                    # 並びが割引率の順になってしまう。時刻まで持たせる。
                    item["bumpedAt"] = datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S")
                item["tags"] = [t for t in item.get("tags", []) if t != "ウォッチ中"]
            elif seed and not prev:
                # 種まきモード。値下がりはまだ分からないので、
                # 割引の主張はせず「ウォッチ中」として置く。
                item["listPrice"] = None
                item["priceBasis"] = None
                if "ウォッチ中" not in item.get("tags", []):
                    item["tags"] = ["ウォッチ中"] + item.get("tags", [])
                candidates.setdefault(cat["slug"], []).append(
                    (raw.get("reviewCount") or 0, raw.get("shop", ""),
                     raw.get("srcGenre", ""), pid, item))
                continue
            elif watch_frame and not prev:
                # 観測枠。値引きの裏付けはまだ無いが、実績のある商品を
                # 「ウォッチ中」として観測に入れる（詳細は
                # watch_frame_eligible の説明）。この時点では候補に
                # 貯めるだけで、採用は上限を見てループのあとで決める。
                if watch_frame_eligible(raw, watch_min_reviews,
                                         watch_min_rating):
                    item["listPrice"] = None
                    item["priceBasis"] = None
                    if "ウォッチ中" not in item.get("tags", []):
                        item["tags"] = ["ウォッチ中"] + item.get("tags", [])
                    watch_candidates.setdefault(cat["slug"], []).append(
                        (raw.get("reviewCount") or 0, raw.get("shop", ""),
                         raw.get("srcGenre", ""), pid, item))
                else:
                    dropped += 1
                    why_drop["観測枠の基準に届かない"] += 1
                continue
            elif not prev:
                dropped += 1
                why_drop["値引きの裏付けが無い" if not item.get("listPrice")
                         else "値引きが%d%%未満" % min_off] += 1
                continue          # 通常モードでは、値下がりしていない新規は載せない

            # 前に載せていて外した商品が、また拾えることがある。
            # そのとき手で書いた内容が消えていた（2026-09-05）。物置から戻す。
            if not prev and restore_hand(attic, item):
                print("  ↩ 手で書いた内容を戻しました: %s" % item["title"][:30])
            result[pid] = item
            if prev:
                kept += 1
            else:
                added += 1

    # 種まきモード: カテゴリごとに、レビュー数の多い順から一定数だけ採用する
    # （ジャンルを均す回し方は pick_capped_candidates に切り出してある）
    if seed:
        picked, not_taken = pick_capped_candidates(
            candidates, seed_per_category, max_per_shop, max_per_shop * 2,
            room=sum(len(v) for v in candidates.values()))
        for pid, item in picked:
            result[pid] = item
            added += 1
        dropped += not_taken

    # 観測枠の採用。カテゴリごとに均し、1回ぶんの追加件数と、
    # ウォッチ中の総数（既存ぶんを含む）の両方に上限を付ける。
    # 総数の頭打ちは既存のウォッチ中件数を基準に数える（保持で残る
    # ぶんが大半なので、実数とのずれは小さい。際限なく太らせない
    # ための歯止めとして置く）。
    if watch_frame and watch_candidates:
        room = min(watch_max_new, max(0, watch_max_total - watch_existing))
        picked, not_taken = pick_capped_candidates(
            watch_candidates, watch_per_category, max_per_shop,
            max_per_shop * 2, room)
        for pid, item in picked:
            if pid in result:
                continue
            result[pid] = item
            added += 1
            watch_added += 1
        dropped += not_taken

    # APIの結果から外れた商品の扱い。
    # レビュー数順の上位しか取らないため、売り切れていなくても
    # 順位が落ちただけで結果から外れる。すぐ消すと、Threadsに貼った
    # リンクが次々404になる。最後に見かけた日から retention_days は残す。
    cutoff = (datetime.now(JST) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    kept_stale, expired = 0, 0
    for pid, p in existing.items():
        if pid in result:
            continue
        if pid in excluded:
            expired += 1
            continue
        if p.get("pinned"):
            # 手で選んで貼った商品。APIの検索結果に出るかどうかは関係なく載せる。
            # ここでは日付で切らない代わりに、下で1件ずつ在庫を見に行く。
            result[pid] = p
            pinned_stale.append(pid)
            continue
        last = p.get("lastSeen") or p.get("postedAt") or today
        if last >= cutoff:
            result[pid] = p
            kept_stale += 1
        else:
            expired += 1

    # 留め置きの商品は、消えていないかを1件ずつ確かめる。
    # 日付で切らないぶん、売り切れたまま残り続けるのを防ぐ。
    gone = []
    for pid in pinned_stale:
        p = result[pid]
        code = p.get("itemCode")
        if not code:
            continue
        try:
            data = api_get(ITEM_API, {
                "applicationId": app_id, "accessKey": access_key, "affiliateId": aff_id,
                "itemCode": code, "format": "json", "formatVersion": 2,
            }, site_url)
        except Exception as ex:                          # noqa: BLE001
            # 黙って飛ばすと、売り切れの確認が抜けたまま載り続ける。
            # 「確かめて残した」と「確かめられなかった」は違う。
            print("  留め置きの確認ができませんでした（%s）: %s"
                  % (p.get("title", "")[:24], ex), file=sys.stderr)
            # ポイントの保存データは壊さない。「取得失敗」としてだけ
            # 記録する（倍率が終わったことにはしない）。
            if p.get("pointInfo"):
                p["pointInfo"] = point_check_failed(p["pointInfo"],
                                                     _fetched_stamp())
            time.sleep(REQUEST_INTERVAL)
            continue
        got = data.get("Items") or []
        if not got:
            gone.append((p["title"], "見つかりません（売り切れの可能性）"))
            stash_hand(attic, p)
            del result[pid]
            expired += 1
            time.sleep(REQUEST_INTERVAL)
            continue
        it = got[0]
        ok, why, _ = sale_status(it, sale_tolerance)
        if not ok:
            gone.append((p["title"], why))
            stash_hand(attic, p)
            del result[pid]
            expired += 1
            time.sleep(REQUEST_INTERVAL)
            continue
        price = int(it.get("itemPrice") or 0)
        if price:
            update_history(history, pid, price, today)
            p["price"] = price
        # タイトルも取り直す。「本日24時間限定」のような煽り文句は
        # 翌日には嘘になるので、留め置きのあいだ固定しておくわけにいかない。
        raw_name = (it.get("itemName") or "").strip()
        if raw_name:
            p["rawTitle"] = raw_name
            p["title"] = clean_title(raw_name)
            title_ref = list_price_from_title(raw_name, price)
            if p.get("priceBasis") != "manual":
                if title_ref:
                    p["listPrice"] = title_ref
                    p["priceBasis"] = "title"
                elif p.get("priceBasis") == "title":
                    # セール前の表記が消えた＝セールが終わった。%OFF を下ろす。
                    ref = reference_price(history.get(pid, []), price)
                    p["listPrice"] = ref
                    p["priceBasis"] = "history" if ref else None
        p["reviewCount"] = it.get("reviewCount") or p.get("reviewCount")
        p["reviewAverage"] = it.get("reviewAverage") or p.get("reviewAverage")
        # ポイント倍率も取り直す（価格・題名・レビューと同じ扱い）。
        fresh_pi = point_info_from_api(it, _fetched_stamp())
        if fresh_pi is not None:
            p["pointInfo"] = merge_point_info(p.get("pointInfo"), fresh_pi)
            update_point_history(point_history, pid,
                                 p["pointInfo"]["rate"], today)
        elif p.get("pointInfo"):
            # 取得はできたが倍率フィールドが返らなかった回。
            # 保存済みの倍率データには触らず、結果だけ記録する。
            p["pointInfo"] = point_check_no_rate(p["pointInfo"],
                                                  _fetched_stamp())
        # 送料も取り直す（2026-11-12 修正）。留め置きの更新は価格・題名・
        # レビューだけを見ていて、postageFlag を tags に反映する経路が
        # 無かった。そのため、送料無料の商品でもタグが付かないまま
        # 選定のゲート5（送料無料）で落ち続ける漏れがあった
        # （例: コシヒカリ r0c08d9066。手書きキャプションに
        # 「送料もかからない」とあるのに tags は空のままだった）。
        # 他の経路と同じく、APIのフラグを正として tags に反映する。
        p["tags"] = merge_shipping_tag(p.get("tags"),
                                        it.get("postageFlag") == 0)
        p["lastSeen"] = today
        time.sleep(REQUEST_INTERVAL)

    # 巡回の途中で見つけた「まだ始まっていない特価」を載せる。
    #
    # 別処理で探し直すのではなく、いま見た結果から拾う。
    # 追加のAPI呼び出しは要らない。
    pre_added = []
    if pre_start:
        waiting = 0
        for p in result.values():
            st = (p.get("startTime") or "").strip()
            if not st:
                continue
            try:
                if datetime.strptime(st[:16].replace("T", " "),
                                     "%Y-%m-%d %H:%M") > datetime.now(JST).replace(tzinfo=None):
                    waiting += 1
            except ValueError:
                continue
        room = max(0, pre_max_total - waiting)
        by_shop, by_cat = {}, {}
        # 深く下がっている順に採る
        for pid, raw in sorted(
                pre_start.items(),
                key=lambda kv: -round((kv[1]["listPrice"] - kv[1]["price"])
                                      / kv[1]["listPrice"] * 100)):
            if len(pre_added) >= room:
                break
            shop = raw.get("shop", "")
            cat = raw.get("_cat") or "kaden"
            if by_shop.get(shop, 0) >= pre_max_shop:
                continue
            if by_cat.get(cat, 0) >= pre_max_cat:
                continue
            by_shop[shop] = by_shop.get(shop, 0) + 1
            by_cat[cat] = by_cat.get(cat, 0) + 1
            off = round((raw["listPrice"] - raw["price"]) / raw["listPrice"] * 100)
            _slot = with_prev(existing.get(pid), {
                "id": pid, "category": cat,
                "title": clean_title(raw["rawTitle"]), "rawTitle": raw["rawTitle"],
                "price": raw["price"], "image": raw["image"],
                "affiliateUrl": raw["affiliateUrl"], "shop": shop,
                "reviewAverage": raw.get("reviewAverage"),
                "reviewCount": raw.get("reviewCount") or 0,
                "itemCode": raw["itemCode"], "genreId": raw.get("genreId", ""),
                "startTime": raw.get("startTime", ""),
                "endTime": raw.get("endTime", ""),
                "listPrice": raw["listPrice"],
                "priceBasis": raw.get("_basis") or "title",
                "caption": "", "points": [], "description": "",
                "tags": merge_shipping_tag(list(raw.get("autoTags") or []),
                                           raw.get("freeShipping")),
                "unitNote": raw.get("unitNote"),
                "postedAt": today, "bumpedAt": today + "T00:00:00",
                "lastSeen": today, "pitch_status": "pending",
            })
            # 前に載せていて、いったん落ちた商品かもしれない。物置を見る。
            restore_hand(attic, _slot)
            if raw.get("pointInfo") is not None:
                _slot["pointInfo"] = raw["pointInfo"]
            result[pid] = _slot
            pre_added.append((clean_title(raw["rawTitle"]), raw["price"], off,
                              raw.get("startTime", "")))

    # 履歴プールからの復活（2026-11-12）。価格履歴だけで価格ゲートを
    # 通ったのに products.json に居ない商品を、APIで引き直して戻す。
    # 選定の母集団を観測プール全体に広げるための入口はここだけにする
    # （APIを叩けるのは認証情報のある取得の過程だけなので）。
    # 種まきモードは候補の作りが違うので対象外。止めるときは
    # 環境変数 YASUMIRU_POOL_EXPAND=0。
    expanded = 0
    if not seed and os.environ.get("YASUMIRU_POOL_EXPAND") != "0":
        try:
            expanded = expand_from_history(
                cfg, history, point_history, result, existing, attic, codes,
                app_id, access_key, aff_id, site_url, today, sale_tolerance)
        except Exception as ex:                          # noqa: BLE001
            # 復活の失敗で見張り全体を落とさない。通常分の更新は守る。
            print("  × 履歴プールからの復活で失敗しました: %s" % ex,
                  file=sys.stderr)
            traceback.print_exc()

    products = sorted(result.values(),
                      key=lambda p: (p.get("postedAt", ""), -p.get("price", 0)), reverse=True)

    # 中身のある products.json を空で上書きしない。
    # 値下がりが1件も無い日に、サイトが丸ごと消えるのを防ぐ。
    if not products and existing:
        save_json("price_history.json", history)
        save_json("point_history.json", point_history)
        raise SystemExit(
            "\n値下がりしている商品が1件も見つかりませんでした。\n"
            "既存の %d件 はそのまま残します（products.json は変更していません）。\n\n"
            "価格の履歴 %d件 は記録したので、明日以降の比較に使われます。\n\n"
            "まだ履歴が浅くて値下がりを検知できない場合は、\n"
            "  python3 fetch_rakuten.py --seed\n"
            "で、いま買える商品を「ウォッチ中」として掲載できます。"
            % (len(existing), len(history))
        )

    # ゲートを通ったのにキャプションが無くて掲載に回らない商品には、
    # 保存の前に実測の定型文を入れる（恒常対策・2026-12-02）。
    # fetch → apply_selection → build の順で回るので、ここで埋めれば
    # 同じ巡回の選定（apply_selection の evaluate）から掲載に回る。
    _filled = fill_auto_captions(products, history)
    if _filled["price"] or _filled["point"]:
        print("   キャプションを自動で入れました（価格軸 %d件 / ポイント軸 %d件）"
              % (len(_filled["price"]), len(_filled["point"])))

    # 手で書いたぶんは、消える前に全部を物置に預ける。
    #
    # 2026-09-10 に with_prev を入れたが、翌朝また消えていた。
    # 今度は「上書き」ではなく「いったん落ちて、空で拾い直された」。
    # 物置に預けていたのは del を書いた2箇所だけで、
    # 取得の窓から外れて静かに落ちた商品は預けられていなかった。
    #
    # 消えかたを1つずつ塞ぐのをやめる。どう消えたかに関係なく、
    # 保存する前に全部を預ける。次に拾ったときに戻せる。
    for _p in existing.values():
        stash_hand(attic, _p)
    for _p in result.values():
        stash_hand(attic, _p)
    save_json("hand_attic.json", attic)
    save_json("item_codes.json", codes)
    stamp_keisoku({"products": products})
    save_json("products.json", {
        "_readme": "商品データ。手で書いた caption / points / description / tags / "
                   "marketing / hidden は、更新でも、いったん外して拾い直したときでも "
                   "残ります（外すときは hand_attic.json に預けています）。",
        "updatedAt": today,
        "products": products,
    })
    save_json("price_history.json", history)
    save_json("point_history.json", point_history)

    if watch_added:
        print("\n   観測枠（ウォッチ中）を %d件 追加しました"
              "（ウォッチ中は合計 %d件）"
              % (watch_added, watch_existing + watch_added))
    if update_probe:
        # 記録の書き出しで見張り全体を落とさない（復活経路と同じ扱い）。
        try:
            write_probe_log(probe_rows, probe_calls, probe_hits)
            print("   更新順プローブ: 呼び出し %d回 / ヒット %d件 / "
                  "動きのあった商品 %d件（ops/update_probe.md に記録）"
                  % (probe_calls, probe_hits, len(probe_rows)))
        except Exception as ex:                          # noqa: BLE001
            print("  × 更新順プローブの記録に失敗しました: %s" % ex,
                  file=sys.stderr)

    if failed_cats:
        print("\n⚠️  取れなかった売場が %d件あります: %s"
              % (len(failed_cats), "、".join(failed_cats)))
        print("   次の回で拾い直します。")

    no_caption = sum(1 for p in products if not p.get("caption"))
    print("\n✅ products.json を更新しました")
    print("   新規 %d件 / 更新 %d件 / 見送り %d件 → 合計 %d件" % (added, kept, dropped, len(products)))
    if why_drop:
        print("   見送りの内訳: " + " / ".join("%s %d" % kv for kv in why_drop.most_common()))
    if pre_added:
        print("\n   開始前の特価を %d件 拾いました（巡回の途中で見つけたもの）:"
              % len(pre_added))
        for t, pr, off, st in pre_added[:8]:
            print("     ◦ %-28s ¥%-7s %d%%OFF  %s開始"
                  % (t[:28], "{:,}".format(pr), off, st[5:16]))
    if not_on_sale:
        print("   いま買えないため見送り: %d件" % len(not_on_sale))
        for t, why in not_on_sale[:5]:
            print("     − %-30s %s" % (t[:30], why))
    if gone:
        print("   留め置きから外しました: %d件" % len(gone))
        for title, why in gone:
            print("     − %-34s %s" % (title[:34], why))
    pending = sum(1 for p in result.values()
                  if (p.get("pitch_status") or "pending") == "pending")
    if pending:
        print("   親投稿のもとが未作成: %d件（python3 pitch.py --pending）" % pending)
    if price_back:
        print("   値段が戻った %d件 を外しました:" % len(price_back))
        for t, lo, now_p in price_back[:5]:
            print("     %s円 → %s円  %s" % ("{:,}".format(lo), "{:,}".format(now_p), t[:34]))
    if pinned_stale:
        print("   留め置き %d件（手で選んだので保持ルールの対象外）" % (len(pinned_stale) - len(gone)))
    if kept_stale or expired:
        print("   掲載継続 %d件（今日はAPIの結果に無いが%d日以内）/ 掲載終了 %d件"
              % (kept_stale, retention_days, expired))
    if price_drops:
        print("\n   値下がりを見つけました: %d件" % len(price_drops))
        for t, was, now, off in price_drops[:8]:
            print("     ↓ %-28s ¥%s → ¥%s (%d%%OFF)"
                  % (t[:28], "{:,}".format(was), "{:,}".format(now), off))
    if no_caption:
        print("   ※ ひとことキャプション未記入が %d件あります。" % no_caption)
        print("      caption を書くとカードの見え方がかなり変わります。")

    # サイトに出している「価格の確認日」は毎日変わる。
    # その日の1回目だけは、中身に動きがなくても残す必要がある。
    first_today = (existing_doc.get("updatedAt") or "") != today
    write_run_summary(added, len(price_drops), len(products), no_caption,
                      price_drops, fresh, gone, first_today)
    print("\n次: python3 build.py")


def write_run_summary(added, drops, total, no_caption, price_drops, fresh, gone,
                      first_today=True):
    """自動実行のコミットメッセージに使う要約を書き出す。

    クラウドで動かすと実行画面を誰も見ないので、
    何が起きたのかは git の履歴に残す。あとから追えるように。
    """
    head = []
    if drops:
        head.append("値下がり%d件" % drops)
    if added:
        head.append("新規%d件" % added)
    if gone:
        head.append("掲載終了%d件" % len(gone))
    title = "auto: " + ("・".join(head) if head else "変更なし")

    body = []
    for t, was, now, off in price_drops[:10]:
        body.append("  ↓ %s  %s円 → %s円 (%d%%OFF)"
                    % (t[:38], "{:,}".format(was), "{:,}".format(now), off))
    for t, price, off in fresh[:10]:
        body.append("  + %s  %s円 (%d%%OFF)" % (t[:38], "{:,}".format(price), off))
    for t, why in gone[:10]:
        body.append("  − %s  %s" % (t[:38], why))
    body.append("")
    body.append("掲載 %d件 / キャプション未記入 %d件" % (total, no_caption))

    with open(os.path.join(ROOT, ".run_summary.txt"), "w", encoding="utf-8") as f:
        f.write(title + "\n\n" + "\n".join(body) + "\n")

    # 反映する価値があるかを、自動実行の側から判断できるようにする。
    # 中身に動きが無い回まで毎度コミットすると、
    # 「価格の確認日が1日ずれただけ」で再デプロイが走る。
    worth = bool(head) or first_today
    with open(os.path.join(ROOT, ".run_changed"), "w", encoding="utf-8") as f:
        f.write("yes" if worth else "no")


if __name__ == "__main__":
    main()
