"""patch/btmeta.c: with Bluetooth on, /tmp/q2-bt/nowplaying holds the record q2mpris sends (patch/mpris.c, whose
test/mpris.py writes the same lines), written whole when the track, the status or the position changes."""
import ctypes as C
import struct

import pytest

from conftest import O, Config, Files
from test_headset import links, status_callback, stock_status  # noqa: F401
from test_onlinematch import Queue, records  # noqa: F401  the play queue and its songs

FILE = '/tmp/q2-bt/nowplaying'
OFF = b'status=Stopped\ntitle=Q2 Pod\n'
PLAYING, PAUSED = 2, 3  # mclGetPlayStatus
ARTIST = 'Tran' + 'é' * 97  # 'Tran' and 100 é cut at 199 bytes, then back to a whole character


def record(status, position, now, title='Moment s Notice', track=1):
    return (f'status={status}\ntitle={title}\nartist={ARTIST}\nalbum=Blue Train\ngenre=Jazz\n'
            f'duration=200000\ntrack={track}\nposition={position}\nnow={now}\n').encode()


@pytest.mark.parametrize('stale', [200, 293])
def test_the_record_is_written_whole_on_a_change(fw, mcl, records, stale):
    files, now = Files(fw), {'ms': 10000, 'status': PLAYING, 'sec': 5}
    fw.mock('time_now_ms', lambda *_: now['ms'])
    fw.mock('fw_clock_gettime', lambda which, t, *_: struct.pack_into('<qq', (C.c_char * 16).from_address(t), 0,
                                                                        now['ms'] // 1000, now['ms'] % 1000 * 1000000))
    fw.mock('mclGetPlayStatus', lambda *_: now['status'])
    fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(s, struct.pack('<i', now['sec']), 4)
            and C.memmove(t, struct.pack('<i', now.get('total', 200)), 4) and 0)
    info = fw.var('fw_ctx_g_play_id3_info', C.c_char * 2716)
    for field, text in ((O['ID3_TITLE'], 'Moment\x02s Notice'), (O['ID3_ARTIST'], 'Tran' + 'é' * 100),
                        (O['ID3_ALBUM'], 'Blue Train'), (0x604, 'Jazz')):
        C.memmove(C.addressof(info) + field, text.encode() + b'\0', len(text.encode()) + 1)
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A/01 Blue Train.flac'), records.song(b'/mnt/mmc/A/02 Moment.flac')])
    bt = fw.var('g_bluetoothflag', C.c_ubyte)
    poll, seek = fw.fn('btmeta_poll', None), fw.fn('btmeta_seek', None, C.c_int)

    def look(ms=250, **change):
        now.update(change)
        now['ms'] += ms
        poll()
        return files.files.pop(FILE, None)

    assert look() is None  # Bluetooth off
    links(fw, (3, HOME))
    bt.value = 1
    files.fail_rename = True
    assert look(ms=0) is None
    files.fail_rename = False
    fw.fn('btmeta_refresh', None)()
    assert FILE not in files.files
    poll()
    assert files.files.pop(FILE) == record('Playing', 5000, 10250)  # retry the same slot
    mcl.pos = 1
    assert b'position=0\n' in (look(ms=250) or b'')
    mcl.pos = 0
    seek(5)
    fw.fn('btmeta_refresh', None)()
    assert FILE not in files.files
    poll()
    assert files.files.pop(FILE) == record('Playing', 5000, 10500)
    assert look(ms=100) is None  # four a second at most
    assert look(ms=1900, sec=7) is None  # playing on as expected
    assert look(sec=12) == record('Playing', 12000, 12750)  # a seek
    assert look(status=PAUSED) == record('Paused', 12000, 13000)
    assert look(ms=5000) is None  # paused: the position stays
    seek(60)
    assert look() == record('Paused', 60000, 18250)  # stock still reports 12 until Play
    assert look() is None
    assert look(status=PLAYING, sec=60) == record('Playing', 60000, 18750)
    info[O['ID3_TITLE']] = b'\0'
    mcl.pos = 1
    assert look(sec=60, total=0) == record('Playing', 0, 19000, title='02 Moment.flac', track=2).replace(b'200000', b'0')  # no title: the file's name
    bt.value = 0
    assert look() == OFF
    bt.value = 1
    assert look(sec=0, total=200) == record('Playing', 0, 19500, title='02 Moment.flac', track=2)  # written again on Bluetooth's return

    # At track start the new title may still have the old running clock.
    changed = fw.fn('btmeta_refresh', None)
    mcl.pos = 0
    now.update(sec=4)
    changed()
    assert FILE not in files.files
    poll()
    first = record('Playing', 0, 19500, title='01 Blue Train.flac')
    assert files.files.pop(FILE) == first.replace(b'duration=200000', b'duration=0')
    assert look() is None
    assert look(sec=0) is None  # elapsed can reset before duration
    paused = look(status=PAUSED, sec=4)
    assert paused and b'duration=0\n' in paused and b'position=0\n' in paused
    new = look(status=PLAYING, sec=0, total=293)
    assert new and b'duration=293000\n' in new
    # A replacement queue can start at the same index.
    Queue(fw, mcl, [records.song(b'/mnt/mmc/B/Fresh.flac')])
    mixed = look(sec=4)
    assert mixed and b'title=Fresh.flac' in mixed and b'duration=0\n' in mixed and b'position=0\n' in mixed
    assert look(ms=1500, sec=5) == record('Playing', 5000, 22250, title='Fresh.flac').replace(b'200000', b'293000')
    # A transient unavailable clock followed by the previous duration.
    Queue(fw, mcl, [records.song(b'/mnt/mmc/C/Next.flac')])
    unknown = look(sec=60, total=0)
    assert unknown and b'duration=0\n' in unknown
    assert look(sec=5, total=293) is None
    assert look(sec=0, total=210) is not None
    # Two replacements with identical displayed fields must still settle on time.
    Queue(fw, mcl, [records.song(b'/mnt/mmc/D/Same.flac')])
    assert look(sec=2, status=PAUSED) is not None
    Queue(fw, mcl, [records.song(b'/mnt/mmc/E/Same.flac')])
    assert look() is None
    assert look(ms=1250) is None
    resolved = look()
    assert resolved and b'duration=210000\n' in resolved

    # The previous song's duration can change while an atomic write fails.
    files.fail_rename = True
    assert look(sec=60, total=293, status=PLAYING) is None
    files.fail_rename = False
    Queue(fw, mcl, [records.song(b'/mnt/mmc/F/New.flac')])
    assert b'position=0\n' in (look() or b'')
    # A failed first fresh record must leave the guard active for a retry.
    files.fail_rename = True
    assert look(sec=0, total=300) is None
    files.fail_rename = False
    assert look(sec=60, total=293) is None
    assert look(sec=2, total=0, status=PAUSED) is not None
    assert b'position=2000\n' in (look(ms=1500) or b'')

    # Skip again before a failed fresh clock can be published.
    assert look(sec=1, total=200, status=PLAYING)
    Queue(fw, mcl, [records.song(b'/mnt/mmc/G/B.flac')])
    assert b'position=0\n' in (look() or b'')
    files.fail_rename = True
    assert look(total=293) is None
    files.fail_rename = False
    assert look(total=200) is None  # stale again before the second skip
    Queue(fw, mcl, [records.song(b'/mnt/mmc/H/C.flac')])
    assert b'duration=0\n' in (look(total=stale) or b'')
    # A new segment can share both the file and the queue slot.
    path = b'/mnt/mmc/Full.flac'
    Queue(fw, mcl, [records.song(path, cue=(0, 200))])
    assert look(sec=60, total=200, status=PAUSED)
    seek(42)
    assert b'position=42000\n' in (look() or b'')
    Queue(fw, mcl, [records.song(path, cue=(0, 300))])
    assert b'position=0\n' in (look() or b'')
    assert b'position=1000\n' in (look(sec=1, total=300) or b'')

    # Reconnect while still paused. A subsequent Play and Pause with Bluetooth off
    # must retire the old seek even if the same song is selected on reconnect.
    seek(42)
    assert b'position=42000\n' in look()
    bt.value = 0
    assert look() == OFF
    bt.value = 1
    changed()
    assert b'position=42000\n' in look(ms=0)
    bt.value = 0
    assert look(status=PLAYING, sec=51) == OFF
    assert look(status=PAUSED, sec=52) is None
    bt.value = 1
    changed()
    assert b'position=52000\n' in look(ms=0)


CAR, HOME = '1A:2B:3C:4D:5E:6F', 'AA:BB:CC:DD:EE:FF'


class Receiver:
    """Read the shared record published by the UI for both AVRCP paths."""
    def __init__(self, fw, **config):
        self.fw, self.now = fw, 10000
        self.config, self.files = Config(fw, **config), Files(fw)
        fw.mock('time_now_ms', lambda *_: self.now)
        fw.mock('mclGetPlayStatus', lambda *_: PLAYING)
        fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(t, struct.pack('<i', 200), 4) and 0)
        info = fw.var('fw_ctx_g_play_id3_info', C.c_char * 2716)
        for field, text in ((O['ID3_TITLE'], b'Moment s Notice'), (O['ID3_ARTIST'], b'John Coltrane'),
                            (O['ID3_ALBUM'], b'Blue Train'), (0x604, b'Jazz')):
            C.memmove(C.addressof(info) + field, text + b'\0', len(text) + 1)
        fw.var('g_bluetoothflag', C.c_ubyte).value = 1

    def track_starts(self):
        self.fw.fn('btmeta_refresh', None)()
        assert FILE not in self.files.files

    def poll(self, ms=250):
        self.now += ms
        self.fw.fn('btmeta_poll', None)()
        return self.files.files.pop(FILE, None)


