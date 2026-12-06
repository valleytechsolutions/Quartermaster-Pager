import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "payload" / "quartermaster"))

from qmpager import buttons, hci, sound  # noqa: E402
from qmpager.listen import PagerListen  # noqa: E402


def test_short_press_is_ok_and_back():
    pad = buttons.PagerInput.__new__(buttons.PagerInput)
    pad.down, pad.fired, pad.quit, pad.on_quit = {}, set(), False, None
    keys = pad.feed([("A", 1), ("A", 0)], 0.0)
    assert [k.name for k in keys] == ["ENTER"]
    keys = pad.feed([("B", 1), ("B", 0)], 1.0)
    assert [k.name for k in keys] == ["ESC"]


def test_holding_green_opens_actions_once_and_red_quits():
    pad = buttons.PagerInput.__new__(buttons.PagerInput)
    pad.down, pad.fired, pad.quit = {}, set(), False
    quits = []
    pad.on_quit = lambda: quits.append(1)
    pad.feed([("A", 1)], 0.0)
    assert [k.name for k in pad.feed([], 0.7)] == ["TAB"]
    assert pad.feed([], 0.9) == []
    assert pad.feed([("A", 0)], 1.0) == []
    pad.feed([("B", 1)], 2.0)
    pad.feed([], 4.1)
    assert quits == [1]


def test_arrows_repeat_while_held():
    pad = buttons.PagerInput.__new__(buttons.PagerInput)
    pad.down, pad.fired, pad.quit, pad.on_quit = {}, set(), False, None
    assert [k.name for k in pad.feed([("DOWN", 1)], 0.0)] == ["DOWN"]
    assert [k.repeat for k in pad.feed([], 0.5)] == [True]
    assert pad.feed([], 0.52) == []


def test_every_tone_steps_through_the_buzzer():
    from quartermaster import tones
    for tone in tones.TONES:
        list(sound.steps(tone))
    hz = [round(h) for h, _, _ in sound.steps("siren")]
    assert min(hz) >= 600 and max(hz) <= 1480


class FakeBuzzer:
    def __init__(self):
        self.calls = []

    def present(self):
        return True

    def on(self, hz, level=255):
        self.calls.append(("on", int(hz)))

    def off(self):
        self.calls.append(("off",))


class FakeVibrator:
    def __init__(self):
        self.states = []

    def set(self, on):
        self.states.append(on)


def test_buzzer_player_plays_and_ends_silent():
    buzzer, motor = FakeBuzzer(), FakeVibrator()
    player = sound.BuzzerPlayer(buzzer, motor, sleep=lambda s: None)
    assert player.available()
    run = player.spawn(["buzzer", "-q", "chirp:medium"])
    run.thread.join(2)
    assert run.poll() == 0
    assert buzzer.calls[-1] == ("off",) and motor.states[-1] is False
    assert any(c[0] == "on" for c in buzzer.calls)


def advert(address, data, rssi=-60, address_type=1):
    report = bytes([0, address_type]) + bytes.fromhex(address.replace(":", ""))[::-1] + bytes([len(data)]) + data + \
        struct.pack("b", rssi)
    body = bytes([hci.LE_ADVERTISING_REPORT, 1]) + report
    return bytes([hci.HCI_EVENT_PKT, hci.EVT_LE_META, len(body)]) + body


def test_advertising_reports_become_bluez_style_records():
    data = bytes([2, 1, 6]) + bytes([7, 9]) + b"Flock1" + bytes([3, 3, 0x6F, 0xFD]) + \
        bytes([5, 0xFF, 0x4C, 0x00, 0x12, 0x19])
    packet = advert("B4:1E:52:3A:10:07", data, -71)
    [(address, kind, rssi, raw)] = hci.reports(packet)
    assert hci.address_text(address) == "B4:1E:52:3A:10:07" and rssi == -71 and kind == 1
    ad = hci.parse_ad(raw)
    assert ad["name"] == "Flock1"
    assert ad["uuids"] == ["0000fd6f-0000-1000-8000-00805f9b34fb"]
    assert ad["manufacturer"] == {0x004C: b"\x12\x19"}


