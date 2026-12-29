# wisun_broute.py の単体テスト（CPythonで実行可能、UARTはモック）
# 実行: python3 -m unittest discover -s tests -v
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'lib'))
import wisun_broute as wb


def erxudp_line(frame_bytes):
    hex_data = ''.join('%02X' % b for b in frame_bytes)
    return ('ERXUDP FE80:0000:0000:0000:021D:1290:0000:0001 '
            'FE80:0000:0000:0000:0000:0000:0000:0002 0E1A 0E1A '
            '001D129000000001 1 %04X %s' % (len(frame_bytes), hex_data))


def response_frame(props, esv=0x72, tid=1):
    """スマートメーターからの応答フレームを組み立てる。props: [(epc, edt_bytes)]"""
    frame = bytearray(b'\x10\x81')
    frame += bytes([(tid >> 8) & 0xFF, tid & 0xFF])
    frame += wb.EOJ_SMART_METER
    frame += wb.EOJ_CONTROLLER
    frame.append(esv)
    frame.append(len(props))
    for epc, edt in props:
        frame.append(epc)
        frame.append(len(edt))
        frame += edt
    return bytes(frame)


class TestPureLogic(unittest.TestCase):
    def test_build_get_frame_e7(self):
        self.assertEqual(
            wb.build_get_frame([0xE7]),
            b'\x10\x81\x00\x01\x05\xff\x01\x02\x88\x01\x62\x01\xe7\x00')

    def test_build_get_frame_e7_e8(self):
        self.assertEqual(
            wb.build_get_frame([0xE7, 0xE8], tid=0x1234),
            b'\x10\x81\x12\x34\x05\xff\x01\x02\x88\x01\x62\x02\xe7\x00\xe8\x00')

    def test_parse_erxudp_instant_power(self):
        frame = response_frame([(0xE7, (1234).to_bytes(4, 'big'))])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertIsNotNone(parsed)
        self.assertEqual(wb.instant_power_w(parsed['props']), 1234)

    def test_parse_erxudp_negative_power(self):
        # 売電時は負値（符号付き32bit）
        frame = response_frame([(0xE7, (-500).to_bytes(4, 'big', signed=True))])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertEqual(wb.instant_power_w(parsed['props']), -500)

    def test_parse_erxudp_power_and_current(self):
        edt_e8 = (105).to_bytes(2, 'big', signed=True) + \
                 (98).to_bytes(2, 'big', signed=True)
        frame = response_frame([(0xE7, (2000).to_bytes(4, 'big')), (0xE8, edt_e8)])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertEqual(wb.instant_power_w(parsed['props']), 2000)
        self.assertEqual(wb.instant_current_a(parsed['props']), (10.5, 9.8))

    def test_parse_coefficient_and_unit(self):
        frame = response_frame([(0xD3, (1).to_bytes(4, 'big'))])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertEqual(wb.coefficient(parsed['props']), 1)
        frame = response_frame([(0xE1, b'\x01')])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertEqual(wb.power_unit(parsed['props']), 0.1)
        frame = response_frame([(0xE1, b'\x0a')])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        self.assertEqual(wb.power_unit(parsed['props']), 10.0)

    def test_parse_total_power(self):
        edt = (2026).to_bytes(2, 'big') + bytes([12, 30, 4, 0, 0]) + \
              (12345).to_bytes(4, 'big')
        frame = response_frame([(0xEA, edt)])
        parsed = wb.parse_erxudp(erxudp_line(frame))
        kwh, stamp = wb.total_power(parsed['props'], 1, 0.1)
        self.assertAlmostEqual(kwh, 1234.5)
        self.assertEqual(stamp, '2026-12-30 04:00:00')

    def test_parse_rejects_garbage(self):
        self.assertIsNone(wb.parse_erxudp('OK'))
        self.assertIsNone(wb.parse_erxudp('ERXUDP foo'))
        self.assertIsNone(wb.parse_erxudp(None))
        self.assertIsNone(wb.parse_erxudp(b'\xff\xfe'))

    def test_load_config_text(self):
        config = wb.load_config_text(
            '# comment\nBRID:0123456789ABCDEF0123456789ABCDEF\n'
            'BRPSWD:ABCDEFGHIJKL\n\n')
        self.assertEqual(config['BRID'], '0123456789ABCDEF0123456789ABCDEF')
        self.assertEqual(config['BRPSWD'], 'ABCDEFGHIJKL')


