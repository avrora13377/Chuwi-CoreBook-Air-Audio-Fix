#!/usr/bin/env python3
"""Chuwi CoreBook Air Plus SN6180 speaker keep-alive (issue #3).

No arguments, --probe and --watch SECONDS only read /proc. The original
systemd unit passes an interval (0.2) to start the actual writer.
"""
import argparse
import os
import re
import signal
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path

VENDOR, SUBSYSTEM = 0x14F120D1, 0x20147054
ANALOG, LEFT, RIGHT = 0x11, 0x22, 0x23
NIDS = (ANALOG, LEFT, RIGHT)
MAX_GAIN = 0x4A
PVERSION, VERB_WRITE = 0x80044810, 0xC0084811
GET_FMT, GET_CONV, GET_AMP = 0xA00, 0xF06, 0xB00
SET_FMT, SET_CONV, SET_AMP = 0x200, 0x706, 0x300
STOP = False


def stop(*_):
    global STOP
    STOP = True


def log(message):
    print(message, flush=True)


@dataclass(frozen=True)
class Dac:
    stream: int
    channel: int
    left: int
    right: int
    controls: tuple = ()
    device: bool = False

    @property
    def speaker(self):
        return any(re.search(r'\bSpeaker Playback (Volume|Switch)$', name)
                   for name in self.controls)

    @property
    def managed(self):
        return bool(self.controls or self.device)

    @property
    def gain(self):
        return min(self.left & 0x7F, self.right & 0x7F)

    @property
    def muted(self):
        return bool((self.left | self.right) & 0x80)


def identity(text):
    def field(name):
        values = re.findall(rf'^{name}:[ \t]*(0x[0-9a-fA-F]+|\d+)[ \t]*$', text, re.MULTILINE)
        if len(values) != 1 or len(values[0]) > 10:
            return None
        return int(values[0], 16 if values[0].startswith('0x') else 10)
    return field('Vendor Id'), field('Subsystem Id'), field('Address')


def find_codec(root=Path('/proc/asound')):
    matches = []
    for path in sorted(root.glob('card[0-9]*/codec#*')):
        card = re.fullmatch(r'card(\d+)', path.parent.name)
        dev = re.fullmatch(r'codec#(\d+)', path.name)
        if not card or not dev:
            continue
        try:
            ids = identity(path.read_text(errors='replace'))
        except OSError:
            continue
        addr = int(dev[1])
        if ids == (VENDOR, SUBSYSTEM, addr) and 0 <= addr <= 15:
            matches.append((path, f'/dev/snd/hwC{card[1]}D{addr}', addr))
    if len(matches) != 1:
        raise OSError(f'expected one SN6180 14f120d1:20147054, found {len(matches)}. '
                      'Check /proc/asound permissions and model.')
    return matches[0]


def parse_nodes(text, addr):
    """Treat incomplete reads as errors, never as silence or a default gain."""
    if identity(text) != (VENDOR, SUBSYSTEM, addr):
        raise OSError('codec identity changed or incomplete')
    nodes = {}
    for block in re.split(r'(?m)(?=^Node )', text):
        header = re.match(r'^Node (0x[\da-fA-F]+) \[Audio Output\]', block)
        if not header:
            continue
        nid = int(header[1], 16)
        if nid not in NIDS:
            continue
        conv = re.findall(r'Converter:\s*stream=(\d+),\s*channel=(\d+)\b', block)
        amp = re.findall(r'Amp-Out vals:\s*\[(0x[\da-fA-F]{1,2})\s+'
                         r'(0x[\da-fA-F]{1,2})\]', block)
        if nid in nodes or len(conv) != 1 or len(amp) != 1:
            raise OSError(f'bad converter or amp data on {nid:#04x}')
        stream, channel = map(int, conv[0])
        left, right = (int(value, 16) for value in amp[0])
        if max(stream, channel) > 15 or max(left & 127, right & 127) > MAX_GAIN:
            raise OSError(f'invalid stream/channel/gain on {nid:#04x}')
        controls = tuple(re.findall(r'Control:\s*name="([^"]+)"', block))
        if block.count('Control:') != len(controls):
            raise OSError(f'incomplete control on {nid:#04x}')
        nodes[nid] = Dac(stream, channel, left, right, controls, 'Device:' in block)
    if len(nodes) != len(NIDS):
        raise OSError('missing SN6180 output nodes')
    return nodes


