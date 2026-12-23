---
name: amath
description: AMath GPUクラスターの「今」を1枚で: リアルタイム状況(GPU使用率/空き/Pending/Node異常)+ 運用・ビジネスコンテキスト(Notionのcluster-insights・改善リスト・GPU上限申請、Slack #1_team_cluster の最近の動き)。
---

# /amath — AMathクラスター状況レポート

AMath = AKARI Mathematicians。燈(AKARI)社内のGPU計算資源(Kubernetesクラスタ)。クライアント案件ではなく社内インフラなので機密フィルター上の「クライアント名」制限は対象外。

## 手順

### 0. 予約キャッシュを確かめる(fuq が 10 分ごとに自動更新)

offload hook と fuq の枠チェックは `~/.config/fu-guard/amath-reservations.json` を読む。fuq が 10 分ごとに headless Claude で予約表を読み直して書く(`amath_quota.refresh_board()`)。60 分より古いと GPU ジョブはすべて拒否され、保留中のジョブも戻らない。そのときだけ下の手順で手動更新する(または `python3 -c "import sys; sys.path.insert(0,'$HOME/.claude/skills/offload'); import amath_quota as q; print(q.refresh_board())"`)。

1. `notion-query-data-sources`(sql)で `collection://41a57d06-3444-818d-ad61-000b2c8ce714` から、`種別` が NULL か `予約` で、終了(`date:期間:end`、空なら開始日)が昨日以降の行を取る(用途・PJ・GPU 枚数・ノード・期間)。
2. ノードの relation を名前にする: `41a57d06344481cf9febf14a1d5d3389` = akariworkerramanujan、`41a57d06344481dc8befe4ed6ef3bc4f` = akariworkerzariski(ほかは `collection://41a57d06-3444-81fa-b562-000b55c68d5a` で引く)。
3. 書き出す: `{"t": <epoch>, "rows": [{"pj", "node", "gpus", "start", "end"}]}`(end が空の日付だけの行はその日だけ)。確認: `python3 -c "import sys; sys.path.insert(0,'$HOME/.claude/skills/offload'); import amath_quota as q; print(q.limits(q.reserved_now()))"`

### 1. リアルタイム状況取得

```bash
~/.claude/scripts/amath_status.sh
```

設定は `~/.claude/scripts/amath_config.json`(Grafana URL/認証, Prometheus datasource uid, Slackチャンネルid, 参照Notionページid)。ファイルが無ければユーザーに再作成を促す(Grafana admin認証が要る)。

出力から以下を拾う:
- `pending_pods` — 起動待ちPod数。0が正常
- `gpu_total` / `gpu_idle` / `gpu_in_use` — 総GPU数・未使用数・使用中数
- `nodes_not_ready` — 空配列なら全ノード正常。値があればノード名を報告
- `gpu_usage_by_user` — 各GPUの `label_username` / `modelName` / `namespace` / `pod` / 使用率(%)

### 2. 運用・ビジネスコンテキスト取得(並列実行)

**Notion** — `notion-fetch` で以下を取得し、直近更新分だけ拾う(全文は不要、更新日時と要点):
- cluster-insights: `~/.claude/scripts/amath_config.json` の `notion_context_pages.cluster_insights`
- amath改善したいことリスト: `improvement_backlog`
- nas周りに関する課題: `nas_issues`
- Amathのgpu上限変更申請: `gpu_quota_request`

id が古くて404の場合は `notion-search query:"amath"` で該当ページを探し直し、config の id を更新する。

**Slack** — `slack_search_public_and_private`:
- query: `in:<#$(slack_cluster_channel_id)>` sort: `timestamp`, `response_format: concise`, `limit: 15`, `include_context: false`
- 直近1〜2週間で障害・メンテ・GPU拡張・仕様変更に関わるメッセージのみ拾う(雑談は除外)

### 2.5 チーム枠と予約(ユーザー 2026-12-10/11)

- Simulation(physical AI)チームの上限は同時に **ノード全部(H200 8 / L40S 4)から、他チーム(Simulation Team・polaris 以外の PJ)がその時間に予約している枚数を引いた数**(ユーザー 2026-12-11。ほかの上限は無い)。queue 中の pod も数える。予約が始まって走っている pod だけで超えるときは、自分の pod を新しく始まった順に引っ込めて、空いたら戻す。足りないときは Mac 通知と本人への Slack DM。例外なし(上書きコメントは無い)。
- 現在値は `~/.cache/offload/amath-quota.json`(fuq が 3 分ごとに書く: limit / used / queued / held)。保留中の自分のジョブは `~/.config/fu-guard/amath-held/`。
- pod のチームは `username` ラベルを Slack canvas https://akari-all.enterprise.slack.com/docs/T0722S4GC3D/F0CGULCB7C3 で引く(solution: lMotol, uchishiba, SugiZ0261, terukine / platform: ommusuc, tommy83754 / 表に無い人は Simulation として数える)。
- 予約は Notion「amath 予約希望ダッシュボード」https://app.notion.com/p/akari-makes-it-possible/amath-41a57d06344480209e95df6d8b6b726c (`collection://41a57d06-3444-818d-ad61-000b2c8ce714` を今日以降で query。予約は希望であって確定ではない)。
- レポートに「チーム枠」節を足す: GPU モデルごとに Simulation / solution / その他 の使用枚数、上限超過があれば ⚠️、今日にかかる予約(PJ・枚数・期間・予約希望者)。

### 3. レポート組み立て

日本語で以下のセクション構成、簡潔に(見出し+箇条書き、長文説明は不要):

```
## AMath クラスター状況 (YYYY-MM-DD HH:MM)

### リアルタイム
- GPU: 使用中 X / 未使用 Y / 全 Z
- Pending Pods: N
- Node: 全て Ready / ⚠️ <node名> が Not Ready

### 使用中GPU
| ユーザー | GPUモデル | namespace | 使用率 |
|---|---|---|---|
...(gpu_usage_by_user から。使用率降順)

### チーム枠
- H200: Simulation X/6・solution Y・その他 Z (⚠️ 超過なら明記)
- L40S: Simulation X/3・solution Y・その他 Z
- 今日の予約: <PJ> <枚数> <ノード> <期間> <予約希望者>

### 運用トピック(直近)
- [Notion] <ページ名>: <一言> (更新日)
- [Slack #1_team_cluster] <一言> (日付)
(該当なしなら「特になし」)

### 参照
- Grafana: config の `grafana_url` + `/d/<dashboard-uid>/amath-cluster`
- Notionクラスター管理: (For team matesセクションのリンク)
```

会話内に表示するのみでよい。ファイル保存は不要(ライブ状況表示のため)。
