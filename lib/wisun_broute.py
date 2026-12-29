# wisun_broute.py
# Wi-SUN / Bルート通信ライブラリ（BP35A1 + スマートメーター）
#
# UIFlow（MicroPython）から import して使うためのライブラリです。
# Wi-SUN接続・PANA認証・ECHONET Lite による瞬時電力取得など、
# UIFlowのブロックでは対応できない通信部分だけを担当します。
# 表示・警報・ESP-NOW送信などのUI部分は含みません（呼び出し側で実装してください）。
#
# 対応ハードウェア:
#   - M5StickC / M5StickC Plus / Plus2（UIFlowファームウェア）
#   - Wi-SUN HATキット + BP35A1（UART 115200bps, 既定 tx=0 / rx=26）
#
# 使い方:
#   import wisun_broute
#   meter = wisun_broute.WisunBRoute()   # 設定は /flash/wisun_set.txt から読む
#   meter.connect()
#   power_w = meter.get_instant_power()  # 瞬時電力[W]（売電時は負値）、取得失敗時は None
#
# 設定ファイル（既定 /flash/wisun_set.txt）:
#   BRID:<Bルート認証ID 32文字>
#   BRPSWD:<Bルートパスワード 12文字>
# 認証情報はコードに埋め込まず、必ず設定ファイルで渡してください。
#
# 参考・出典:
#   - rin-ofumi/m5stickc_wisun_hat（MIT License, Copyright (c) 2019 rin_ofumi）
#     https://github.com/rin-ofumi/m5stickc_wisun_hat
#     BP35A1のSKコマンド手順（スキャン〜PANA接続〜ECHONET Lite要求）の
#     流れを参考に、本ライブラリは自前で実装しています。
#   - ROHM BP35A1 コマンドリファレンス（SKSCAN/SKJOIN/SKSENDTO/ERXUDP 等）
#   - ECHONET Lite 規格（低圧スマート電力量メータ: 0x028801）
#
# 注意: 実機（M5StickC + BP35A1）での動作は未検証です。

try:
    import utime as _time
except ImportError:  # CPython（単体テスト用）
    import time as _time

# --- ECHONET Lite 定数 ---------------------------------------------------
EOJ_CONTROLLER = b'\x05\xff\x01'   # コントローラ
EOJ_SMART_METER = b'\x02\x88\x01'  # 低圧スマート電力量メータ
ESV_GET = 0x62                     # プロパティ値読み出し要求
ESV_GET_RES = 0x72                 # プロパティ値読み出し応答
ESV_INF = 0x73                     # プロパティ値通知（一斉同報）

EPC_COEFFICIENT = 0xD3  # 積算電力量係数
EPC_UNIT = 0xE1         # 積算電力量単位
EPC_INSTANT_POWER = 0xE7   # 瞬時電力計測値 [W]（符号付き32bit）
EPC_INSTANT_CURRENT = 0xE8  # 瞬時電流計測値 [0.1A]（R相/T相 各符号付き16bit）
EPC_TOTAL_POWER = 0xEA     # 定時積算電力量（日時7byte + 積算値4byte）

# 積算電力量単位（E1）のコード -> 倍率
_UNIT_TABLE = {
    0x00: 1.0, 0x01: 0.1, 0x02: 0.01, 0x03: 0.001, 0x04: 0.0001,
    0x0A: 10.0, 0x0B: 100.0, 0x0C: 1000.0, 0x0D: 10000.0,
}


class WisunError(Exception):
    pass


# --- 純粋ロジック（UART不要・単体テスト対象） -----------------------------

def load_config_text(text):
    """'KEY:VALUE' 形式の設定テキストを dict にする。'#' 以降はコメント。"""
    config = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        config[key.strip()] = value.strip()
    return config


def load_config(path):
    with open(path, 'r') as f:
        return load_config_text(f.read())