def pcm_state(card):
    """Only PCM 0 playback on the same analog card. Exclude capture and HDMI."""
    states = []
    for path in sorted(card.glob('pcm0p/sub[0-9]*/status')):
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        state = re.search(r'^state:\s*([A-Z]+)\b', text, re.MULTILINE)
        if state:
            states.append(state[1])
        elif text.strip() == 'closed':
            states.append('CLOSED')
    for playing in ('RUNNING', 'DRAINING'):
        if playing in states:
            return playing
    return states[0] if states else 'UNKNOWN'


def playing(state):
    return state in ('RUNNING', 'DRAINING')


def targets(source):
    if source == ANALOG:
        return (LEFT, RIGHT)
    if source == LEFT:
        return (RIGHT,)
    return ()


def choose(nodes, pcm, requested=None, locked=None):
    """Prefer speaker mixer ownership. Never promote our own copy on 0x22."""
    a, b, r = (nodes[n] for n in NIDS)
    if r.managed:
        return None, '0x23 has an ALSA control or PCM device'
    if a.speaker and b.speaker:
        return None, 'both DACs have Speaker controls'
    speaker = ANALOG if a.speaker else LEFT if b.speaker else None
    if requested and speaker and requested != speaker:
        return None, 'manual source conflicts with Speaker controls'
    if not (requested or speaker) and locked == LEFT and a.stream:
        # A mirror of 0x22 only writes 0x23. Activity on 0x11 is new evidence.
        return None, '0x11 became active without clear speaker ownership'
    source = requested or speaker or locked
    if source:
        reason = 'manual' if requested else 'Speaker control' if speaker else 'latched'
    else:
        # Step 8 seeds tag 5 on both I2S DACs even in silence.
        if not playing(pcm):
            return None, 'waiting for analog PCM playback'
        if bool(a.stream) == bool(b.stream):
            return None, 'ambiguous streams. Check the speaker controls'
        source = ANALOG if a.stream else LEFT
        reason = 'candidate based on one active DAC and PCM playback'
    src = nodes[source]
    if source == ANALOG and b.managed:
        return None, '0x22 is managed by ALSA'
    if not src.speaker and any('Headphone' in name or 'Line Out' in name for name in src.controls):
        return None, 'non-speaker route'
    if src.channel != 0 and not (locked or requested or speaker):
        return None, 'source is not on channel 0'
    return source, reason


def describe(nodes, pcm, source, reason):
    dac = f'{source:#04x}' if source else 'undecided'
    fields = [f'pcm0p={pcm} source={dac} ({reason})']
    for nid in NIDS:
        d = nodes[nid]
        controls = ','.join(d.controls) or '-'
        fields.append(f'{nid:#04x}={d.stream}/{d.channel} '
                      f'amp={d.left:02x},{d.right:02x} controls={controls} device={int(d.device)}')
    return ' | '.join(fields)


def read_snapshot(path, addr):
    return parse_nodes(path.read_text(errors='replace'), addr), pcm_state(path.parent)


def probe(seconds, requested):
    path, _, addr = find_codec()
    log(f'Read-only SN6180 issue #3 | kernel={os.uname().release} | {path} | '
        f'vendor={VENDOR:#x} subsystem={SUBSYSTEM:#x}')
    start = time.monotonic()
    previous = None
    conflict = False
    while not STOP:
        nodes, pcm = read_snapshot(path, addr)
        source, reason = choose(nodes, pcm, requested)
        conflict = source is None and (requested is not None or nodes[RIGHT].managed
                                        or nodes[ANALOG].speaker or nodes[LEFT].speaker)
        status = describe(nodes, pcm, source, reason)
        elapsed = time.monotonic() - start
        if status != previous:
            log(f'{elapsed:5.1f}s {status}')
            previous = status
        if elapsed >= seconds:
            break
        time.sleep(min(0.25, seconds - elapsed))
    log('Read-only check finished. No hwdep device opened.')
    return 2 if conflict else 0


