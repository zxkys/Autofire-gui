# rkbx_cue_bridge

Bridges rekordbox hot-cue points to Synesthesia scene changes over OSC —
by reading rekordbox's memory (via rkbx_link), not the screen.

```
rekordbox ──memory──> rkbx_link ──OSC──> rkbx_cue_bridge ──OSC──> Synesthesia
```

Name a hot cue `S#2` in rekordbox. When the playhead crosses it, the bridge
sends `/playlist/position 2` to Synesthesia, jumping to the 2nd scene in
your Synesthesia playlist.

## Cue naming convention

Name a hot cue (the cue's name/comment field in rekordbox) one of:

- `S#2`, `S2`, `s # 2` — jump to playlist scene 2
- `Scene 5`, `scene5` — jump to playlist scene 5

Any cue whose name doesn't match this pattern (e.g. `00:04`, `#breakdown`)
is simply ignored — no scene change. Capitalisation and spaces don't matter.

## Requirements

- **rkbx_link** (https://github.com/grufkork/rkbx_link) — reads rekordbox's
  live playhead position. Paid license for current rekordbox versions.
- **Synesthesia Pro** — OSC input requires a Pro license.
- **Python** with `python-osc`:

  ```
  pip install python-osc
  ```

## One-time setup

### 1. Export your rekordbox collection to XML

In rekordbox: **File > Export Collection in xml format**. Save it
somewhere stable. This file holds every track's cue names and times.

Re-export whenever you add tracks or rename cues.

### 2. Configure rkbx_link

In rkbx_link's `config` file:
- Set `keeper.rekordbox_version` to your rekordbox version
- Enable OSC: `osc.enabled true`
- Make sure the master deck's time + track messages are on:
  `osc.msg.master/time true` and the master track-info messages
- Note `osc.destination` (default `127.0.0.1:4460`) — the bridge listens there

### 3. Configure Synesthesia

- Synesthesia **Settings > OSC**: turn **Input** on, note the **Input Port**
- Build a **scene playlist** in Synesthesia and order your scenes — playlist
  position 1, 2, 3… is what `S#1`, `S#2`, `S#3` will jump to

### 4. Configure the bridge

Run it once to generate `rkbx_cue_bridge.config.json`, then edit:

```json
{
  "collection_xml": "C:\\Users\\you\\rekordbox.xml",
  "rkbx_link_listen_host": "127.0.0.1",
  "rkbx_link_listen_port": 4460,
  "synesthesia_host": "127.0.0.1",
  "synesthesia_port": 7000,
  "deck": "master",
  "trigger_window_sec": 0.20
}
```

- `collection_xml` — path to the XML you exported in step 1
- `rkbx_link_listen_port` — must match rkbx_link's `osc.destination` port
- `synesthesia_port` — must match Synesthesia's OSC Input Port
- `deck` — `master` (the audible deck drives scenes) or `1`–`4` for a fixed deck

## Usage

**Check your cues** — lists every scene cue the bridge found in the XML:

```
python rkbx_cue_bridge.py cues
```

```
Wizards  --  xaev
   00:12.50  'S#2'  ->  /playlist/position [2]
   00:30.00  'Scene 5'  ->  /playlist/position [5]
```

**Test without rekordbox** — simulates a track playing, fires real OSC to
Synesthesia so you can confirm scenes switch:

```
python rkbx_cue_bridge.py test "Wizards"
```

**Run the live bridge:**

```
python rkbx_cue_bridge.py run
```

```
Loaded 1240 tracks from C:\Users\you\rekordbox.xml
Synesthesia OSC -> 127.0.0.1:7000
Listening for rkbx_link OSC on 127.0.0.1:4460 (deck 'master'). Ctrl+C to stop.
Track loaded: 'Wizards' / 'xaev' -- 8 cues, 3 scene cue(s)
  CUE 'S#2'  ->  /playlist/position [2]
```

Order of startup: rekordbox running → rkbx_link → this bridge → Synesthesia
with OSC input on.

## How crossing detection works

The bridge knows each cue's time (from the XML) and the live playhead
position (from rkbx_link). A cue fires when the playhead enters a small
window (`trigger_window_sec`, default 0.2 s) around the cue's time, and
re-arms once the playhead leaves that window. This means:

- Playing through a cue → fires once
- Jumping straight onto a cue → fires (you landed in its window)
- Jumping away and back → fires again

## Troubleshooting

- **"Track loaded ... NOT found in collection XML"** — the playing track
  isn't in your exported XML, or its title/artist differ. Re-export the
  collection. Matching is by title + artist.
- **`cues` shows nothing** — no cue names match the `S#N` pattern. Rename
  cues in rekordbox and re-export.
- **`test` fires but `run` doesn't** — rkbx_link OSC isn't reaching the
  bridge. Check `rkbx_link_listen_port` matches rkbx_link's `osc.destination`,
  and that rkbx_link has master time/track messages enabled.
- **Scenes don't switch in Synesthesia** — turn on "log OSC" in Synesthesia's
  console to see if messages arrive; check the port matches; confirm you have
  a playlist with enough scenes.
- **Wrong scene fires** — playlist position is 1-indexed; `S#2` = the 2nd
  scene in your Synesthesia playlist.
