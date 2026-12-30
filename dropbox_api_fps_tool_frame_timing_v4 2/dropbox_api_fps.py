#!/usr/bin/env python3
"""Dropbox cloud video converter. Downloads to temporary local files, converts, uploads, cleans up.
Supports Dropbox Scoped App folder or Full Dropbox permissions: files.metadata.read, files.content.read, files.content.write.
"""
import argparse
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

try:
    import dropbox
    from dropbox import DropboxOAuth2FlowNoRedirect
    from dropbox.files import FileMetadata, WriteMode, CommitInfo, UploadSessionCursor
except ImportError:
    print('Missing Dropbox SDK. Run: python3 -m pip install dropbox', file=sys.stderr)
    sys.exit(1)

APP_DIR = Path.home() / '.config' / 'dropbox-api-fps-tool'
CONFIG = APP_DIR / 'config.json'
STATE_FILE = APP_DIR / 'state_frame_timing_v4.json'
VIDEO_EXT = {'.mp4', '.webm', '.mov', '.mkv'}
CHUNK = 8 * 1024 * 1024


def load_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return fallback


def save_json(path, data):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with open(tmp, 'w', encoding='utf-8') as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def create_client():
    config = load_json(CONFIG, {})
    if not config.get('app_key') or not config.get('refresh_token'):
        print('\n=== FIRST-TIME DROPBOX SETUP ===')
        print('Create an app at https://www.dropbox.com/developers/apps')
        print('Choose Scoped access -> App folder (or Full Dropbox), enable:')
        print('  files.metadata.read, files.content.read, files.content.write')
        print('Then copy the App key (NOT App secret).\n')
        key = input('Dropbox App key: ').strip()
        if not key:
            sys.exit('Missing App key.')
        flow = DropboxOAuth2FlowNoRedirect(key, use_pkce=True,
                 token_access_type='offline',
                 scope=['files.metadata.read','files.content.read','files.content.write'])
        url = flow.start()
        print('\nOpen this URL to allow access:\n' + url + '\n')
        webbrowser.open(url)
        code = input('Paste authorization code: ').strip()
        result = flow.finish(code)
        if not result.refresh_token:
            sys.exit('No refresh token received. Check the app permissions and try again.')
        config = {'app_key': key, 'refresh_token': result.refresh_token}
        save_json(CONFIG, config)
        print('Login saved securely in:', CONFIG)
    return dropbox.Dropbox(oauth2_refresh_token=config['refresh_token'], app_key=config['app_key'], timeout=180, max_retries_on_error=4)


def cloud_path(directory):
    p = '/' + directory.strip(' /')
    return '' if p == '/' else p


def listing(client, directory):
    # Scans recursively; output subdirectory is excluded by run_once.
    res = client.files_list_folder(directory, recursive=True)
    while True:
        for entry in res.entries:
            if isinstance(entry, FileMetadata) and Path(entry.name).suffix.lower() in VIDEO_EXT:
                yield entry
        if not res.has_more:
            break
        res = client.files_list_folder_continue(res.cursor)


def metadata(client, path):
    try:
        result = client.files_get_metadata(path)
        return result if isinstance(result, FileMetadata) else None
    except dropbox.exceptions.ApiError as e:
        # Not found only; other errors should not be silently swallowed.
        if 'not_found' in str(e).lower():
            return None
        raise


def download(client, cloud, target, expected_size):
    # SDK streams a single file into a local path. No Finder hydration.
    client.files_download_to_file(str(target), cloud)
    if target.stat().st_size != expected_size:
        raise RuntimeError(f'Download incomplete: {target.stat().st_size}/{expected_size} bytes')


def ffmpeg_run(cmd, name):
    """Capture noisy FFmpeg output; surface the end of the error on failure."""
    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, errors='replace')
    if result.returncode:
        raise RuntimeError(f'{name} failed (FFmpeg {result.returncode}):\n{result.stderr[-3500:]}')


def validate_video(path):
    result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=codec_name,width,height,nb_frames:format=duration',
        '-of', 'json', str(path)], capture_output=True, text=True,
        errors='replace', timeout=120, check=True)
    info = json.loads(result.stdout)
    streams = info.get('streams', [])
    if not streams or streams[0].get('codec_name') != 'h264' or path.stat().st_size == 0:
        raise RuntimeError('Converted MP4 failed validation')
    try:
        if float(info.get('format', {}).get('duration', 0)) <= 0:
            raise RuntimeError('Converted MP4 has invalid duration')
    except ValueError:
        raise RuntimeError('Converted MP4 duration is unreadable')


def decoded_frame_count(src):
    """Count decoded frames, not container FPS/metadata timestamps."""
    logging.info('Pass 1/3: counting decodable video frames (can take time)...')
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
           '-fflags', '+genpts+discardcorrupt', '-err_detect', 'ignore_err',
           '-i', str(src), '-map', '0:v:0', '-an', '-sn', '-dn',
           '-fps_mode', 'passthrough', '-f', 'null', '-',
           '-progress', 'pipe:1', '-nostats']
    result = subprocess.run(cmd, capture_output=True, text=True, errors='replace')
    if result.returncode != 0:
        raise RuntimeError('Cannot count decoded frames: ' + result.stderr[-1200:])
    frames = [int(line.split('=', 1)[1]) for line in result.stdout.splitlines()
              if line.startswith('frame=') and line.split('=', 1)[1].strip().isdigit()]
    count = frames[-1] if frames else 0
    if count <= 0:
        raise RuntimeError('No decodable video frames')
    return count


