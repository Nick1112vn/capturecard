Dropbox API Frame Timing v4 — macOS

Method: keep every decodable image frame and change ONLY playback interval so
video runtime matches the decoded audio runtime. No frame drop/duplication.
The output frame rate may not be exactly 60 FPS; it is N / audio_duration.
No interpolation. This corrects uniform clock drift, not mid-file gaps or
source image corruption, and may not correct independently corrupted audio.

Source: Dropbox App folder root (API path /)
Output: /fixed/<original-stem>_synced.mp4
Originals and previous _60fps outputs preserved. Temporary local files deleted.

Run: double-click Start_Mac.command (or ./Start_Mac.command in Terminal).
Uses existing ~/.config/dropbox-api-fps-tool/config.json authentication.
First run may install Dropbox SDK in a local Python virtualenv.
Needs Homebrew FFmpeg/FFprobe.

Expect a first pass to count frames, second pass to decode audio, third
pass to encode video, then mux and upload. Long recordings may take time.

Caveats: Extra temporary storage is needed for decoded stereo PCM audio
(approximately 11.5 MB/minute). Abrupt audio gaps and source edits may
require segment-based synchronization; frame spacing cannot reconstruct
missing pictures. No cloud files are deleted.
