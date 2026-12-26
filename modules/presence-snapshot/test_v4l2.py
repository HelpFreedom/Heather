import errno
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
import imaging
import v4l2


def grab(world, **kw):
    args = dict(target=640, count=1, interval=1.0, warmup_frames=5, warmup_sec=1.0,
                timeout=10.0, convert=imaging.convert, opener=world.opener, clock=world.clock)
    args.update(kw)
    return v4l2.capture("/dev/video0", **args)


class Constants(unittest.TestCase):
    def test_ioctl_numbers_match_videodev2(self):
        # значения напечатаны программой на C с <linux/videodev2.h> (x86_64)
        self.assertEqual(v4l2.VIDIOC_QUERYCAP, 0x80685600)
        self.assertEqual(v4l2.VIDIOC_ENUM_FMT, 0xC0405602)
        self.assertEqual(v4l2.VIDIOC_G_FMT, 0xC0D05604)
        self.assertEqual(v4l2.VIDIOC_S_FMT, 0xC0D05605)
        self.assertEqual(v4l2.VIDIOC_REQBUFS, 0xC0145608)
        self.assertEqual(v4l2.VIDIOC_QUERYBUF, 0xC0585609)
        self.assertEqual(v4l2.VIDIOC_QBUF, 0xC058560F)
        self.assertEqual(v4l2.VIDIOC_DQBUF, 0xC0585611)
        self.assertEqual(v4l2.VIDIOC_STREAMON, 0x40045612)
        self.assertEqual(v4l2.VIDIOC_STREAMOFF, 0x40045613)
        self.assertEqual(v4l2.VIDIOC_ENUM_FRAMESIZES, 0xC02C564A)

    def test_fourcc(self):
        self.assertEqual(v4l2.fourcc_str(v4l2.MJPG), "MJPG")
        self.assertEqual(v4l2.MJPG, 0x47504A4D)


class Choice(unittest.TestCase):
    def test_pick_size(self):
        sizes = [(640, 360), (640, 480), (176, 144), (320, 240), (1280, 720)]
        self.assertEqual(v4l2.pick_size(sizes, 640), (640, 480))
        self.assertEqual(v4l2.pick_size(sizes, 1280), (1280, 720))
        self.assertEqual(v4l2.pick_size(sizes, 1920), (1280, 720))
        self.assertEqual(v4l2.pick_size(sizes, 300), (320, 240))
        self.assertIsNone(v4l2.pick_size([], 640))

    def test_pick_format(self):
        self.assertEqual(v4l2.pick_format([v4l2.YUYV, v4l2.MJPG]), v4l2.MJPG)
        self.assertEqual(v4l2.pick_format([v4l2.YUYV]), v4l2.YUYV)
        self.assertIsNone(v4l2.pick_format([v4l2.fourcc("H264")]))


class DeviceStructs(unittest.TestCase):
    """Упаковка структур без железа: ioctl подменён и отвечает как драйвер."""

    def setUp(self):
        self.dev = v4l2.Device.__new__(v4l2.Device)
        self.dev.fd = -1
        self.dev.path = "/dev/video0"

    def test_set_format_and_buffers(self):
        seen = {}

        def fake_ioctl(fd, req, buf, mutate):
            seen.setdefault(req, []).append(bytes(buf))
            if req == v4l2.VIDIOC_S_FMT:
                self.assertEqual(len(buf), 208)
                self.assertEqual(struct.unpack_from("=I", buf, 0)[0], 1)
                w, h, pix = struct.unpack_from("=III", buf, 8)
                struct.pack_into("=6I", buf, 8, w, h, pix, 1, 0, 614400)
            elif req == v4l2.VIDIOC_REQBUFS:
                self.assertEqual(struct.unpack_from("=III", buf, 0), (4, 1, 1))
                struct.pack_into("=I", buf, 0, 3)
            elif req == v4l2.VIDIOC_QUERYBUF:
                self.assertEqual(len(buf), 88)
                self.assertEqual(struct.unpack_from("=I", buf, 60)[0], 1)   # memory = MMAP
                struct.pack_into("=I", buf, 64, 0x8000)
                struct.pack_into("=I", buf, 72, 614400)
            elif req == v4l2.VIDIOC_DQBUF:
                struct.pack_into("=IIII", buf, 0, 2, 1, 12345, 0x40)
            return 0

        with mock.patch.object(v4l2.fcntl, "ioctl", fake_ioctl):
            fmt = self.dev.set_format(v4l2.MJPG, 640, 480)
            self.assertEqual((fmt.width, fmt.height, fmt.pixfmt, fmt.sizeimage),
                             (640, 480, v4l2.MJPG, 614400))
            self.assertEqual(self.dev.request_buffers(4), 3)
            self.assertEqual(self.dev.query_buffer(1), (0x8000, 614400))
            self.assertEqual(self.dev.dqbuf(), (2, 12345, 0x40))
            self.dev.stream(True)
            self.dev.stream(False)
        self.assertIn(v4l2.VIDIOC_STREAMON, seen)
        self.assertIn(v4l2.VIDIOC_STREAMOFF, seen)

    def test_dqbuf_eagain_is_none(self):
        def eagain(*a):
            raise BlockingIOError(errno.EAGAIN, "again")
        with mock.patch.object(v4l2.fcntl, "ioctl", eagain):
            self.assertIsNone(self.dev.dqbuf())

    def test_enum_stops_on_einval(self):
        def fake_ioctl(fd, req, buf, mutate):
            index = struct.unpack_from("=I", buf, 0)[0]
            if req == v4l2.VIDIOC_ENUM_FMT:
                if index >= 2:
                    raise OSError(errno.EINVAL, "end")
                struct.pack_into("=I", buf, 44, [v4l2.MJPG, v4l2.YUYV][index])
            elif req == v4l2.VIDIOC_ENUM_FRAMESIZES:
                if index >= 2:
                    raise OSError(errno.EINVAL, "end")
                struct.pack_into("=III", buf, 8, 1, *[(640, 480), (1280, 720)][index])
            return 0
        with mock.patch.object(v4l2.fcntl, "ioctl", fake_ioctl):
            self.assertEqual(self.dev.enum_formats(), [v4l2.MJPG, v4l2.YUYV])
            self.assertEqual(self.dev.enum_sizes(v4l2.MJPG), [(640, 480), (1280, 720)])

    def test_querycap(self):
        def fake_ioctl(fd, req, buf, mutate):
            struct.pack_into("=16s32s32sIII", buf, 0, b"uvcvideo", b"HP Cam", b"usb",
                             1, 0x84A00001, 0x04200001)
            return 0
        with mock.patch.object(v4l2.fcntl, "ioctl", fake_ioctl):
            caps = self.dev.querycap()
        self.assertEqual(caps["card"], "HP Cam")
        self.assertTrue(v4l2.is_capture(caps))