def decoded_audio(src, raw):
    """Decode audio in playback order to raw stereo PCM; number of samples is reliable.
    No PTS-based padding or splitting; starts at zero, constant sample clock.
    """
    check = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                            '-show_entries', 'stream=index', '-of', 'csv=p=0', str(src)],
                           capture_output=True, text=True, errors='replace', timeout=90)
    if check.returncode != 0 or not check.stdout.strip():
        return None
    logging.info('Pass 2/3: decoding audio to measure exact sample duration...')
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
           '-fflags', '+genpts+discardcorrupt', '-err_detect', 'ignore_err',
           '-i', str(src), '-map', '0:a:0', '-vn', '-sn', '-dn',
           '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', '-f', 's16le', str(raw)]
    ffmpeg_run(cmd, 'audio decode')
    samples = raw.stat().st_size // 4  # stereo x signed 16-bit
    if samples <= 0:
        raise RuntimeError('Audio exists but has no decoded samples')
    return samples / 48000.0


def encode(src, dst, crf):
    """Keep every decodable frame in order. Stretch/compress *frame spacing* only.
    Audio is the timeline reference; NO frame insertion, dropping or interpolation.
    """
    video_only = dst.with_name('video_only.mp4')
    audio_raw = dst.with_name('audio_decoded.s16le')
    count = decoded_frame_count(src)
    duration = decoded_audio(src, audio_raw)
    if duration is None:
        logging.warning('No audio stream; fallback to original 60 FPS frame spacing.')
        duration = count / 60.0
    actual_fps = count / duration
    interval_ms = 1000 * duration / count
    logging.info('Timeline: %d decoded frames, reference %.3fs; %.4f ms/frame; %.4f FPS',
                 count, duration, interval_ms, actual_fps)
    if not 1 <= actual_fps <= 240:
        raise RuntimeError(f'Implausible effective FPS {actual_fps:.2f}; source may have badly damaged audio. Not uploading.')

    # In a timebase of 1/60000 sec, spread N frames across duration.
    # The last frame duration is one additional frame interval, so total video
    # and audio duration are approximately the same.
    ticks_per_frame = duration * 60000.0 / count
    vf = f'settb=expr=1/60000,setpts=N*{ticks_per_frame:.12f},format=yuv420p'
    logging.info('Pass 3/3: encoding video with adjusted frame spacing (no drop/duplicate)...')
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
           '-fflags', '+genpts+discardcorrupt', '-err_detect', 'ignore_err',
           '-i', str(src), '-map', '0:v:0', '-an', '-sn', '-dn',
           '-vf', vf, '-fps_mode:v', 'passthrough', '-enc_time_base:v', '1:60000',
           '-c:v', 'libx264', '-bf', '0', '-preset', 'veryfast', '-crf', str(crf),
           '-pix_fmt', 'yuv420p', '-video_track_timescale', '60000',
           '-movflags', '+faststart', str(video_only)]
    ffmpeg_run(cmd, 'frame-spacing video encode')
    validate_video(video_only)
    if audio_raw.exists() and audio_raw.stat().st_size > 0:
        logging.info('Muxing audio with original playback speed...')
        cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
               '-i', str(video_only), '-f', 's16le', '-ar', '48000', '-ac', '2',
               '-i', str(audio_raw), '-map', '0:v:0', '-map', '1:a:0',
               '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k',
               '-movflags', '+faststart', str(dst)]
        ffmpeg_run(cmd, 'mux with reference audio')
    else:
        video_only.replace(dst)
    video_only.unlink(missing_ok=True)
    audio_raw.unlink(missing_ok=True)
    validate_video(dst)
    # Output duration should closely match recovered audio length.
    probe = subprocess.run(['ffprobe','-v','error','-show_entries','format=duration',
                            '-of','default=noprint_wrappers=1:nokey=1',str(dst)],
                           capture_output=True, text=True, timeout=60)
    if probe.returncode == 0 and probe.stdout.strip():
        got = float(probe.stdout.strip())
        if abs(got - duration) > max(.20, duration * .005):
            raise RuntimeError(f'Unexpected output duration {got:.3f}s versus reference {duration:.3f}s')

