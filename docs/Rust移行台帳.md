# Rust 移行台帳

Photo Cleaner を Python（tkinter の窓）から Rust（EXE 1 つ・Tauri の窓）へ移した記録です。
移す前の版はブランチ `before-rust`（132f9d1）に残しています。

## 1. 決まり

- 既存の機能・計算・判定・画面・帳票・保存先・データの形は変えない。元の写真・音声は変えない
- 答えが違ったら Rust を直す。Python の側の誤りと思うときも、いまの動きに合わせ、6 章に書く
- 窓だけ。ブラウザ版は作らず、ポートも開かない
- 起動・通知・状態・停止は [連携契約 v1](連携契約_v1.md)（原本は python-business-tools-launcher）。app_id は `photo-cleaner`

## 2. 機能と置き場所

| 機能 | もとの Python | Rust | 画面 |
|---|---|---|---|
| 起動・終了・二重起動・状態・停止 | main.py、gui/home_window.py | crates/app | — |
| メニュー・設定 | gui/home_window.py | crates/ui/src/home.rs | web/home.js |
| 重複削除・GPS/EXIF 削除 | gui/main_window.py、core/photo_*、duplicate_checker、metadata_cleaner、formats/ | crates/photo、crates/ui/src/clean.rs | web/clean.js |
| 変換・修正 | gui/convert_window.py、core/imaging/ | crates/imaging、crates/ui/src/convert.rs | web/convert.js |
| 印刷・見本 | gui/print_window.py、gui/preview.py、gui/thumbnail.py、core/printing/ | crates/print、crates/imaging/src/enhance.rs、crates/ui/src/print.rs | web/print.js |
| 写真を探す | gui/photo_finder_window.py、core/drives.py、core/photo_finder.py | crates/places、crates/ui/src/finder.rs | web/finder.js |
| 音声の加工 | gui/audio_window.py、core/audio/ | crates/audio、crates/ui/src/audio.rs | web/audio.js |
| 波形と再生 | gui/waveform_window.py | crates/audio/src/view.rs、crates/ui/src/wave.rs | web/wave.js |
| エラーの記録（なぜなぜ） | gui/event_log_window.py、utils/event_* | crates/base/src/event_*、crates/ui/src/events.rs | web/events.js |
| ログ・エラーの番号・CSV | utils/、core/diagnostics.py | crates/base | — |

画面の裏側（crates/ui）は窓の土台（Tauri）に依存しない。画面からの入口は `App::call` の 1 か所だけ。

## 3. データ（形も場所も変えていない）