def pack(nid, verb, param=0):
    return (nid << 24) | (verb << 8) | param


class Codec:
    """Linux-only boundary. The read-only modes never construct this class."""

    def __init__(self, path):
        import fcntl
        self.ioctl = fcntl.ioctl
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.ioctl(self.fd, PVERSION, struct.pack('I', 0))
            if self.verb(0, 0xF00) != VENDOR:
                raise OSError('hwdep vendor mismatch')
        except BaseException:
            self.close()
            raise

    def verb(self, nid, verb, param=0):
        data = struct.pack('II', pack(nid, verb, param), 0)
        result = struct.unpack('II', self.ioctl(self.fd, VERB_WRITE, data))[1]
        if result == 0xFFFFFFFF:
            raise OSError(f'HDA command {nid:#04x}/{verb:#05x} failed')
        return result

    def close(self):
        os.close(self.fd)


def valid_format(fmt):
    # PCM stereo, 16/20/24/32 bits, no reserved bit or reserved multiplier.
    return (0 <= fmt <= 0x7FFF and (fmt & 0xF) == 1 and not (fmt & 0x80)
            and 1 <= (fmt >> 4) & 7 <= 4 and (fmt >> 11) & 7 <= 3)


class Follower:
    """A fixed route per codec session, with protection for ALSA-owned DACs."""

    def __init__(self, codec, requested=None):
        self.codec = codec
        self.requested = requested
        self.source = None
        self.candidate = None
        self.owned = {}
        self.last_message = None

    def report(self, msg):
        if self.last_message != msg:
            log(msg)
            self.last_message = msg

    def write(self, nid, verb, value):
        if nid not in targets(self.source) or verb not in (SET_AMP, SET_CONV, SET_FMT):
            raise ValueError('refusing to write outside the selected follower route')
        self.codec.verb(nid, verb, value)

    def release(self, nodes):
        """Mute only followers we claimed and still recognize. Never touch a new owner."""
        for nid, tag in list(self.owned.items()):
            d = nodes[nid]
            if d.managed or d.stream not in (0, tag):
                del self.owned[nid]
                continue
            self.write(nid, SET_AMP, 0xB080)
            self.write(nid, SET_CONV, 0)
            del self.owned[nid]

    def seeded(self, nid, d):
        # pa-bringup.py step 8 leaves this exact assignment even with no PCM.
        return (d.stream == 5 and d.channel == int(nid == RIGHT)
                and self.codec.verb(nid, GET_FMT) == 0x11)

    def current(self, src, fmt):
        read = self.codec.verb
        return (not STOP and read(self.source, GET_CONV) == src.stream << 4
                and read(self.source, GET_FMT) == fmt
                and read(self.source, GET_AMP, 0xA000) == src.left
                and read(self.source, GET_AMP, 0x8000) == src.right)

    def tick(self, nodes, pcm):
        selected, why = choose(nodes, pcm, self.requested, self.source)
        if selected != self.source:
            self.release(nodes)
            self.source = None
            if selected is not None:
                # Reject transient snapshots during setup and resume.
                key = (selected, nodes[selected].stream)
                if self.candidate != key:
                    self.candidate = key
                    self.report(f'checking source={selected:#04x} ({why})')
                    return
                self.source = selected
            self.candidate = None
        if not self.source:
            self.candidate = None
            self.report(f'waiting: {why}')
            return

        src = nodes[self.source]
        prefix = f'source={self.source:#04x}'
        confirmed = bool(src.speaker or self.requested)
        if self.source == LEFT and not confirmed and not src.managed and self.seeded(LEFT, src):
            self.release(nodes)
            self.report('waiting: 0x22 still looks like the boot assignment')
            return
        if not playing(pcm) or not src.stream or src.channel != 0:
            if confirmed and pcm == 'CLOSED':
                for nid in targets(self.source):
                    if self.seeded(nid, nodes[nid]):
                        self.owned[nid] = 5
            self.release(nodes)
            self.report(f'{prefix} idle (pcm0p={pcm}, stream={src.stream}, ch={src.channel})')
            return

        dests = targets(self.source)
        for nid in dests:
            d = nodes[nid]
            foreign = d.stream not in (0, src.stream, self.owned.get(nid))
            if d.managed or (foreign and not (confirmed and self.seeded(nid, d))):
                # Do not seize a competing stream, including during a route change.
                self.release(nodes)
                self.report(f'{prefix} waiting: busy DAC {nid:#04x}')
                return

        fmt = self.codec.verb(self.source, GET_FMT)
        if not valid_format(fmt):
            self.release(nodes)
            self.report(f'{prefix} unsupported PCM format {fmt:#x}')
            return

        level = src.gain | (0x80 if src.muted else 0)
        for nid in dests:
            d = nodes[nid]
            channel = int(nid == RIGHT)
            rebind = (d.stream != src.stream or d.channel != channel
                      or self.codec.verb(nid, GET_FMT) != fmt)
            self.owned[nid] = src.stream
            if rebind:
                # Mute before attaching, including on recovery after a parser reset.
                self.write(nid, SET_AMP, 0xB080)
                self.write(nid, SET_FMT, fmt)
                self.write(nid, SET_CONV, (src.stream << 4) | channel)
            if rebind or (d.left, d.right) != (level, level):
                if not src.muted and not self.current(src, fmt):
                    self.write(nid, SET_AMP, 0xB080)
                    self.report(f'{prefix} source changed, waiting for next sample')
                    return
                self.write(nid, SET_AMP, 0xB000 | level)
        self.report(f'{prefix} followers={",".join(hex(n) for n in dests)} '
                    f'stream={src.stream} fmt={fmt:#06x} gain={src.gain:#04x} mute={src.muted}')


