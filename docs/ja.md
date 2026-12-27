# MCAP Salvage

途中のチャンクが壊れた MCAP ファイルから、境界を確認できる後続の正常なチャンクを救出します。元ファイルは更新しません。記録を停止した後、必ず別の場所に保存したコピーを対象にしてください。

```sh
pip install 'git+https://github.com/sige0002/mcap-salvage.git'
mcap-salvage --demo
mcap-salvage input.mcap
mcap-salvage input.mcap saved.mcap --json > report.json
```

出力名を省くと調査だけ行います。終了コード3は一部復旧、警告または出力対象なしを示します。`written` と `warnings`、チャンクごとの欠落を確認してください。

ROS 2 の標準設定ではチャンクのCRCが無効です。構造を読める記録を含める場合は `--include-unchecked` を明示します。センサー値の変化を見逃す可能性があります。[原本との比較実験](../bench/)でも、CRCのないデータを1ビット変えた3件すべてで、比較した全CLIが変更済みの値をそのまま出力しました。

ファイル全体のメタデータと添付ファイルは出力しません。壊れた測定値の補完や非チャンク形式には対応していません。[復旧の判断基準](recovery.md)

末尾のメッセージ索引を書いている途中で記録が止まった場合、チャンク本体の長さが二つの記録で一致し、完全に読める索引項目に矛盾がなければ、そのチャンクを未検証のまま回収候補に残します。CRCなしの取り出しには `--include-unchecked` が必要です。チャンクのCRCが一致しても、トピック名や型の定義が範囲外にある場合があります。JSONの `unchecked_channel_messages` と `unchecked_schema_messages` で該当数を確認してください。CRC一致のメッセージに未確認の定義が使われた場合も終了コード3になります。