| データ | 場所 | 引き継ぎ |
|---|---|---|
| 設定 | EXE のフォルダの `config/settings.json`（もとは main.py のフォルダ） | 同じファイルを読み書きする。知らない項目も消さない |
| ログ・記録・出来事・なぜなぜ・レポート | `logs/photocleaner/` か、設定した保存先の `photocleaner/`。名前は `photocleaner_…` | 同じ場所に書き足す。前の版の記録も画面に出る |
| 保存先に書けないときの逃げ先 | `%LOCALAPPDATA%\PhotoCleaner\logs\photocleaner\` | 同じ |
| 起動中の印（異常終了の検出） | `photocleaner_起動中_<PC>.json` | 同じ形 |
| 保存する写真・音声 | `PhotoCleaner_出力_日時`・`重複`・`PhotoCleaner_変換_日時`・`PhotoCleaner_音声加工_日時` など | 同じ名前の決まり |
| 状態（契約 v1） | `%LOCALAPPDATA%\PhotoCleaner\runtime\` | 新しく足した。消してもよい |

DB と共有 DB は使っていない。localStorage も使っていない（ポートが変わって消える値は無い）。

**入れ替え方**：前の版のフォルダに `PhotoCleaner.exe`・`start.bat`・`Start.vbs`・`stop.bat`・`launcher_check.bat`・`launcher_stop.bat` を置くと、設定とログがそのまま続く。`config/settings.json` は上書きしない。

## 4. 外とのつながり

| つながり | 使うもの |
|---|---|
| 画像の読み書き（JPG・HEIC・WebP・TIFF など） | Windows の WIC。PNG・GIF・WebP（可逆）は自前の処理も持つ |
| 印刷・PDF | winspool・GDI（プリンター「Microsoft Print to PDF」を含む） |
| 音声の読み書き・再生 | Media Foundation・PlaySound |
| ドライブ・写真のフォルダ | Win32 のドライブ一覧・既知フォルダ |
| 縮小画像 | エクスプローラーのサムネイル（取れなければ WIC） |
| 窓 | WebView2（Windows 10・11 の標準の部品） |
| 通信 | しない |

## 5. 自分で決めたこと

| 決めたこと | 理由 |
|---|---|
| 版は 1.0.0 から | EXE になった最初の版 |
| 同じ PC・同じ利用者で動くのは 1 つ。2 つ目は先の窓を前に出し、渡された写真・フォルダを先のメニューに預けて終わる（もとは何個でも開けた） | 契約 v1 の「app_id ごとに 1 つ」 |
| `--browser` は、契約の error を返して終わる | 窓だけのツール |
| 契約の確認は desktop だけで流す。「別モードの起動」は「確かめていない」になる | 相手のモードが無い |
| 起動の失敗の記録は、Python の経路の代わりに Rust の場所を書く | Python が無い |
| 強制停止は、処理の区切りを 2 秒待ち、終わらなければ「強制終了」の印を付けて終わる | 次の起動で「異常終了」と誤って知らせない |
| ログの途中の壊れた文字は、読める所だけ読む | 1 行のために一覧全部を出せなくしない |
| Visual C++ の部品を EXE に含める | ラインPC に部品を求めない |
| 画面の試験は、試験のときだけ環境変数で WebView2 の調査用の口を開く | EXE にポートを開く仕組みは無い |

## 6. Python の癖で、そのまま残したもの

直すかどうかは利用者が決める。

| 場所 | 癖 |
|---|---|
| 並べ替え（写真・画像・音声・フォルダ探し） | 名前の数字でない所が「①」「²」だけのファイル・フォルダ（例「写真1①」「①2.wav」）があると、読み込み全体がエラーになる |
| ページの指定 | 「²」「①」を入れると、英語のエラー文が出る |
| 重複一覧の CSV | 行の終わりが CR CR LF になる |
| EXIF の全削除 | 向きの値が 1〜8 以外の写真は「向きが変わった」として失敗することが多い |
| 0 バイトの写真 | 読み込みで警告、処理で失敗と、2 回出る |
| 写真のフォルダの日付 | 更新日時が 1970 年ちょうどのファイルは「日時なし」になる |
| 選ばれるドライブ | DCIM のある固定ドライブも、新しくつながると自動で選ぶ |
| 音声の結合 | 1 つ目の WAV が空だと、途中からの再生の位置がずれる。「左右を入れ替える」でモノラルとステレオをつなぐと、2 つ目の長さが倍になる |
| 音声の入力欄 | フェードの秒数に `nan` を入れると、確認を通ったあとでエラーになる |
| 使用中のファイル | 読めない理由は、開くときの番号だけで分類する（E102） |

## 7. Python と違う所

| 場所 | 違い |
|---|---|
| 画像データの終わりが無く、最後が 0xFF の壊れた JPEG | Python は終わらなくなる。Rust は「終わりが見つかりません」として失敗にする |
| 設定の `hash_chunk_size_kb` が 0 | Python はハッシュが壊れて誤った重複を出す。Rust は 1MB ずつ読む |
| ファイルの改名に失敗したときの文 | Python の「 -> 移動先」が付かない |
| 計算の丸め | 現場の Python が 3.11 以前なら、画像の縮小（WIC を使わない処理）の最後の桁が違うことがある。3.12 と比べて合わせた |

## 8. 比べた結果

固めた見本は `crates/*/tests/golden/`。答え合わせの道具（Python と Rust を並べて動かすもの）は、Python と一緒に取り除いた（最後の版はコミット 7b4d144 の `compat/`。プログラムの注釈にある `compat/…`・`….py` も、その版のもの）。

| 比べたもの | 件数 | 違い |
|---|---|---|
| 写真 1 枚ごと（GPS・EXIF・壊れた写真） | 約 160 万 | 0 |
| 重複削除の処理全体（出力・CSV・ログ・中止） | 7,000 場面 | 0（更新日時の 1 ナノ秒の差は、そのあと直した） |
| 画像（壊れた PNG・GIF、大きさ、加工、変換、CSV） | 約 20 万 | 0 |
| 印刷の割付と、余白 5mm の総当たり | 26,466 と 73,728 | 0 |
| 写真を探す | 41,000 | 0 |
| 音声（壊した WAV、加工、分割・結合、試聴、波形、CSV） | 22,003 | 0 |

Windows（Actions）で、Python 3.12 と Rust に同じことをさせた結果：

| 比べたもの | 件数 | 違い |
|---|---|---|
| 画像の読み書き・変換・縮小画像（WIC） | 906 | 0 |
| 写真 1 枚ごと・重複削除の処理全体 | 5,000 と 処理全体 | 0 |
| 音声の読み書き（M4A・MP3）・頭出し・再生（Media Foundation） | 596 | 0 |
| 写真を探す | 1,640 | 0 |
| 印刷の割付・呼び出し | 3,651 | 0 |
| 印刷の紙面（EMF と「Microsoft Print to PDF」の PDF） | 5 場面 | 0 |

Python を取り除いたあと、Python の無い Windows（Actions、コミット 3424856）で確かめた結果：

| 確かめたもの | 合格 | 不合格 |
|---|---|---|
| 連携契約の確認（contract_check.ps1。モードが 1 つなので「別モードの起動」だけ対象外） | 12 | 0 |
| 画面の操作、はみ出し、前の版の設定・ログの引き継ぎ、元のファイルが変わらないこと | 46 | 0 |
| start.bat・Start.vbs からの起動 | 2 | 0 |

比べるときに除いたもの（どれも、Python を 2 回動かしても変わる）：

- M4A の中の作成日時、PDF の中の作成日時と ID
- EMF の文字の記録にある、奇数文字のあとの詰め物 2 バイト（Windows が中身を決めない所）
- エクスプローラーの縮小画像は、2 回目から取り置き（JPEG）が返り画素が変わる。両方に、初めて見るファイルを渡して比べた

比べて見つけて直したもの：

- EXE に「Windows 10 対応」の宣言が無く、M4A に書かれる Windows の版の番号が違っていた → 宣言を足した（crates/app/app.manifest）
- 「/」で打ち込んだ道の見え方が違っていた → Windows では「\」にそろえる
- `--stop` が、終わりきる少し前に「終了しました」と答えることがあった（すぐあとの `--status` が「準備中」になる）→ 消えるまで待つ
- 終わりかけにもう一度起動すると、開かないことがあった → 先のものが消えたら、自分で起動する
- 写真を探す：すぐ終わる検索の結果を画面が取りこぼしていた → 画面の用意ができてから探し始める

## 9. 実機待ち

- 紙に印刷したときの見え方、プリンターごとの設定の画面、部数・両面
- 本物の HEIC・iPhone の写真、SD カードの抜き差し、OneDrive の「クラウドのみ」のファイル
- 音が実際に鳴ること（試聴・波形からの再生）
- エクスプローラーからのドラッグ＆ドロップ、ファイルを選ぶ画面
- 複数の画面・拡大率の違う画面での見え方
- WebView2 の無い PC での知らせ（起動の失敗として理由を出す作り）
