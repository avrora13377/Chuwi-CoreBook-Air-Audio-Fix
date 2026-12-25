#!/usr/bin/env python3
"""Offline SN6180 regression tests. No /dev, root, audio or extra packages required."""
import contextlib
import importlib.util
import io
import os
import struct
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'bin' / 'maintain-stream.py'
spec = importlib.util.spec_from_file_location('keepalive', SCRIPT)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

A, L, R = 0x11, 0x22, 0x23
SPK = ('Speaker Playback Volume', 'Speaker Playback Switch')
PLAY, IDLE = 'RUNNING', 'CLOSED'


def dac(stream=0, channel=0, gain=0x20, controls=(), device=False):
    return m.Dac(stream, channel, gain, gain, controls, device)


def legacy():
    return {A: dac(5, 0, 0x3D, SPK), L: dac(0, 0, 0x80), R: dac(0, 0, 0x80)}


def fedora(controls=SPK):
    # The before/after traces in #3 confirm both Speaker controls on 0x22.
    return {A: dac(0, 0, 0x4A), L: dac(5, 0, 0, controls), R: dac(5, 1, 0)}


def dump(nodes, addr=0, vendor='0x14f120d1', sub='0x20147054'):
    lines = ['Codec: Conexant SN6180', f'Address: {addr}', f'Vendor Id: {vendor}',
             f'Subsystem Id: {sub}', 'Revision Id: 0x100001']
    for nid, d in nodes.items():
        lines.append(f'Node {nid:#04x} [Audio Output] wcaps 0xc1d: Stereo Amp-Out R/L')
        for control in d.controls:
            lines += [f'  Control: name="{control}", index=0, device=0',
                      '    ControlAmp: chs=3, dir=Out, idx=0, ofs=0']
        if d.device:
            lines.append('  Device: name="SN6180 Analog", type="Audio", device=0')
        lines += ['  Amp-Out caps: ofs=0x4a, nsteps=0x4a, stepsize=0x03, mute=1',
                  f'  Amp-Out vals: [0x{d.left:02x} 0x{d.right:02x}]',
                  f'  Converter: stream={d.stream}, channel={d.channel}']
        if nid == A:
            lines += ['Node 0x12 [Beep Generator Widget] wcaps 0x70000c: Mono Amp-Out',
                      '  Amp-Out vals: [0x00]']
    return '\n'.join(lines) + '\n'


class FakeCodec:
    """Apply writes to the next /proc sample, including the daemon's own copies."""

    def __init__(self, nodes):
        self.nodes = nodes.copy()
        self.formats = {A: 0x31, L: 0x31, R: 0x31}
        self.writes = []
        self.closed = False

    def close(self):
        self.closed = True

    def verb(self, nid, verb, param=0):
        d = self.nodes[nid]
        if verb == m.GET_CONV:
            return d.stream << 4 | d.channel
        if verb == m.GET_FMT:
            return self.formats[nid]
        if verb == m.GET_AMP:
            return {0xA000: d.left, 0x8000: d.right}[param]
        if nid == A or d.managed:
            raise AssertionError(f'write to managed 0x{nid:x}')
        self.writes.append((nid, verb, param))
        if verb == m.SET_FMT:
            self.formats[nid] = param
        elif verb == m.SET_CONV:
            self.nodes[nid] = replace(d, stream=param >> 4, channel=param & 15)
        elif verb == m.SET_AMP:
            if param & 0xFF00 != 0xB000:
                raise AssertionError('not a stereo output-amp command')
            self.nodes[nid] = replace(d, left=param & 255, right=param & 255)
        else:
            raise AssertionError('unexpected verb')
        return 0


class Offline(unittest.TestCase):
    def setUp(self):
        m.STOP = False
        self.logger = mock.patch.object(m, 'log').start()
        self.addCleanup(mock.patch.stopall)

    def start(self, nodes, requested=None):
        self.codec = FakeCodec(nodes)
        self.f = m.Follower(self.codec, requested)
        self.tick()
        self.assertEqual(self.codec.writes, [], 'no write on a single snapshot')
        self.tick()
        return self.codec

    def tick(self, pcm=PLAY):
        self.f.tick(self.codec.nodes.copy(), pcm)