def named(record):
    return any(word in record for word in (b'Moment', b'Coltrane', b'Blue Train', b'Jazz', b'200000'))


def test_hide_track_info_on_switch_seek_and_skip(fw, mcl, records, stock_status):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    Queue(fw, mcl, [records.song(b'/mnt/mmc/First.flac'), records.song(b'/mnt/mmc/Private.flac')])
    links(fw, (3, HOME))
    assert named(r.poll())
    links(fw, (3, CAR))
    notify = status_callback(fw)
    notify(3, CAR.encode(), None, None)
    hidden = b'status=Playing\ntitle=Q2 Pod\nartist=\nalbum=\ngenre=\nduration=0\ntrack=0\n'
    assert r.poll(ms=1).startswith(hidden)
    fw.fn('btmeta_seek', None, C.c_int)(42)
    assert r.poll().startswith(hidden + b'position=42000\n')
    mcl.pos = 1
    info = fw.var('fw_ctx_g_play_id3_info', C.c_char * 2716)
    C.memmove(C.addressof(info) + O['ID3_TITLE'], b'Private\0', 8)
    r.track_starts()
    r.track_starts()  # coalesced, no write until the next UI pass
    assert r.poll(ms=1).startswith(hidden + b'position=0\n')
    assert r.poll(ms=1500).startswith(hidden)  # the settled clock must still hide the tags
    links(fw, (5, CAR))  # no address while connecting
    r.track_starts()
    assert r.poll(ms=1) is None
    links(fw, (3, HOME))
    notify(3, HOME.encode(), None, None)
    assert b'title=Private\n' in r.poll(ms=1)


