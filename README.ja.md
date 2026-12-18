# aspi

低スペック環境（例：Acer Aspire One, Intel Atom CPU, 1GB RAM）で動作する、超軽量なコーディングエージェントです。OpenAI 準拠の外部 LLM API（OpenAI, OpenRouter, Ollama, LM Studio など）に接続でき、**Python 3.8 標準ライブラリのみ**で動作します。`pip install` もビルドも不要、Rust や Node.js ツールチェーンも不要です。

## クイックスタート

```sh
# 1. サンプル設定ファイルを作成して編集
python3 aspi.py --init
vi ~/.config/aspi/config.json   # api_base, api_key, model を設定

# 2. SliTaz 上で root コマンド用に doas を準備
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf

# 3. 起動
python3 aspi.py
```

### セッション例

```
build> read the file main.py and add a todo comment at the top
  -> read_file(path='main.py')
  ok /home/shinji/main.py (24 lines)
  -> edit_file(path='main.py', old_string='...', new_string='...')
  ok edited /home/shinji/main.py (1 replacement)
Done.
```

## 機能

| 機能 | 詳細 |
|---|---|
| OpenAI 準拠 API | `urllib` で `/chat/completions` を直接呼び出し。OpenAI、OpenRouter、Ollama、LM Studio 等で動作。`api_base` と `api_key` を `~/.config/aspi/config.json` に設定。 |
| ツール呼び出し | `read_file`, `write_file`, `edit_file`, `list_dir`, `run_command`, `web_fetch`, `web_search`（DuckDuckGo、API キー不要） |
| Build / Plan モード切替 | `/build` で編集可能、`/plan` で読取専用。書き込み系ツールは Plan モードで非表示、`run_command` は読取専用コマンドのみ許可。 |
| Root 権限は doas で実行 | `root=true` のコマンドは `doas` 経由。まず `doas -n` を試し、パスワードが必要なら `doas` 自身が端末上で入力を求める（`/dev/tty`）。aspi はパスワードを見ない。 |
| Markdown カラー表示 | 回答を見出し・リスト・表・コードブロック・インライン装飾などで色付け。日本語（全角）を考慮した表の自動整列。`/config markdown false` で無効化。 |
| 推論表示 | 推論モデルは `  (thinking...)` またはディム表示。`/config show_reasoning true` で推論本文も表示。 |
| 軽量設計 | 単一ファイル・標準ライブラリのみ。`max_tokens` 既定 4096、ストリーミング、コンテキストトリム、履歴制限でメモリ使用を抑制。 |

## スラッシュコマンド

```
/help              このヘルプを表示
/plan              Plan モード（読取専用）に切替
/build             Build モード（編集可能）に切替
/mode              現在のモードを表示
/tools             このモードで利用可能なツールを表示
/model [name]      モデルを表示または変更（セッションのみ）
/models            エンドポイントが提供するモデル一覧を表示
/config [k v]      設定を表示、またはキーを設定（~/.config/aspi/config.json に保存）
/clear             会話を忘れる
/undo              最後の write_file / edit_file を元に戻す
/doas              doas の診断（パス、setuid、id、doas.conf、doas -n true）
/exit              終了（/quit も可、Ctrl-D も可）
```

行の末尾を `\` にすると次の行へ続けられます。Ctrl-C は現在の回答を中断するだけで、エージェントは終了しません。

## 設定

設定ファイル：`~/.config/aspi/config.json`（`--init` で作成）

```json
{
  "api_base": "https://api.openai.com/v1",
  "api_key": "sk-...",
  "model": "gpt-4o-mini",
  "temperature": 0.2,
  "max_tokens": 4096,
  "stream": true,
  "stream_idle_timeout": 120,
  "show_reasoning": false,
  "markdown": true,
  "max_steps": 24,
  "max_context_chars": 60000,
  "history_limit": 20,
  "tool_output_limit": 6000,
  "tls_verify": true,
  "auto_doas": true,
  "restrict_to_workspace": false,
  "web_search_results": 5,
  "web_fetch_chars": 8000,
  "command_timeout": 120,
  "language": ""
}
```

環境変数で上書き可能：`ASPI_API_KEY`, `ASPI_API_BASE`, `ASPI_MODEL`, `ASPI_TLS_VERIFY`, `ASPI_STREAM`

### OpenRouter の例

```json
{
  "api_base": "https://openrouter.ai/api/v1",
  "api_key": "sk-or-v1-...",
  "model": "openai/gpt-4o-mini"
}
```

## 要件

- Python 3.8+
- 標準ライブラリのみ（外部パッケージ不要）
- SliTaz で root コマンドを使う場合：`doas`（`tazpkg install doas` でインストール）
- HTTPS 接続には `ca-certificates` を推奨（`tazpkg install ca-certificates`）または `"tls_verify": false`

## モード

**Plan モード** (`/plan`)：読取専用の調査モード。ファイルの閲覧や読取専用コマンドの実行で現状を把握し、変更前に使います。`run_command` は許可リスト（`ls`, `cat`, `grep`, `find` 等）のみ、`write_file` / `edit_file` は LLM から非表示になります。

**Build モード** (`/build`)：フル編集モード。ファイルの作成・変更、コマンド実行が可能です。ファイル全体を書き換えるより、`edit_file` で外科的に編集することを推奨します。

## root コマンドと doas

aspi はパスワードを一切扱いません。`root=true` が必要なコマンドの場合：

1. まず `doas -n sh -c "<command>"` を試します（キャッシュ済み／パスワード不要の場合）。
2. 認証が必要な場合は、端末にアタッチされた状態で `doas sh -c "<command>"` を実行し、doas 自身が `doas (user@host) password:` とプロンプトを表示します。そこにユーザーパスワードを直接入力してください。
3. 標準入力が端末でない場合（パイプ入力など）は root コマンドは失敗します。対話端末で `python3 aspi.py` を起動してください。

`/etc/doas.conf` は一度だけ設定します：

```sh
tazpkg install doas
echo 'permit persist :wheel' > /etc/doas.conf
```

自分のアカウントが wheel グループに入っていない場合は `:wheel` を `:users` に変更してください。

## 注意点

- aspi はローカルのエージェントで、マシン上のファイルの読み書きやコマンド実行が可能です。
- Plan モードは誤操作防止のガードレールであり、セキュリティ境界ではありません。
- 秘密情報を含むファイルは、aspi に読ませる意図がある場合のみ配置してください。
- LLM はパスやコマンド出力を誤認することがあります。重要な変更は必ずレビューしてからコミットしてください。

## ライセンス

パブリックドメインとして公開された、無権利・無保証のソフトウェアです。
