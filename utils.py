"""
Utility functions for the Rock Art application.

Image storage strategy
----------------------
When USE_DROPBOX is True (production), originals and thumbnails live in Dropbox
under the configured DROPBOX_ORIGINAL_FOLDER / DROPBOX_THUMBNAIL_FOLDER. The
DB stores relative paths like ``original_images/123_foo.JPG`` /
``thumbnails/thumb_123_foo.jpg`` — only the basename matters; the routing is
done in app.get_image_url().

When USE_DROPBOX is False (local dev), the same files are written to the
filesystem under static/uploads/{originals,thumbnails}.
"""
import os
from io import BytesIO
from pathlib import Path

from PIL import Image as PILImage
from flask import current_app
from werkzeug.utils import secure_filename


def allowed_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in current_app.config['ALLOWED_EXTENSIONS']


def _get_dropbox_client():
    """Return an SDK client using the configured refresh-token credentials."""
    import dropbox
    return dropbox.Dropbox(
        oauth2_refresh_token=current_app.config['DROPBOX_REFRESH_TOKEN'],
        app_key=current_app.config['DROPBOX_APP_KEY'],
        app_secret=current_app.config['DROPBOX_APP_SECRET'],
    )


def _build_thumbnail_bytes(image_bytes, size=(200, 200)):
    """Return JPEG bytes of a thumbnail built in memory from arbitrary input."""
    with PILImage.open(BytesIO(image_bytes)) as img:
        if img.mode in ('RGBA', 'LA', 'P'):
            background = PILImage.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            mask = img.split()[-1] if img.mode == 'RGBA' else None
            background.paste(img, mask=mask)
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')
        img.thumbnail(size, PILImage.Resampling.LANCZOS)
        out = BytesIO()
        img.save(out, 'JPEG', quality=85)
        return out.getvalue()


def save_uploaded_image(file, record_id):
    """Persist an uploaded image and its thumbnail.

    Returns (rel_original, rel_thumbnail, original_filename) on success,
    or (None, None, None) on failure.
    """
    if not file or not allowed_file(file.filename):
        return None, None, None

    original_filename = secure_filename(file.filename)
    filename = f"{record_id}_{original_filename}"
    thumb_filename = f"thumb_{Path(filename).stem}.jpg"

    image_bytes = file.read()
    if not image_bytes:
        return None, None, None

    try:
        thumb_bytes = _build_thumbnail_bytes(
            image_bytes, current_app.config['THUMBNAIL_SIZE']
        )
    except Exception as e:
        print(f"Thumbnail generation failed: {e}")
        return None, None, None

    if current_app.config.get('USE_DROPBOX', False):
        try:
            import dropbox
            dbx = _get_dropbox_client()
            mode = dropbox.files.WriteMode('overwrite')
            dbx.files_upload(
                image_bytes,
                f"{current_app.config['DROPBOX_ORIGINAL_FOLDER']}/{filename}",
                mode=mode,
            )
            dbx.files_upload(
                thumb_bytes,
                f"{current_app.config['DROPBOX_THUMBNAIL_FOLDER']}/{thumb_filename}",
                mode=mode,
            )
        except Exception as e:
            print(f"Dropbox upload failed for record {record_id}: {e}")
            return None, None, None
    else:
        original_folder = Path(current_app.config['ORIGINAL_FOLDER'])
        thumbnail_folder = Path(current_app.config['THUMBNAIL_FOLDER'])
        original_folder.mkdir(parents=True, exist_ok=True)
        thumbnail_folder.mkdir(parents=True, exist_ok=True)
        (original_folder / filename).write_bytes(image_bytes)
        (thumbnail_folder / thumb_filename).write_bytes(thumb_bytes)

    rel_original = f"original_images/{filename}"
    rel_thumbnail = f"thumbnails/{thumb_filename}"
    return rel_original, rel_thumbnail, original_filename


def delete_image_files(image_path, thumbnail_path):
    """Delete an image and its thumbnail from the active backend."""
    if current_app.config.get('USE_DROPBOX', False):
        try:
            dbx = _get_dropbox_client()
            for path in (image_path, thumbnail_path):
                if not path:
                    continue
                filename = path.replace('\\', '/').split('/')[-1]
                folder_key = (
                    'DROPBOX_THUMBNAIL_FOLDER'
                    if 'thumbnails' in path.lower()
                    else 'DROPBOX_ORIGINAL_FOLDER'
                )
                dbx_path = f"{current_app.config[folder_key]}/{filename}"
                try:
                    dbx.files_delete_v2(dbx_path)
                except Exception as e:
                    # File may already be gone; log and continue.
                    print(f"Dropbox delete skipped for {dbx_path}: {e}")
            return True
        except Exception as e:
            print(f"Dropbox delete failed: {e}")
            return False

    try:
        static_folder = Path(current_app.static_folder)
        for path in (image_path, thumbnail_path):
            if not path:
                continue
            local = static_folder / path.replace('\\', '/')
            if local.exists():
                local.unlink()
        return True
    except Exception as e:
        print(f"Local image delete failed: {e}")
        return False


def fetch_image_bytes_from_dropbox(rel_path):
    """Download an image from Dropbox by its DB-relative path. Returns bytes or None."""
    if not rel_path or not current_app.config.get('USE_DROPBOX', False):
        return None
    try:
        dbx = _get_dropbox_client()
        filename = rel_path.replace('\\', '/').split('/')[-1]
        folder_key = (
            'DROPBOX_THUMBNAIL_FOLDER'
            if 'thumbnails' in rel_path.lower()
            else 'DROPBOX_ORIGINAL_FOLDER'
        )
        dbx_path = f"{current_app.config[folder_key]}/{filename}"
        _, response = dbx.files_download(dbx_path)
        return response.content
    except Exception as e:
        print(f"Dropbox download failed for {rel_path}: {e}")
        return None


def parse_geopackage_filename(filename):
    """Extract (site, motif) from filenames like 'SHP412_M011_Mixed motifs_2.JPG'."""
    import re
    match = re.match(r'^([^_]+)_([^_]+)_.*', filename)
    if match:
        return match.group(1), match.group(2)
    return None, None


def import_type_descriptions_from_excel(excel_path):
    try:
        import pandas as pd
        df = pd.read_excel(excel_path, sheet_name='Sheet1')
        return dict(zip(df['Type'], df['Description']))
    except Exception as e:
        print(f"Error importing type descriptions: {e}")
        return {}
