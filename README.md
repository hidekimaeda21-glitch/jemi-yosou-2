# jemi-yosou-2（ジェミ予想2 SIM1000 V3.3）

1,000回試走（モンテカルロ・シミュレーション）と映像学習メモを融合させた、JRA 3連複特化型予想AI。
不変の設計方針は [DESIGN_POLICY.md](DESIGN_POLICY.md) を参照してください。

## 成績集計・ダッシュボード（3区分対応）

Webダッシュボード（`docs/index.html`）および `docs/review.json` / `data/cumulative_stats.json` では、以下の3区分の成績（投資額・回収額・純損益・的中率・回収率）を正式に集計・表示します。

1. **5頭BOX（10点 / 1,000円）**: `◎・○・▲・☆・△1`
2. **フォーメーションB（7頭12点 / 1,200円）**: `◎ − ○▲☆ − ○▲☆△1△2・7番手`（7頭未満は自動点数調整）
3. **5頭BOX ＋ フォーメーションB 合算**: 両方購入時の合算成績（両的中件数も表示）

画面上部KPIバーのタブ（`5頭BOX` / `フォーメーション` / `BOX＋F合算`）および振り返りタブの「買い方別（3区分）通算成績比較」でいつでも切り替えられます。

## 自動購入（即PAT連携）の使い方

### 1. 事前設定（本番購入・ログインテスト時のみ）
`.env.ipat.example` を `.env.ipat` にコピーし、ご自身の即PAT認証情報を設定します。
※ `.env.ipat`、購入台帳 `data/bet_ledger.json`、診断スクリーンショット `logs/` は `.gitignore` 対象のため GitHub には送信されません。
※ `.env.ipat` は Windowsメモ帳の UTF-8 BOM / UTF-16 BOM / CP932・CRLF・全角スペース・引用符・行末コメントに自動対応しています。

```text
IPAT_INET_ID=...
IPAT_SUBSCRIBER_NO=...
IPAT_PIN=...
IPAT_PARS_NO=...
```

現在のJRA即PAT（PC版）は JavaScript フォーム（EUC-JP `index.cgi` → `pw_080_i.cgi`）と AngularJS SPA（`2017/pw_890_i.cgi`）を使用しているため、本番購入およびログインテストには Selenium 4 を利用します（ドライランは Selenium 不要で動作します）。

```bash
pip install selenium
```
※ Selenium 4 は Windows にインストール済みの Chrome または Edge のドライバを自動管理します（既定は Chrome → Edge の順で自動選択）。

### 2. Windowsから対話メニューで実行
`run_auto_bet.bat` をダブルクリックし、以下を番号で選択します。
- 実行モード：`1: ドライラン（テスト実行）` / `2: 本番購入（即PAT送信）` / `3: ログイン接続テストのみ（購入なし）`
- 買い方（モード 1・2 のみ）：`1: box` / `2: formation` / `3: both`

### 3. コマンドライン（CLI）から実行

```bash
# ログイン接続テスト（.env.ipat 認証・画面遷移のみ確認。購入・台帳記録なし）
python3 src/auto_bet_ipat.py --login-test

# ドライラン（デフォルト：本番送信も台帳書き込みもしない）
python3 src/auto_bet_ipat.py --bet-type box
python3 src/auto_bet_ipat.py --bet-type formation
python3 src/auto_bet_ipat.py --bet-type both

# 開催日・1点金額・上限予算・CSV出力の指定例
python3 src/auto_bet_ipat.py --bet-type both --date 20261227 --unit-yen 100 --max-budget 20000 --export-csv tickets.csv

# 本番送信（--live と対話確認 YES が必要。--yes で確認スキップ可）
python3 src/auto_bet_ipat.py --bet-type both --live

# ブラウザ指定・ヘッドレス・エラー時画面保持オプション
python3 src/auto_bet_ipat.py --login-test --browser edge
python3 src/auto_bet_ipat.py --bet-type both --live --headless
python3 src/auto_bet_ipat.py --login-test --keep-open-on-error
```

### 主な安全ガード
- **デフォルトはドライラン**：`--live` を明示しない限り送信・台帳記録は一切行いません。
- **SKIP・トリガミ回避レース自動除外**：`action == "BUY"` かつ `torigami_filtered == false` のレースのみ購入対象。
- **二重購入防止**：`data/bet_ledger.json` に `race_id:bet_kind` 単位で記録（例：`box` 購入後に `both` を実行すると未購入の `formation` のみ対象）。
- **上限予算ガード**：総投資予定額が `--max-budget`（既定 `30,000円`）を超えると即停止。
- **金額不一致ガード**：即PAT画面上の合計金額と予定金額が一致しない場合は投票確定せず即停止。
- **発走直前スキップ**：発走2分前以降（`--min-minutes-before` で変更可）のレースを自動除外。
- **認証情報保護付き診断ログ**：エラー時は認証情報を伏字化（`***`）したうえで `[DIAG] step=... | http=... | url=... | title=... | detail=...` を出力。