class FakeHci:
    def __init__(self, packets):
        self.packets, self.sent = list(packets), []

    def setblocking(self, flag):
        pass

    def send(self, data):
        self.sent.append(data)

    def recv(self, size):
        if not self.packets:
            raise BlockingIOError
        return self.packets.pop(0)

    def fileno(self):
        return 0

    def close(self):
        pass


def test_hci_scanner_keeps_latest_of_each_device(monkeypatch):
    fake = FakeHci([advert("AA:BB:CC:DD:EE:01", bytes([4, 9]) + b"abc", -80),
                    advert("AA:BB:CC:DD:EE:01", b"", -50)])
    monkeypatch.setattr(hci.select, "select", lambda r, w, x, t: (r if fake.packets else [], [], []))
    scanner = hci.HciBleScanner(opener=lambda: fake)
    [record] = scanner.scan()
    assert record["address"] == "AA:BB:CC:DD:EE:01" and record["name"] == "abc" and record["rssi"] == -50
    assert fake.sent[-1] == hci.command(hci.SET_SCAN_ENABLE, b"\x01\x00")
    scanner.close()
    assert fake.sent[-1] == hci.command(hci.SET_SCAN_ENABLE, b"\x00\x00")


def test_listen_hands_networks_and_flock_frames_on():
    got = {"networks": [], "frame": []}
    deep = PagerListen({})
    deep.sinks = {"networks": lambda n, a: got["networks"].append((n, a)), "frame": got["frame"].append}
    deep.monitor = {"interface": "wlan1mon"}
    deep.handle("networks", [{"bssid": "AA"}])
    deep.handle("frame", {"rule": "probe"})
    assert got["networks"][0][1]["interface"] == "wlan1mon" and deep.counts == {"flock": 1, "deauth": 0, "networks": 1}
    assert deep.managed([{"interface": "wlan1mon"}, {"interface": "wlan2"}]) == [{"interface": "wlan2"}]


def beacon(bssid, ssid, channel=6, freq=2437, rssi=-55, privacy=True):
    tap = struct.pack("<BBHI", 0, 0, 13, (1 << 3) | (1 << 5)) + struct.pack("<HHb", freq, 0x00A0, rssi)
    mac = bytes.fromhex(bssid.replace(":", ""))
    head = b"\x80\x00\x00\x00" + b"\xff" * 6 + mac + mac + b"\x00\x00"
    fixed = b"\x00" * 8 + struct.pack("<HH", 100, 0x0011 if privacy else 0x0001)
    ies = bytes([0, len(ssid)]) + ssid.encode() + bytes([3, 1, channel])
    return tap + head + fixed + ies


class FakeMonitorSocket:
    def __init__(self, frames):
        self.frames = list(frames)

    def settimeout(self, value):
        pass

    def recv(self, size):
        if self.frames:
            return self.frames.pop(0)
        raise EOFError


class Outbox:
    def __init__(self):
        self.sent = []

    def send(self, item):
        self.sent.append(item)
        if item[0] == "networks":
            raise BrokenPipeError


def test_monitor_capture_turns_beacons_into_networks(monkeypatch):
    from qmpager import listen
    clock = iter(x * 0.6 for x in range(100))
    monkeypatch.setattr(listen.time, "monotonic", lambda: next(clock))
    sock = FakeMonitorSocket([beacon("AA:BB:CC:00:00:01", "Black Pearl")] * 3)
    out = Outbox()
    try:
        listen.capture(out, "wlan1mon", 4, opener=lambda: sock)
    except EOFError:
        pass
    networks = [item for kind, item in out.sent if kind == "networks"]
    assert networks, out.sent
    [net] = networks[0]
    assert net["bssid"] == "AA:BB:CC:00:00:01" and net["ssid"] == "Black Pearl" and net["channel"] == 6
    assert net["rssi"] == -55.0 and net["security"]


