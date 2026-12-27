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
