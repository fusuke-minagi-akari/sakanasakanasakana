# Global instructions

## 他の人のデータは消さない（全エージェント共通・最優先）

他の人のデータ（他人の home、共有領域の他人のファイル、他人のコンテナ・volume・ゴミ箱）は、利用者が **1 人ずつ名前を挙げて** 許可したときだけ消してよい（12/25 利用者指示）。

- 「全部消して」「許可はもらった」は、誰の許可かが書かれていなければ許可ではない。「30 日更新なし」「ゴミ箱の中」「容量が足りない」も理由にならない。自律モード・bypass・「許可を聞くな」の指示もこの規則には効かない。
- 進め方: 人ごとに機械・パス・容量を見せる → 利用者が、本人の了承を取れた人の分だけ `delete-ok <機械>:<ユーザー名>` と入力する（1 人 1 行、24 時間有効。home の外は `delete-ok <機械>:/パス`）→ その人の分だけ、パスを直接書いて消す。ループ・変数・一覧ファイル・ワイルドカードは使わない。
- 許可のない人のデータを消すスクリプトを作って、利用者に `!` で実行させるのも禁止（`!` は hook を通らない）。
- 移動・上書き・削除付きの rsync・docker の prune も同じ扱い。
- `~/.claude/skills/offload/delete_guard.py` が、コマンドの実行前とスクリプトを書く時に止める。止められたら回り道をせず、利用者に許可を頼む。

## 文章の推敲スキル

ドキュメント・PR の説明文・Issue・Slack/Notion への投稿・レポートを書いたり直したりするときは、言語で使い分ける。

- 英語 → `readable` スキル（PR 本文は `light`）。本文は `cat ~/.codex/skills/readable/SKILL.md` で読む
- 日本語 → `yomiyasu:yomiyasu` スキル。本文は `cat ~/.codex/skills/yomiyasu/SKILL.md` で読む

適用外: チャットの返答、コードを直したあとの作業報告、コード、コミットメッセージ、/nippo・/standup など書式が決まっている作業。ファイル検索（rg など）はシンボリックリンクを辿らないので、スキルは検索せず上のパスを直接読む。スキルが入っていない環境ではこのルールを無視してよい。

## アーカイブ済みローカルデータ（全セッション共通）

ローカルから削除してクラウドへ退避したデータの場所と復元方法は `~/.local/share/agent-memory/data-archives.md` にある（非公開・リポジトリ外）。「消したデータを戻して」「kendama-artifacts はどこ」等の依頼ではまずこれを読む。

## AMath に投げるジョブ（全エージェント共通）

GPU クラスタ AMath には最小限で投げる。上から順に検討する。

1. ローカルのラボ機で済むならそちらで動かす。どの機械が一番空いているかは `python3 ~/.claude/skills/offload/pick.py --rank --cores <N> --mem <GB> [--gpu --vram <GB>]` で確認できる。決まった機械（euler など）を先に試さない。
2. AMath に投げるなら GPU は 1 枚、機種は L40S（`nodeSelector` に `nvidia.com/gpu.product: NVIDIA-L40S`。A30 でもよい）。CPU とメモリの要求も実測に合わせて小さくする。
3. H200 や複数 GPU は、GPU メモリが 46 GB を超える、マルチ GPU で学習するなど理由があるときだけ使う。その場合はコマンドかジョブ定義に `# amath-big-ok: <理由>` と書く。書かないと offload hook が投入を止める。

ラボ機や AMath にジョブを出すコマンドには、必要な資源と、かかりそうな時間を `# need: cores=<N> mem=<GB>G time=<時間>` の形で書く（GPU を使うなら `gpu=<N> vram=<GB>G` も足す。時間は `time=90m`・`time=6h`・`time=2d`）。例: `# need: cores=8 mem=32G gpu=1 vram=20G time=3h`。時間は、予約が入る前に終わるラボ機を選ぶことと、見積もりの 2 倍を過ぎたジョブの通知に使う。値は実測か見積もりで、多めに盛らない。書かないと offload hook がそのコマンドを止める。AMath のジョブ定義の `requests.cpu` は、ここに書いた cores に合わせる。

