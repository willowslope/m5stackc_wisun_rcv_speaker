# SmartMeter_SND.py
# 親機（送信側）サンプル: スマートメーターから瞬時電力を取得し、
# ESP-NOWで子機（SmartMeter_RCV）へ "NPD=<電力W>" 形式で一斉同報します。
#
# Wi-SUN/Bルート通信は lib/wisun_broute.py に分離してあります。
# UIFlowで使う場合は:
#   1. wisun_broute.py を親機M5StickCのルート（/flash）へ置く
#   2. wisun_set.txt（Bルート認証ID/パスワード）をルートへ置く
#   3. このファイルの内容を「カスタムコード」ブロック等に貼るか、
#      .pyとして実行する。表示部分はUIFlowのブロックに置き換え可能です。
#
# 注意: 実機（M5StickC + BP35A1）での動作は未検証です。

from m5stack import *
from m5ui import *
from uiflow import *
import espnow
import wifiCfg

try:
    import wisun_broute
except ImportError:
    import sys
    sys.path.append('/flash/lib')
    import wisun_broute

lcd.setRotation(1)
setScreenColor(0x000000)
lcd.font(lcd.FONT_DejaVu40)

# --- ESP-NOW 初期化（子機 SmartMeter_RCV と同じ形式で送る） ---
wifiCfg.wlan_ap.active(True)
try:
    espnow.init(0)  # UIFlow v1.10.2以降
except Exception:
    espnow.init()

# --- Wi-SUN / Bルート接続 ---
# 設定ファイル /flash/wisun_set.txt に BRID / BRPSWD を書いておくこと
lcd.print('connecting...', 0, 25, 0xffffff)
meter = wisun_broute.WisunBRoute()
meter.connect()
lcd.clear()

fail_count = 0
while True:
    power_w = meter.get_instant_power(timeout=10)
    if power_w is None:
        fail_count += 1
        lcd.print('no data   ', 0, 25, 0xff0000)
        if fail_count >= 10:
            # 長時間取得できない場合は再接続を試みる
            lcd.print('reconnect', 0, 25, 0xffffff)
            try:
                meter.reconnect()
            except Exception as e:
                print(e)
            fail_count = 0
    else:
        fail_count = 0
        # 子機と互換の形式で一斉同報（例: "NPD=1234"、売電時は "NPD=-500"）
        espnow.broadcast(data='NPD=' + str(power_w))
        # ↓ 表示は最小限。UIFlowのラベル表示ブロック等に置き換えてください
        if power_w > 3000:
            color = 0xff0000
        elif power_w >= 0:
            color = 0xffffff
        else:
            color = 0x3366ff
        lcd.print(str(power_w) + 'W   ', 0, 25, color)
    wait_ms(5000)  # 要求間隔は5秒以上を推奨