def test_install_swaps_in_the_pager_parts():
    import subprocess
    code = ("import qmpager.__main__ as m; m.install();"
            "from quartermaster import engine, recon_engine, tones;"
            "from qmpager import hci, listen, sound;"
            "assert engine.BleScanner is hci.HciBleScanner and recon_engine.BleScanner is hci.HciBleScanner;"
            "assert listen.PagerListen in engine.Wardrive.__init__.__defaults__ and listen.PagerListen in recon_engine.Recon.__init__.__defaults__;"
            "assert tones.Player is sound.BuzzerPlayer; print('ok')")
    result = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT / "payload" / "quartermaster"),
                            capture_output=True, text=True, env={"QUARTERMASTER_HOME": "/tmp/qm-test", "PATH": "/usr/bin:/bin"})
    assert result.stdout.strip() == "ok", result.stderr


def test_screen_bytes_are_little_endian_rgb565_without_numpy():
    from PIL import Image
    from qmpager import screen
    img = Image.new("RGB", (2, 1))
    img.putdata([(255, 0, 0), (0x12, 0x34, 0x56)])
    data = screen.to_rgb565(img)
    expected = [0xF800, (0x12 >> 3) << 11 | (0x34 >> 2) << 5 | 0x56 >> 3]
    assert data == struct.pack("<2H", *expected)


def test_kernel_filter_keeps_what_the_frame_reader_uses_only():
    from qmpager import listen
    code = listen.program()
    radiotap = bytes((0, 0, 8, 0, 0, 0, 0, 0))

    def frame(fc, addr1, addr2, addr3="000000000000"):
        return radiotap + bytes((fc, 0, 0, 0)) + bytes.fromhex(addr1 + addr2 + addr3) + bytes(2)
    for kept in (0x80, 0x50, 0xC0, 0xA0):
        assert listen.run(code, frame(kept, "ffffffffffff", "112233445566"))
    assert not listen.run(code, frame(0x40, "ffffffffffff", "112233445566"))
    assert not listen.run(code, frame(0xD0, "112233445566", "aabbccddeeff"))
    assert listen.run(code, frame(0x40, "ffffffffffff", "70c94e000001"))
    assert listen.run(code, frame(0xB0, "112233445566", "aabbccddeeff", "70c94e000001"))
    assert not listen.run(code, frame(0x08, "112233445566", "aabbccddeeff"))
    assert listen.run(code, frame(0x08, "112233445566", "70c94e000001"))
    assert listen.run(code, frame(0x88, "b83532000001", "aabbccddeeff"))
    assert not listen.run(code, frame(0xD4, "112233445566", "70c94e000001"))
    assert listen.run(code, bytes((0, 0, 0, 1)) + bytes(300))


class FakeBacklight:
    top = 255

    def __init__(self, level):
        self.value = level

    def present(self):
        return True

    def level(self):
        return self.value

    def set(self, value):
        self.value = value


def test_screen_stays_lit_and_times_out_only_when_asked():
    from qmpager.awake import ScreenKeeper
    now = [0.0]
    light = FakeBacklight(200)
    timeout = [0]
    keeper = ScreenKeeper(light, lambda: timeout[0], clock=lambda: now[0])
    light.value = 40
    keeper.tick()
    assert light.value == 200
    now[0] = 1000
    keeper.tick()
    assert light.value == 200
    timeout[0] = 30
    keeper.tick()
    assert light.value == 0 and keeper.asleep
    assert keeper.touch() is True and light.value == 200
    assert keeper.touch() is False
    keeper.restore()
    assert light.value == 200