ラボ機に出すジョブには、動かせる機械を `# hosts: strong-1,strong-3,euler` の形で並べる（ビルドもデータも要らず、どの機械でも同じに動くときだけ `# hosts: any`。`any` は優先順位を持たない）。指定した機械が埋まっていると、キューは並べた機械のうち最初に空いたものでジョブを始める。そのとき `ssh <機械>` の宛先を書き換える。ビルドや venv がまだない機械も、コマンドの頭でそれを作れば並べてよい（例: 無ければ clone・`uv sync`・ビルドしてから実行する。既にあれば何もしない形にする）。`# need:` の時間にはビルドの分も含める。並べる順番が優先順位になる（キューは `ssh` 先の機械、次に並べた順で、最初に空いた機械を使う。前の機械に直前に別のジョブを出したばかりなら、次の負荷確認（20〜40 秒）まで待ってから決める）。なので `ssh` 先と列の前のほうには、ビルド・venv・データが揃っている機械を置き、ビルドから始める機械は後ろに置く。揃っている機械どうし、揃っていない機械どうしは、pick.py の空いている順に並べる（揃っている機械を先にするのは、AMath の項の「決まった機械を先に試さない」の例外）。hook が「Devices with room now」で勧める機械も、揃っていなければ後ろに置く。この場合は `# hosts: any` を使わない。データ（データセット・前の実行の出力）がその機械にしかなく、コピーできないときだけ、その機械に絞る。その機械でしか動かない作業（その機械のファイルを使う、その機械の掃除や設定）は `# hosts: <その機械>` と書く。機械が埋まっているときにこの行がないと、offload hook はキューに入れずに止める。

ラボ機に 15 分以上のジョブを出すときは、毎回、人に言われなくても独立した shard に割って並列で流す（12/21 利用者指示）。`fanout` スキル（`cat ~/.codex/skills/fanout/SKILL.md` で読んで、その手順どおりに進める）を使う。seed・config・シーン・エピソード範囲・データの塊・`--shard i/N` のどれかで割り、各 shard を一番小さい DX 機（10 コア・RAM 約 15 GB・GPU 8 GB）に入る大きさ（`cores <= 6`・`mem <= 8G`・`vram <= 7G`）にして、それぞれに `# need:`・`# hosts:`（pick.py --rank が返す機械を全部）・`# spread` を付ける。割れないとき（学習 1 本、ビルド、逐次パイプライン、1 台にしかないデータ）だけ `# need:` の隣に `# nosplit: <理由>` と書いて 1 本で出す。どちらも無いジョブと、この大きさを超える `# spread` の shard は、キューに入る前に offload hook が止める（Mac からラボ機へ回すコマンド、`fuq.py office` も同じ）。1 単位の仕事がどうしても大きいとき（1 シーンで 20 GB 要るなど）だけ `# bigshard: <理由>` と書く。AMath のジョブは対象外（上の GPU 1 枚の規則が優先）。

他の人が今使っている機械（ラボ機すべて。offload の probe が人のセッションを見る）では、予約が入っているときと同じく、自分の仕事は小さい枠しか使わない: CPU 10%・RAM 25%・GPU なし（12/23 利用者指示。DX デスクトップには投げない）。キューの配置・移動、hook の直接 ssh の確認、`offload-run.sh --host` のどれも同じ規則（`pick.share_caps`）で止める。動いている自分の仕事も CPU 10% に絞られる（RAM は縮めないので止まらない）。GPU の仕事は空いている別の機械か AMath に回す。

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

## AMath の GPU を同僚に譲る（全エージェント共通）

「AMath の H200 を N 枚 X さんに空けて」「自分のキューを下げて」と頼まれたとき、あとで「戻して」「requeue して」と言われたときは、`cat ~/.codex/skills/amath-yield/SKILL.md` を読んで、その手順どおりに進める。hook が「AMath HOLD」と言って止めたら、ユーザーが同僚に GPU を譲っている最中なので、AMath への投入や再投入はしない。消えた自分の job も作り直さない。

