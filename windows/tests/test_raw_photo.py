"""Sony ARW import without relying on private samples or a specific LibRaw build."""
import struct
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, TiffImagePlugin

from birdlock.core import frames, raw_photo


def sony_arw(*, make='SONY', full_size=(48, 32), length=None, width=48):
    # Three linked TIFF directories. IFD0 and IFD1 point to a small JPEG.
    small, large = BytesIO(), BytesIO()
    Image.new('RGB', (12, 8), 'blue').save(small, 'JPEG')
    Image.new('RGB', (48, 32), 'red').save(large, 'JPEG')
    exif = Image.Exif()
    exif.endian = '<'
    exif[271], exif[272], exif[274] = make, 'ILCE-7M5', 6
    exif[34665] = {40962: full_size[0], 40963: full_size[1],
                   36867: '2025:12:18 12:34:56', 37521: '125'}
    exif[513], exif[514] = 512, len(small.getvalue())
    data = bytearray(exif.tobytes()[6:])  # strip Exif\0\0
    struct.pack_into('<I', data, 10 + 12 * len(exif), len(data))
    thumb = TiffImagePlugin.ImageFileDirectory_v2(data[:8])
    thumb[513], thumb[514] = exif[513], exif[514]
    data += thumb.tobytes()
    struct.pack_into('<I', data, len(data) - 4, len(data))
    preview = TiffImagePlugin.ImageFileDirectory_v2(data[:8])
    preview[256], preview[257], preview[259] = width, 32, 7
    preview[513] = 512 + len(small.getvalue())
    preview[514] = len(large.getvalue()) if length is None else length
    data += preview.tobytes()
    return data.ljust(512, b'\0') + small.getvalue() + large.getvalue()


class SonyPreviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / '连拍.ARW'
        self.path.write_bytes(sony_arw())

        class Unsupported(Exception):
            pass

        decoder = Mock(LibRawFileUnsupportedError=Unsupported, LibRawError=Unsupported)
        decoder.imread.side_effect = Unsupported
        self.enterContext(patch.dict(sys.modules, rawpy=decoder))

    def test_import_and_reload_use_oriented_full_preview(self):
        for mode in ('camera', 'raw'):
            with self.subTest(mode=mode):
                frame, = frames.import_frames([self.path], raw_mode=mode)
                self.assertEqual(frame.raw, dict(mode=mode, source='embedded', fullWidth=32, fullHeight=48))
                self.assertEqual((frame.pixelWidth, frame.pixelHeight, frame.orientation), (32, 48, 6))
                self.assertEqual(frame.exif.model, 'ILCE-7M5')
                self.assertEqual(frame.captureTime % 1, .125)
                notices = raw_photo.quality_notices([frame])
                if mode == 'raw':
                    self.assertIn('已改用机内预览', notices[0])
                else:
                    self.assertEqual(notices, [])
                restored = frames.SourceFrame.from_dict(frame.to_dict())
                image = frames.load_image(restored)
                self.assertEqual(image.shape, (48, 32, 3))
                self.assertGreater(image[0, 0, 2], 240)  # red in BGR
                self.assertEqual(frames.load_image(restored, .5, gray=True).shape, (24, 16))

    def test_preview_does_not_replace_saved_raw_decode(self):
        frame = frames.read_frame(self.path, 0, 'raw')
        frame.raw['source'] = 'decoded'
        with self.assertRaisesRegex(ValueError, 'RAW'):
            raw_photo.pixels(frame, 1, False)

    def test_smaller_preview_keeps_export_limit(self):
        self.path.write_bytes(sony_arw(full_size=(96, 64)))
        self.assertTrue(raw_photo.has_preview_limit(frames.read_frame(self.path, 0)))

    def test_unknown_native_size_can_be_saved_with_export_limit(self):
        self.path.write_bytes(sony_arw(full_size=(0, 0)))
        frame = frames.read_frame(self.path, 0)
        restored = frames.SourceFrame.from_dict(frame.to_dict())
        self.assertTrue(raw_photo.has_preview_limit(restored))

    def test_other_raw_extensions_do_not_use_sony_fallback(self):
        other = self.path.with_suffix('.nef')
        self.path.rename(other)
        with self.assertRaisesRegex(ValueError, 'RAW'):
            frames.read_frame(other, 0)

    def test_invalid_directory_or_jpeg_does_not_hide_paired_photo(self):
        jpeg = self.path.with_suffix('.jpg')
        Image.new('RGB', (48, 32)).save(jpeg)
        broken = sony_arw()
        offset = broken.rfind(b'\xff\xd8')
        broken[offset:offset+2] = b'XX'
        for bad in (b'II*\0', sony_arw(length=0xffffffff), sony_arw()[:-10], broken,
                    sony_arw(width=24), sony_arw(make='OTHER')):
            self.path.write_bytes(bad)
            rejected = []
            imported = frames.import_frames([self.path, jpeg], pair_policy='raw',
                                            rejected=lambda p, e: rejected.append(p))
            self.assertEqual(rejected, [str(self.path)])
            self.assertEqual([f.path for f in imported], [str(jpeg)])
