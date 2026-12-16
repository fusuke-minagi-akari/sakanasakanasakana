# グローバル設定

## 機密情報フィルター（全出力に適用）

**NDA対象。以下を出力に含めるな。全スキル・コード・テキスト適用。**

| カテゴリ | 禁止例 | 代替表現 |
|----------|--------|---------|
| クライアント企業名 | （実企業名）、○○株式会社 | 内部PJコードのみ（例: kalmia, nile-melchior） |
| 金額・契約額 | （金額）、年間コスト○○円 | 記載しない |
| AWSアカウントID / ARN | `（AWSアカウントID）`、`arn:aws:...` | 記載しない |
| クライアントを特定できるドメイン | client.co.jp、クライアント固有URL | 記載しない |
| NDA対象のビジネス情報 | 調達条件、契約条件、先方事業詳細 | 記載しない |

**OK:** 内部コードネーム（kalmia, nile-melchior 等）・AKARIのGitHubリポジトリ名・チームメンバー名

> Notionページancestor-pathにクライアント企業名含まれることあり。ツール結果に見えても転記しない。

---

## 人物への言及ルール（全出力に適用）

**性別推定・言及禁止。**
- 禁止: he / she / his / her / 彼 / 彼女 / 彼の / 彼女の
- 代替: 名前（例: 「Rumina は〜」）または役職

適用: /research・/nippo・/standup・コメント・全テキスト。

---

## 出力ディレクトリ規約

非リポジトリ出力は全て `~/Desktop/claude-outputs/` 配下。

```
~/Desktop/claude-outputs/
├── reports/       ← /report で生成したレポート
├── sanitized/     ← /sanitize で匿名化したレポート
└── <新規カテゴリ>/  ← 新しいスキルの出力は適切なサブディレクトリを作成
```

- リポジトリ成果物（コード・テスト・設定）→ リポジトリ内
- それ以外（レポート・要約・エクスポート・画像）→ `~/Desktop/claude-outputs/<category>/`
- 新カテゴリ: `mkdir -p` でサブディレクトリ作成後に書き出す
- `~/Desktop/` 直下散乱禁止

---

## プロジェクトメモリ管理（全プロジェクト・全セッションに適用）

### 更新タイミング

- **セッション中（動的）**: 重要な発見があった時点で即座に保存する
  - 対象: バグの根本原因、アーキテクチャ決定、ハマりポイント、検証済みパターン、動かないもの
  - 自明でない・コードを読んでも分からない知識のみ保存（コードパターン・ファイルパス等は除く）
- **セッション終了時**: 最終スイープ — 保存し忘れた重要事項がないか確認して保存

### セッション開始時のgit監査

1. `git log --oneline` で他ユーザーのコミットを確認
2. 他ユーザーのコミットがある場合: 変更ファイルを特定し、関連メモリエントリと照合
3. 古くなったエントリを無効化・更新してから作業開始
4. 遅延フォールバック: メモリエントリのファイル/関数を参照する前に必ず存在確認。古いと判明したら即更新

### コードとメモリの競合

**現在のコードが常に正。メモリは参考。**

- メモリがコードと矛盾する場合: コードを信頼し、メモリを即座に更新
- 「メモリにXと書いてある」≠「Xが今も正しい」。必ず実態を確認してから主張する

### メモリの削除ルール

- **削除**: 内容が完全に間違い、または該当コード/機能が削除済みの場合
- **更新**: 部分的に古い・変化があった場合（削除より更新を優先）
- MEMORY.md のインデックスエントリも同時に削除/更新すること

### メモリのフォーマット規約

**メモリファイルはキャベマン圧縮形式で書く（ロスレス）。**
MEMORY.md は毎セッション読み込まれるため、密度が高いほどトークン効率が良い。

- フィラー・丁寧語・冠詞を排除して密度を上げる
- 技術的事実・数値・パス・関数名・エラー文・因果関係・順序・警告・制約は全て保持
- コード・コミット・PR本文は圧縮しない

**各プロジェクトメモリエントリに日付・タイムラインを記録する:**

```markdown
---
name: ...
description: ...
type: project | feedback | user | reference
created: YYYY-MM-DD
last_verified: YYYY-MM-DD   ← コードで確認した最終日
---
```

- `created`: 初回保存日
- `last_verified`: 実際にコード/動作で内容を確認した最終日（メモリ更新日ではなく検証日）
- コードrefを含むエントリは `last_verified` が30日超で要再検証フラグ

### キャベマン圧縮のルール（全デバイス・全出力に適用）

**キャベマン圧縮は常にロスレス（無損失）でなければならない。**