class FakeUART(object):
    """BP35A1の応答を模したモックUART。"""

    def __init__(self, power_w=1500):
        self.rx = []          # 受信行キュー（str）
        self.written = []     # 送信ログ
        self.power_w = power_w
        self._pending_frame = b''

    def any(self):
        return len(self.rx)

    def read(self):
        self.rx = []
        return b''

    def readline(self):
        if not self.rx:
            return None
        return (self.rx.pop(0) + '\r\n').encode('utf-8')

    def write(self, data):
        if isinstance(data, bytes):
            # SKSENDTOのヘッダ or ECHONETフレーム本体
            try:
                text = data.decode('utf-8')
            except Exception:
                text = ''
            if text.startswith('SKSENDTO'):
                self.written.append(text)
                return len(data)
            self._pending_frame = data
            self.written.append(data)
            self._respond_to_frame(data)
            return len(data)
        text = data.strip()
        self.written.append(text)
        self._respond_to_command(text)
        return len(data)

    def _respond_to_command(self, cmd):
        if cmd.startswith('ROPT'):
            self.rx.append('OK 01')  # ASCIIモード
        elif cmd.startswith('SKTERM'):
            self.rx.append('FAIL ER10')  # 前セッションなし
        elif cmd.startswith('SKSCAN'):
            self.rx.append('OK')
            self.rx += [
                'EPANDESC',
                'Channel:21',
                'Channel Page:09',
                'Pan ID:1234',
                'Addr:001D129000000001',
                'LQI:A0',
                'PairID:01234567',
                'EVENT 22 FE80:0000:0000:0000:021D:1290:0000:0001',
            ]
        elif cmd.startswith('SKLL64'):
            self.rx.append('FE80:0000:0000:0000:021D:1290:0000:0001')
        elif cmd.startswith('SKJOIN'):
            self.rx.append('OK')
            self.rx.append('EVENT 25 FE80:0000:0000:0000:021D:1290:0000:0001')
        elif cmd == '':
            pass
        else:
            self.rx.append('OK')

    def _respond_to_frame(self, frame):
        parsed = wb.parse_echonet_frame(frame)
        props = []
        for epc in parsed['props']:
            if epc == 0xE7:
                props.append((0xE7, self.power_w.to_bytes(4, 'big', signed=True)))
            elif epc == 0xE8:
                props.append((0xE8, (100).to_bytes(2, 'big', signed=True) +
                              (90).to_bytes(2, 'big', signed=True)))
            elif epc == 0xD3:
                props.append((0xD3, (1).to_bytes(4, 'big')))
            elif epc == 0xE1:
                props.append((0xE1, b'\x01'))
            elif epc == 0xEA:
                edt = (2026).to_bytes(2, 'big') + bytes([12, 30, 4, 0, 0]) + \
                      (10000).to_bytes(4, 'big')
                props.append((0xEA, edt))
        self.rx.append('EVENT 21 FE80:0000:0000:0000:021D:1290:0000:0001 00')
        self.rx.append(erxudp_line(response_frame(props, tid=parsed['tid'])))


class TestConnectWithMockUART(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmp, 'wisun_set.txt')
        with open(self.config_path, 'w') as f:
            f.write('BRID:0123456789ABCDEF0123456789ABCDEF\n')
            f.write('BRPSWD:ABCDEFGHIJKL\n')
        self.cache_path = os.path.join(self.tmp, 'Wi-SUN_SCAN.txt')

    def make_meter(self, power_w=1500):
        uart = FakeUART(power_w=power_w)
        meter = wb.WisunBRoute(uart=uart, config_path=self.config_path,
                               scan_cache_path=self.cache_path, log=None)
        meter.sleep = lambda s: None
        return meter, uart

    def test_connect_and_get_instant_power(self):
        meter, uart = self.make_meter(power_w=1500)
        self.assertTrue(meter.connect())
        self.assertTrue(meter.connected)
        self.assertEqual(meter.channel, '21')
        self.assertEqual(meter.coefficient, 1)
        self.assertEqual(meter.unit, 0.1)
        self.assertEqual(meter.get_instant_power(timeout=2), 1500)
        # SKコマンドの順序確認（抜粋）
        commands = [w for w in uart.written if isinstance(w, str)]
        self.assertIn('SKSETPWD C ABCDEFGHIJKL', commands)
        self.assertIn('SKSETRBID 0123456789ABCDEF0123456789ABCDEF', commands)
        self.assertTrue(any(c.startswith('SKJOIN ') for c in commands))
        # スキャンキャッシュが保存される
        self.assertTrue(os.path.exists(self.cache_path))

    def test_negative_power_and_current(self):
        meter, _ = self.make_meter(power_w=-800)
        meter.connect()
        self.assertEqual(meter.get_instant_power(timeout=2, with_current=True), -800)
        self.assertEqual(meter.last_current_a, (10.0, 9.0))

    def test_get_total_power(self):
        meter, _ = self.make_meter()
        meter.connect()
        kwh, stamp = meter.get_total_power(timeout=2)
        self.assertAlmostEqual(kwh, 1000.0)
        self.assertEqual(stamp, '2026-12-30 04:00:00')

    def test_bad_config_raises(self):
        bad_path = os.path.join(self.tmp, 'bad.txt')
        with open(bad_path, 'w') as f:
            f.write('BRID:short\nBRPSWD:short\n')
        meter = wb.WisunBRoute(uart=FakeUART(), config_path=bad_path,
                               scan_cache_path=self.cache_path, log=None)
        meter.sleep = lambda s: None
        with self.assertRaises(wb.WisunError):
            meter.connect()


if __name__ == '__main__':
    unittest.main()