def test_a_track_start_before_the_link_poll_uses_the_new_receivers_setting(fw):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    links(fw, (3, HOME))
    assert named(r.poll())
    links(fw, (3, CAR))
    r.track_starts()
    assert not named(r.poll(ms=1))
    assert r.poll() is None


@pytest.mark.parametrize('devices', [(), ((5, CAR),), ((3, CAR), (3, HOME)), ((3, HOME), (5, CAR))])
def test_only_one_known_receiver_may_see_tags(fw, devices):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    links(fw, (3, HOME))
    assert named(r.poll())
    links(fw, *devices)
    assert not named(r.poll())
    links(fw, (3, HOME))
    assert named(r.poll())


def test_link_change_during_read_retries_on_the_next_pass(fw):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    links(fw, (3, HOME))
    assert named(r.poll())

    def switch(*_):
        links(fw, (3, CAR))
        r.track_starts()
        return PLAYING

    fw.mock('mclGetPlayStatus', switch)
    assert r.poll() is None
    fw.mock('mclGetPlayStatus', lambda *_: PLAYING)
    assert not named(r.poll(ms=1))


def test_paused_seek_survives_reindex_and_delayed_clock(fw, mcl, records):
    r = Receiver(fw)
    links(fw, (3, HOME))
    song = b'/mnt/mmc/B.flac'
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A.flac'), records.song(song)])
    mcl.pos = 1
    status, sec = PAUSED, 12
    fw.mock('mclGetPlayStatus', lambda *_: status)
    fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(s, struct.pack('<i', sec), 4) and
            C.memmove(t, struct.pack('<i', 200), 4) and 0)
    r.poll()
    seek = fw.fn('btmeta_seek', None, C.c_int)
    seek(42)
    assert b'position=42000\n' in r.poll()
    Queue(fw, mcl, [records.song(song)])
    mcl.pos = 0
    assert b'position=42000\n' in r.poll()
    status = PLAYING
    assert b'position=42000\n' in r.poll()
    assert b'position=12000\n' in r.poll(ms=2000)
    status = PAUSED
    seek(42)
    assert b'position=42000\n' in r.poll()
    sec = 53  # a quick Play and Pause between polls
    assert b'position=53000\n' in r.poll()