class ParserTests(Offline):
    def test_roundtrip_dumps(self):
        for nodes in (legacy(), fedora(), fedora(())):
            nodes[A] = replace(nodes[A], device=True)
            self.assertEqual(m.parse_nodes(dump(nodes), 0), nodes)

    def test_wrong_device_or_duplicate_identity(self):
        for text in (dump(legacy(), sub='0x27821221'), dump(fedora(), vendor='0x12345678'),
                     dump(legacy(), addr=2), dump(legacy()) + 'Address: 0\n'):
            with self.assertRaises(OSError):
                m.parse_nodes(text, 0)

    def test_invalid_or_partial_data_is_never_default_gain(self):
        text = dump(fedora())
        for before, after in [('0x4a 0x4a', '0x4a'), ('[0x4a', '[0xff'),
                              ('[0x4a', '[0x4b'), ('[Audio Output]', '[Audio Input]'),
                              ('stream=5', 'stream=16'), ('channel=1', 'channel=16'),
                              ('Amp-Out vals:', 'omitted:'), ('Converter:', 'xxx:'),
                              ('Control: name=', 'Control: corrupt=')]:
            with self.subTest(case=before), self.assertRaises(OSError):
                m.parse_nodes(text.replace(before, after, 1), 0)
        with self.assertRaises(OSError):
            m.parse_nodes(text + text[text.index('Node 0x23'):], 0)

    def test_find_codec_uses_card_and_address(self):
        with tempfile.TemporaryDirectory() as root:
            top = Path(root)
            card = top / 'card12'
            card.mkdir()
            (card / 'codec#0').write_text(dump(legacy(), sub='0x27821221'))
            (card / 'codec#1').write_text(dump(fedora(), addr=2))
            (card / 'codec#2').write_text(dump(fedora(), addr=2))
            (card / 'codec#2.bak').write_text(dump(fedora(), addr=2))
            self.assertEqual(m.find_codec(top), (card / 'codec#2', '/dev/snd/hwC12D2', 2))
            (card / 'codec#1').write_text(dump(fedora(), addr=1))
            with self.assertRaises(OSError):
                m.find_codec(top)
            with self.assertRaises(OSError):
                m.find_codec(card)

    def test_pcm_playback_state(self):
        with tempfile.TemporaryDirectory() as root:
            card = Path(root)
            for name in ('pcm0c', 'pcm1p'):
                path = card / name / 'sub0'
                path.mkdir(parents=True)
                (path / 'status').write_text('state: RUNNING\n')
            self.assertEqual(m.pcm_state(card), 'UNKNOWN')
            path = card / 'pcm0p' / 'sub0'
            path.mkdir(parents=True)
            for value in ('closed', 'PREPARED', 'SUSPENDED', 'XRUN', 'DRAINING', 'RUNNING'):
                data = value if value == 'closed' else f'state: {value}\nowner_pid: 123'
                (path / 'status').write_text(data)
                self.assertEqual(m.pcm_state(card), value.upper())
            (path / 'status').write_text('closed\n')
            (path.parent / 'sub1').mkdir()
            (path.parent / 'sub1' / 'status').write_text('state: RUNNING\n')
            self.assertEqual(m.pcm_state(card), PLAY)


