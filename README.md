# ブレーカー落ち警報器（M5StickC用「WiSUN HAT」キット利用)


ブレーカーが落ちる直前にブザーで警報します


## Description

PHVの充電の際に家のブレーカーが落ちる問題に悩んでいたのですが、WiSUN通信でSmartMeterから現在の使用電力を入手できることを知り

警報デバイスを作成しました。(rukihena様の[参考ページ](https://qiita.com/rukihena/items/82266ed3a43e4b652adb))  

rin-ofumi様作の[WiSUN HATキット](https://github.com/rin-ofumi/m5stickc_wisun_hat)を利用しています。


## Requirement

以下のデバイスが必要です。

*[M5StickC](https://www.switch-science.com/catalog/5517/)　×2台

*[WiSUN HATキット](https://kitto-yakudatsu.booth.pm/items/1650727)

*[BP35A1](https://www.zaikostore.com/zaikostore/stockDetail?stockID=st29863403&productName_forFind=BP35A1&typeStock_forFind=all&productIdOfHitotsukara=pr6714723)

*[Speaker Hat](https://www.switch-science.com/catalog/5754/)

また、事前に[Bルートサービス](http://www.tepco.co.jp/pg/consignment/liberalization/smartmeter-broute.html)の申し込みが必要です。

1台のM5StickCは親機としてBP35A1とWiSUN HATキットを接続してスマートメーターに接続します。もう1台は子機としてSpeaker Hatを接続し、親機からESP-NOWで受け取った電力値を表示・警報します。


## Install

### 子機（受信・警報側）

UI FlowでSmartMeter_RCV.m5fを読み込んで実行してください。

### 親機（送信側）— m5flow対応（Issue #1）

Wi-SUN/Bルート通信などUIFlowのブロックで対応できない部分をライブラリ化し、表示などはUIFlow側で対応できる形にしました。

> **注意: 親機側のコード（`lib/wisun_broute.py` / `SmartMeter_SND.py`）は実機未検証です。**
> BP35A1のSKコマンド手順とECHONET Liteフレームは、rin-ofumi様の実装（MIT License）とコマンド仕様を基に実装し、モックUARTによる単体テスト（`tests/`）で検証していますが、実機での接続確認はまだ行っていません。検証手順は後述します。

ファイル構成:

| ファイル | 役割 |
|---|---|
| `lib/wisun_broute.py` | Wi-SUN/Bルート通信ライブラリ（接続・瞬時電力取得・再接続）。表示や警報などのUIは含みません |
| `SmartMeter_SND.py` | 親機サンプル。ライブラリで電力値を取得し、子機と互換の `NPD=<電力W>` 形式でESP-NOW一斉同報します |
| `wisun_set.txt.sample` | Bルート設定ファイルのサンプル |
| `tests/test_wisun_broute.py` | ライブラリの単体テスト（CPython + モックUART） |

親機への配置:

1. `lib/wisun_broute.py` を親機M5StickCのルート（`/flash`）へ置きます（UIFlowのファイル管理からアップロード）。
2. `wisun_set.txt.sample` を `wisun_set.txt` にリネームし、Bルートの認証ID（32文字）とパスワード（12文字）を記入して、同じくルートへ置きます。
   ```
   BRID:<認証ID>
   BRPSWD:<パスワード>
   ```
   ※実物の認証情報を書いた `wisun_set.txt` は絶対にGitHub等へ公開しないでください（`.gitignore` で除外済みです）。
3. `SmartMeter_SND.py` を実行します。初回はスマートメーターのスキャン結果が `/flash/Wi-SUN_SCAN.txt` にキャッシュされ、次回以降はスキャンを省略します。

UIFlowブロックから使う場合:

「カスタムコード」ブロックに以下のように書くと、表示部分は通常のブロックで組めます。

```python
import wisun_broute
meter = wisun_broute.WisunBRoute()
meter.connect()
```

```python
# ループ内（5秒以上の間隔を推奨）
power_w = meter.get_instant_power()   # 瞬時電力[W]、売電時は負値、失敗時はNone
```

子機へ送る場合は `espnow.broadcast(data='NPD=' + str(power_w))` の形式にしてください（既存子機 `SmartMeter_RCV` と互換です）。

### 実機での検証手順（未検証のため）

1. UIFlowのシリアルモニタ（または `print` 出力）を見ながら親機を起動します。
2. ログの確認ポイント:
   - `>> meter found: ch=.. pan=.. mac=..` … スキャンでスマートメーターが見つかった
   - `>> PANA authentication OK` … Bルート認証成功（失敗する場合は認証ID/パスワードと、スマートメーターとの距離を確認）
   - その後5秒ごとに電力値が表示され、子機の表示が追従すれば成功です。
3. 接続できない場合は、`/flash/Wi-SUN_SCAN.txt` を削除して再起動すると再スキャンします。
4. UARTピンは既定で tx=0 / rx=26（Wi-SUN HAT rev0.2）です。rev0.1 の場合は `WisunBRoute(rx=36)` のように指定してください。


## Usage

電力使用量が高くなるにつれ、文字表示が青(マイナス)⇒白⇒赤⇒警報音と変わるようになっています。閾値は各家庭の契約電力に合わせて変えてください。


## Licence

[MIT](https://github.com/tcnksm/tool/blob/master/LICENCE)

`lib/wisun_broute.py` は、rin-ofumi様の [m5stickc_wisun_hat](https://github.com/rin-ofumi/m5stickc_wisun_hat)（MIT License, Copyright (c) 2019 rin_ofumi）のSKコマンド手順を参考に自前実装したものです。


## Author

[ういろう](https://github.com/willowslope)