@pytest.mark.parametrize('capture', [True, False])
def test_failed_clock_read_does_not_erase_paused_seek(fw, mcl, records, capture):
    r = Receiver(fw)
    links(fw, (3, HOME))
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A.flac')])
    fw.mock('mclGetPlayStatus', lambda *_: PAUSED)
    valid = True

    def clock(s, t, *_):
        if not valid:
            return -1
        C.memmove(s, struct.pack('<i', 12), 4)
        C.memmove(t, struct.pack('<i', 200), 4)
        return 0

    fw.mock('player_playtime_and_length', clock)
    r.poll()
    valid = not capture
    fw.fn('btmeta_seek', None, C.c_int)(42)
    valid = True
    assert b'position=42000\n' in r.poll()
    for valid in (capture, True):
        rec = r.poll()
        assert not rec or b'position=42000\n' in rec


def test_receiver_change_during_close_cancels_publication(fw):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    links(fw, (3, HOME))
    assert named(r.poll())

    def switch(*args):
        links(fw, (3, CAR))
        fw.fn('btmeta_refresh', None)()
        return r.files.fclose(*args)

    fw.mock('fw_fclose', switch)
    info = fw.var('fw_ctx_g_play_id3_info', C.c_char * 2716)
    C.memmove(C.addressof(info) + O['ID3_TITLE'], b'Private\0', 8)
    assert r.poll() is None
    fw.mock('fw_fclose', r.files.fclose)
    assert b'title=Q2 Pod\n' in r.poll(ms=1)


@pytest.mark.parametrize('paused', [False, True])
def test_skip_to_a_duplicate_queue_entry(fw, mcl, records, paused):
    r = Receiver(fw)
    links(fw, (3, HOME))
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A.flac') for _ in range(2)])
    fw.mock('mclGetPlayStatus', lambda *_: PAUSED if paused else PLAYING)
    fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(s, struct.pack('<i', 70), 4) and
            C.memmove(t, struct.pack('<i', 200), 4) and 0)
    assert named(r.poll())
    if paused:
        fw.fn('btmeta_seek', None, C.c_int)(42)
        assert b'position=42000\n' in r.poll()
    mcl.pos = 1
    r.track_starts()
    assert b'track=2\nposition=0\n' in r.poll()


def test_link_change_and_rename_share_a_lock(fw, stock_status):
    r = Receiver(fw, BTH1A2B3C4D5E6F=1)
    links(fw, (3, HOME))
    held, commits, locks = [], [], []
    fw.mock('fw_pthread_mutex_lock', lambda lock, *_: locks.append(lock) or held.append(lock) or 0)
    fw.mock('fw_pthread_mutex_unlock', lambda lock, *_: held.remove(lock) or 0)
    fw.mock('fw_rename', lambda *args: commits.append(held[:]) or r.files.rename(*args))
    assert named(r.poll())
    assert not held and len(commits[0]) == 1
    locks.clear()
    links(fw, (3, CAR))
    status_callback(fw)(3, CAR.encode(), None, None)
    assert not held and locks == commits[0] * 2
    assert not named(r.poll(ms=1))
    # Two overlapping callbacks must both finish before a visible record can commit.
    link = fw.fn('btmeta_link', None, C.c_int)
    link(1)
    link(1)
    links(fw, (3, HOME))
    link(0)
    assert r.poll() is None
    link(0)
    assert named(r.poll(ms=1))


