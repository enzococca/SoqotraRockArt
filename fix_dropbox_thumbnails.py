"""
Fix missing thumbnails on Dropbox by:
  1. Listing every thumbnail referenced in the Postgres images table.
  2. For each missing one in /Soqotra/ROCKART DATABASE/thumbnails/, search the
     wider /Soqotra tree for an existing copy and copy it into place.
  3. For thumbnails not found anywhere, download the matching original from
     /Soqotra/ROCKART DATABASE/original_images/, regenerate a 200x200 JPEG and
     upload it to the canonical thumbnails folder.

Env required: DATABASE_URL, DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REFRESH_TOKEN.
"""
import os
import sys
from io import BytesIO

import dropbox
import psycopg2
from PIL import Image as PILImage

DB_URL = os.environ['DATABASE_URL']
THUMBS_FOLDER = '/Soqotra/ROCKART DATABASE/thumbnails'
ORIG_FOLDER = '/Soqotra/ROCKART DATABASE/original_images'
SEARCH_ROOT = '/Soqotra'
THUMB_SIZE = (200, 200)


def get_dbx():
    return dropbox.Dropbox(
        oauth2_refresh_token=os.environ['DROPBOX_REFRESH_TOKEN'],
        app_key=os.environ['DROPBOX_APP_KEY'],
        app_secret=os.environ['DROPBOX_APP_SECRET'],
    )


def list_dropbox_folder_filenames(dbx, path):
    names = set()
    try:
        result = dbx.files_list_folder(path, limit=2000)
    except dropbox.exceptions.ApiError as e:
        print(f'!! list {path}: {e}')
        return names
    while True:
        for entry in result.entries:
            if isinstance(entry, dropbox.files.FileMetadata):
                names.add(entry.name)
        if not result.has_more:
            break
        result = dbx.files_list_folder_continue(result.cursor)
    return names


def find_anywhere(dbx, filename):
    """Return the first matching file path under SEARCH_ROOT, else None."""
    try:
        res = dbx.files_search_v2(
            query=filename,
            options=dropbox.files.SearchOptions(
                path=SEARCH_ROOT,
                max_results=20,
                file_status=dropbox.files.FileStatus.active,
                filename_only=True,
            ),
        )
    except dropbox.exceptions.ApiError as e:
        print(f'!! search {filename}: {e}')
        return None
    for match in res.matches:
        meta = match.metadata.get_metadata()
        if isinstance(meta, dropbox.files.FileMetadata) and meta.name == filename:
            # Skip if it's the canonical missing target itself
            if meta.path_lower == f'{THUMBS_FOLDER.lower()}/{filename.lower()}':
                continue
            return meta.path_display
    return None


def regenerate_from_original(dbx, original_basename, thumb_basename):
    """Download original, build thumbnail in memory, upload."""
    src_path = f'{ORIG_FOLDER}/{original_basename}'
    try:
        _, response = dbx.files_download(src_path)
    except dropbox.exceptions.ApiError as e:
        print(f'   no original at {src_path}: {e}')
        return False
    with PILImage.open(BytesIO(response.content)) as img:
        if img.mode in ('RGBA', 'LA', 'P'):
            bg = PILImage.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
            img = bg
        elif img.mode != 'RGB':
            img = img.convert('RGB')
        img.thumbnail(THUMB_SIZE, PILImage.Resampling.LANCZOS)
        out = BytesIO()
        img.save(out, 'JPEG', quality=85)
    dbx.files_upload(
        out.getvalue(),
        f'{THUMBS_FOLDER}/{thumb_basename}',
        mode=dropbox.files.WriteMode('overwrite'),
    )
    return True


def main():
    print('Connecting to Postgres…')
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute('SELECT thumbnail_path, image_path FROM images')
    rows = cur.fetchall()
    print(f'  {len(rows)} image rows')

    # Unique thumbnail filename (basename only) → an example original basename
    thumb_to_original = {}
    for thumb_path, orig_path in rows:
        if not thumb_path:
            continue
        thumb_name = thumb_path.replace('\\', '/').split('/')[-1]
        orig_name = orig_path.replace('\\', '/').split('/')[-1] if orig_path else ''
        thumb_to_original.setdefault(thumb_name, orig_name)
    print(f'  {len(thumb_to_original)} unique thumbnails referenced')

    print('Listing Dropbox /thumbnails …')
    dbx = get_dbx()
    existing = list_dropbox_folder_filenames(dbx, THUMBS_FOLDER)
    print(f'  {len(existing)} present on Dropbox')

    missing = [(t, o) for t, o in thumb_to_original.items() if t not in existing]
    print(f'  {len(missing)} missing — fixing …\n')

    copied = regenerated = failed = 0
    for thumb_name, orig_name in missing:
        # Try to find an existing copy elsewhere
        elsewhere = find_anywhere(dbx, thumb_name)
        if elsewhere:
            try:
                dbx.files_copy_v2(elsewhere, f'{THUMBS_FOLDER}/{thumb_name}')
                copied += 1
                if copied <= 5 or copied % 50 == 0:
                    print(f'  ✓ copy {thumb_name} ← {elsewhere}')
                continue
            except dropbox.exceptions.ApiError as e:
                print(f'  ! copy failed for {thumb_name}: {e}')

        # Fallback: regenerate from original
        if not orig_name:
            print(f'  ✗ no original known for {thumb_name}; skip')
            failed += 1
            continue
        try:
            if regenerate_from_original(dbx, orig_name, thumb_name):
                regenerated += 1
                if regenerated <= 5 or regenerated % 50 == 0:
                    print(f'  ✓ regenerated {thumb_name} from {orig_name}')
            else:
                failed += 1
        except Exception as e:
            print(f'  ! regenerate failed for {thumb_name}: {e}')
            failed += 1

    print(
        f'\nDone: copied={copied}, regenerated={regenerated}, '
        f'failed={failed}, total_processed={len(missing)}'
    )
    cur.close()
    conn.close()


if __name__ == '__main__':
    main()