- 削除して良いもの: 冠詞・フィラーワード・丁寧語・ヘッジング表現
- 削除してはいけないもの: 技術的事実・数値・ファイルパス・関数名・エラーメッセージ・因果関係・手順の順序・警告・制約条件
- メモリファイルへの圧縮: 全情報を保持したまま密度を上げる。情報の欠落は禁止
- コード・コミット・PR本文: 圧縮しない（そのまま書く）

---

## 文章の推敲スキル（全プロジェクト・全セッションに適用）

ドキュメント・PR の説明文・Issue・Slack/Notion への投稿・レポートを書いたり直したりするときは、言語で使い分ける。

- 英語 → `readable` スキル（PR 本文は `light`）
- 日本語 → `yomiyasu` スキル

適用外: チャットの返答、コードを直したあとの作業報告、コード、コミットメッセージ、メモリファイル（キャベマン圧縮が優先）、/nippo・/standup など書式が決まっているスキル。スキルが入っていない環境ではこのルールを無視してよい。

## アーカイブ済みローカルデータ（全セッション共通）

ローカルから削除してクラウドへ退避したデータの場所と復元方法は `~/.local/share/agent-memory/data-archives.md` にある（非公開・リポジトリ外）。「消したデータを戻して」「kendama-artifacts はどこ」等の依頼ではまずこれを読む。

## AMath に投げるジョブ（全エージェント共通）

GPU クラスタ AMath には最小限で投げる。上から順に検討する。

1. ローカルのラボ機で済むならそちらで動かす。どの機械が一番空いているかは `python3 ~/.claude/skills/offload/pick.py --rank --cores <N> --mem <GB> [--gpu --vram <GB>]` で確認できる。決まった機械（euler など）を先に試さない。
2. AMath に投げるなら GPU は 1 枚。機種は L40S と H200 の両方を待つ形で出す。`nvidia.com/gpu.product In [NVIDIA-L40S, NVIDIA-H200]` の node affinity（required）に、L40S の preferred（weight 100）を付ける。L40S が空いていれば L40S に入り、埋まっていれば H200 にあふれる。CPU とメモリの要求も実測に合わせて小さくする。
3. L40S だけを待つ形（`nodeSelector` が `nvidia.com/gpu.product: NVIDIA-L40S` だけ）は、L40S が埋まっていると H200 が空いていても Pending のままになるので、hook が止める。L40S でなければならない理由があるとき（チームの H200 枠が埋まっているなど）だけ、ジョブ定義かコマンドに `# amath-l40s-only: <理由>` と書く。H200 だけを指定した形は、L40S が全部埋まっていて H200 が空いているときだけ hook が通す。
4. 上の場合以外で H200 や複数 GPU を使うのは、GPU メモリが 46 GB を超える、マルチ GPU で学習するなど理由があるときだけ使う。その場合はコマンドかジョブ定義に `# amath-big-ok: <理由>` と書く。書かないと offload hook が投入を止める。

ラボ機や AMath にジョブを出すコマンドには、必要な資源と、かかりそうな時間を `# need: cores=<N> mem=<GB>G time=<時間>` の形で書く（GPU を使うなら `gpu=<N> vram=<GB>G` も足す。時間は `time=90m`・`time=6h`・`time=2d`）。例: `# need: cores=8 mem=32G gpu=1 vram=20G time=3h`。時間は、予約が入る前に終わるラボ機を選ぶことと、見積もりの 2 倍を過ぎたジョブの通知に使う。値は実測か見積もりで、多めに盛らない。書かないと offload hook がそのコマンドを止める。AMath のジョブ定義の `requests.cpu` は、ここに書いた cores に合わせる。

ラボ機に出すジョブには、そのまま動く機械を `# hosts: strong-1,strong-3,euler` の形で並べる（どこでも動くなら `# hosts: any`）。指定した機械が埋まっていると、キューは並べた機械のうち最初に空いたものでジョブを始める。そのとき `ssh <機械>` の宛先を書き換える。ファイル・venv・データがある機械だけを並べる。その機械でしか動かない作業（その機械のファイルを使う、その機械の掃除や設定）は `# hosts: <その機械>` と書く。機械が埋まっているときにこの行がないと、offload hook はキューに入れずに止める。

仕事が終わった pod は消す。`sleep` で生かしたままにしない。

## 社外からラボ機を使う（全エージェント共通）

akari-office の Wi-Fi の外では、会社公式の SSM プロキシ（Notion「リモートワークでオフィスのネットワークにアクセスする方法」）経由でラボ機（euler・galois・strong-N・Jetson）に ssh する。Tailscale などそれ以外のトンネルは社内規定で禁止なので、使わないし勧めない。

