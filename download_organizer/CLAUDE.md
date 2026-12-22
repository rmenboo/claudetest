# ダウンロードフォルダ整理ツール

## 目的
ダウンロードフォルダ直下のファイルを、種類ごとのサブフォルダに分ける。
圧縮ファイルは展開せずに中身の一覧を読み、「圧縮ファイル/中身の種類」に分ける。

## 構成
- organizer.py      : 処理部分(整理案→移動→取り消し)。コマンドラインからも実行可
- organizer_gui.py  : Tkinter GUI。organizer.pyを呼ぶ
- test_organizer.py : 動作確認(`python -m unittest`)

## 方針
- 整理案を見せてから移動する。上書き・削除はしない(同名は「(2)」を付ける)
- 移動は「_整理履歴」に記録し、直前の整理から順に元に戻せる
- 分類の変更は organizer.py 冒頭の CATEGORIES、混在の判定は MAJORITY
- zip/tar系は標準機能のみ。7zは py7zr、rarは rarfile を入れると中身を確認できる。lzh/cabは未対応

## 未確認事項
- Windows実機での見た目・動作(Linuxの仮想画面では確認済み)
- 正常なrarファイルの読み取り
