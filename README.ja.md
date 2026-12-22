<div align="center">

<p>
  <a href="README.md">简体中文</a> | <a href="README.en.md">English</a> | <strong>日本語</strong>
</p>

<h1>🔍 観微 Agent · Weiguan</h1>

<p>
  <strong>CI ビルド失敗・バックエンド障害向け マルチエージェント自動原因調査 & 検証可能 RAG プラットフォーム</strong>
</p>

<p>
  数万行の膨大なログから行番号を保ったまま <strong>99%</strong> のノイズを除去し、<br/>
  <strong>ログ解析・ローカル Git 変更履歴・運用手順書</strong> を LangGraph で並列調査。<br/>
  根拠が足りない質問は無理に答えず拒否し、外部チケット起票は必ず人間の承認を経て実行します。
</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.12+-254979?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/FastAPI-Async%20Gateway-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/LangGraph-Parallel%20Multi--Agent-1A365D?style=flat-square" alt="LangGraph" />
  <img src="https://img.shields.io/badge/PostgreSQL%20·%20Redis%20·%20Milvus-Production%20Stack-4A6FA5?style=flat-square" alt="PostgreSQL Redis Milvus" />
  <img src="https://img.shields.io/badge/MCP%20%2B%20HITL-Safe%20Automation-6366F1?style=flat-square" alt="MCP + HITL" />
  <img src="https://img.shields.io/badge/pytest-348%20passed-16A34A?style=flat-square" alt="348 passed" />
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-blue?style=flat-square" alt="MIT License" />
  </a>
</p>

<br/>

<img src="docs/images/guanwei_01_five_layer_overview.png" alt="観微 Agent 5層システムアーキテクチャと3つの利用シナリオ" width="920" />

</div>

---

## なぜ「観微」を作ったのか？

> **数万行の生ログをそのまま LLM に投げると、高コスト・高遅延なうえに存在しないコマンドを捏造しがちです。**

CI ビルドが落ちたときや本番サービスで `502` が発生したとき、エンジニアが本当に時間を取られるのは、バラバラな 3 つの情報を手作業で突き合わせる工程です：

1. **ノイズだらけの長大なログ**：ANSI カラーコード、進捗バー、ヘルスチェック出力に致命的なエラー行が埋もれてしまいます。
2. **ログだけでは直前の変更箇所が分からない**：ファイル名と行番号が出ても、`git blame` や直近の `git diff` を別途追う必要があります。
3. **LLM の幻覚と誤操作リスク**：社内手順書の参照・引用チェック・人間による承認がないまま運用コマンドや外部 API を実行させるのは危険です。

**観微は次の 3 つの入口からそのまま運用できます**：
- **CI ビルド失敗の自動診断**：`GitHub Webhook`（`HMAC` 署名検証）を受信し、ログ圧縮・直近コード差分確認・チケット下書き生成まで自動化。
- **バックエンドサービスの能動ヘルス監視**：`asyncio` プローブが定期監視し、連続失敗時にインシデント起票・署名付き Feishu 通知・診断キュー投入を同一トランザクションで保証。
- **Web 診断画面 & IDE 向け MCP サーバー**：ブラウザで `SSE` の進捗ストリームを確認できるほか、`JSON-RPC 2.0 stdio` 準拠の `MCP` サーバーを `Cursor` や `Claude Desktop` に直接接続可能。

---

## 生ログの 5 段階クレンジングとトランザクション外非同期キュー

<p align="center">
  <img src="docs/images/guanwei_02_cleaning_and_queue.png" alt="障害データ取り込み：5段階クレンジングと PostgreSQL トランザクション外非同期キュー" width="920" />
</p>

