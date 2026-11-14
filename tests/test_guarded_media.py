"""Synthetic visual evidence only: no customer media or provider requests."""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'src'))
import guarded_media as media
from guarded_tools import GuardedTools, atomic_context, serve
from work_control import config, execution_guard


def png():
    def chunk(name, data):
        return struct.pack('>I', len(data)) + name + data + struct.pack('>I', zlib.crc32(name + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00\x00\x00\xff')) + chunk(b'IEND', b''))


# Actual 16x16 blue JPEG generated from a synthetic ffmpeg color source.
JPEG = base64.b64decode('/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjExLjEwMAD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYGBgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABMAAEBAAAAAAAAAAAAAAAAAAAABwEBAQAAAAAAAAAAAAAAAAAABQcQAQAAAAAAAAAAAAAAAAAAAAARAQAAAAAAAAAAAAAAAAAAAAD/wAARCAAQABADASIAAhEAAxEA/9oADAMBAAIRAxEAPwCOAL+Kf//Z')
VIDEO_INFO = json.dumps({'format': {'duration': '30.5'}, 'streams': [
    {'codec_type': 'video', 'codec_name': 'h264', 'width': 1920, 'height': 1080}]}).encode()


class GuardedMediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'workspace'
        self.root.mkdir()
        self.control = self.base / 'control'
        self.image = self.root / 'fixture.png'
        self.image.write_bytes(png())
        self.video = self.root / 'fixture.mp4'
        self.video.write_bytes(b'synthetic-container-stub')
        self.context = {'schema': 1, 'active': True, 'control_root': str(self.control),
                        'project': 'tcna', 'project_root': str(self.root),
                        'workflow_id': 'workflow-test', 'request_id': 'request-test',
                        'selected': {'agent': 'codex', 'pool': 'openai_personal', 'model': 'test'},
                        'authorized_media_paths': []}
        self.path = self.control / 'projects/tcna/runtime/recovery-console/guard-context.json'
        atomic_context(self.path, self.context)
        self.executor = GuardedTools(self.path, module_loader=lambda _: execution_guard,
                                    client_factory=lambda *a: self.fail('Provider transport must not start'))
        alias = patch.dict(config.PROJECT_ALIASES, {'tcna': 'tcna'})
        alias.start()
        self.addCleanup(alias.stop)

    def call(self, name, args, identity='media-test'):
        return self.executor.media(name, args, call_id=identity)

    def test_png_pixels_are_actual_mcp_image_content_and_logged_without_path_or_bytes(self):
        result = self.call('view_image', {'path': str(self.image)})
        self.assertFalse(result['isError'])
        image = result['content'][1]
        self.assertEqual(image['type'], 'image')
        self.assertEqual(image['mimeType'], 'image/png')
        self.assertEqual(base64.b64decode(image['data']), png())
        receipt = json.loads(result['content'][0]['text'])
        self.assertEqual(receipt['images_delivered'], 1)
        self.assertFalse(receipt['interpretation_verified'])
        self.assertFalse(receipt['complete_video_review'])
        log = (self.path.parent / 'requests/request-test/guarded-media.jsonl').read_text()
        self.assertNotIn(str(self.image), log)
        self.assertNotIn(image['data'], log)
        self.assertEqual(json.loads(log)['source_size_bytes'], self.image.stat().st_size)
        self.assertIsNone(self.executor.client)

    def test_same_read_can_repeat_without_replaying_provider_turn_or_claiming_operation(self):
        self.call('view_image', {'path': str(self.image)})
        self.call('view_image', {'path': str(self.image)})
        status = execution_guard.workflow_status('tcna', 'workflow-test', root=self.control)
        self.assertEqual(status['operations'], [])
        logs = (self.path.parent / 'requests/request-test/guarded-media.jsonl').read_text().splitlines()
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(json.loads(line)['provider_turn_started'] is False for line in logs))

    def test_external_path_requires_exact_user_file_authorization(self):
        other = self.base / 'other-account.png'
        other.write_bytes(png())
        with self.assertRaisesRegex(ValueError, 'not authorized'):
            self.call('view_image', {'path': str(other)})
        atomic_context(self.path, {**self.context, 'authorized_media_paths': [str(other)]})
        self.assertFalse(self.call('view_image', {'path': str(other)})['isError'])
        atomic_context(self.path, {**self.context, 'authorized_media_paths': [str(other.parent)]})
        with self.assertRaisesRegex(ValueError, 'not authorized'):
            self.call('view_image', {'path': str(other)})

    def test_windows_short_name_grant_matches_only_the_same_canonical_file(self):
        other = self.base / 'Media authorization fixture.png'
        other.write_bytes(png())
        short = str(self.base / 'MEDIAA~1.PNG')
        plain_file = media._plain_file
        def canonical(value):
            return other.resolve() if str(value) == short else plain_file(value)
        # Deterministic Windows 8.3 resolution behavior, even on CI volumes
        # where creation of short names has been disabled.
        with patch('guarded_media._plain_file', side_effect=canonical) as strict:
            context = {**self.context, 'authorized_media_paths': [short]}
            self.assertEqual(media.authorized_path(context, str(other)), other.resolve())
            strict.assert_any_call(short)
            context['authorized_media_paths'] = [str(other)]
            self.assertEqual(media.authorized_path(context, short), other.resolve())
            distinct = self.base / 'Different file.png'
            distinct.write_bytes(png())
            with self.assertRaisesRegex(ValueError, 'not authorized'):
                media.authorized_path(context, str(distinct))

    def test_short_name_grant_does_not_bypass_strict_link_rejection(self):
        other = self.base / 'Media authorization fixture.png'
        other.write_bytes(png())
        short = str(self.base / 'LINKED~1.PNG')
        plain_file = media._plain_file
        def canonical(value):
            if str(value) == short:
                raise ValueError('Linked media paths are not allowed')
            return plain_file(value)
        with patch('guarded_media._plain_file', side_effect=canonical):
            with self.assertRaisesRegex(ValueError, 'not authorized'):
                media.authorized_path({**self.context, 'authorized_media_paths': [short]}, str(other))

    def test_link_and_account_configuration_paths_are_rejected_even_when_authorized(self):
        protected = self.root / '.codex' / 'private.png'
        protected.parent.mkdir()
        protected.write_bytes(png())
        with self.assertRaisesRegex(ValueError, 'configuration'):
            self.call('view_image', {'path': str(protected)})
        link = self.root / 'redirect.png'
        try:
            link.symlink_to(self.image)
        except OSError:
            self.skipTest('Local policy does not allow creating a synthetic symlink')
        with self.assertRaisesRegex(ValueError, 'Linked'):
            self.call('view_image', {'path': str(link)})

    def test_malformed_bounds_and_arbitrary_tool_arguments_fail_before_read_or_provider(self):
        for name, args in [('view_image', {'path': str(self.image), 'command': 'forbidden'}),
                           ('unknown', {'path': str(self.image)}),
                           ('video_frames', {'path': str(self.video), 'timestamps': []}),
                           ('video_frames', {'path': str(self.video), 'timestamps': [0] * 5}),
                           ('video_frames', {'path': str(self.video), 'timestamps': [float('nan')]}),
                           ('video_frames', {'path': str(self.video), 'timestamps': [True]}),
                           ('video_frames', {'path': str(self.video), 'timestamps': [-1]}),
                           ('video_frames', {'path': str(self.video), 'timestamps': [0], 'max_dimension': 1601})]:
            with self.subTest(name=name, args=args), patch('guarded_tools.inspect_media') as read:
                with self.assertRaises(ValueError):
                    self.call(name, args)
                read.assert_not_called()

    def test_inactive_invalid_identity_and_workflow_hold_fail_before_media_read(self):
        for update in ({'active': False}, {'request_id': '../foreign'}):
            atomic_context(self.path, {**self.context, **update})
            with patch('guarded_tools.inspect_media') as read:
                with self.assertRaises(ValueError):
                    self.call('view_image', {'path': str(self.image)})
                read.assert_not_called()
        atomic_context(self.path, self.context)
        execution_guard.hold_workflow('tcna', 'workflow-test', operation_id='fixture', reason='synthetic_hold', root=self.control)
        with patch('guarded_tools.inspect_media') as read:
            with self.assertRaises(config.ConfigError):
                self.call('view_image', {'path': str(self.image)})
            read.assert_not_called()

    def test_frames_are_jpeg_pixels_with_requested_timestamps_not_full_review_claim(self):
        with patch('guarded_media.resolve_binary', side_effect=lambda name: '/installed/' + name), \
                patch('guarded_media._run', side_effect=[VIDEO_INFO, JPEG, JPEG]) as run:
            result = self.call('video_frames', {'path': str(self.video), 'timestamps': [0, 10.25]})
        images = [item for item in result['content'] if item['type'] == 'image']
        self.assertEqual(len(images), 2)
        self.assertEqual(base64.b64decode(images[0]['data']), JPEG)
        receipt = json.loads(result['content'][0]['text'])
        self.assertEqual(receipt['requested_timestamps_seconds'], [0, 10.25])
        self.assertFalse(receipt['continuous_coverage_verified'])
        self.assertFalse(receipt['complete_video_review'])
        self.assertEqual(self.video.read_bytes(), b'synthetic-container-stub')
        for call in run.call_args_list:
            command = call.args[0]
            self.assertEqual(command[command.index('-i') + 1], str(self.video.resolve()))
            self.assertEqual(command[command.index('-protocol_whitelist') + 1], 'file,pipe')
            self.assertEqual(command[command.index('-format_whitelist') + 1], 'mov,matroska,webm,avi')
            self.assertNotIn('-Command', command)
        self.assertLess(len(json.dumps(result).encode()), 3 * 1024 * 1024)

    def test_metadata_and_invalid_timestamp_do_not_decode_images(self):
        with patch('guarded_media.resolve_binary', return_value='/installed/ffprobe'), \
                patch('guarded_media._run', return_value=VIDEO_INFO) as run:
            result = self.call('video_info', {'path': str(self.video)})
            self.assertEqual(len(result['content']), 1)
            self.assertEqual(json.loads(result['content'][0]['text'])['evidence_status'], 'metadata_only')
            with self.assertRaisesRegex(ValueError, 'outside the video'):
                self.call('video_frames', {'path': str(self.video), 'timestamps': [30.5]})
            self.assertEqual(run.call_count, 2)

    def test_decoder_diagnostics_are_not_exposed_and_batch_size_is_bounded(self):
        with patch('guarded_media.subprocess.Popen', side_effect=OSError('SECRET_TOKEN private/path')):
            with self.assertRaisesRegex(ValueError, '^Local media inspection failed or timed out') as raised:
                media._run(['/installed/ffmpeg'], 1)
            self.assertNotIn('SECRET', str(raised.exception))
        huge = JPEG + b'x' * media.MAX_IMAGE_BYTES
        with self.assertRaisesRegex(ValueError, '2 MiB'):
            media.image_details(huge)
        large = JPEG[:-2] + b'x' * (media.MAX_IMAGE_BYTES // 2) + JPEG[-2:]
        with patch('guarded_media.resolve_binary', side_effect=lambda name: '/installed/' + name), \
                patch('guarded_media._run', side_effect=[VIDEO_INFO, large, large]):
            with self.assertRaisesRegex(ValueError, 'batch exceeds'):
                self.call('video_frames', {'path': str(self.video), 'timestamps': [0, 1]})

    def test_mcp_server_serializes_real_image_block_instead_of_json_text_wrapping(self):
        requests = [{'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                    {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                     'params': {'name': 'view_image', 'arguments': {'path': str(self.image)}}}]
        output = io.StringIO()
        with patch('guarded_tools.GuardedTools', return_value=self.executor):
            serve(self.path, io.StringIO('\n'.join(json.dumps(row) for row in requests)), output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual({tool['name'] for tool in rows[0]['result']['tools']},
                         {'run_command', 'view_image', 'video_info', 'video_frames'})
        image = rows[1]['result']['content'][1]
        self.assertEqual(image['type'], 'image')
        self.assertEqual(base64.b64decode(image['data']), png())

    def test_actual_bounded_subprocess_never_uses_shell_and_kills_oversized_output(self):
        # Independent synthetic interpreter, no network, files or provider.
        self.assertEqual(media._run([sys.executable, '-c', 'print("ok",end="")'], 5), b'ok')
        with self.assertRaisesRegex(ValueError, 'bounded delivery limit'):
            media._run([sys.executable, '-c', 'import sys;sys.stdout.write("x"*10000)'], 5, output_limit=100)

    def test_exact_file_grant_cannot_cross_into_another_project(self):
        foreign = self.control / 'projects/rpminc/private.png'
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(png())
        context = {**self.context, 'authorized_media_paths': [str(foreign)]}
        with self.assertRaisesRegex(ValueError, 'another project'):
            media.authorized_path(context, str(foreign))
        own = self.base / 'LupItA-Work/TCNA'
        own.mkdir(parents=True)
        sibling = own.parent / 'RPM-INC/private.png'
        sibling.parent.mkdir()
        sibling.write_bytes(png())
        with self.assertRaisesRegex(ValueError, 'another project'):
            media.authorized_path({**context, 'project_root': str(own),
                                   'authorized_media_paths': [str(sibling)]}, str(sibling))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Installed ffmpeg and ffprobe required')
    def test_real_synthetic_video_delivers_three_jpegs_without_modifying_source(self):
        generated = subprocess.run([media.resolve_binary('ffmpeg'), '-hide_banner', '-loglevel', 'error',
                                    '-nostdin', '-y', '-f', 'lavfi', '-i',
                                    'testsrc=size=64x48:rate=2:duration=2', '-c:v', 'mpeg4',
                                    '-pix_fmt', 'yuv420p', str(self.video)],
                                   capture_output=True, timeout=20, check=False,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.assertEqual(generated.returncode, 0, 'Could not build a synthetic video fixture')
        original = self.video.read_bytes()
        result = self.call('video_frames', {'path': str(self.video), 'timestamps': [0, 0.75, 1.5]})
        images = [item for item in result['content'] if item['type'] == 'image']
        self.assertEqual(len(images), 3)
        for image in images:
            details = media.image_details(base64.b64decode(image['data']))
            self.assertEqual((details['width'], details['height']), (64, 48))
        self.assertEqual(self.video.read_bytes(), original)

    @unittest.skipUnless(shutil.which('ffprobe'), 'Installed ffprobe required')
    def test_disguised_playlist_cannot_return_external_file_content(self):
        private = self.base / 'other-project-private.jpg'
        private.write_bytes(JPEG)
        for text in ('ffconcat version 1.0\nfile ' + str(private.as_posix()) + '\n',
                     '#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n' + str(private.as_posix()) + '\n#EXT-X-ENDLIST\n'):
            self.video.write_text(text, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'could not decode'):
                self.call('video_info', {'path': str(self.video)})
        logs = (self.path.parent / 'requests/request-test/guarded-media.jsonl').read_text()
        self.assertNotIn(str(private), logs)
        self.assertNotIn(base64.b64encode(JPEG).decode(), logs)
        self.assertTrue(all(json.loads(line)['state'] == 'not_delivered' for line in logs.splitlines()))


if __name__ == '__main__':
    unittest.main()
