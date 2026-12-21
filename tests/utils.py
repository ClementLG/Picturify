import os
from PIL import Image, ImageCms
from PIL.PngImagePlugin import PngInfo
import piexif


def get_srgb_icc_profile():
    return ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()


def create_dummy_image(
    filename,
    format='JPEG',
    size=(100, 100),
    exif_data=None,
    mode='RGB',
    icc_profile=None,
    png_text=None,
    quality=85,
):
    """
    Creates a realistic non-uniform test image with optional EXIF, ICC profile, and PNG text metadata.
    """
    if mode == 'RGBA':
        image = Image.new('RGBA', size, (0, 0, 0, 0))
        px = image.load()
        for y in range(size[1]):
            for x in range(size[0]):
                alpha = 0 if x < size[0] // 4 else 255
                px[x, y] = ((x * 3) % 256, (y * 5) % 256, ((x + y) * 2) % 256, alpha)
    else:
        image = Image.new(mode, size)
        px = image.load()
        for y in range(size[1]):
            for x in range(size[0]):
                px[x, y] = ((x * 3) % 256, (y * 5) % 256, ((x + y) * 2) % 256)

    save_kwargs = {'format': format}
    if exif_data:
        save_kwargs['exif'] = piexif.dump(exif_data)
    if icc_profile:
        save_kwargs['icc_profile'] = icc_profile

    if format == 'JPEG':
        save_kwargs['quality'] = quality
    elif format == 'PNG' and png_text:
        pnginfo = PngInfo()
        for k, v in png_text.items():
            pnginfo.add_text(k, v)
        save_kwargs['pnginfo'] = pnginfo
    elif format == 'WEBP':
        save_kwargs['lossless'] = True

    image.save(filename, **save_kwargs)
    return filename


def get_exif_data(filename):
    """Returns raw piexif dict if EXIF bytes are present, else None."""
    try:
        with Image.open(filename) as img:
            if 'exif' in img.info:
                return piexif.load(img.info['exif'])
            return None
    except Exception:
        return None