class Capture(unittest.TestCase):
    def test_single_frame_after_warmup(self):
        w = fakes.World()
        shots = grab(w)
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0].image.size, (1280, 720))     # уменьшает уже core
        self.assertEqual(w.set_formats, [(v4l2.MJPG, 640, 480)])
        # прогрев: не меньше 5 кадров и не меньше секунды
        self.assertGreaterEqual(w.dequeued, 30)
        self.assertEqual(w.stream_calls, [True, False])
        self.assertEqual(w.reqbufs, [4, 0])
        self.assertEqual(w.mapped, w.unmapped)
        self.assertEqual(w.open_handles, 0)

    def test_warmup_frames_dominate_when_fps_low(self):
        w = fakes.World(fps=2)                    # в темноте камера даёт мало кадров
        grab(w, warmup_frames=5, warmup_sec=0.5)
        self.assertEqual(w.dequeued, 6)

    def test_several_frames_with_pause(self):
        w = fakes.World()
        stamps = []

        def conv(data, fmt):
            stamps.append(w.clock())
            return imaging.convert(data, fmt)

        shots = grab(w, target=1280, count=3, convert=conv)
        self.assertEqual(len(shots), 3)
        self.assertEqual(w.set_formats, [(v4l2.MJPG, 1280, 720)])
        for a, b in zip(stamps, stamps[1:]):
            self.assertGreaterEqual(b - a, 1.0)
        self.assertLess(stamps[-1] - stamps[0], 2.2)

    def test_bad_frames_skipped(self):
        good = fakes.jpeg(64, 48)
        frames = [(good, 0)] * 40 + [(good, v4l2.BUF_FLAG_ERROR), (b"\xff\xd8garbage", 0),
                                     (good[:200], 0), (good, 0)]
        w = fakes.World(frames)
        shots = grab(w, warmup_frames=40, warmup_sec=0)
        self.assertEqual(len(shots), 1)
        self.assertEqual(w.dequeued, 44)

    def test_only_broken_frames(self):
        w = fakes.World(iter([(b"\xff\xd8junk", 0)] * 100))
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w, warmup_sec=0)
        self.assertEqual(cm.exception.kind, "io")
        self.assertEqual(w.open_handles, 0)
        self.assertEqual(w.stream_calls, [True, False])

    def test_busy(self):
        w = fakes.World()
        w.busy = True
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w)
        self.assertEqual(cm.exception.kind, "busy")
        self.assertEqual(w.stream_calls, [])          # чужой поток не трогали
        self.assertEqual(w.open_handles, 0)

    def test_open_errors(self):
        for code, kind in ((errno.EBUSY, "busy"), (errno.ENOENT, "missing"),
                           (errno.EACCES, "denied"), (errno.EIO, "io")):
            w = fakes.World()
            w.open_errors["/dev/video0"] = code
            with self.assertRaises(v4l2.CameraError) as cm:
                grab(w)
            self.assertEqual(cm.exception.kind, kind)

    def test_timeout(self):
        w = fakes.World(iter([]))
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w, timeout=5)
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertEqual(w.stream_calls, [True, False])
        self.assertEqual(w.mapped, w.unmapped)
        self.assertEqual(w.open_handles, 0)

    def test_partial_on_timeout(self):
        good = fakes.jpeg(64, 48)
        w = fakes.World(iter([(good, 0)] * 45))
        shots = grab(w, count=5, interval=1.0, warmup_sec=0, timeout=4)
        self.assertEqual(len(shots), 2)       # 45 кадров при 30 fps — полторы секунды

    def test_unplugged_mid_stream(self):
        w = fakes.World()
        w.dq_error = errno.ENODEV
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w)
        self.assertEqual(cm.exception.kind, "missing")
        self.assertEqual(w.stream_calls, [True, False])
        self.assertEqual(w.open_handles, 0)

    def test_unsupported(self):
        w = fakes.World()
        w.formats = [v4l2.fourcc("H264")]
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w)
        self.assertEqual(cm.exception.kind, "unsupported")
        w = fakes.World()
        w.caps["/dev/video0"] = 0x00800000          # только метаданные
        with self.assertRaises(v4l2.CameraError) as cm:
            grab(w)
        self.assertEqual(cm.exception.kind, "unsupported")

    def test_yuyv_camera(self):
        frame = bytes([81, 90, 81, 240]) * (64 * 48 // 2)     # красный
        w = fakes.World(iter([(frame, 0)] * 50))
        w.formats = [v4l2.YUYV]
        w.sizes = [(64, 48)]
        shots = grab(w, warmup_sec=0)
        r, g, b = shots[0].image.getpixel((10, 10))
        self.assertGreater(r, 200)
        self.assertLess(g, 40)


class Discovery(unittest.TestCase):
    def test_auto_skips_metadata_node(self):
        w = fakes.World()
        w.caps["/dev/video0"] = 0x00800000 | v4l2.CAP_STREAMING
        path = v4l2.find_camera("auto", opener=w.opener,
                                nodes=lambda: ["/dev/video0", "/dev/video1"])
        self.assertEqual(path, "/dev/video1")
        self.assertEqual(w.open_handles, 0)

    def test_auto_none(self):
        w = fakes.World()
        with self.assertRaises(v4l2.CameraError) as cm:
            v4l2.find_camera("auto", opener=w.opener, nodes=lambda: [])
        self.assertEqual(cm.exception.kind, "missing")
        w.open_errors["/dev/video0"] = errno.EACCES
        with self.assertRaises(v4l2.CameraError) as cm:
            v4l2.find_camera("auto", opener=w.opener, nodes=lambda: ["/dev/video0"])
        self.assertEqual(cm.exception.kind, "denied")

    def test_configured_path(self):
        self.assertEqual(v4l2.find_camera("/dev/video2", validate=lambda p: True), "/dev/video2")
        with self.assertRaises(v4l2.CameraError):
            v4l2.find_camera("/etc/hostname")              # не видеоустройство
        with self.assertRaises(v4l2.CameraError) as cm:
            v4l2.find_camera("/dev/video-nope")
        self.assertEqual(cm.exception.kind, "missing")

    def test_valid_device_path(self):
        self.assertFalse(v4l2.valid_device_path("/etc/passwd"))
        self.assertFalse(v4l2.valid_device_path("/dev/null"))

    def test_list_nodes(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("video10", "video2", "video0", "videoX", "media0"):
                Path(d, n).touch()
            self.assertEqual([os.path.basename(p) for p in v4l2.list_nodes(d)],
                             ["video0", "video2", "video10"])

    def test_probe(self):
        w = fakes.World()
        self.assertEqual(v4l2.probe("/dev/video0", opener=w.opener), "free")
        self.assertEqual(w.reqbufs, [0])
        w.busy = True
        self.assertEqual(v4l2.probe("/dev/video0", opener=w.opener), "busy")
        self.assertEqual(w.stream_calls, [])
        w.open_errors["/dev/video0"] = errno.ENOENT
        self.assertEqual(v4l2.probe("/dev/video0", opener=w.opener), "missing")
        self.assertEqual(w.open_handles, 0)

    def test_holders_and_name(self):
        with tempfile.TemporaryDirectory() as d:
            proc = Path(d, "proc")
            (proc / "4242" / "fd").mkdir(parents=True)
            (proc / "4242" / "comm").write_text("zoom\n")
            os.symlink("/dev/video0", proc / "4242" / "fd" / "7")
            (proc / "4343" / "fd").mkdir(parents=True)
            (proc / "4343" / "comm").write_text("kitty\n")
            os.symlink("/dev/null", proc / "4343" / "fd" / "1")
            self.assertEqual(v4l2.holders("/dev/video0", str(proc)), ["zoom"])
            sysfs = Path(d, "sys")
            (sysfs / "video0").mkdir(parents=True)
            (sysfs / "video0" / "name").write_text("HP Wide Vision\n")
            self.assertEqual(v4l2.device_name("/dev/video0", sysfs), "HP Wide Vision")
            self.assertEqual(v4l2.device_name("/dev/video9", sysfs), "")


if __name__ == "__main__":
    unittest.main()