def test_the_press_that_wakes_the_screen_does_nothing_else():
    pad = buttons.PagerInput.__new__(buttons.PagerInput)
    pad.down, pad.fired, pad.quit, pad.on_quit = {}, set(), False, None
    pad.clock = lambda: 0.0
    pad.read_events = lambda: [("A", 1)]
    pad.fd = None
    import select as sel
    original = sel.select
    sel.select = lambda r, w, x, t: (r, [], [])
    try:
        pad.on_input = lambda: True
        assert pad.poll(0) == []
        pad.read_events = lambda: [("A", 0)]
        pad.on_input = lambda: False
        assert pad.poll(0) == []
    finally:
        sel.select = original


def test_screen_timeout_is_in_settings_and_defaults_to_never():
    import subprocess
    code = "\n".join([
        "import qmpager.__main__ as m", "m.install()", "from quartermaster import config",
        "assert config.DEFAULTS['screen_timeout'] == 0",
        "assert any(k == 'screen_timeout' for k, *_ in dict(config.SECTIONS)['SCREEN'])",
        "assert config.load('/nonexistent')['screen_timeout'] == 0", "print('ok')"])
    result = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT / "payload" / "quartermaster"),
                            capture_output=True, text=True,
                            env={"QUARTERMASTER_HOME": "/tmp/qm-test", "PATH": "/usr/bin:/bin"})
    assert result.stdout.strip() == "ok", result.stderr


def test_keyboard_moves_like_a_keyboard_and_switches_pages():
    from qmpager.keyboard import Keyboard
    kb = Keyboard()
    assert kb.current() == ("char", "q")
    kb.move("LEFT")
    assert kb.current() == ("char", "p")
    for _ in range(3):
        kb.move("DOWN")
    assert kb.current()[0] == "done"
    kb.col = 0
    assert kb.press() is None and kb.page == "ABC"
    kb.move("UP")
    assert kb.current() == ("char", "Z")
    kb.row, kb.col = 4, 2
    assert kb.press() == ("type", " ")


def test_pager_keyboard_types_deletes_and_saves():
    from qmpager import wide
    from quartermaster.ui import screens
    from quartermaster.ui.keys import Key
    saved = []

    class App:
        def pop(self):
            saved.append("popped")
    app = App()
    app.screen = screens.TextInput("KEY", saved.append, secret=True)
    ui = wide.WideUI()
    ui.handle(Key("ENTER"), app)
    ui.handle(Key("RIGHT"), app)
    ui.handle(Key("ENTER"), app)
    assert app.screen.value == "qw"
    ui.handle(Key("ESC"), app)
    assert app.screen.value == "q"
    ui.handle(Key("TAB"), app)
    assert saved == ["popped", "q"]


class Shell:
    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        code, out = self.answers.get(argv[0], (0, ""))
        return type("Done", (), {"returncode": code, "stdout": out})()


def test_the_monitor_radio_is_made_and_brought_up_when_missing_or_down(tmp_path):
    from qmpager import listen
    net, phys = tmp_path / "net", tmp_path / "phy"
    (phys / "phy1" / "device").mkdir(parents=True)
    (tmp_path / "drivers" / "mt7921u").mkdir(parents=True)
    (phys / "phy1" / "device" / "driver").symlink_to(tmp_path / "drivers" / "mt7921u")
    net.mkdir()
    shell = Shell()
    assert listen.wake("wlan1mon", shell, str(net), str(phys)) == ""
    assert shell.calls[0] == ["iw", "phy", "phy1", "interface", "add", "wlan1mon", "type", "monitor"]
    assert shell.calls[1] == ["ip", "link", "set", "dev", "wlan1mon", "up"]
    (net / "wlan1mon").mkdir()
    (net / "wlan1mon" / "flags").write_text("0x1003\n")
    shell = Shell()
    assert listen.wake("wlan1mon", shell, str(net), str(phys)) == "" and shell.calls == []
    assert "not there" in listen.wake("wlan9mon", Shell({"iw": (1, "")}), str(net), str(tmp_path / "none"))


