"""Bounded, read-only visual evidence for the owned MCP server.

No provider calls, shell commands, downloads, file writes, or implicit video
review. Returned image blocks contain pixels; receipts describe delivery only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import threading


# App-server transport caps a JSON line at 4 MiB. Base64 plus four receipts
# must fit with margin, so this also caps total raw pixels per tool response.
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_DIMENSION = 4096
VIDEO_SUFFIXES = {'.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi'}
VIDEO_FORMATS = 'mov,matroska,webm,avi'
MEDIA_TOOLS = [
    {'name': 'view_image', 'description':
     'Read one authorized local PNG/JPEG and deliver its actual pixels. '
     'Paths must be inside this project or explicitly supplied by its user. '
     'Delivery is evidence, not confirmation of successful interpretation.',
     'inputSchema': {'type': 'object', 'properties': {'path': {'type': 'string', 'minLength': 1}},
                     'required': ['path'], 'additionalProperties': False}},
    {'name': 'video_info', 'description':
     'Read local video duration and visual stream metadata without changing the '
     'file or sending a model request. Does not watch or transcribe the video.',
     'inputSchema': {'type': 'object', 'properties': {'path': {'type': 'string', 'minLength': 1}},
                     'required': ['path'], 'additionalProperties': False}},
    {'name': 'video_frames', 'description':
     'Deliver actual JPEG pixels at 1–4 requested seconds of an authorized '
     'local video. Call video_info first for duration. Each result records '
     'requested timestamps; isolated frames do not prove complete video coverage. '
     'Read-only: never modifies the video, starts another agent, or retries a task.',
     'inputSchema': {'type': 'object', 'properties': {
         'path': {'type': 'string', 'minLength': 1},
         'timestamps': {'type': 'array', 'minItems': 1, 'maxItems': 4,
                        'items': {'type': 'number', 'minimum': 0}},
         'max_dimension': {'type': 'integer', 'minimum': 320, 'maximum': 1600}},
         'required': ['path', 'timestamps'], 'additionalProperties': False}},
]


def validate_arguments(name, arguments):
    allowed = {'path', 'timestamps', 'max_dimension'} if name == 'video_frames' else {'path'}
    if name not in {tool['name'] for tool in MEDIA_TOOLS}:
        raise ValueError('Unknown controlled media tool')
    if (not isinstance(arguments, dict) or set(arguments) - allowed
            or not isinstance(arguments.get('path'), str)
            or not 0 < len(arguments['path']) <= 4096 or '\x00' in arguments['path']):
        raise ValueError('Invalid media arguments')
    if name == 'video_frames':
        values = arguments.get('timestamps')
        if (not isinstance(values, list) or not 1 <= len(values) <= 4
                or any(type(value) not in (int, float) or not math.isfinite(value)
                       or not 0 <= value <= 7 * 24 * 3600 for value in values)):
            raise ValueError('Provide 1–4 finite video timestamps in seconds')
        dimension = arguments.get('max_dimension', 1280)
        if type(dimension) is not int or not 320 <= dimension <= 1600:
            raise ValueError('Frame dimension must be 320–1600 pixels')


def _plain_file(value):
    path = Path(value)
    if not path.is_absolute() or str(value).startswith(('\\\\', '//')):
        raise ValueError('An absolute local media path is required')
    if os.name == 'nt' and ':' in str(path)[len(path.drive):]:
        raise ValueError('Alternate file streams are not allowed')
    protected = {'.codex', '.aws', '.ssh', '.azure', '.gnupg', '.kube', 'user data'}
    if {part.casefold() for part in path.parts} & protected:
        raise ValueError('Account and browser configuration paths are not media sources')
    # Reject links/junctions at every ancestor, including an otherwise authorized
    # alias. Authorization is for a real file, never a mutable redirection.
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
            raise ValueError('Linked media paths are not allowed')
    try:
        resolved = path.resolve(strict=True)
        if {part.casefold() for part in resolved.parts} & protected:
            raise ValueError('Account and browser configuration paths are not media sources')
        if not resolved.is_file():
            raise ValueError('Media source must be a regular file')
    except OSError as exc:
        raise ValueError('Media source is unavailable') from exc
    return resolved


def authorized_path(context, value):
    path = _plain_file(value)
    root = Path(context['project_root']).resolve(strict=True)
    control = Path(context['control_root']).resolve()
    if path.is_relative_to(control / 'projects'):
        relative = path.relative_to(control / 'projects').parts
        if not relative or relative[0].casefold() != context['project'].casefold():
            raise ValueError('Media belongs to another project; cross-project reads are not allowed')
    if root.parent.name.casefold() in {'lupita-work', 'lupita-workspace'}:
        if path.is_relative_to(root.parent) and not path.is_relative_to(root):
            raise ValueError('Media belongs to another project; cross-project reads are not allowed')
    if os.name == 'nt' and os.environ.get('USERPROFILE'):
        owner = Path(os.environ['USERPROFILE']).resolve()
        if path.is_relative_to(owner.parent) and not path.is_relative_to(owner):
            raise ValueError('Media belongs to another Windows account')
    approved = context.get('authorized_media_paths', [])
    if (not isinstance(approved, list) or len(approved) > 128
            or any(not isinstance(item, str) or len(item) > 4096 for item in approved)):
        raise ValueError('Invalid controller media authorization')
    if not path.is_relative_to(root):
        # Resolve both sides identically: Windows 8.3 spellings and the long
        # spelling may name the same file. Every grant still passes strict link,
        # regular-file and protected-path checks; no directory grants or reads.
        nominated = False
        for item in approved:
            try:
                candidate = _plain_file(item)
            except (ValueError, OSError):
                continue
            if os.path.normcase(str(candidate)) == os.path.normcase(str(path)):
                nominated = True
                break
        if not nominated:
            raise ValueError('Media path is outside the project and was not authorized by its user')
    return path


def _identity(path):
    stat = path.stat()
    return {'source_path_sha256': hashlib.sha256(str(path).encode()).hexdigest(),
            'source_size_bytes': stat.st_size, 'source_mtime_ns': stat.st_mtime_ns}


def image_details(raw):
    """Recognize bounded raster formats without returning arbitrary file bytes."""
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError('Image is empty or exceeds the 2 MiB delivery limit')
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        if len(raw) < 45 or raw[8:16] != b'\x00\x00\x00\rIHDR' or not raw.endswith(b'IEND\xaeB`\x82'):
            raise ValueError('Invalid PNG image')
        width, height = struct.unpack('>II', raw[16:24])
        mime = 'image/png'
    elif raw.startswith(b'\xff\xd8') and raw.endswith(b'\xff\xd9'):
        position = 2
        width = height = 0
        while position + 4 <= len(raw):
            if raw[position] != 255:
                break
            while position < len(raw) and raw[position] == 255:
                position += 1
            if position >= len(raw):
                break
            marker = raw[position]
            position += 1
            if marker in (0xD9, 0xDA):
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                continue
            length = int.from_bytes(raw[position:position + 2], 'big')
            if length < 2 or position + length > len(raw):
                break
            if marker in {0xC0, 0xC1, 0xC2} and length >= 8:
                height, width = struct.unpack('>HH', raw[position + 3:position + 7])
                break
            position += length
        if not width or not height:
            raise ValueError('Invalid or unsupported JPEG image')
        mime = 'image/jpeg'
    else:
        raise ValueError('Only PNG and JPEG visual evidence is supported')
    if not (0 < width <= MAX_IMAGE_DIMENSION and 0 < height <= MAX_IMAGE_DIMENSION):
        raise ValueError('Image dimensions exceed the 4096 pixel delivery limit')
    return {'mimeType': mime, 'width': width, 'height': height,
            'image_sha256': hashlib.sha256(raw).hexdigest(), 'image_bytes': len(raw)}


def _image_block(raw, details):
    return {'type': 'image', 'mimeType': details['mimeType'],
            'data': base64.b64encode(raw).decode('ascii')}


def resolve_binary(name):
    """Installed PATH/conventional locations only; never download or shell out."""
    if name not in ('ffmpeg', 'ffprobe'):
        raise ValueError('Unsupported media executable')
    candidates = []
    found = shutil.which(name)
    if found:
        candidates.append(Path(found))
    suffix = '.exe' if os.name == 'nt' else ''
    if os.name == 'nt':
        if os.environ.get('LOCALAPPDATA'):
            candidates.append(Path(os.environ['LOCALAPPDATA']) / 'Microsoft/WinGet/Links' / (name + suffix))
        if os.environ.get('ProgramFiles'):
            candidates.append(Path(os.environ['ProgramFiles']) / 'ffmpeg/bin' / (name + suffix))
    else:
        candidates.extend(Path(folder) / name for folder in ('/usr/bin', '/usr/local/bin', '/opt/homebrew/bin'))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    raise ValueError('Installed ' + name + ' was not found; no media command was started')


def _run(arguments, timeout, output_limit=MAX_IMAGE_BYTES):
    process = None
    reader = None
    try:
        process = subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        parts = []
        outcome = {'size': 0, 'oversized': False, 'read_failed': False}
        def read_output():
            try:
                while True:
                    chunk = process.stdout.read(min(65536, output_limit + 1 - outcome['size']))
                    if not chunk:
                        return
                    parts.append(chunk)
                    outcome['size'] += len(chunk)
                    if outcome['size'] > output_limit:
                        outcome['oversized'] = True
                        process.kill()
                        return
            except (OSError, ValueError):
                outcome['read_failed'] = True
                if process.poll() is None:
                    process.kill()
        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        code = process.wait(timeout=timeout)
        reader.join(timeout=1)
        if reader.is_alive() or outcome['read_failed']:
            raise ValueError('Local media output was incomplete')
        if outcome['oversized']:
            raise ValueError('Local media output exceeds the bounded delivery limit; request smaller frames')
        if code != 0:
            raise ValueError('Local media inspection could not decode the requested evidence')
        return b''.join(parts)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Local media inspection failed or timed out; no retry was made') from exc
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if reader is not None:
                reader.join(timeout=1)
            if process.stdout:
                process.stdout.close()


def _video_info(path):
    raw = _run([resolve_binary('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe',
                '-format_whitelist', VIDEO_FORMATS,
                '-show_entries', 'format=duration:stream=index,codec_type,codec_name,width,height,avg_frame_rate,duration',
                '-of', 'json', '-i', str(path)], 15, output_limit=256 * 1024)
    if len(raw) > 256 * 1024:
        raise ValueError('Video metadata exceeds the bounded response limit')
    try:
        data = json.loads(raw)
        streams = [stream for stream in data.get('streams', []) if stream.get('codec_type') == 'video']
        duration = float(data.get('format', {}).get('duration', 0))
        if not streams or not math.isfinite(duration) or duration <= 0:
            raise ValueError()
        # Keep only bounded technical fields; never copy tags, attachments or
        # arbitrary decoder strings into the model context.
        first = streams[0]
        width, height = int(first['width']), int(first['height'])
        if not 0 < width <= 65536 or not 0 < height <= 65536:
            raise ValueError()
        codec = str(first.get('codec_name', ''))
        if not codec.isascii() or not codec.replace('_', '').isalnum() or len(codec) > 48:
            codec = 'unknown'
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError('Video has no usable bounded visual metadata') from exc
    return {'duration_seconds': duration, 'width': width, 'height': height,
            'video_codec': codec, 'video_stream_count': len(streams)}


def inspect_media(context, name, arguments, *, recheck=lambda: None):
    validate_arguments(name, arguments)
    path = authorized_path(context, arguments['path'])
    before = _identity(path)
    receipt = {**before, 'tool': name, 'read_only': True, 'complete_video_review': False,
               'interpretation_verified': False, 'images_delivered': 0}
    blocks = []
    recheck()
    if name == 'view_image':
        if path.suffix.lower() not in {'.png', '.jpg', '.jpeg'} or before['source_size_bytes'] > MAX_IMAGE_BYTES:
            raise ValueError('Choose one PNG/JPEG within the 2 MiB delivery limit')
        with path.open('rb') as source:
            raw = source.read(MAX_IMAGE_BYTES + 1)
        details = image_details(raw)
        blocks.append(_image_block(raw, details))
        receipt.update(images_delivered=1, images=[details])
    else:
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise ValueError('Unsupported local video container')
        info = _video_info(path)
        receipt.update(info)
        if name == 'video_frames':
            times = arguments['timestamps']
            if any(value >= info['duration_seconds'] for value in times):
                raise ValueError('Requested timestamp is outside the video duration')
            dimension = arguments.get('max_dimension', 1280)
            executable = resolve_binary('ffmpeg')
            images = []
            for timestamp in times:
                recheck()
                raw = _run([executable, '-hide_banner', '-loglevel', 'error', '-nostdin',
                            '-protocol_whitelist', 'file,pipe', '-format_whitelist', VIDEO_FORMATS, '-threads', '2',
                            '-ss', format(timestamp, '.6f'), '-i', str(path),
                            '-map', '0:v:0', '-frames:v', '1', '-an', '-sn', '-dn',
                            '-vf', f'scale=w=min({dimension}\\,iw):h=min({dimension}\\,ih):force_original_aspect_ratio=decrease',
                            '-threads', '2', '-c:v', 'mjpeg', '-q:v', '3',
                            '-f', 'image2pipe', 'pipe:1'], 25)
                details = image_details(raw)
                if details['mimeType'] != 'image/jpeg' or max(details['width'], details['height']) > dimension:
                    raise ValueError('Frame decoder exceeded the requested image bounds')
                images.append({**details, 'requested_timestamp_seconds': timestamp,
                               'actual_frame_timestamp_verified': False})
                if sum(image['image_bytes'] for image in images) > MAX_IMAGE_BYTES:
                    raise ValueError('Frame batch exceeds 2 MiB; request fewer or smaller frames')
                blocks.extend([{'type': 'text', 'text': 'Video frame requested at ' + str(timestamp) + ' seconds.'},
                               _image_block(raw, details)])
            receipt.update(images_delivered=len(images), images=images,
                           requested_timestamps_seconds=times, continuous_coverage_verified=False)
    recheck()
    if _identity(path) != before or authorized_path(context, arguments['path']) != path:
        raise ValueError('Media source changed during inspection; evidence was not delivered')
    receipt['evidence_status'] = 'pixels_delivered' if blocks else 'metadata_only'
    blocks.insert(0, {'type': 'text', 'text': json.dumps(receipt, ensure_ascii=False)})
    return {'content': blocks, 'isError': False}, receipt