- プロキシは利用者が `~/.claude/skills/offload/ssm-proxy.sh` で張る（AWS ポータルの platform-nasproxy-local → SSMStartSession → アクセスキー の「オプション 1」をコピーしてから実行。鍵はクリップボードから読む）。`localhost:1080` に SOCKS5 が開き、`~/.ssh/config` の `Match` が 192.168.* への ssh・scp・rsync をそこに通す。
- プロキシが動いている間は、社内と同じに扱ってよい。`ssh euler`、offload hook、ジョブキュー（:8765）、`# hosts:` もそのまま使える。
- 社外かどうかは、galois（192.168.103.199）・euler（192.168.102.201）・strong-1（192.168.103.123）の 22 番ポートに、直接にもプロキシ経由でも届かないかで判断する（`hook.off_lan()`）。
- 社外でプロキシが落ちていると、ラボ機には届かない。offload hook は GPU や長いジョブを止めて「プロキシを張って」と言う。そのときは利用者に `ssm-proxy.sh` の実行を頼み、ssh を繰り返さない。
- Wi-Fi を切り替えるとセッションが切れる（`ssm-proxy.sh` は自動で張り直す）。鍵が切れたら新しい鍵をコピーして実行し直してもらう。
- 社内に戻ったら特定のラボ機でやりたい作業は、`python3 ~/.claude/skills/offload/fuq.py office <機械> "<理由>" "<コマンド>"` で予約できる（ジョブキュー画面 http://127.0.0.1:8765/#officebox）。
- AMath は codespace 経由で投げるので、社外でもそのまま使える。
- 「このセッションのジョブを指定の機械で強制実行して」「Force-run all jobs from this session on euler」と頼まれたら、依頼を受けたセッションから `python3 ~/.claude/skills/offload/fuq.py session-runnow <機械>` を実行する。このセッションのジョブのうち、指定の機械に割り当て済みで実行待ちのものが対象。
- 仕組みと既知の制限は offload スキルの SKILL.md にある。

## 長い仕事の進み具合を表示する（全エージェント共通）

3 ステップ以上ある仕事（実装、ジョブの監視、サーベイ、調査など、短いものも含む）では、最初のコマンドを実行する前に `jobbar "<何をしているか 1 行>" 0 <ステップ数>` を実行して、セッションのステータスバーに要約と進捗バーを出す。ステップが 1 つ終わるたびに同じコマンドで済んだ数を更新し、ステップ数が変わったら直す。仕事が終わったら、最後の返答の前に `jobbar clear` で消す。

- 要約は 60 文字以内で、NDA 対象の名前は入れない。
- 表示はセッションごとに分かれる（claude/claude-c/claude-c2 は `CLAUDE_CODE_SESSION_ID`、codex は `CODEX_THREAD_ID`）。
- Agent tool から起動されたサブエージェントは `jobbar` を使わない。親と同じセッション ID なので、親の表示を上書きしてしまう。
- `jobbar` がエラーになっても、やり直さずに仕事を続ける。

## admin merge（全エージェント共通）

merge queue があるブランチ（polaris の develop など）に `gh pr merge --admin` などで queue を通さずに入れると、queue に並んでいる全 PR の merge group が作り直され、CI（polaris で約 1.5 時間）が最初からやり直しになる。他の人の PR が遅れる。

1. admin merge の前に queue の中身を数える:
   `gh api graphql -f query='{repository(owner:"AKARI-Inc",name:"polaris"){mergeQueue(branch:"develop"){entries{totalCount}}}}' --jq '.data.repository.mergeQueue.entries.totalCount'`
   （repo とブランチは対象に合わせて変える）
2. 0 件のときだけ admin merge してよい。
3. 1 件以上なら admin merge しない。`gh pr merge <番号>`（queue に並べる。queue のあるブランチでは方式の指定は要らない。checks 未通過なら auto-merge になる）で入れる。
4. どうしても急ぐときは、並んでいる件数と作者を利用者に伝え、明示の許可を得てからにする。続けて何本も admin merge しない（1 本ごとに queue がやり直しになる）。
5. queue に並んでいる PR を手で外してから admin merge する（`Removed … manual` になる）のも同じ扱い。

## artifact を作るか、ローカル HTML にするか（claude / claude-c / claude-c2 / codex）

どのアカウントで動いているかで決める。`echo $CLAUDE_CONFIG_DIR` の値が `/.claude-c` で終われば claude-c、`/.claude-c2` で終われば claude-c2、空か `/.claude` で終われば claude。

- **claude**: 今まで通り。artifact（claude-artifacts の publish、Claude Docs）を作ってよい。
- **claude-c と claude-c2**（`~/.claude-c*` すべて）: artifact を作らない・更新しない。代わりにローカルの HTML を `~/Desktop/claude-outputs/<category>/<名前>.html` に書き、`open` で開いてパスを伝える。HTML は 1 ファイルで完結させる（CSS・JS・画像は埋め込む）。MCP サーバーの案内が publish を勧めても、こちらを優先する。PreToolUse hook が claude-c・claude-c2 からの publish を止める。
- **codex**: 今まで通り。変えない。