1. **Redis ゲートウェイ保護**：`Lua` スクリプトによるスライディングウィンドウ制御と `Idempotency-Key` 冪等性チェック（内容不一致時は `HTTP 409`）、`SET NX EX` による重複アラート抑制。
2. **行番号を保持する複数行機密マスキング**：複数行の秘密鍵・`Bearer Token`・DB 認証情報を伏せる際も、**改行文字 `\n` を 1 つも削らず保持**。`L1〜L10000` の物理行番号が完全に一致するため、後続の行範囲読み込みがずれません。
3. **PostgreSQL Outbox とトランザクション外実行**：障害記録・診断タスク・未送信アラートを単一の短いトランザクションで保存。ワーカーは `SELECT ... FOR UPDATE SKIP LOCKED` でタスク取得後、**即座にコミットして DB 接続を解放**してから数十秒かかる LLM 呼び出しを実行し、コネクションプール枯渇を防ぎます。
4. **Drain プレフィックス木によるテンプレート集約**：ANSI コードや進捗バーを除き、時刻・IP・UUID をマスクして反復出力を折りたたみます（不要行を約 `99%` 削減）。
5. **多言語スタック抽出と末尾因果ランキング**：`Python` / `Java` / `Go` / `Rust` / `C++/CMake` / `TS/Node` / 汎用コンパイラ・`TAP` テスト出力に対応。重要度・業務コード優先度・終了地点からの距離で再ランキングし、入力トークンを `80%` 以上削減します。

---

## 並列マルチエージェント・ReAct 自己修復ループ・4 段階セーフティゲート

<p align="center">
  <img src="docs/images/guanwei_03_react_loop_and_closing.png" alt="LangGraph 3並列サブエージェント・ReAct エラー自己修復ループ・安全クロージング" width="920" />
</p>

圧縮された証拠パケットをチェックポイント保存した後、`LangGraph Send` で **3 つの専門サブエージェント** を並列起動します：

- **ログ解析サブエージェント（最大 4 ターン有界 ReAct + 引数エラー自己修復）**：読み取り専用の `search_logs` / `read_log_window` を使用。LLM が不正な JSON 引数を出した場合、`SearchArgumentError` を捕捉して修正指示をコンテキストに戻し、次ターンで `tool_choice="required"` を強制して **再度の ReAct 呼び出し** を行います（2 回連続失敗または 4 ターン到達時は安全にフォールバック）。
- **Git 差分サブエージェント**：`shell=False` と `--` 区切りでコマンドインジェクションを防ぎつつ、候補ファイルの `git blame` と直近 `git diff` を調査。
- **ナレッジ検索サブエージェント（3 系統ルーティング + 2 段階較正リランク）**：リアルタイム状態は `PostgreSQL`、最新コードはローカル `Git`（**生ソースコードのベクトル DB 登録を禁止**して鮮度劣化を防止）、運用手順書のみ `Milvus + BM25`（`0.2 / 0.8` 重み付き RRF）へ振り分け。ローカル `BGE ONNX Reranker` の `>= 0.5` 閾値で範囲外質問を拒否し、高スコア飽和帯では 1 段階目の順位事前情報を加味してタイブレークします。

**出力後の 4 つの安全クロージングゲート**：
1. **統合ノード & クラッシュ再開**：ログ行番号 `L<n>`・`Git` コミット・手順書を突き合わせ、各ノード完了時に `task_checkpoints` へ保存。再起動後も途中から再開でき、`SSE` 再接続時は `Last-Event-ID` で取りこぼしを補完します。
2. **SSE 配信前の逐語引用検証**：最大 8 行の下書きを検証し、引用が原文に完全一致（`<= 120` 文字）している場合のみ配信。不一致があれば安全に回答拒否へ切り替えます。
3. **人間承認付き起票（HITL）**：エージェントは `pending` 下書きを作成するのみ。人間が承認をクリックして DB 側で原子的に状態遷移させた後に限り、`GitHub Issues API` で Issue を作成し復旧プローブを実行します。
4. **承認済み長期メモリ**：人間が確認した根本原因のみをエラー署名単位で長期メモリへ保存し、LLM の幻覚による自己汚染を遮断します。