def build_get_frame(epc_list, tid=0x0001):
    """ECHONET Lite の Get 要求フレームを組み立てる。

    epc_list: 取得したいプロパティコードのリスト（例: [0xE7] / [0xE7, 0xE8]）
    """
    frame = bytearray()
    frame += b'\x10\x81'                      # EHD1/EHD2
    frame += bytes([(tid >> 8) & 0xFF, tid & 0xFF])
    frame += EOJ_CONTROLLER                   # SEOJ
    frame += EOJ_SMART_METER                  # DEOJ
    frame.append(ESV_GET)
    frame.append(len(epc_list))               # OPC
    for epc in epc_list:
        frame.append(epc)
        frame.append(0x00)                    # PDC（Get要求では0）
    return bytes(frame)


def parse_echonet_frame(data):
    """ECHONET Lite フレーム（bytes）を解析する。

    戻り値: {'tid': int, 'seoj': bytes, 'deoj': bytes, 'esv': int,
             'props': {epc: edt_bytes}}  解析できない場合は None。
    """
    if data is None or len(data) < 12:
        return None
    if data[0] != 0x10 or data[1] != 0x81:
        return None
    tid = (data[2] << 8) | data[3]
    seoj = bytes(data[4:7])
    deoj = bytes(data[7:10])
    esv = data[10]
    opc = data[11]
    props = {}
    pos = 12
    for _ in range(opc):
        if pos + 2 > len(data):
            return None
        epc = data[pos]
        pdc = data[pos + 1]
        pos += 2
        if pos + pdc > len(data):
            return None
        props[epc] = bytes(data[pos:pos + pdc])
        pos += pdc
    return {'tid': tid, 'seoj': seoj, 'deoj': deoj, 'esv': esv, 'props': props}


def parse_erxudp(line):
    """BP35A1 の ERXUDP 行（ASCIIモード）を解析する。

    形式: ERXUDP <送信元> <宛先> <送信元ポート> <宛先ポート>
                <送信元MAC> <暗号化> <データ長> <データ(16進文字列)>
    戻り値: parse_echonet_frame() と同じ dict。対象外の行は None。
    """
    if line is None:
        return None
    if isinstance(line, bytes):
        try:
            line = line.decode('utf-8')
        except Exception:
            return None
    cols = line.strip().split(' ')
    if len(cols) != 9 or cols[0] != 'ERXUDP':
        return None
    hex_data = cols[8].strip()
    if len(hex_data) % 2 != 0:
        return None
    try:
        data = bytes(int(hex_data[i:i + 2], 16) for i in range(0, len(hex_data), 2))
    except ValueError:
        return None
    frame = parse_echonet_frame(data)
    if frame is None:
        return None
    # スマートメーターからの応答(0x72)または一斉通知(0x73)だけを受け付ける
    if frame['seoj'] != EOJ_SMART_METER:
        return None
    if frame['esv'] not in (ESV_GET_RES, ESV_INF):
        return None
    return frame


def _signed(data):
    """big-endian の符号付き整数として読む。"""
    value = 0
    for b in data:
        value = (value << 8) | b
    bits = len(data) * 8
    if value >= (1 << (bits - 1)):
        value -= (1 << bits)
    return value


def instant_power_w(props):
    """E7 瞬時電力計測値[W]。売電時は負値になる。無ければ None。"""
    edt = props.get(EPC_INSTANT_POWER)
    if edt is None or len(edt) != 4:
        return None
    return _signed(edt)


def instant_current_a(props):
    """E8 瞬時電流計測値 (R相[A], T相[A])。無ければ None。"""
    edt = props.get(EPC_INSTANT_CURRENT)
    if edt is None or len(edt) != 4:
        return None
    return (_signed(edt[0:2]) * 0.1, _signed(edt[2:4]) * 0.1)


def coefficient(props):
    """D3 積算電力量係数。無ければ None。"""
    edt = props.get(EPC_COEFFICIENT)
    if edt is None or len(edt) != 4:
        return None
    return int.from_bytes(edt, 'big') if hasattr(int, 'from_bytes') else _unsigned(edt)


def _unsigned(data):
    value = 0
    for b in data:
        value = (value << 8) | b
    return value


def power_unit(props):
    """E1 積算電力量単位（倍率）。無ければ None。"""
    edt = props.get(EPC_UNIT)
    if edt is None or len(edt) != 1:
        return None
    return _UNIT_TABLE.get(edt[0])