class RouteTests(Offline):
    def test_issue_3_fedora_trial_from_idle_through_volume_changes(self):
        # Reduced from the Fedora 45 service log in issue #3. Tag 5 remains
        # on 0x22 even when the analog PCM is closed.
        nodes = fedora()
        nodes[R] = dac(0, 0, 0x80)
        c = self.codec = FakeCodec(nodes)
        self.f = m.Follower(c)
        self.tick(IDLE)
        self.tick(IDLE)
        self.assertEqual(self.f.source, L)
        self.assertEqual(c.writes, [])
        for gain in (0x05, 0x31, 0x2A, 0x00, 0x3E, 0x44, 0x2D):
            c.nodes[L] = dac(5, 0, gain, SPK)
            self.tick()
            self.assertEqual(c.nodes[R], dac(5, 1, gain))
            self.assertEqual(c.nodes[A], nodes[A])
        self.assertEqual([w for w in c.writes if w[1] == m.SET_CONV],
                         [(R, m.SET_CONV, 0x51)])
        self.f.release(c.nodes.copy())
        self.assertEqual(c.nodes[R], dac(0, 0, 0x80))
        self.assertEqual({w[0] for w in c.writes}, {R})

    def test_original_route_after_boot_pause_and_restart(self):
        # Step 8 of pa-bringup seeds both outputs before 0x11 starts.
        nodes = {A: dac(0, 0, 0x14, SPK), L: dac(5), R: dac(5, 1)}
        c = self.codec = FakeCodec(nodes)
        c.formats.update({L: 0x11, R: 0x11})
        self.f = m.Follower(c)
        self.tick(IDLE)
        self.tick(IDLE)
        for stream in (5, 7):
            c.nodes[A] = dac(stream, 0, 0x14, SPK)
            self.tick()
            self.assertEqual(self.f.source, A)
            for nid, channel in ((L, 0), (R, 1)):
                self.assertEqual(c.nodes[nid], dac(stream, channel, 0x14))
                self.assertEqual(c.formats[nid], c.formats[A])
            c.nodes[A] = nodes[A]
            self.tick(IDLE)
            self.assertTrue(all(c.nodes[n].muted and c.nodes[n].stream == 0 for n in (L, R)))

    def test_legacy_rebind_order_and_idempotence(self):
        c = self.start(legacy())
        for nid, channel in ((L, 0), (R, 1)):
            self.assertEqual([w[1:] for w in c.writes if w[0] == nid], [
                (0x300, 0xB080), (0x200, 0x31), (0x706, 0x50 + channel), (0x300, 0xB03D)])
        c.writes.clear()
        for _ in range(10):
            self.tick()
        self.assertEqual(c.writes, [])

    def test_reported_fedora_values_with_and_without_mixer_names(self):
        for controls in (SPK, ()):
            c = self.start(fedora(controls))
            self.assertEqual(self.f.source, L)
            self.assertFalse(c.writes)
            c.nodes[L] = dac(5, 0, 0x2B, controls)
            self.tick()
            c.nodes[L] = dac(5, 0, 0, controls)
            self.tick()
            self.assertEqual(c.writes, [(R, 0x300, 0xB02B), (R, 0x300, 0xB000)])
            self.tick(IDLE)
            self.assertEqual(c.writes[-2:], [(R, 0x300, 0xB080), (R, 0x706, 0)])
            self.tick()
            self.f.release(c.nodes.copy())
            self.assertEqual({w[0] for w in c.writes}, {R})
            self.assertEqual(c.nodes[L], fedora(controls)[L])

    def test_fedora_changes_and_cleanup_never_write_left(self):
        c = self.start(fedora())
        c.nodes[R] = dac()
        c.nodes[L] = dac(7, 0, 0x2B, SPK)
        c.formats[L] = 0x4011
        self.tick()
        self.assertEqual(c.nodes[R], dac(7, 1, 0x2B))
        self.assertEqual(c.formats[R], 0x4011)
        c.nodes[L] = dac(0, 0, 0x80, SPK)
        self.tick()
        self.f.release(c.nodes)
        self.assertEqual({w[0] for w in c.writes}, {R})

    def test_wait_on_bootstrap_5_no_pcm(self):
        for pcm in ('UNKNOWN', 'PAUSED', IDLE, 'PREPARED', 'SUSPENDED', 'XRUN'):
            c = FakeCodec(fedora(()))
            f = m.Follower(c)
            for _ in range(5):
                f.tick(c.nodes, pcm)
            self.assertIsNone(f.source)
            self.assertFalse(c.writes)

    def test_ambiguous_routes_cannot_write(self):
        for right in (dac(5, 1), dac(5, 1, controls=SPK)):
            for a, b in ((dac(5), dac(5)), (dac(), dac()), (dac(2), dac(5)),
                         (dac(5, controls=SPK), dac(5, controls=SPK)),
                         (dac(5), dac(device=True)), (dac(5, 1), dac()),
                         (dac(5, controls=('Headphone Playback Volume',)), dac())):
                c = self.start({A: a, L: b, R: right})
                self.assertFalse(c.writes)
                self.assertIsNone(self.f.source)

    def test_explicit_source_respects_managed_dacs(self):
        for nodes, requested in ((fedora(), A), (legacy(), L),
                                 ({**legacy(), A: dac(5, controls=('Headphone Playback Volume',))}, A),
                                 ({**legacy(), L: dac(device=True)}, A),
                                 ({**fedora(), R: dac(controls=('PCM Playback Switch',))}, L)):
            self.assertFalse(self.start(nodes, requested).writes)
        c = self.start({A: dac(5), L: dac(5), R: dac()}, L)
        self.assertEqual({w[0] for w in c.writes}, {R})
        c = self.start({A: dac(5), L: dac(5, gain=0x11), R: dac()}, A)
        self.assertEqual({w[0] for w in c.writes}, {L, R})

    def test_legacy_does_not_follow_its_own_stream_after_pause(self):
        c = self.start({**legacy(), A: dac(5)})
        c.nodes[A] = dac()
        self.tick()
        self.assertEqual(self.f.source, A)
        self.assertEqual([c.nodes[n].stream for n in (L, R)], [0, 0])
        c.nodes[A] = dac(6)
        self.tick()
        self.assertEqual(c.nodes[R].stream, 6)
        self.assertEqual(self.f.source, A)

    def test_speaker_control_resolves_equal_tags(self):
        for source in (A, L):
            nodes = {A: dac(5), L: dac(5), R: dac(5, 1)}
            nodes[source] = replace(nodes[source], controls=SPK)
            self.start(nodes)
            self.assertEqual(self.f.source, source)

    def test_topology_change_relinquishes_new_alsa_owner(self):
        c = self.start(legacy())
        c.writes.clear()
        c.nodes.update(fedora())
        self.tick()
        self.tick()
        self.assertEqual(self.f.source, L)
        self.assertFalse(any(nid == L for nid, _, _ in c.writes))