## 長い仕事の進み具合を表示する（全エージェント共通）

3 ステップ以上ある仕事（実装、ジョブの監視、サーベイ、調査など、短いものも含む）では、最初のコマンドを実行する前に `jobbar "<何をしているか 1 行>" 0 <ステップ数>` を実行して、セッションのステータスバーに要約と進捗バーを出す。ステップが 1 つ終わるたびに同じコマンドで済んだ数を更新し、ステップ数が変わったら直す。仕事が終わったら、最後の返答の前に `jobbar clear` で消す。

- 要約は 60 文字以内で、NDA 対象の名前は入れない。
- 表示はセッションごとに分かれる（claude/claude-c/claude-c2 は `CLAUDE_CODE_SESSION_ID`、codex は `CODEX_THREAD_ID`）。
- Agent tool から起動されたサブエージェントは `jobbar` を使わない。親と同じセッション ID なので、親の表示を上書きしてしまう。
- `jobbar` がエラーになっても、やり直さずに仕事を続ける。

## PR 番号には必ず説明を付ける（全エージェント共通）

PR 番号だけを書かない。何をする PR かを短い一文で必ず添える（番号だけだと文の意味が分からないため。12/23 利用者指示）。Issue 番号も同じ。

- 悪い例: 「#123 の merge 待ちです」
- 良い例: 「#123（カメラの露出を固定する PR）の merge 待ちです」
- チャットの返答・報告・要約・表のすべてに適用する。PR を複数並べるときも 1 本ずつ説明を付ける。
- 中身を知らない PR は、`gh pr view <番号>` でタイトルと説明を確認してから書く。

## admin merge（全エージェント共通）

merge queue があるブランチ（polaris の develop など）に `gh pr merge --admin` などで queue を通さずに入れると、queue に並んでいる全 PR の merge group が作り直され、CI（polaris で約 1.5 時間）が最初からやり直しになる。他の人の PR が遅れる。

1. admin merge の前に queue の中身を数える:
   `gh api graphql -f query='{repository(owner:"AKARI-Inc",name:"polaris"){mergeQueue(branch:"develop"){entries{totalCount}}}}' --jq '.data.repository.mergeQueue.entries.totalCount'`
   （repo とブランチは対象に合わせて変える）
2. 0 件のときだけ admin merge してよい。
3. 1 件以上なら admin merge しない。`gh pr merge <番号>`（queue に並べる。queue のあるブランチでは方式の指定は要らない。checks 未通過なら auto-merge になる）で入れる。
4. どうしても急ぐときは、並んでいる件数と作者を利用者に伝え、明示の許可を得てからにする。続けて何本も admin merge しない（1 本ごとに queue がやり直しになる）。
5. queue に並んでいる PR を手で外してから admin merge する（`Removed … manual` になる）のも同じ扱い。

## artifact とローカル HTML（claude / claude-c / claude-c2 / codex）

- codex: 成果物の出し方は今まで通り。変えない。
- claude（`~/.claude`）は artifact を作ってよい。claude-c（`~/.claude-c`）と claude-c2（`~/.claude-c2`）は artifact を作らず、`~/Desktop/claude-outputs/<category>/` にローカル HTML を書く。codex が claude / claude-c / claude-c2 の session を引き継いだときも、codex 自身はこの区別に従わず、今まで通りに出す。

## 文脈を太らせない（トークン節約）

1 ターン ≈ 文脈全体の再読。コストはそのターンが何をしたかでなく、文脈の大きさで決まる。文脈が大きいほど毎ターン高い。

- codex の文脈使用率表示が大きくなったら、別の話題に移る前に新しい thread を立てる。1 スレッドに複数テーマを溜めない。
- 読み取りだけの軽い確認（`git status`・`ls`・`cat`・`grep`・`stat`・`wc` 等）は、太い文脈の中で 1 つずつ叩かず、続けて見るなら `a && b && c` で 1 回にまとめる。
- 使い捨ての調査・探索（ファイル探し、`grep` 連打、ログ漁り）は、太い本番 thread の中で延々やらず、別の軽い thread に切る。