def run(interval, requested):
    failures = 0
    while not STOP:
        try:
            path, hwdep, addr = find_codec()
            read_snapshot(path, addr)  # validate all nodes before opening the device
            codec = Codec(hwdep)
            follower = Follower(codec, requested)
            try:
                log(f'maintain-stream issue #3: {hwdep} mode={hex(requested) if requested else "auto"}')
                while not STOP:
                    follower.tick(*read_snapshot(path, addr))
                    failures = 0
                    time.sleep(interval)
            finally:
                try:
                    if follower.owned:
                        nodes, _ = read_snapshot(path, addr)
                        follower.release(nodes)
                except OSError as exc:
                    log(f'cleanup skipped or incomplete: {exc}')
                finally:
                    codec.close()
        except OSError as exc:
            if STOP:
                break
            failures += 1
            log(f'maintain-stream: {exc} (attempt {failures})')
            if failures >= 30:
                return 1
            for _ in range(20):
                if STOP:
                    break
                time.sleep(0.1)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('interval', nargs='?', type=float,
                        help='start the writer, polling every 0.05 to 2 seconds')
    parser.add_argument('--source', choices=('auto', '0x11', '0x22'),
                        default=os.environ.get('COREBOOK_DAC_SOURCE', 'auto'),
                        help='default: COREBOOK_DAC_SOURCE or auto')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--probe', action='store_true', help='show one read-only snapshot (default)')
    mode.add_argument('--watch', type=int, metavar='SECONDS', help='read-only changes for 1 to 300 s')
    args = parser.parse_args(argv)
    if args.source not in ('auto', '0x11', '0x22'):
        parser.error('invalid COREBOOK_DAC_SOURCE')
    requested = None if args.source == 'auto' else int(args.source, 16)
    if args.watch is not None and not 1 <= args.watch <= 300:
        parser.error('--watch must be 1 to 300 seconds')
    if args.interval is not None and (
        args.probe or args.watch is not None or not 0.05 <= args.interval <= 2
    ):
        parser.error('supply only a valid interval for the writer, or use a read-only mode')
    if not sys.platform.startswith('linux'):
        parser.error('live diagnostics and playback require Linux')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if args.interval is None:
        try:
            return probe(args.watch or 0, requested)
        except OSError as exc:
            print(f'Probe failed: {exc}', file=sys.stderr)
            return 1
    return run(args.interval, requested)


if __name__ == '__main__':
    sys.exit(main())