class SafetyTests(Offline):
    def test_seeded_boot_stream_can_be_replaced_when_speaker_is_known(self):
        for owner in (A, L):
            nodes = {A: dac(), L: dac(5), R: dac(5, 1)}
            nodes[owner] = dac(7, 0, 0x18, SPK)
            self.codec = FakeCodec(nodes)
            self.f = m.Follower(self.codec)
            for dest in m.targets(owner):
                self.codec.formats[dest] = 0x11
            self.tick()
            self.tick()
            self.assertEqual(self.f.source, owner)
            for dest in m.targets(owner):
                self.assertEqual(self.codec.nodes[dest].stream, 7)
                self.assertEqual(self.codec.formats[dest], 0x31)

    def test_cold_idle_only_releases_proven_boot_followers(self):
        for owner in (A, L):
            nodes = {A: dac(), L: dac(5), R: dac(5, 1)}
            nodes[owner] = replace(nodes[owner], controls=SPK)
            self.codec = FakeCodec(nodes)
            self.codec.formats = {A: 0x31, L: 0x11, R: 0x11}
            self.f = m.Follower(self.codec)
            for _ in range(3):
                self.tick(IDLE)
            self.assertEqual({w[0] for w in self.codec.writes}, set(m.targets(owner)))
            self.assertTrue(all(self.codec.nodes[n].muted for n in m.targets(owner)))

    def test_unmanaged_boot_format_is_not_sufficient_even_if_pcm_runs(self):
        self.codec = FakeCodec(fedora(()))
        self.codec.formats[L] = 0x11
        self.codec.nodes[R] = dac()
        self.f = m.Follower(self.codec)
        for _ in range(10):
            self.tick()
        self.assertFalse(self.codec.writes)
        self.assertLessEqual(self.logger.call_count, 2)
        self.codec.formats[L] = 0x31
        self.tick()
        self.assertEqual(self.codec.nodes[R].stream, 5)

    def test_new_analog_stream_cancels_unconfirmed_left_mirror(self):
        c = self.start(fedora(()))
        c.nodes[A] = dac(6)
        self.tick()
        self.assertIsNone(self.f.source)
        self.assertTrue(c.nodes[R].muted)
        self.assertEqual({w[0] for w in c.writes}, {R})

    def test_lower_gain_and_either_mute_bit_win(self):
        for source in (A, L):
            c = self.start(legacy() if source == A else fedora())
            for left, right, expected in ((0x41, 0x13, 0x13), (0x82, 0x03, 0x82),
                                          (0x4A, 0x80, 0x80), (0x00, 0x00, 0x00)):
                c.nodes[source] = replace(c.nodes[source], left=left, right=right)
                self.tick()
                for nid in m.targets(source):
                    self.assertEqual((c.nodes[nid].left, c.nodes[nid].right), (expected, expected))

    def test_steady_stream_recovers_format_amp_and_channel_drift(self):
        c = self.start(legacy())
        for corrupt in ('format', 'gain', 'channel', 'stream'):
            c.writes.clear()
            if corrupt == 'format':
                c.formats[R] = 0x11
            else:
                changes = {'gain': {'left': 0x04}, 'channel': {'channel': 0},
                           'stream': {'stream': 0}}
                c.nodes[R] = replace(c.nodes[R], **changes[corrupt])
            self.tick()
            self.assertEqual({w[0] for w in c.writes}, {R})
            self.assertEqual(c.nodes[R], dac(5, 1, 0x3D))
            self.assertEqual(c.formats[R], 0x31)

    def test_quiet_on_stale_snapshot_before_unmute(self):
        for reason in ('gain', 'stream', 'format', 'mute', 'stop'):
            c = self.start(fedora())
            c.nodes[R] = dac()
            snap = c.nodes.copy()
            if reason == 'gain':
                c.nodes[L] = replace(c.nodes[L], right=1)
            elif reason == 'mute':
                c.nodes[L] = replace(c.nodes[L], left=0x80)
            elif reason == 'stream':
                c.nodes[L] = replace(c.nodes[L], stream=4)
            elif reason == 'format':
                c.formats[R] = 0
                original = c.verb

                def race(n, v, p=0, c=c, original=original):
                    if v == m.SET_FMT:
                        c.formats[L] = 0x4011
                    return original(n, v, p)
                c.verb = race
            else:
                m.stop()
            self.f.tick(snap, PLAY)
            self.assertTrue(c.nodes[R].muted, reason)
            m.STOP = False

    def test_supported_and_malformed_formats(self):
        for fmt in (0x11, 0x21, 0x31, 0x41, 0x4011, 0x4031, 0x831):
            self.assertTrue(m.valid_format(fmt), hex(fmt))
        for fmt in (0x0, 0x01, 0x10, 0x13, 0x51, 0x91, 0xFFFF, 0xFFFFFFFF, 0x8011, 0x2011):
            self.assertFalse(m.valid_format(fmt), hex(fmt))
        c = self.start(legacy())
        c.formats[A] = 0xFFFF
        c.writes.clear()
        self.tick()
        self.assertTrue(all(c.nodes[n].muted and not c.nodes[n].stream for n in (L, R)))
        self.assertFalse(any(v == m.SET_FMT for _, v, _ in c.writes))

    def test_foreign_stream_is_left_alone(self):
        c = self.start(legacy())
        c.nodes[L] = dac(7, 0, 0x30)
        c.writes.clear()
        self.tick()
        self.assertFalse(any(nid == L for nid, _, _ in c.writes))
        self.assertEqual(c.nodes[L], dac(7, 0, 0x30))
        self.assertTrue(c.nodes[R].muted)

    def test_guard_rejects_source_or_unrelated_writes(self):
        self.start(fedora())
        for nid, verb in ((A, m.SET_CONV), (L, m.SET_AMP), (R, 0x705), (0x1B, 0x520)):
            with self.assertRaises(ValueError):
                self.f.write(nid, verb, 0)
        self.assertFalse(m.targets(None))

    def test_no_guess_when_candidate_disappears(self):
        self.codec = FakeCodec(fedora(()))
        self.f = m.Follower(self.codec)
        self.tick()
        self.tick(IDLE)
        self.tick()
        self.assertIsNone(self.f.source)
        self.assertEqual(self.codec.writes, [])


