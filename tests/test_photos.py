"""Exercise photo metadata and resource limits using small in-memory fixtures."""

import io
import struct
import tempfile
import unittest
from pathlib import Path

from scripts import photos, verify

JPEG = b"\xff\xd8\xff\xd9"
ID = "1B1E4D51-6227-4C63-82AE-FEA02AF4A40B"


def box(kind, payload):
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def mp4(size=24):
    return box(b"ftyp", b"isom\0\0\0\0") + box(b"moov", b"metadata") + box(b"mdat", bytes(size))


def legacy(offset, active="1"):
    packet = photos.XMP + (f'<image xmlns:C="{photos.CAMERA}" C:MicroVideo="{active}" '
                           f'C:MicroVideoOffset="{offset}"/>').encode()
    return JPEG[:2] + b"\xff\xe1" + struct.pack(">H", len(packet) + 2) + packet + JPEG[2:]


class Photos(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "original"
        self.destination = Path(folder.name) / "new.mp4"

    def test_apple_id_is_read_from_makernote_only(self):
        jpeg = verify.paired_jpeg(JPEG, ID)
        # The second occurrence is a decoy ImageDescription.
        pos = jpeg.rindex(ID.encode())
        self.source.write_bytes(jpeg[:pos] + b"X" * len(ID) + jpeg[pos + len(ID):])
        self.assertEqual(photos.identifier(self.source), ID)
        for plain in (JPEG, jpeg.replace(b"\0\x11\0\x02", b"\0\x12\0\x02"),
                      jpeg.replace(b"Apple iOS", b"Different")):
            self.source.write_bytes(plain)
            self.assertIsNone(photos.identifier(self.source))

    def test_heif_exif_is_associated_with_the_primary_image(self):
        heic = verify.heic_from_mp4(box(b"mdat", b"data") + box(b"hvcC", b"cfg"))
        tiff = photos.metadata(io.BytesIO(verify.paired_jpeg(JPEG, ID)), photos.EXIF)
        paired = photos.paired_heic(heic, tiff)
        self.source.write_bytes(paired)
        self.assertEqual(photos.identifier(self.source), ID)
        self.source.write_bytes(paired.replace(b"cdsc\0\x02\0\x01\0\x01", b"cdsc\0\x02\0\x01\0\x03"))
        self.assertIsNone(photos.identifier(self.source))
        self.source.write_bytes(paired[:-1])
        with self.assertRaisesRegex(ValueError, "range"):
            photos.identifier(self.source)

    def test_motion_directory_streams_to_a_new_file_only(self):
        video = mp4(1024 * 1024 + 17)
        original = photos.motion_jpeg(JPEG, video)
        self.source.write_bytes(original)
        self.assertTrue(photos.motion(self.source, self.destination))
        self.assertEqual(self.destination.read_bytes(), video)
        for collision in (self.destination, self.source):
            with self.assertRaises(FileExistsError):
                photos.motion(self.source, collision)
        self.assertEqual(self.source.read_bytes(), original)

    def test_legacy_offset_and_no_guessed_video(self):
        video = mp4()
        for plain in (JPEG, JPEG + video, legacy(len(video), "0") + video,
                      photos.motion_jpeg(JPEG, video).replace(b'MotionPhoto="1"', b'MotionPhoto="0"')):
            self.source.write_bytes(plain)
            self.assertFalse(photos.motion(self.source, self.destination))
            self.assertFalse(self.destination.exists())
        self.source.write_bytes(legacy(len(video)) + video)
        self.assertTrue(photos.motion(self.source, self.destination))
        self.assertEqual(self.destination.read_bytes(), video)

    def test_declared_motion_must_be_well_formed(self):
        video = mp4()
        invalid = [legacy(n) + video for n in ("x", -1, 0, len(video) - 1, photos.MAX_VIDEO + 1)]
        invalid += [photos.motion_jpeg(JPEG, data) for data in
                    (video[:-1], video.replace(b"moov", b"free"), b"random" + video)]
        for i, sample in enumerate(invalid):
            self.source.write_bytes(sample)
            with self.subTest(i=i), self.assertRaises(ValueError):
                photos.motion(self.source, self.destination)
            self.assertFalse(self.destination.exists())
        with self.assertRaisesRegex(ValueError, "declarations"):
            photos.video_length(b'<!DOCTYPE MotionPhoto><image/>')

    def test_heif_motion_item_data_and_video_data_box(self):
        video = mp4()
        packet = photos.metadata(io.BytesIO(photos.motion_jpeg(JPEG, video)), photos.XMP)
        packet = packet.replace(b'image/jpeg"', b'image/heic" Item:Padding="8"')
        flags = bytes(4)
        # A version-1 iloc points at metadata inside idat instead of the file.
        iloc = struct.pack(">IHHHHHHII", 1 << 24, 0x4400, 1, 2, 1, 0, 1, 0, len(packet))
        infe = struct.pack(">IHH", 2 << 24, 2, 0) + b"mime\0application/rdf+xml\0"
        meta = (flags + box(b"pitm", flags + b"\0\x01") + box(b"iloc", iloc) +
                box(b"iinf", flags + b"\0\x01" + box(b"infe", infe)) + box(b"idat", packet))
        primary = box(b"ftyp", b"heic" + flags) + box(b"meta", meta)
        self.source.write_bytes(primary + box(b"free", video))
        with self.assertRaisesRegex(ValueError, "mpvd"):
            photos.motion(self.source, self.destination)
        self.source.write_bytes(primary + box(b"mpvd", video))
        self.assertTrue(photos.motion(self.source, self.destination))
        self.assertEqual(self.destination.read_bytes(), video)