def upload(client, file_path, cloud):
    size = file_path.stat().st_size
    logging.info('Uploading repaired file (%.1f MB)...', size / 1e6)
    with file_path.open('rb') as f:
        if size <= CHUNK:
            md = client.files_upload(f.read(), cloud, mode=WriteMode.overwrite, mute=True)
        else:
            session = client.files_upload_session_start(f.read(CHUNK))
            cursor = UploadSessionCursor(session_id=session.session_id, offset=f.tell())
            commit = CommitInfo(path=cloud, mode=WriteMode.overwrite, mute=True)
            while f.tell() < size:
                remaining = size - f.tell()
                if remaining <= CHUNK:
                    md = client.files_upload_session_finish(f.read(CHUNK), cursor, commit)
                    break
                piece = f.read(CHUNK)
                client.files_upload_session_append_v2(piece, cursor)
                cursor.offset += len(piece)
    remote = metadata(client, cloud)
    if remote is None or remote.size != size or remote.rev != md.rev:
        raise RuntimeError('Dropbox did not confirm the output upload')
    return md


def run_once(client, root, out, state, crf, stable_seconds, delay):
    now = dt.datetime.now(dt.timezone.utc)
    found = done = skipped = waiting = failed = 0
    entries = list(listing(client, root))
    logging.info('SCAN: listed %d video(s) in Dropbox cloud (including excluded output)', len(entries))
    for item in entries:
        found += 1
        src = item.path_display or item.path_lower
        # App folder root includes /fixed; NEVER process generated outputs again.
        normalized = (item.path_lower or src).lower()
        excluded = out.lower()
        if normalized == excluded or normalized.startswith(excluded + '/'):
            continue
        if Path(src).stem.lower().endswith(('_60fps', '_synced')):
            continue
        rel = src[len(root):].lstrip('/')
        relpath = Path(rel)
        dest = out + '/' + str(relpath.with_name(relpath.stem + '_synced.mp4')).replace(os.sep, '/')
        if item.size == 0:
            logging.warning('SKIP empty source: %s', rel)
            skipped += 1
            continue
        since = (now - item.server_modified.replace(tzinfo=dt.timezone.utc)).total_seconds()
        if since < stable_seconds:
            waiting += 1
            continue
        source_key = item.id
        prev = state.get(source_key)
        if prev and prev.get('source_rev') == item.rev and prev.get('output') == dest:
            skipped += 1
            continue
        # Preexisting output from older tool: avoid duplicate work if present.
        old = metadata(client, dest)
        if old and not prev:
            logging.info('SKIP already exists in cloud: %s', dest)
            state[source_key] = {'source_rev': item.rev, 'output': dest, 'output_rev': old.rev}
            save_json(STATE_FILE, state)
            skipped += 1
            continue
        logging.info('START: %s (%.1f MB)', rel, item.size / 1e6)
        try:
            # Temp location outside Dropbox keeps no permanent offline copies.
            with tempfile.TemporaryDirectory(prefix='dropbox-fps-') as temp:
                tmp = Path(temp)
                input_path = tmp / ('input' + relpath.suffix)
                output_path = tmp / 'fixed.mp4'
                download(client, src, input_path, item.size)
                encode(input_path, output_path, crf)
                result = upload(client, output_path, dest)
                state[source_key] = {'source_rev': item.rev, 'output': dest, 'output_rev': result.rev}
                save_json(STATE_FILE, state)
                logging.info('DONE: %s', dest)
                done += 1
        except KeyboardInterrupt:
            raise
        except Exception:
            failed += 1
            logging.exception('FAILED: %s', rel)
            if delay:
                time.sleep(delay)
    logging.info('SCAN COMPLETE: found=%s converted=%s skipped=%s waiting-new=%s failed=%s', found, done, skipped, waiting, failed)


def main():
    p = argparse.ArgumentParser(description='Dropbox API auto 60fps converter; no Finder/Online-only required')
    p.add_argument('--source', default='/', help='Dropbox App folder root (default /) or cloud source path')
    p.add_argument('--output', default='/fixed', help='Dropbox App folder output path (default /fixed)')
    p.add_argument('--interval', type=int, default=30, help='Scan interval, seconds')
    p.add_argument('--stable', type=int, default=90, help='Minimum seconds since server-modified before convert')
    p.add_argument('--crf', type=int, default=18)
    p.add_argument('--once', action='store_true')
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        sys.exit('ffmpeg and ffprobe not found. Install with brew install ffmpeg.')
    root = cloud_path(a.source)
    out = cloud_path(a.output)
    if not out or root == out or (root and out.startswith(root + '/')):
        sys.exit('Output must be separate from source, except a subfolder of the App folder root is allowed.')
    client = create_client()
    state = load_json(STATE_FILE, {})
    logging.info('CLOUD SOURCE: %s | CLOUD OUTPUT: %s', root, out)
    logging.info('Mode: adaptive frame spacing aligned to audio (NO frame drops). Files are stored as *_synced.mp4.')
    logging.info('Original cloud files are never deleted or overwritten; temp files are removed.')
    while True:
        try:
            run_once(client, root, out, state, a.crf, a.stable, delay=2)
        except KeyboardInterrupt:
            logging.info('Stopped')
            break
        except Exception:
            logging.exception('SCAN FAILED; will retry')
        if a.once:
            break
        try:
            time.sleep(max(5, a.interval))
        except KeyboardInterrupt:
            logging.info('Stopped')
            break

if __name__ == '__main__':
    main()