class InterfaceTests(Offline):
    def test_hwdep_word_encoding(self):
        self.assertEqual(m.pack(L, m.SET_CONV, 0x50), 0x22070650)
        self.assertEqual(m.pack(R, m.SET_FMT, 0x4031), 0x23024031)
        self.assertEqual(m.pack(R, m.SET_AMP, 0xB080), 0x2303B080)
        self.assertEqual(m.pack(A, m.GET_AMP, 0xA000), 0x110BA000)

    def test_hwdep_lifetime_and_error_sentinel(self):
        fcntl = mock.MagicMock()
        fcntl.LOCK_NB, fcntl.LOCK_EX = 4, 2
        with mock.patch.dict(sys.modules, {'fcntl': fcntl}), \
             mock.patch.object(m.os, 'open', return_value=33), \
             mock.patch.object(m.os, 'close') as close, \
             mock.patch.object(m.os, 'O_CLOEXEC', 0, create=True), \
             mock.patch.object(m.os, 'O_NOFOLLOW', 0, create=True):
            for value in (0, 0xFFFFFFFF):
                fcntl.ioctl.side_effect = [bytes(4), struct.pack('II', 0, value)]
                with self.assertRaises(OSError):
                    m.Codec('fake')
            self.assertEqual(close.call_count, 2)
            fcntl.ioctl.side_effect = [bytes(4), struct.pack('II', 0, m.VENDOR),
                                       struct.pack('II', 0, 0x31)]
            codec = m.Codec('fake')
            self.assertEqual(codec.verb(L, m.GET_FMT), 0x31)
            fcntl.ioctl.assert_called_with(33, 0xC0084811, struct.pack('II', 0x220A0000, 0))
            codec.close()
            self.assertEqual(close.call_count, 3)

    def test_actual_proc_probe_never_opens_hwdep(self):
        with tempfile.TemporaryDirectory() as root:
            top = Path(root)
            card = top / 'card1'
            (card / 'pcm0p' / 'sub0').mkdir(parents=True)
            (card / 'pcm0p' / 'sub0' / 'status').write_text('state: RUNNING\n')
            (card / 'codec#0').write_text(dump(fedora()))
            with mock.patch.object(m, 'find_codec', return_value=m.find_codec(top)), \
                 mock.patch.object(m, 'Codec', side_effect=AssertionError('hwdep opened')), \
                 mock.patch.object(m.os, 'uname', return_value=mock.Mock(release='fixture'),
                                   create=True), mock.patch.object(m.sys, 'platform', 'linux'), \
                 mock.patch.object(m.signal, 'signal'), mock.patch.dict(os.environ, {}, clear=True):
                for args in ([], ['--probe'], ['--source', '0x22', '--watch', '1']):
                    with mock.patch.object(m.time, 'monotonic', side_effect=[0, 0, 1]), \
                         mock.patch.object(m.time, 'sleep'):
                        self.assertEqual(m.main(args), 0)
                data = str(self.logger.call_args_list)
                self.assertIn('source=0x22', data)
                self.assertIn('0x23=5/1', data)
                self.assertNotIn('owner_pid', data)
                self.assertEqual(m.main(['--probe', '--source', '0x11']), 2)

    def test_cli_rejects_bad_options_and_does_not_run_on_probe_failure(self):
        with mock.patch.object(m, 'run') as writer, mock.patch.object(m.signal, 'signal'), \
             mock.patch.object(m.sys, 'platform', 'linux'), mock.patch.dict(os.environ, {}, clear=True), \
             contextlib.redirect_stderr(io.StringIO()):
            for args in (['nan'], ['-1'], ['3'], ['0.2', '--probe'], ['--watch', '0'],
                         ['--watch', '301'], ['--source', '0x23']):
                with self.assertRaises(SystemExit):
                    m.main(args)
            with mock.patch.dict(os.environ, {'COREBOOK_DAC_SOURCE': 'bad'}), \
                 self.assertRaises(SystemExit):
                m.main(['0.2'])
            with mock.patch.object(m.sys, 'platform', 'win32'), self.assertRaises(SystemExit):
                m.main([])
            with mock.patch.object(m, 'find_codec', side_effect=OSError('not found')):
                self.assertEqual(m.main(['--probe']), 1)
            writer.assert_not_called()
            with mock.patch.dict(os.environ, {'COREBOOK_DAC_SOURCE': '0x22'}):
                m.main(['0.2'])
                writer.assert_called_once_with(0.2, L)

    def test_session_reconnect_resets_route_and_sigterm_releases_followers(self):
        first, second = FakeCodec(legacy()), FakeCodec(fedora())
        connected = []

        def connect(_):
            codec = first if not connected else second
            connected.append(codec)
            return codec

        def read(*_):
            if connected and connected[-1] is first and first.writes and not first.closed:
                raise OSError('simulated suspend')
            if first.closed:
                return second.nodes.copy(), PLAY
            return first.nodes.copy(), PLAY

        sleeps = iter(range(50))

        def sleep(_):
            next(sleeps)  # Bound the test even if a future regression prevents shutdown.
            if connected and connected[-1] is second and self.logger.call_args and \
                    'followers=0x23' in self.logger.call_args.args[0]:
                m.stop()

        with mock.patch.object(m, 'find_codec', return_value=('proc', 'hw', 0)), \
             mock.patch.object(m, 'read_snapshot', side_effect=read), \
             mock.patch.object(m, 'Codec', side_effect=connect), \
             mock.patch.object(m.time, 'sleep', side_effect=sleep):
            self.assertEqual(m.run(0.2, None), 0)
        self.assertEqual(connected, [first, second])
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(second.writes, [(R, 0x300, 0xB080), (R, 0x706, 0)])

    def test_retry_limit_and_interrupt(self):
        with mock.patch.object(m, 'find_codec', side_effect=OSError('offline')) as find, \
             mock.patch.object(m.time, 'sleep') as sleep:
            self.assertEqual(m.run(0.2, None), 1)
            self.assertEqual(find.call_count, 30)
            sleep.side_effect = m.stop
            self.assertEqual(m.run(0.2, None), 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