@pytest.mark.parametrize('hidden', [True, False])
def test_skip_while_the_previous_clock_is_still_visible(fw, mcl, records, hidden):
    r = Receiver(fw, BTH1A2B3C4D5E6F=int(hidden))
    links(fw, (3, CAR))
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A.flac'), records.song(b'/mnt/mmc/B.flac')])
    sec, total = (2, 200) if hidden else (70, 200)
    fw.mock('mclGetPlayStatus', lambda *_: PLAYING if hidden else PAUSED)
    fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(s, struct.pack('<i', sec), 4) and
            C.memmove(t, struct.pack('<i', total), 4) and 0)
    assert r.poll()
    mcl.pos = 1
    r.track_starts()
    r.files.fail_rename = True
    assert r.poll(ms=1) is None
    r.files.fail_rename = False
    assert b'position=0\n' in r.poll()
    if not hidden:
        fw.fn('btmeta_seek', None, C.c_int)(42)
        assert b'duration=0\ntrack=2\nposition=42000\n' in r.poll()
        sec, total = 0, 293
        assert b'duration=293000\ntrack=2\nposition=42000\n' in r.poll()


def test_power_off_withdraws_visible_record_if_rename_fails(fw):
    r = Receiver(fw)
    links(fw, (3, HOME))
    fw.fn('btmeta_poll', None)()
    assert named(r.files.files[FILE])
    fw.var('g_bluetoothflag', C.c_ubyte).value = 0
    fw.fn('btmeta_refresh', None)()
    r.files.fail_rename = True
    fw.fn('btmeta_poll', None)()
    assert FILE not in r.files.files
    r.files.fail_rename = False
    assert r.poll() is None
    assert r.poll() is None


@pytest.mark.parametrize('action', ['resume', 'reconnect', 'quick', 'offline'])
def test_paused_seek_before_the_first_clock_after_a_skip(fw, mcl, records, action):
    r = Receiver(fw)
    links(fw, (3, HOME))
    Queue(fw, mcl, [records.song(b'/mnt/mmc/A.flac'), records.song(b'/mnt/mmc/B.flac')])
    sec, total, status = 70, 200, PAUSED
    fw.mock('mclGetPlayStatus', lambda *_: status)
    fw.mock('player_playtime_and_length', lambda s, t, *_: C.memmove(s, struct.pack('<i', sec), 4) and
            C.memmove(t, struct.pack('<i', total), 4) and 0)
    assert r.poll()
    mcl.pos = 1
    r.track_starts()
    assert b'position=0\n' in r.poll()
    bt = fw.var('g_bluetoothflag', C.c_ubyte)
    if action == 'offline':
        bt.value = 0
        assert r.poll() == OFF
    fw.fn('btmeta_seek', None, C.c_int)(42)
    if action != 'offline':
        assert b'position=42000\n' in r.poll()
    if action == 'reconnect':
        bt.value = 0
        assert r.poll() == OFF
    bt.value = 1
    status = PLAYING if action == 'resume' else PAUSED
    sec, total = (53 if action == 'quick' else 0), 293
    expected = 53 if action == 'quick' else 42
    assert f'position={expected}000\n'.encode() in r.poll()
    sec = 57
    assert b'position=57000\n' in r.poll()


def bluetooth_page(fw):
    from test_nav_painters import MINIMAL, settings_page
    ui, win, view, settings, build = settings_page(fw, MINIMAL, 'bluetooth_page', 'scroll_view_bluetooth', 7)
    fw.mock('stock_btrows_trampoline', build)
    fw.var('bt_linkstatus', C.c_ubyte).value = 1
    return ui, win, view


