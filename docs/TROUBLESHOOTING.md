# Troubleshooting

## Air Plus routing

If audio clips or becomes unexpectedly loud, stop playback and mute. Avoid
full-volume tests. Keep the current installation in place while collecting a
read-only trace from the checkout.

```bash
python3 bin/maintain-stream.py --watch 30 2>&1 | tee airplus-route.txt
journalctl -b -u corebook-speakers-keepalive --no-pager -n 25 -o cat
```

If playback is comfortable, capture idle, quiet music, a small volume change,
mute and the return to idle. The log shows each DAC as `stream/channel`.

| Observation | Meaning |
|---|---|
| `source=0x11 followers=0x22,0x23` in the journal | The keep-alive follows the analog speaker DAC. |
| `source=0x22 followers=0x23` | The keep-alive leaves `0x22` to ALSA. Only `0x23` follows it. |
| `source=undecided` while idle | The diagnostic may need a playback sample. |
| `waiting` during playback | Check for conflicting controls, another active stream, or the initial tag 5 / format `0x0011`. Share the trace instead of forcing a guess. |
| `pcm0p=UNKNOWN` | The status for analog PCM device 0 is missing or unreadable. The writer will not start a new binding. |

The diagnostic reads `/proc` only. It can run alongside a working keep-alive,
so both DACs showing the same stream may be the result of that daemon.
Note which version was running. `0x00` is a valid gain, `0x80` is its mute bit,
and `0x4a` is maximum gain on the tested codec. Mute or stop the player before
restarting the service. Older versions can also mute `0x22` when stopping.

If you still see `maintain-stream issue #3: ... mode=auto` in the journal,
that message alone does not distinguish an installed copy from the trial.
Run `systemctl show -p ExecStart --value corebook-speakers-keepalive` to
check the path. The installed script lives under `/usr/local/lib/corebook-audio/`.
A path under `/run/corebook-airplus-issue3/` means the temporary trial is
still active. Reboot to clear it before updating.

## Quick layer-by-layer check

Run these after a fresh boot if speakers are silent:

```bash
# 1) Did the service run?
systemctl status corebook-speakers
journalctl -u corebook-speakers --no-pager | tail -20

# 2) Did the amplifier respond at boot?
journalctl -b -u corebook-speakers --no-pager -o cat | grep 'PA status'

# 3) Check the DACs and PCM status, without changing volume.
python3 bin/maintain-stream.py --probe

# 4) Is anything actually playing through the right device?
wpctl status          # default sink must be "Ryzen HD Audio Controller Analog Stereo"
```

## Symptoms

### Silent after boot, works after running the script manually
The service ran before your desktop session existed, so the PipeWire resync
step had nothing to talk to — but the retry loop should cover that. Check the
log line `sink resynced for uid ...`. If missing: your user session lives under
a different UID path; adjust `/run/user/*` handling in
`/usr/local/bin/corebook-speakers.sh`.

### Silent after suspend/resume
The resume hook is not installed or failed. It lives in
`/usr/lib/systemd/system-sleep/corebook-audio`. Test with:
pause playback, lower the volume and run `sudo systemctl restart corebook-speakers`.
The restore script can unmute the output.

### Only one channel / very quiet
Check both DAC amps and the selected source (step 3 above). If a channel stays
muted while the desktop shows sound enabled, pause playback, lower the volume
and toggle mute from the desktop. Capture a trace before retrying.

### Headphones work, speakers never do
That's the original bug — you're in the right repo. Headphone path doesn't go
through the SmartPA.

### Speakers work but no volume control changes loudness
Volume slider maps onto DAC amps only after the sink got resynced once.
Toggle mute twice in the audio applet.

## Adapting to another laptop

1. Confirm the codec: `grep -i conexant /proc/asound/card*/codec#*`
   (SN61xx family). Different vendor → different protocol, this repo won't work.
2. Extract *your* firmware: from the Windows driver package take
   `ext-OEM-common.inf`, find key `8022Register,1,<hex...>`, convert hex bytes
   to a file laid out like `firmware/pa8022_fw.hex` (plain hex, any whitespace).
3. PA I²C address may differ (`AMP_ADDR` in `bin/pa-bringup.py`; sweep it by
   polling status `0xD29` per candidate address).
4. Init tables may differ per board — compare against the driver binary's init
   functions if sound still fails.

## Manual full reset (clean slate)

```bash
# stop sound servers so modules can unload
systemctl --user stop pipewire pipewire.socket wireplumber pulseaudio
sudo sh -c 'rmmod snd_hda_intel snd_hda_codec_atihdmi snd_hda_codec_hdmi \
  snd_hda_codec_conexant snd_hda_codec_generic snd_hda_codec snd_hda_core; \
  modprobe snd_hda_intel'
sudo /usr/local/bin/corebook-speakers.sh
```

Note the codec keeps register state across module reloads; only a real power
cycle clears everything.