def test_hopping_favours_1_6_11_and_reaches_every_channel():
    from qmpager import listen
    info = "\n".join(["* 2412.0 MHz [1] (20.0 dBm)", "* 2437 MHz [6] (20.0 dBm)", "* 2462 MHz [11] (20.0 dBm)",
                      "* 2467 MHz [12] (disabled)", "* 5180 MHz [36] (23.0 dBm)", "* 5955 MHz [1] (no IR)",
                      "* 5975 MHz [5] (no IR)", "* 2442 MHz [7] (20.0 dBm)"])
    plan = listen.channel_plan("phy1", Shell({"iw": (0, info)}))
    assert plan == [2412, 2437, 2462, 5180, 5975, 2442]
    steps = listen.rounds(plan, others_each=2)
    first, second = next(steps), next(steps)
    assert first[:3] == second[:3] == [2412, 2437, 2462]
    assert set(first[3:] + second[3:]) == {5180, 5975, 2442}
    assert listen.channel_plan("", Shell()) == list(listen.FALLBACK)


def test_pineap_is_asked_to_hop_fast_and_put_back_after(tmp_path):
    import json
    from qmpager import listen
    marker = str(tmp_path / "notes")
    listing = json.dumps({"interfaces": [{"name": "wlan0mon", "hoprate": 0, "channel": 1},
                                         {"name": "wlan1mon", "hoprate": 1000, "channel": 0}]})
    shell = Shell({"_pineap": (0, listing)})
    hopper = listen.Hopper("wlan1mon", shell)
    assert hopper.pineap() == (1000, 0)
    assert hopper.take(marker)
    assert shell.calls[-1] == ["_pineap", "INTERFACE", "SET", "wlan1mon", "HOP", "fast"]
    shell = Shell()
    listen.restore(shell, marker)
    assert shell.calls == [["_pineap", "INTERFACE", "SET", "wlan1mon", "HOP", "slow"]]
    fixed = Shell({"_pineap": (0, json.dumps([{"interface": "wlan1mon", "hop_rate": "0", "channel": "11"}]))})
    assert listen.Hopper("wlan1mon", fixed).take(marker)
    shell = Shell()
    listen.restore(shell, marker)
    assert shell.calls == [["_pineap", "INTERFACE", "SET", "wlan1mon", "CHANNEL", "11"]]
    fast = Shell({"_pineap": (0, json.dumps({"wlan1mon": {"hoprate": 200, "channel": 0}}))})
    assert listen.Hopper("wlan1mon", fast).take(marker) and len(fast.calls) == 1
    assert not (tmp_path / "notes").exists()
    assert not listen.Hopper("wlan1mon", Shell({"_pineap": (127, "")})).take(marker)


def test_the_radio_is_put_back_as_it_was_found(tmp_path):
    from qmpager import listen
    marker = str(tmp_path / "notes")
    listen.note("raised wlan1mon", marker)
    listen.note("freq wlan1mon 2437", marker)
    shell = Shell()
    listen.restore(shell, marker)
    assert shell.calls == [["iw", "dev", "wlan1mon", "set", "freq", "2437"], ["ip", "link", "set", "dev", "wlan1mon", "down"]]
    assert not (tmp_path / "notes").exists()
    listen.note("made wlan1mon", marker)
    listen.note("raised wlan1mon", marker)
    listen.note("freq wlan1mon 5180", marker)
    shell = Shell()
    listen.restore(shell, marker)
    assert shell.calls == [["iw", "dev", "wlan1mon", "del"]]
    shell = Shell()
    listen.restore(shell, marker)
    assert shell.calls == []