@pytest.mark.parametrize('hidden', [True, False])
def test_a_track_start_between_two_clicks_does_not_leave_the_wrong_title(fw, hidden):
    from test_nav_painters import click
    ui, win, view = bluetooth_page(fw)
    r = Receiver(fw, BTH1A2B3C4D5E6F=int(hidden))
    links(fw, (3, CAR))
    r.poll()
    fw.mock('write_int_config', lambda v, section, key, *_: r.config.values.update({C.string_at(key): str(v).encode()}) or 0)
    fw.fn('ringnav_btrows', C.c_int, C.c_void_p, C.c_void_p)(win.addr, None)
    item = view.children[8]
    click(ui, item)
    r.track_starts()
    click(ui, item)
    restored = r.poll(ms=1)
    if hidden:
        assert restored is None
    else:
        assert named(restored)
    assert r.poll() is None


def test_the_row_turns_it_on_and_off_for_the_device_connected(fw):
    from test_nav_painters import click, label_of, switch
    ui, win, view = bluetooth_page(fw)
    r = Receiver(fw)
    write = lambda v, section, key, *_: r.config.values.update({C.string_at(key): str(v).encode()}) or 0  # noqa: E731
    fw.mock('write_int_config', write)
    links(fw, (3, CAR))
    r.poll()
    fw.fn('ringnav_btrows', C.c_int, C.c_void_p, C.c_void_p)(win.addr, None)
    item = view.children[8]
    assert ui.text(label_of(item)) == 'Hide Track Info' and switch(item) == 'switch_off' and item.box[3] == 78
    assert ui.text(label_of(view.children[9])) == 'Headset Button Test'
    click(ui, item)
    assert switch(item) == 'switch_on' and r.config.values[b'BTH1A2B3C4D5E6F'] == b'1'
    assert not named(r.poll(ms=1))
    click(ui, item)
    assert switch(item) == 'switch_off' and r.config.values[b'BTH1A2B3C4D5E6F'] == b'0'
    assert named(r.poll(ms=1))
    fw.mock('write_int_config', lambda *_: -1)  # the switch never says more than was saved
    click(ui, item)
    assert switch(item) == 'switch_off' and named(r.poll())  # restore after failed save
    links(fw)  # gone with the page still open
    fw.mock('write_int_config', write)
    click(ui, item)
    assert switch(item) == 'switch_off' and r.config.values[b'BTH1A2B3C4D5E6F'] == b'0'


def test_no_row_without_a_connected_device_s_address(fw):
    ui, win, view = bluetooth_page(fw)
    Receiver(fw)
    links(fw, (5, CAR))
    fw.fn('ringnav_btrows', C.c_int, C.c_void_p, C.c_void_p)(win.addr, None)
    assert not any(ui.text(w) == 'Hide Track Info' for w in view.walk())


@pytest.mark.parametrize('fault', ['open', 'rename', 'unlink'])
def test_hide_does_not_leave_a_public_record_on_write_failure(fw, fault):
    from test_nav_painters import click, switch
    ui, win, view = bluetooth_page(fw)
    r = Receiver(fw)
    links(fw, (3, CAR))
    poll = fw.fn('btmeta_poll', None)
    poll()
    assert named(r.files.files[FILE])
    fw.mock('write_int_config', lambda v, section, key, *_: r.config.values.update({C.string_at(key): str(v).encode()}) or 0)
    fw.fn('ringnav_btrows', C.c_int, C.c_void_p, C.c_void_p)(win.addr, None)
    item = view.children[8]
    if fault == 'unlink':
        fw.mock('fw_unlink', lambda *_: -1)
        r.files.errno()[0] = 13
        click(ui, item)
        assert switch(item) == 'switch_off' and named(r.files.files[FILE])
        return
    if fault == 'open':
        fw.mock('fw_fopen', lambda p, m, *a: 0 if C.string_at(p).endswith(b'nowplaying.tmp') else r.files.fopen(p, m, *a))
    r.files.fail_rename = fault == 'rename'
    click(ui, item)
    assert switch(item) == 'switch_on' and FILE not in r.files.files
    for _ in range(16):
        r.now += 250
        poll()
        assert FILE not in r.files.files
    fw.mock('fw_fopen', r.files.fopen)
    r.files.fail_rename = False
    assert b'title=Q2 Pod\n' in r.poll()
