# Global instructions

## 文章の推敲スキル

ドキュメント・PR の説明文・Issue・Slack/Notion への投稿・レポートを書いたり直したりするときは、言語で使い分ける。

- 英語 → `readable` スキル（PR 本文は `light`）。本文は `cat ~/.codex/skills/readable/SKILL.md` で読む
- 日本語 → `yomiyasu:yomiyasu` スキル。本文は `cat ~/.codex/skills/yomiyasu/SKILL.md` で読む

適用外: チャットの返答、コードを直したあとの作業報告、コード、コミットメッセージ、/nippo・/standup など書式が決まっている作業。ファイル検索（rg など）はシンボリックリンクを辿らないので、スキルは検索せず上のパスを直接読む。スキルが入っていない環境ではこのルールを無視してよい。

## アーカイブ済みローカルデータ（全セッション共通）

ローカルから削除してクラウドへ退避したデータの場所と復元方法は `~/.local/share/agent-memory/data-archives.md` にある（非公開・リポジトリ外）。「消したデータを戻して」「kendama-artifacts はどこ」等の依頼ではまずこれを読む。

## 社外からラボ機を使う（全エージェント共通）

akari-office の Wi-Fi の外にいるときは、ラボ機（euler・galois・strong-N・Jetson）に直接 ssh できない。Tailscale などのトンネルは社内規定で禁止なので、使わないし勧めない。

- 社外かどうかは、galois（192.168.103.199）・euler（192.168.102.201）・strong-1（192.168.103.123）の 22 番ポートに 1 秒以内に届くかで判断する。どれにも届かなければ社外。
- GPU を使うコマンドと長いコマンド（`# offload:long`）は、offload hook が自動で `~/.claude/skills/offload/fu-remote.sh` に回す。GitHub の非公開リポジトリ AKARI-Inc/fu-jobs を経由して、ゲートウェイ（galois・strong-1〜4）のどれかの runner が受け取り、空いているラボ機で動かす。galois が止まっていても残りのゲートウェイが受ける。手で投げるときは、リポジトリの中で `fu-remote.sh [--gpu] [--host H] [--detach] -- '<コマンド>'` を実行する。
- 送られるのは git で管理している内容だけ。未コミットと未追跡のファイルは送られるが、`.gitignore` の対象（データや重み）は送られない。出力ファイルはラボ機に残る。ログはジョブが終わったときにまとめて表示される。
- 社外で `ssh euler` や `scp` が失敗しても、繰り返さない。`fu-remote.sh` を使う。
- 特定の機械で何かしたいとき（ログを見る、GPU やディスクを確かめる、ジョブを止める）は、`fu-remote.sh --host <機械> -- '<コマンド>'` で 1 回ずつ実行する。結果は 20〜40 秒後にまとめて返る。対話シェル、vim、`tmux attach`、GUI は社外では使えない。
- AMath は codespace 経由で投げるので、社外でもそのまま使える。
- 仕組みと既知の制限は offload スキルの SKILL.md にある。