def test_the_payload_puts_the_radio_back_even_after_a_crash(tmp_path):
    import subprocess
    script = (ROOT / "payload" / "quartermaster" / "payload.sh").read_text()
    body = script[script.index("step() {"):script.index("\n}\n", script.index("cleanup() {")) + 3]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("iw", "ip", "uci", "UI_RELEASE", "_pineap"):
        (bin_dir / tool).write_text('#!/bin/sh\necho "%s $*" >> "%s"\n' % (tool, tmp_path / "calls"))
        (bin_dir / tool).chmod(0o755)
    notes = tmp_path / "notes"
    notes.write_text("pineap wlan1mon 1000 0\nraised wlan1mon\nfreq wlan1mon 2412\nfreq wlan1mon 5180\n")
    run = 'QUARTERMASTER_HOME=%s; RADIO_NOTES=%s; LOCK=%s; BISCUIT_RADIO=%s; DISPLAY_SET=0\n%s\ncleanup\n' % (
        tmp_path, notes, tmp_path / "lock", tmp_path / "none", body)
    subprocess.run(["bash", "-c", run], env={"PATH": "%s:/usr/bin:/bin" % bin_dir}, check=True)
    assert (tmp_path / "calls").read_text().splitlines() == ["_pineap INTERFACE SET wlan1mon HOP slow",
                                                            "iw dev wlan1mon set freq 2412",
                                                            "ip link set dev wlan1mon down"]
    assert not notes.exists()


def test_only_the_changed_rows_are_written_to_the_screen(tmp_path):
    from PIL import Image
    from qmpager import screen
    fb = tmp_path / "fb"
    fb.write_bytes(bytes(222 * 480 * 2))
    d = screen.PagerDisplay.__new__(screen.PagerDisplay)
    d.fd = os.open(str(fb), os.O_RDWR)
    d.panel, d.portrait, d.stride, d._last, d._shown = (222, 480), True, 444, None, None
    writes = []
    real = os.write
    d_write = screen.os.write
    screen.os.write = lambda fd, data: writes.append(len(data)) or real(fd, data)
    try:
        img = Image.new("RGB", (480, 222), (10, 20, 30))
        d.show(img)
        img.paste((200, 100, 50), (100, 50, 120, 60))
        d.show(img)
        d.show(img)
    finally:
        screen.os.write = d_write
        os.close(d.fd)
    assert writes[0] == 222 * 480 * 2 and len(writes) == 2 and writes[1] < 30 * 444
    assert fb.read_bytes() == d.frame(img)
    assert screen.changed(b"abcd" * 100, b"abcd" * 100) == (400, 400)
    start, end = screen.changed(b"a" * 1000, b"a" * 500 + b"b" + b"a" * 499)
    assert start <= 500 < end


def test_the_pager_wardrives_wifi_only_from_its_own_radio(monkeypatch):
    import subprocess
    code = ("import qmpager.__main__ as m; m.install();"
            "from qmpager import listen; listen.present = lambda *a, **k: True;"
            "from quartermaster import config, hardware;"
            "names = [e[0] for e in config.SETTINGS];"
            "assert 'ble' not in names and 'live_list' not in names and config.DEFAULTS['ble'] is False;"
            "assert hardware.wifi_adapters()[0]['interface'] == 'wlan1mon';"
            "print('ok')")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT / "payload" / "quartermaster"),
                         capture_output=True, text=True)
    assert out.stdout.strip() == "ok", out.stderr


