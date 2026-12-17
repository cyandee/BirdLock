"""Read camera previews or render RAW to sRGB without editing the original."""
from contextlib import contextmanager
from datetime import timezone
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore

import cv2
import numpy as np
from PIL import Image, ImageCms, TiffImagePlugin
from PIL.ExifTags import Base as Tag

RAW_EXT = {'.arw', '.nef', '.nrw', '.cr2', '.cr3', '.raf', '.dng', '.rw2', '.orf', '.pef', '.srw'}
RAW_MODES = ('camera', 'raw')
_decode_slots = BoundedSemaphore(2)
_raw_orientation = {0: 1, 3: 3, 5: 8, 6: 6}


@contextmanager
def _opened(path, *, allow_preview=True):
    try:
        import rawpy
    except ImportError as error:
        raise ValueError('缺少 RAW 解码组件；请使用完整安装包，或先在相机软件中转换为 JPEG。') from error
    try:
        with _decode_slots:
            try:
                raw = rawpy.imread(str(path))
            except rawpy.LibRawFileUnsupportedError:
                # Some Sony compressions are rejected before extract_thumb is available.
                if not allow_preview or Path(path).suffix.lower() != '.arw':
                    raise
                preview = _sony_preview(path)
                if preview is None:
                    raise
                yield rawpy, None, preview
                return
            with raw:
                yield rawpy, raw, _preview(rawpy, raw) if allow_preview else None
    except (rawpy.LibRawError, OSError) as error:
        raise ValueError('无法读取该 RAW 或压缩格式；可尝试相机内直出 JPEG 或转换为 DNG。') from error


