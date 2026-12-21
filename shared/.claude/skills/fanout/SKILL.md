---
name: fanout
description: ラボ機（offload キュー）に 15 分以上のジョブを投げるときは毎回、人に言われなくても使う（12/21 利用者指示・hook が強制: `# spread` も `# nosplit: <理由>` も無いジョブは止められる）。大きなJobを複数のshardに分割し、`# spread`付きでoffloadキューへ投げて複数ラボ機で並列・最速実行する。各shardは空きデバイスへ分散する（build優先ではなくspread）。「大きいジョブを分割して並列で回して」「fanoutして」「細かく割って最速で」と言われたときと、hook に「not split」で止められたときにも使う。割れないジョブ（学習1本・build・逐次パイプライン・1台にしかないデータ）だけ `# nosplit: <理由>` を付けて1本で投げる。
argument-hint: [大きなjobのコマンド or 説明] [--n N] [--subagents]
---

# /fanout — 大Jobをshard分割して spread 並列実行

**強制（12/21 利用者指示）**: ラボ機に投げる `# need: time=` 15 分以上のジョブは、`# spread` 付き shard に割るか `# nosplit: <理由>` を書くかしないと offload hook（`hook.py` の `split_problem`）が止める。人に聞かずに自動で割る。AMath のジョブは対象外（GPU 1 枚ルールが優先）。

目的: 1本の大きな計算（sweep・多seed・多config・データ分割・多シーン等）を独立な N shard に割り、`# spread`（fast split mode）で複数ラボ機へ散らして最速で回す。

**前提**: offload が動いていること。dispatch の `# spread`・storage の `autoclean` は実装済み（offload/SKILL.md 参照）。このskillは「どう割るか」を決めて正しいコマンドを投げるだけ。

## 1. 分割方法を決める（最重要・ここだけは推論）

任意コマンドは機械的に割れない。**各 shard が単独で完結する独立コマンド**になる分割軸を、ユーザー指定 or 推論で決める。人には聞かずに決める（自動で回すのが利用者の指示）。典型:
- seed/試行: `--seed 0..K` を N 個に分配
- config/scene/データ: ファイル群を N 分配、または `--shard i/N` が既にあるなら使う
- 範囲: `--start/--end`・`--episodes` を N 分割

割れない（相互依存・学習1本・build・逐次処理・1台にしかないデータ）なら fanout せず、コマンドに `# nosplit: <理由>` を書いて1本で投げる（`# spread` 無し・build優先）。

**shard の大きさ**: 各 shard が DX 機（dx014〜dx024: 10〜16 コア・RAM 約 15 GB・GPU 8 GB）に入るよう割る。上限は `cores <= 6`・`mem <= 8G`・`vram <= 7G`（10 コアの DX でも入る大きさ。hook `SHARD_MAX` が強制）。超える `# spread` shard は hook が止める。1 単位がどうしても大きいときだけ `# bigshard: <理由>`。大きい 1 本は DX に入らず strong/euler の空きを待つだけになる。

**順番**: 割るのはキューに入れる前（このスキル）。hook は `# spread`/`# nosplit:` の無いジョブと大きすぎる shard をキューに入る前に止める（直接実行・Mac からの reroute・`fuq.py office` すべて）。

## 2. デバイスを選ぶ

```
python3 ~/.claude/skills/offload/pick.py --rank --cores <c> [--mem <m>] [--gpu --vram <v>]
```
出てきた順（resource-fit, pick.py 準拠）が `# hosts:` の並び。`N = min(shard数, --n 指定, デバイス数 + 少数)`。
- shard数 ≫ デバイス数は可（余りはキューで順次 spread される）。**build-time gate 実装済(12/18)**: `# spread` ジョブは、build-ready でないデバイス(このsessionが未起動 かつ ssh先でない)への spill を、推定 build 時間 > job 時間(`# need: time=`)なら自動で弾く。推定 = `build_cost_core_hours`(設定・既定8 core-h) ÷ デバイスの実cores。短い shard は build-ready機に留まり(直列化)、長い build を無駄にしない。**Polaris の build が重くなったら `build_cost_core_hours` を上げる**(校正ノブ)。短すぎる shard を大量に出すと ready機で直列化するだけなので、目安: shard数 ≒ build済みデバイス数 + 1〜2。

## 3. 各 shard コマンドを組む

各 shard = 1本のコマンド。必須の付帯（offload 規約）:
- `# need: cores=<N> mem=<G>G time=<t>` （GPU なら `gpu=1 vram=<G>G`。time は **build 時間込み**）
- `# hosts: <ranked devices をカンマ区切り>` （先頭=最優先。build/data 揃い機を前、未build機を後ろ）
- `# spread` （これが fast split mode。これが無いと build優先で1台に積む＝fanout にならない）
- 未build機も `# hosts:` に入れるなら、コマンド頭で「無ければ clone・`uv sync`・build、有れば no-op」を入れる（offload 規約）。`# need: time` にその分を足す。

例（seed 分割・4 shard・ranked= strong-1,euler,galois,dx004）:
```
ssh strong-1 'cd ~/polaris && <setup-if-missing> && python train.py --seeds 0-24'   # need: cores=8 mem=16G gpu=1 vram=20G time=3h
# hosts: strong-1,euler,galois,dx004 # spread
```
残り3 shard は `--seeds 25-49 / 50-74 / 75-99` で同型（同じ `# hosts:` 行 + `# spread`）。全 shard が同じ ranked 先頭を ssh 先にしてよい（先頭が埋まり次第、後続はキュー化され `# spread` で次デバイスへ散る）。

## 4. 投入する

- **既定（token 節約・推奨）**: 本エージェントが各 shard コマンドを順に実行する。hook が heavy と判定し、ssh 先が busy ならキュー化（job #N を返す）→ `# spread` で分散。free なら即実行。全 shard 投げたら job id を控える。
- **`--subagents` 指定時のみ**: shard ごとに 1 subagent（Agent tool）を立て、**最小プロンプト**（「このコマンドを1回実行し、返ってきた job #N だけ報告。`fuq.py wait <N>` で終了を待ち、exit とログ末尾を報告」）で投げる。個別監視・個別リトライが要るときだけ。subagent は token を食うので既定にしない。

shard コマンドは Bash tool でそのまま実行してよい（hook が処理する）。コマンド内に `# spread` 等のコメントを**消さずに**そのまま渡す。

## 5. 監視・集約

```
python3 ~/.claude/skills/offload/fuq.py ls            # 全 job の状態
python3 ~/.claude/skills/offload/fuq.py status <N>    # 1 job
python3 ~/.claude/skills/offload/fuq.py wait <N> [secs]  # 終了まで待つ（exit code で抜ける）
```
ログ: `~/.cache/offload/queue/<N>.log`。全 shard の done/failed を集計して1つに報告。失敗 shard はコマンドを示して再投入可。

## 6. 後片付け（自動）

spread 先に残る `.venv` 等は offload の `autoclean`（idle `disk_autoclean_idle_days` 日・既定 `venv` のみ）が後で回収する。手動不要。巨大な出力データはジョブ側で home（strong-1 等）へ集約するか、relocate が cold 判定で退避する。

## 注意

- `# spread` を付けないと build優先（1台集中）に戻る。fanout の肝は `# spread`。
- build 時間 > job 時間のデバイス除外 gate は実装済(dispatch 側で自動)。短い job は build-ready機で直列化する。Polaris build が重くなったら設定 `build_cost_core_hours` を上げる。
- shard は独立必須（相互依存は fanout 不可）。
- NDA: クライアント名・金額・ARN 等は出力に入れない（グローバル規約）。