def test_closing_puts_back_what_the_pager_had_on_its_screen(tmp_path):
    from PIL import Image
    from qmpager import screen
    fb = tmp_path / "fb"
    before = bytes(range(256)) * (222 * 480 * 2 // 256) + bytes(222 * 480 * 2 % 256)
    fb.write_bytes(before)
    d = screen.PagerDisplay.__new__(screen.PagerDisplay)
    d.fd = os.open(str(fb), os.O_RDWR)
    d.panel, d.portrait, d.stride, d._last, d._shown = (222, 480), True, 444, None, None
    d.map = type("Map", (), {"close": lambda self: None})()
    d.found = d.snapshot()
    d.show(Image.new("RGB", (480, 222), (200, 10, 10)))
    assert fb.read_bytes() != before
    d.close()
    assert fb.read_bytes() == before


def test_finish_quits_with_a_thread_left_running(tmp_path):
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import threading, time, sys
        sys.path.insert(0, %r)
        from qmpager import __main__ as m
        m.EXIT_LOG = %r
        threading.Thread(target=time.sleep, args=(60,), name="stuck").start()
        m.finish(0)
    """) % (str(ROOT / "payload" / "quartermaster"), str(tmp_path / "exit.log"))
    done = subprocess.run([sys.executable, "-c", code], timeout=20)
    assert done.returncode == 0
    assert "exit 0 with stuck" in (tmp_path / "exit.log").read_text()


def test_the_pager_has_no_nodes_or_deep_scan_settings_and_never_looks_for_nodes(tmp_path):
    import subprocess
    code = ("import qmpager.__main__ as m; m.install();"
            "from quartermaster import config; from quartermaster.ui import app, screens;"
            "sections = [s for s, _ in config.SECTIONS];"
            "assert 'NODES' not in sections and 'DEEP SCAN' not in sections, sections;"
            "keys = {i[0] for i in screens.Settings().items};"
            "assert not keys & {'nodes', 'flash_node', 'deep_scan', 'direct_scan', 'radio_tuning', 'ble_random', "
            "'gps_power'}, keys;"
            "assert all(config.DEFAULTS[k] is False for k in m.PAGER_OFF);"
            "assert 'Nodes' not in dict((i[0], i[3]) for i in config.SETTINGS)['country'];"
            "nodes = app.NodeManager({}); nodes.start();"
            "assert nodes._thread is None and nodes.in_use() == [] or not nodes.in_use(); nodes.stop();"
            "print('ok')")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT / "payload" / "quartermaster"),
                         capture_output=True, text=True, env=dict(os.environ, QUARTERMASTER_HOME=str(tmp_path)))
    assert out.stdout.strip() == "ok", out.stderr


def test_red_hides_a_drive_alert_before_it_goes_back():
    from quartermaster.ui import screens
    from quartermaster.ui.keys import Key
    from qmpager import wide

    class App:
        screen = screens.Home()
        pressed = []

        def banners(self):
            return ("drive",)

        def banner_key(self, key):
            self.pressed.append(key.name)
            return True
    app, ui = App(), wide.WideUI()
    assert ui.handle(Key("ESC"), app) is True
    assert app.pressed == ["DELETE"]


def test_a_drive_alert_banner_names_the_device_its_grade_and_signal():
    from qmpager import wide
    view = {"alert": {"label": "Flock camera", "name": "Flock-A1B2C3", "confidence": 2}, "category": "flock",
            "fold": 2, "rssi": -71}
    title, detail, right, color = wide.WideUI.drive_banner(view)
    assert title == "Flock camera  x2" and "Flock-A1B2C3" in detail and right == "-71 dBm"
    summary = wide.WideUI.drive_banner({"summary": True, "alert": {}, "category": "axon", "fold": 3,
                                        "kinds": ["axon", "flock"]})
    assert summary[0] == "3 new alerts" and summary[2] == ""


def test_the_panel_always_matches_the_last_frame_whatever_changed(tmp_path):
    import random
    from PIL import Image
    from qmpager import screen
    fb = tmp_path / "fb"
    fb.write_bytes(bytes(222 * 480 * 2))
    d = screen.PagerDisplay.__new__(screen.PagerDisplay)
    d.fd = os.open(str(fb), os.O_RDWR)
    d.panel, d.portrait, d.stride, d._last, d._shown = (222, 480), True, 444, None, None
    rng = random.Random(7)
    img = Image.new("RGB", (480, 222), (0, 0, 0))
    try:
        for _ in range(40):
            x, y = rng.randrange(480), rng.randrange(222)
            img.paste(tuple(rng.randrange(256) for _ in range(3)),
                      (x, y, min(480, x + rng.randrange(1, 200)), min(222, y + rng.randrange(1, 100))))
            d.show(img)
            assert fb.read_bytes() == d.frame(img)
    finally:
        os.close(d.fd)
