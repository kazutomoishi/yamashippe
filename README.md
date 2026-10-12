# ヤマシルベ 試作版

紙に描いた山林の境界を地図データにするツールの試作です。
最初の目標は、**実在の航空写真と公図を、ローカルの画面で重ねて表示すること**です。

---

## 1. 開発環境を入れる（初回だけ）

| 入れるもの | 用途 | 入手先 |
| --- | --- | --- |
| VS Code | 編集・実行 | https://code.visualstudio.com/ |
| Python 3.12 | サーバーと画像処理 | https://www.python.org/downloads/ （Windowsは「Add python.exe to PATH」にチェック） |
| Git | 変更の記録（開発日誌の証拠にもなる） | https://git-scm.com/ |
| QGIS 3.40 LTR 以降 | 公図データの変換と、結果の確認 | https://qgis.org/ |

インストール後、ターミナルで確認します（VS Code のメニュー「ターミナル → 新しいターミナル」）。

```
python --version     # Mac は python3 --version
git --version
```

## 2. プロジェクトを開く

1. このフォルダ（`yamashirube`）を好きな場所に置き、VS Code の「ファイル → フォルダーを開く」で開く
2. 右下に出る「推奨拡張機能をインストール」を押す（Python・日本語化など）
3. ターミナルで仮想環境を作り、部品を入れる

**Windows（PowerShell）**
```
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
「スクリプトの実行が無効」と出たら、一度だけ `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` を実行してから再度。

**Mac**
```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

4. VS Code 右下の Python の表示をクリックし、`.venv` の Python を選ぶ
5. Git を始める
```
git init
git add .
git commit -m "試作版の初期構成"
```

## 3. サンプルデータを用意する（実在のデータ）

**おすすめは、ご自分の山がある地区です。** 本当の境界を知っているので、精度の確認にそのまま使えます。

### 3-1. 公図（登記所備付地図データ）

法務省が G空間情報センターで公開しているオープンデータです。

1. https://front.geospatial.jp/ で無料のユーザー登録をする
2. 「登記所備付地図データ」と市区町村名で検索し、その市区町村の zip をダウンロード
3. QGIS を起動し、「プラグイン → プラグインの管理とインストール」で **MOJXML Loader** を入れる
4. MOJXML Loader で zip（または中の xml）を読み込む
5. 読み込んだレイヤを右クリック → 「エクスポート → 地物の保存」で
   - 形式: GeoJSON
   - 座標参照系: **EPSG:4326**
   - 保存先: `data/kozu/地区名.geojson`

**注意：任意座標系のデータは位置を持ちません。** 山林の公図には「任意座標系」のものが多く、そのままでは地図に重なりません（画面では「座標なし」と表示されます）。最初のサンプルには、地図上の正しい場所に表示される（公共座標の）地区を選んでください。任意座標の公図を位置合わせする機能は、後の工程で作ります。

### 3-2. 航空写真（国土地理院）

範囲を「西経度,南緯度,東経度,北緯度」で指定します。範囲は、地理院地図（https://maps.gsi.go.jp/ ）や、このアプリの画面右下の緯度経度表示で調べられます。

```
# まず必要な枚数を確認（ダウンロードしない）
python scripts/fetch_aerial.py --bbox 140.300,36.700,140.320,36.715 --zoom 17 --layer now --name myforest --dry-run

# 最新の写真を取得
python scripts/fetch_aerial.py --bbox 140.300,36.700,140.320,36.715 --zoom 17 --layer now --name myforest

# 1974〜1978年の写真を取得（年代別はズーム17まで）
python scripts/fetch_aerial.py --bbox 140.300,36.700,140.320,36.715 --zoom 17 --layer 1974 --name myforest
```

`--layer` に使える値: `now`（最新）, `1987`, `1984`, `1979`, `1974`, `1961`, `1945`
（上の座標は書式の例です。ご自分の地区の値に置き換えてください）

年代によっては写っていない地域があります。そのときは「写真がありません」と表示されます。

## 4. 起動して確認する

```
uvicorn app.main:app --reload
```
ブラウザで http://127.0.0.1:8000 を開きます。VS Code の「実行とデバッグ」から「ヤマシルベ：サーバーを起動」でも起動できます。

確認すること:
- [ ] 背景に最新の航空写真が出る
- [ ] 左の「公図」にチェックすると、白い線が正しい場所に重なる
- [ ] 筆をクリックすると地番などが表示される
- [ ] 「保存した航空写真」にチェックすると、取得した写真が同じ位置に重なる（透明度で比べられる）

## 5. フォルダ構成

```
yamashirube/
├─ app/
│   ├─ main.py           ローカルサーバー（FastAPI）
│   └─ static/index.html 画面（MapLibre GL JS）
├─ scripts/
│   └─ fetch_aerial.py   航空写真タイルを取得してつなげる
├─ data/
│   ├─ aerial/           取得した航空写真（PNG＋範囲情報のJSON）
│   └─ kozu/             公図の GeoJSON
├─ DEVLOG.md             開発日誌（知財の記録）
└─ requirements.txt
```

`data/` の中身は Git に入れない設定にしています（容量が大きく、再取得できるため）。

## 出典と利用条件

- 航空写真・地図: 国土地理院（地理院タイル）。画面や成果物に出典を表示してください。 https://maps.gsi.go.jp/development/ichiran.html
- 公図: 法務省 登記所備付地図データ（G空間情報センター）。ダウンロード時の利用規約に従ってください。