def _jpeg_preview(data, expected_size=None):
    try:
        with Image.open(BytesIO(data), formats=['JPEG']) as image:
            if expected_size is not None and image.size != expected_size:
                return None
            exif = Image.Exif()
            if encoded_exif := image.info.get('exif'):
                exif.load(encoded_exif)
            profile = image.info.get('icc_profile')
            rgb = image.convert('RGB')
            if profile:
                rgb = ImageCms.profileToProfile(rgb, BytesIO(profile), ImageCms.createProfile('sRGB'), outputMode='RGB')
            return np.asarray(rgb), exif
    except (ImageCms.PyCMSError, Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        return None


def _sony_preview(path):
    """Read the camera JPEG in Sony ARW IFD2, skipping the small preview and thumbnail."""
    try:
        with open(path, 'rb') as fp:
            size = fp.seek(0, 2)
            fp.seek(0)
            header = fp.read(8)
            if len(header) != 8 or header[:4] not in (b'II*\0', b'MM\0*'):
                return None
            directory = TiffImagePlugin.ImageFileDirectory_v2(header)
            for index in range(3):
                if not 8 <= directory.next < size:
                    return None
                fp.seek(directory.next)
                directory.load(fp)
                if index == 0 and directory.get(Tag.Make) != 'SONY':
                    return None
            if directory.get(Tag.Compression) != 7:  # JPEG
                return None
            start = directory.get(Tag.JpegIFOffset)
            length = directory.get(Tag.JpegIFByteCount)
            if not (isinstance(start, int) and isinstance(length, int) and
                    0 < length <= (64 << 20) and 0 < start <= size - length):
                return None
            fp.seek(start)
            expected = directory.get(Tag.ImageWidth), directory.get(Tag.ImageLength)
            return _jpeg_preview(fp.read(length), expected)
    except (OSError, ValueError, TypeError, SyntaxError, OverflowError):
        return None


def _preview(rawpy, raw):
    try:
        thumb = raw.extract_thumb()
    except rawpy.LibRawError:
        return None
    if thumb.format == rawpy.ThumbFormat.JPEG:
        return _jpeg_preview(thumb.data)
    if thumb.format == rawpy.ThumbFormat.BITMAP:
        return thumb.data, None
    return None


def _metadata(path, raw, preview):
    from .frames import clean_exif_text, exif_metadata

    if raw is None:
        # The ARW's JPEG has no capture metadata. Read the outer EXIF without
        # asking Pillow to decode the sensor data as a TIFF image.
        with open(path, 'rb') as fp:
            exif = Image.Exif()
            exif.load_from_fp(fp)
            info, captured = exif_metadata(exif)
            sub = exif.get_ifd(Tag.ExifOffset)
            orientation = exif.get(Tag.Orientation, 1)
            width, height = sub.get(Tag.ExifImageWidth, 0), sub.get(Tag.ExifImageHeight, 0)
            if not all(type(n) is int and 0 < n <= 100_000 for n in (width, height)):
                width = height = 0
            return info, captured, orientation if orientation in range(1, 9) else 1, width, height

    sizes = raw.sizes
    orientation = _raw_orientation.get(sizes.flip, 1)
    full_w, full_h = sizes.width, sizes.height
    exif = preview[1] if preview is not None else None
    info, captured = exif_metadata(exif or Image.Exif())
    if exif and exif.get(0x0112) in range(1, 9):
        orientation = int(exif[0x0112])
    try:
        with Image.open(path) as container:
            outer = container.getexif()
            if outer:
                metadata, date = exif_metadata(outer)
                for key, value in vars(metadata).items():
                    if value is not None:
                        setattr(info, key, value)
                if date is not None:
                    captured = date
                if outer.get(0x0112) in range(1, 9):
                    orientation = int(outer[0x0112])
    except (OSError, ValueError, SyntaxError):
        pass
    other = raw.other
    if captured is None and other.timestamp and other.timestamp.year > 1970:
        captured = other.timestamp.replace(tzinfo=timezone.utc).timestamp()
        info.dateTimeOriginal = other.timestamp.strftime('%Y:%m:%d %H:%M:%S')
    if not info.lens:
        info.lens = clean_exif_text(raw.lens.model)
    for field, source in (('iso', 'iso_speed'), ('focalLength', 'focal_length'),
                          ('exposureTime', 'shutter_speed'), ('fNumber', 'aperture')):
        value = getattr(other, source)
        if not getattr(info, field) and value and np.isfinite(value) and value > 0:
            setattr(info, field, int(value) if field == 'iso' else float(value))
    return info, captured, orientation, full_w, full_h


def inspect(path, id, mode):
    from .frames import SourceFrame

    if mode not in RAW_MODES:
        raise ValueError('无效的 RAW 渲染策略')
    with _opened(path) as (rawpy, raw, preview):
        info, captured, orientation, full_w, full_h = _metadata(path, raw, preview)
        if preview is not None and (mode == 'camera' or raw is None):
            h, w = preview[0].shape[:2]
            source = 'embedded'
        else:
            try:
                # Metadata access may already have unpacked this handle.
                _ = raw.raw_image.shape
                w, h, source = full_w, full_h, 'decoded'
            except rawpy.LibRawError:
                if preview is None:
                    raise
                h, w = preview[0].shape[:2]
                source = 'embedded'
    if orientation >= 5:
        w, h, full_w, full_h = h, w, full_h, full_w
    st = Path(path).stat()
    return SourceFrame(id, str(Path(path).absolute()), w, h, orientation, captured, st.st_size,
                       st.st_mtime, info, dict(mode=mode, source=source, fullWidth=full_w, fullHeight=full_h))


def pixels(frame, scale, gray):
    from .frames import _apply_orientation

    use_preview = frame.raw['source'] == 'embedded'
    with _opened(frame.path, allow_preview=use_preview) as (rawpy, raw, embedded):
        if use_preview:
            if embedded is None:
                raise ValueError('RAW 机内预览不可用，请重新导入并选择高分辨率解码。')
            rgb = embedded[0]
        else:
            rgb = raw.postprocess(use_camera_wb=True, output_color=rawpy.ColorSpace.sRGB,
                                  output_bps=8, user_flip=0, half_size=scale <= .5)
    image = _apply_orientation(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY if gray else cv2.COLOR_RGB2BGR), frame.orientation)
    if scale < .999:
        target = (max(1, round(frame.pixelWidth*scale)), max(1, round(frame.pixelHeight*scale)))
        if target[0] < image.shape[1] or target[1] < image.shape[0]:
            image = cv2.resize(image, target, interpolation=cv2.INTER_AREA)
    return image


def fingerprint_suffix(frame):
    try:
        import rawpy
        version = '.'.join(map(str, rawpy.libraw_version))
    except ImportError:
        version = 'unavailable'
    return f"|raw-v1:{version}:{frame.raw['mode']}:{frame.raw['source']}"


def has_preview_limit(frame):
    if not frame.raw or frame.raw.get('source') != 'embedded':
        return False
    width, height = frame.raw['fullWidth'], frame.raw['fullHeight']
    return (width == 0 or height == 0 or
            frame.pixelWidth < width * .95 or frame.pixelHeight < height * .95)


def quality_notices(frames):
    limited = [f for f in frames if has_preview_limit(f)]
    previews = sum(1 for f in frames if f.raw and f.raw['mode'] == 'raw' and f.raw['source'] == 'embedded')
    decoded = sum(1 for f in frames if f.raw and f.raw['mode'] == 'camera' and f.raw['source'] == 'decoded')
    notices = []
    if previews:
        notices.append(f'{previews} 张 RAW 无法高分辨率解码，已改用机内预览')
    if decoded:
        notices.append(f'{decoded} 张 RAW 无可用机内预览，已改用高分辨率解码')
    if limited:
        w, h = limited[0].pixelWidth, limited[0].pixelHeight
        notices.append(f'{len(limited)} 张 RAW 的机内预览有分辨率限制（首张 {w}×{h}）；全分辨率导出需重新导入并选择高分辨率 RAW。')
    return notices
