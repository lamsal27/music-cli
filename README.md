# Music-CLI

Minimal terminal music player. Search YouTube, stream with mpv, save songs for offline play.

## Installation

Install these separately:

- [mpv](https://mpv.io/installation/)
- [ffmpeg](https://ffmpeg.org/download.html)

Then the Python packages.

Windows:

```
pip install rich yt-dlp platformdirs
```

Linux and macOS:

```
pip install rich yt-dlp platformdirs --break-system-packages
```

Optional, only for embedding thumbnails in opus, flac or vorbis files:

```
pip install mutagen
```

## Usage

**Interactive mode**

```
python music.py
```

Type a song or artist and press Enter to search. Pick a result and press Enter to play it.

**Direct play**

```
python music.py "Teri Ore"
```

Plays the first match. No prompts.

### Keys

| Where          | Key                                               |
|----------------|---------------------------------------------------|
| Everywhere     | Up/Down or j/k move, Enter select, Esc or q back  |
| Search results | `a` add to queue, `d` download                    |
| Library, History | `a` add to queue, `/` filter                    |
| Queue          | `x` remove, `c` clear                             |
| Now playing    | Left/Right seek, Space pause, `9` `0` volume, `n` next, `q` stop |
| Settings       | Enter edit, Left/Right adjust, Space toggle       |

Library, History, Queue and Settings are in the menu on the home screen.

## Global command

After this setup you can run `music "Linkin Park - Numb"` from anywhere, or just `music` for interactive mode.

**Linux and macOS**

Add to `~/.bashrc` or `~/.zshrc`, replacing the path with yours:

```
alias music='python ~/music-cli/music.py'
```

Then reload:

```
source ~/.bashrc
```

**Windows (PowerShell)**

```
notepad $PROFILE
```

Add this, replacing the path with yours, then restart PowerShell:

```
function music {
    python "C:\path\music.py" $args
}
```

## How it works

- Search shows your saved songs and YouTube results together. Saved ones are marked green.
- Songs stream by default. With `auto_download` on, each song you play is also saved in the background, so next time it plays from disk.
- Downloads go to `~/Music` unless you change `download_dir`. Title and artist tags are embedded.
- Config and the play history database (`music.db`) live in your user config and data folders.

## Settings

Open Settings from the home menu.

| Key             | Default                          | Description                                  |
|-----------------|----------------------------------|----------------------------------------------|
| download_dir    | ~/Music                          | Where downloads are saved                    |
| audio_format    | opus                             | opus, m4a, mp3, flac, wav, vorbis, aac       |
| audio_quality   | bestaudio[acodec=opus]/bestaudio | yt-dlp format selector                       |
| player          | mpv                              | mpv executable name or path                  |
| search_limit    | 5                                | Results per search (1 to 25)                 |
| search_timeout  | 20                               | Seconds before search gives up (5 to 120)    |
| history_length  | 20                               | History entries shown (5 to 200)             |
| volume          | 100                              | 0 to 130, applies immediately                |
| repeat_mode     | off                              | off, one, all                                |
| auto_download   | on                               | Save every song you play                     |
| cookies_file    | none                             | cookies.txt for age-restricted videos        |
| embed_thumbnail | off                              | Embed cover art in downloads                 |

Thumbnails work with opus, m4a, mp3, flac and vorbis. Opus, flac and vorbis also need `mutagen`. Without it the download still works, just without cover art.

## License

[MIT](https://github.com/lamsal27/music-cli/blob/main/LICENSE)