def total_power(props, coeff, unit):
    """EA 定時積算電力量。戻り値: (kWh, 'YYYY-MM-DD hh:mm:ss') または None。"""
    edt = props.get(EPC_TOTAL_POWER)
    if edt is None or len(edt) != 11 or not coeff or not unit:
        return None
    year = _unsigned(edt[0:2])
    stamp = '%04d-%02d-%02d %02d:%02d:%02d' % (
        year, edt[2], edt[3], edt[4], edt[5], edt[6])
    return (_unsigned(edt[7:11]) * coeff * unit, stamp)


# --- BP35A1 制御 ----------------------------------------------------------

class WisunBRoute(object):
    """BP35A1経由でスマートメーターと通信するクラス。

    uart を渡さない場合は machine.UART(1, tx=tx, rx=rx) を生成します
    （単体テストではモックUARTを渡してください）。
    """

    def __init__(self, uart=None, tx=0, rx=26,
                 config_path='/flash/wisun_set.txt',
                 scan_cache_path='/flash/Wi-SUN_SCAN.txt',
                 scan_retry=6, log=print):
        self._uart = uart
        self._tx = tx
        self._rx = rx
        self.config_path = config_path
        self.scan_cache_path = scan_cache_path
        self.scan_retry = scan_retry
        self.log = log if log is not None else (lambda *a: None)
        self.sleep = _time.sleep  # テスト時に差し替え可能

        self.channel = ''
        self.pan_id = ''
        self.mac_addr = ''
        self.ipv6_addr = ''
        self.connected = False

        # 直近の計測値（取得できていない間は None）
        self.last_power_w = None
        self.last_current_a = None
        self.last_total_kwh = None
        self.last_total_time = None
        self.coefficient = None
        self.unit = None
        self._tid = 0

    # -- UART入出力 ------------------------------------------------------
    def _open_uart(self):
        if self._uart is None:
            import machine
            self._uart = machine.UART(1, tx=self._tx, rx=self._rx)
            self._uart.init(115200, bits=8, parity=None, stop=1,
                            timeout=100, timeout_char=100)
        return self._uart

    def _write_line(self, text):
        self._uart.write(text + '\r\n')

    def _read_line(self):
        """1行読む。データが無ければ None。"""
        if self._uart.any() == 0:
            return None
        line = self._uart.readline()
        if not line:
            return None
        if isinstance(line, bytes):
            try:
                line = line.decode('utf-8')
            except Exception:
                return None
        return line.strip()

    def _wait_for(self, prefixes, timeout):
        """prefixes のいずれかで始まる行を待つ。戻り値: その行 or None（timeout）。"""
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            line = self._read_line()
            if line is None:
                self.sleep(0.05)
                continue
            self._handle_line(line)  # 待機中の一斉通知なども取り込む
            for prefix in prefixes:
                if line.startswith(prefix):
                    return line
        return None

    def _command_ok(self, command, timeout=5):
        """コマンドを送って OK を待つ。FAIL が返ったら False。"""
        self._write_line(command)
        line = self._wait_for(('OK', 'FAIL'), timeout)
        return line is not None and line.startswith('OK')

    def _drain(self):
        self.sleep(0.5)
        if self._uart.any() != 0:
            self._uart.read()

    # -- 受信データの取り込み ---------------------------------------------
    def _handle_line(self, line):
        """ERXUDP行なら計測値を更新し、解析結果dictを返す。それ以外は None。"""
        frame = parse_erxudp(line)
        if frame is None:
            return None
        props = frame['props']
        power = instant_power_w(props)
        if power is not None:
            self.last_power_w = power
        current = instant_current_a(props)
        if current is not None:
            self.last_current_a = current
        coeff = coefficient(props)
        if coeff is not None:
            self.coefficient = coeff
        unit = power_unit(props)
        if unit is not None:
            self.unit = unit
        total = total_power(props, self.coefficient, self.unit)
        if total is not None:
            self.last_total_kwh, self.last_total_time = total
        return frame

    def poll(self):
        """受信バッファを読み切り、一斉通知などがあれば計測値を更新する。"""
        updated = False
        while True:
            line = self._read_line()
            if line is None:
                break
            if self._handle_line(line) is not None:
                updated = True
        return updated

    # -- 接続 -------------------------------------------------------------
    def _load_scan_cache(self):
        try:
            cache = load_config(self.scan_cache_path)
        except Exception:
            return False
        channel = cache.get('Channel', '')
        pan_id = cache.get('Pan_ID', '')
        mac = cache.get('MAC_Addr', '')
        if len(channel) == 2 and len(pan_id) == 4 and len(mac) == 16:
            self.channel, self.pan_id, self.mac_addr = channel, pan_id, mac
            if 'COEFFICIENT' in cache:
                try:
                    self.coefficient = int(cache['COEFFICIENT'])
                except ValueError:
                    pass
            if 'UNIT' in cache:
                try:
                    self.unit = float(cache['UNIT'])
                except ValueError:
                    pass
            self.log('>> scan cache loaded: ch=%s pan=%s' % (channel, pan_id))
            return True
        return False

    def _save_scan_cache(self):
        try:
            with open(self.scan_cache_path, 'w') as f:
                f.write('Channel:%s\r\n' % self.channel)
                f.write('Pan_ID:%s\r\n' % self.pan_id)
                f.write('MAC_Addr:%s\r\n' % self.mac_addr)
                if self.coefficient is not None:
                    f.write('COEFFICIENT:%s\r\n' % self.coefficient)
                if self.unit is not None:
                    f.write('UNIT:%s\r\n' % self.unit)
        except Exception as e:
            self.log('>> scan cache save failed: %s' % e)

    def _scan(self):
        """アクティブスキャンでスマートメーターを探す。"""
        for attempt in range(1, self.scan_retry + 1):
            self.log('>> active scan %d/%d' % (attempt, self.scan_retry))
            # MODE=2（Pairing IDあり）, 全チャンネル, DURATION=6
            if not self._command_ok('SKSCAN 2 FFFFFFFF 6', timeout=5):
                continue
            found = {}
            deadline = _time.time() + 30
            while _time.time() < deadline:
                line = self._read_line()
                if line is None:
                    self.sleep(0.05)
                    continue
                if line.startswith('EVENT 22'):  # スキャン完了
                    break
                if ':' in line:
                    key, value = line.split(':', 1)
                    found[key.strip()] = value.strip()
            channel = found.get('Channel', '')
            pan_id = found.get('Pan ID', '')
            mac = found.get('Addr', '')
            if len(channel) == 2 and len(pan_id) == 4 and len(mac) == 16:
                self.channel, self.pan_id, self.mac_addr = channel, pan_id, mac
                self.log('>> meter found: ch=%s pan=%s mac=%s lqi=%s'
                         % (channel, pan_id, mac, found.get('LQI', '?')))
                self._save_scan_cache()
                return True
        return False

    def connect(self, timeout=120):
        """BP35A1を初期化し、スマートメーターへPANA接続する。

        失敗時は WisunError を送出します。
        """
        config = load_config(self.config_path)
        brid = config.get('BRID', '')
        brpswd = config.get('BRPSWD', '')
        if len(brid) != 32 or len(brpswd) != 12:
            raise WisunError(
                '設定ファイル %s の BRID(32文字)/BRPSWD(12文字) を確認してください'
                % self.config_path)

        self._open_uart()
        self._drain()
        self._write_line('')
        self._drain()

        # コマンドエコーバックON
        if not self._command_ok('SKSREG SFE 1'):
            raise WisunError('BP35A1が応答しません（配線・UARTピンを確認）')

        # ERXUDPデータ部をASCII表示にする（WOPT 01）
        self._write_line('ROPT')
        line = self._wait_for(('OK',), timeout=5)
        if line is not None and line.strip() == 'OK 00':  # バイナリモード
            if not self._command_ok('WOPT 01'):
                raise WisunError('ASCIIモードへの切替に失敗しました')

        # 前回のPANAセッションが残っていれば解除（無ければ FAIL ER10 が返る）
        self._write_line('SKTERM')
        self._wait_for(('OK', 'FAIL'), timeout=5)

        # Bルート認証情報の設定
        if not self._command_ok('SKSETPWD C ' + brpswd):
            raise WisunError('SKSETPWD に失敗しました')
        if not self._command_ok('SKSETRBID ' + brid):
            raise WisunError('SKSETRBID に失敗しました')

        # スマートメーターの探索（キャッシュがあればスキャン省略）
        if not self._load_scan_cache():
            if not self._scan():
                raise WisunError('スマートメーターが見つかりません（距離・認証IDを確認）')

        # チャンネル / PAN ID 設定
        if not self._command_ok('SKSREG S2 ' + self.channel):
            raise WisunError('SKSREG S2 に失敗しました')
        if not self._command_ok('SKSREG S3 ' + self.pan_id):
            raise WisunError('SKSREG S3 に失敗しました')

        # MACアドレス -> IPv6リンクローカルアドレス変換
        self._write_line('SKLL64 ' + self.mac_addr)
        deadline = _time.time() + 5
        self.ipv6_addr = ''
        while _time.time() < deadline:
            line = self._read_line()
            if line is None:
                self.sleep(0.05)
                continue
            if len(line) == 39 and ':' in line:
                self.ipv6_addr = line
                break
        if not self.ipv6_addr:
            raise WisunError('SKLL64 に失敗しました')
        self.log('>> IPv6 = %s' % self.ipv6_addr)

        # エコーバックOFF（以降の受信解析を簡単にするため）
        self._command_ok('SKSREG SFE 0')

        # PANA接続（EVENT 25=成功 / EVENT 24=失敗）
        self.log('>> PANA authentication start')
        self._write_line('SKJOIN ' + self.ipv6_addr)
        line = self._wait_for(('EVENT 25', 'EVENT 24'), timeout=timeout)
        if line is None or line.startswith('EVENT 24'):
            self.connected = False
            # チャンネルが変わった可能性があるためキャッシュを破棄する
            try:
                import os
                os.remove(self.scan_cache_path)
            except Exception:
                pass
            raise WisunError('PANA認証に失敗しました（認証ID/パスワード・距離を確認）')
        self.connected = True
        self.log('>> PANA authentication OK')

        # 積算電力量の換算に必要な係数(D3)・単位(E1)を取得（失敗しても接続は維持）
        if self.coefficient is None:
            self._request([EPC_COEFFICIENT], timeout=10)
        if self.unit is None:
            self._request([EPC_UNIT], timeout=10)
        if self.coefficient is None:
            self.coefficient = 1
        if self.unit is None:
            self.unit = 0.1
        self._save_scan_cache()
        return True

    def reconnect(self, timeout=120):
        self.connected = False
        return self.connect(timeout=timeout)

    # -- 計測値の取得 -------------------------------------------------------
    def _request(self, epc_list, timeout=10):
        """ECHONET Lite Get要求を送り、応答フレームを返す。timeout時は None。"""
        if not self.connected or not self.ipv6_addr:
            return None
        self._tid = (self._tid + 1) & 0xFFFF
        frame = build_get_frame(epc_list, tid=self._tid)
        header = 'SKSENDTO 1 %s 0E1A 1 %04X ' % (self.ipv6_addr, len(frame))
        self._uart.write(header.encode('utf-8'))
        self._uart.write(frame)
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            line = self._read_line()
            if line is None:
                self.sleep(0.05)
                continue
            parsed = self._handle_line(line)
            if parsed is not None and parsed['esv'] == ESV_GET_RES:
                return parsed
        return None

    def get_instant_power(self, timeout=10, with_current=False):
        """瞬時電力[W]を取得する。売電時は負値。取得失敗時は None。

        with_current=True の場合は瞬時電流(E8)も同時に要求し、
        self.last_current_a に (R相[A], T相[A]) が入ります。
        要求間隔は5秒以上空けることを推奨します。
        """
        epcs = [EPC_INSTANT_POWER, EPC_INSTANT_CURRENT] if with_current \
            else [EPC_INSTANT_POWER]
        before = self.last_power_w
        frame = self._request(epcs, timeout=timeout)
        if frame is None:
            return None
        power = instant_power_w(frame['props'])
        return power if power is not None else before

    def get_total_power(self, timeout=10):
        """定時積算電力量 (kWh, 'YYYY-MM-DD hh:mm:ss') を取得する。失敗時は None。"""
        frame = self._request([EPC_TOTAL_POWER], timeout=timeout)
        if frame is None:
            return None
        return total_power(frame['props'], self.coefficient, self.unit)
