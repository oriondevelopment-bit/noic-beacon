# People folders & offline speaker ID

NOIC Beacon keeps a **local friend folder** for each household member and can
recognize them from a short voiceprint computed entirely on-device. Raw
microphone audio is never written to disk after the embedding is extracted.

## Folders

Default location is `people/` next to `grok-spot.db`:

```
~/.local/share/grok-spot/people/<slug>/
  profile.md
  likes.md
  dislikes.md
  schedules.md
  favorites.md
  birthdays-holidays.md
  personal-details.md
  voiceprint.json          # float vectors only
```

On the Echo Spot that is typically `/data/grok-spot/people/<slug>/`.
Override with `memory.people_dir` in `config.yaml`.

`profile.md` holds display name, nicknames, relationship, friend-mode /
preferred vibe, enrollment status, and last seen. The six Markdown files are
plain bullet lists. SQLite `MemoryStore` and `MEMORY.md` stay in sync: creating
a person still upserts the people table, and folder edits are mirrored as
categorized facts.

Upcoming birthdays, holidays, and dated schedule lines (ISO `YYYY-MM-DD`,
`March 3`, `03-03`) within the next 14 days are surfaced in friend-mode context
and on `GET /api/people`.

## Friend mode

Enabled by default (`speaker_id.friend_mode` / `memory.friend_mode`, toggleable
per person). When a speaker is recognized or introduces themselves, Beacon
injects a compact summary of that folder into the Grok Voice session and asks
the model to talk with them like a friend who already knows them, while still
keeping the chosen persona.

Voice tools: `set_active_speaker`, `start_voice_enrollment`,
`update_person_folder`, `inspect_person_folder`, `forget_person_detail`,
`forget_voiceprint`, `delete_person_folder`.

Say things like “remember my voice, I’m Alex”, “I like espresso”, or
“forget that I dislike cilantro”.

## Offline speaker ID (Echo Spot)

Recognition uses `sherpa-onnx` `SpeakerEmbeddingExtractor` (and
`SpeakerEmbeddingManager` inside the helper) in an isolated glibc Python
subprocess — the same pattern as `hardware/echo-spot/kws_worker.py`. Alpine/musl
`run_spot.py` never loads ONNX itself.

Copy the worker next to the KWS helper:

```sh
cp hardware/echo-spot/speaker_id_worker.py /data/grok-spot/speaker_id_worker.py
```

### Recommended model (aarch64, 2 GB RAM)

Lightweight English ERes2Net, **25.3 MB**:

```
URL:  https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx
FILE: 3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx
PATH: /data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx
```

```sh
mkdir -p /data/grok-spot/models
wget -O /data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx
```

(`speaker-recongition-models` is the upstream tag spelling.) Optional slightly
larger English CAM++ (28.2 MB):
`3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx` from the same release.

The helper runs under `/data/grok-spot/glibc-py/bin/python3` (or the
`ld-linux-aarch64.so.1` + `python3.13` fallback used by KWS). `sherpa-onnx`
must already be installed in that glibc prefix, as for keyword spotting.

If `speaker_id.enabled` is false, the backend is `disabled`/`mock`, or the ONNX
file / helper is missing, Beacon continues without crashing. You can still
create folders, pick a speaker in the phone UI, or say “it’s Alice”.

After “Grok” wakes the Spot, ~1.5–3 s of 16 kHz speech is scored
asynchronously so the `hw:0,22` / `hw:0,23` audio path is not blocked.

## Phone UI (`:8742`)

**People & Voices** on `http://grok-spot.local:8742/` (also `noic-beacon.local`):

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/people` | list people, enrollment, active speaker |
| POST | `/api/people` | create folder (`{"name":"Alice"}`) |
| GET | `/api/people/<slug>` | full folder |
| POST | `/api/people/<slug>/category` | add/update/remove item or `friend_mode` |
| POST | `/api/people/<slug>/enroll` | live mic (`{"trigger":"mic"}`) or `pcm16_b64` / `wav_b64` |
| DELETE | `/api/people/<slug>/voiceprint` | drop embeddings |
| POST | `/api/people/<slug>/activate` | set active speaker |
| DELETE | `/api/people/<slug>` | delete folder + voiceprint |

`GET /status` and `GET /api/status` include `active_speaker` and `people_count`.

## Privacy

Voiceprints are numerical embeddings stored only on the device. Do not commit
real names, personal details, or `voiceprint.json` files. Tests use fictional
Alice / Bob.
