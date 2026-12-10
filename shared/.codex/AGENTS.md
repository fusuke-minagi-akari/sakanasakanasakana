# Global instructions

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

仕事が終わった pod は消す。`sleep` で生かしたままにしない。

## 社外からラボ機を使う（全エージェント共通）

akari-office の Wi-Fi の外にいるときは、ラボ機（euler・galois・strong-N・Jetson）に直接 ssh できない。Tailscale などのトンネルは社内規定で禁止なので、使わないし勧めない。

- 社外かどうかは、galois（192.168.103.199）・euler（192.168.102.201）・strong-1（192.168.103.123）の 22 番ポートに 1 秒以内に届くかで判断する。どれにも届かなければ社外。
- GPU を使うコマンドと長いコマンド（`# offload:long`）は、offload hook が自動で `~/.claude/skills/offload/fu-remote.sh` に回す。GitHub の非公開リポジトリ AKARI-Inc/fu-jobs を経由して、ゲートウェイ（galois・strong-1〜4）のどれかの runner が受け取り、空いているラボ機で動かす。galois が止まっていても残りのゲートウェイが受ける。手で投げるときは、リポジトリの中で `fu-remote.sh [--gpu] [--host H] [--detach] -- '<コマンド>'` を実行する。
- 送られるのは git で管理している内容だけ。未コミットと未追跡のファイルは送られるが、`.gitignore` の対象（データや重み）は送られない。出力ファイルはラボ機に残る。ログはジョブが終わったときにまとめて表示される。
- 社外で `ssh euler` や `scp` が失敗しても、繰り返さない。`fu-remote.sh` を使う。
- 特定の機械で何かしたいとき（ログを見る、GPU やディスクを確かめる、ジョブを止める）は、`fu-remote.sh --host <機械> -- '<コマンド>'` で 1 回ずつ実行する。結果は 20〜40 秒後にまとめて返る。対話シェル、vim、`tmux attach`、GUI は社外では使えない。
- 社外にいる間に、特定のラボ機そのものでやる必要がある作業（そのラボ機の設定の更新、dotfiles の pull など）は、`python3 ~/.claude/skills/offload/fuq.py office <機械> "<理由>" "<コマンド>"` で予約する。社内ネットワークに戻ると自動で実行され、結果はジョブキュー画面（http://127.0.0.1:8765/#officebox）の「Waiting for the office network」に出る。
- AMath は codespace 経由で投げるので、社外でもそのまま使える。
- 仕組みと既知の制限は offload スキルの SKILL.md にある。

## AMath の GPU を同僚に譲る（全エージェント共通）

「AMath の H200 を N 枚 X さんに空けて」「自分のキューを下げて」と頼まれたとき、あとで「戻して」「requeue して」と言われたときは、`cat ~/.codex/skills/amath-yield/SKILL.md` を読んで、その手順どおりに進める。hook が「AMath HOLD」と言って止めたら、ユーザーが同僚に GPU を譲っている最中なので、AMath への投入や再投入はしない。消えた自分の job も作り直さない。

## 長い仕事の進み具合を表示する（全エージェント共通）

3 ステップ以上ある仕事（実装、ジョブの監視、サーベイ、調査など、短いものも含む）では、最初のコマンドを実行する前に `jobbar "<何をしているか 1 行>" 0 <ステップ数>` を実行して、セッションのステータスバーに要約と進捗バーを出す。ステップが 1 つ終わるたびに同じコマンドで済んだ数を更新し、ステップ数が変わったら直す。仕事が終わったら、最後の返答の前に `jobbar clear` で消す。

- 要約は 60 文字以内で、NDA 対象の名前は入れない。
- 表示はセッションごとに分かれる（claude/claude-c は `CLAUDE_CODE_SESSION_ID`、codex は `CODEX_THREAD_ID`）。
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

## artifact とローカル HTML（claude / claude-c / codex）

- codex: 成果物の出し方は今まで通り。変えない。
- claude（`~/.claude`）は artifact を作ってよい。claude-c（`~/.claude-c`）は artifact を作らず、`~/Desktop/claude-outputs/<category>/` にローカル HTML を書く。codex が claude / claude-c の session を引き継いだときも、codex 自身はこの区別に従わず、今まで通りに出す。