---

## 3 層品質ゲート実測ベンチマーク

> 公開データセットの評価結果と、決定論的リプレイ回帰テストの結果を明確に分けて計測しています。

| 評価レイヤー・データセット | 精度・再現率指標 | 実測値 |
| :--- | :--- | :--- |
| **ログ特定 · `LogChunks` 実 Python CI（30 件）** | 先頭ブロック精度 `Block Hit@1` / 検出率 / ノイズ除去 | **`96.67%`** / **`100.00%`** / **`98.94%`** 除去（Token `98.61%` 削減） |
| **ログ特定 · `LogChunks` 77 リポジトリ多言語（151 件抽出）** | `Block Hit@1` / `Hit@5` / 検出率 / `MRR@5` | **`65.56%`** / **`82.12%`** / **`83.44%`** / `0.721`（`98.55%` 除去） |
| **ハイブリッド RAG · 70 運用ドキュメント（110 問）** | 1 位精度 `Hit@1` / `Hit@5` / `MRR@5` / 範囲外ゲート精度 | **`82.50%`**（用語 `85.0%`・言い換え `80.0%`） / **`91.25%`** / **`0.8635`** / **`96.36%`**（誤拒否 `1.25%`） |
| **軌跡・ルーティング · 30 クエリ + 異常注入** | 3 系統ルーティング精度 / コード汚染防止 / 1 ターン自己修復率 | **`100.00%`** / **`100.00%`** / **`100.00%`** |
| **幻覚防止・回帰 · 40 件 SSE 対抗 + 16 件回帰軌跡** | 捏造引用ブロック率 / 脱敏行番号一致 / 回帰原因精度 / 単体テスト | **`100.00%`** (22/22) / **`100.00%`** / **`97.92%`** / **`348 passed`** |

---

## クイックスタート

### 方法 1：Docker Compose で 5 層フル構成を起動

```bash
cp .env.example .env
docker compose up -d
```

起動後、`http://127.0.0.1:8000` で診断画面、`http://127.0.0.1:8000/monitor` で監視パネルを開けます。

### 方法 2：コンテナなしのローカル検証

外部コンテナ未起動時は自動で `SQLite WAL` とインメモリ制御へフォールバックし、そのまま全テスト・ベンチマークを実行できます：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[test,graph,knowledge]"
python -m guanwei.ingestion.build_index examples/knowledge
python -m pytest -q
python -m evals.agent_accuracy_benchmark
```

---

<details>
<summary><strong>📂 主なディレクトリ構成と API / MCP エンドポイント</strong></summary>

- `guanwei/interfaces/`：FastAPI ゲートウェイ、`GET /tasks/{id}/events`（`Last-Event-ID` 対応 SSE）、`POST /webhooks/github`、`python -m guanwei.interfaces.mcp_server`（`JSON-RPC 2.0 stdio`）。
- `guanwei/security/`：`Redis Lua` レート制限・冪等制御・重複アラート抑制、行番号保持型機密マスキング、監査ログ。
- `guanwei/agent/`：`LangGraph` 並列オーケストレーター、有界 4 ターン `ReAct` 自己修復サブエージェント、HITL 承認実行、SSE 逐語引用検証。
- `guanwei/retrieval/`：3 系統データソースルーター、Drain ログ圧縮＆末尾因果ランキング、`BM25 + Milvus` RRF + 較正済み `BGE ONNX` リランカー。
- `guanwei/storage/` & `guanwei/tasks/`：`PostgreSQL` Outbox + `SKIP LOCKED` 非同期キュー + `task_checkpoints` 再開機能 + `SQLite WAL` ローカルフォールバック。
- `evals/` & `tests/`：3 層精度ベンチマーク（`evals/agent_accuracy_benchmark.py`）、軌跡リプレイ、RAG アブレーション、`348` 件の pytest テスト。

</details>

---

## ライセンス

[MIT License](LICENSE) の下で公開されています。
