"""
Fix missing originals on Dropbox by searching the wider /Soqotra tree
and copying any matching file into the canonical
/Soqotra/ROCKART DATABASE/original_images/ folder.

Originals cannot be regenerated; truly-missing files are reported but skipped.

Env required: DATABASE_URL, DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REFRESH_TOKEN.
"""
import os

import dropbox
import psycopg2

DB_URL = os.environ['DATABASE_URL']
ORIG_FOLDER = '/Soqotra/ROCKART DATABASE/original_images'
SEARCH_ROOT = '/Soqotra'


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


def find_anywhere(dbx, filename, exclude_path_lower):
    """Return first matching file path under SEARCH_ROOT (excluding the missing target)."""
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
            if meta.path_lower == exclude_path_lower:
                continue
            return meta.path_display
    return None


def main():
    print('Connecting to Postgres…')
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute('SELECT image_path FROM images')
    rows = cur.fetchall()

    unique_originals = set()
    for (p,) in rows:
        if p:
            unique_originals.add(p.replace('\\', '/').split('/')[-1])
    print(f'  {len(rows)} image rows, {len(unique_originals)} unique originals referenced')

    print('Listing Dropbox /original_images …')
    dbx = get_dbx()
    existing = list_dropbox_folder_filenames(dbx, ORIG_FOLDER)
    print(f'  {len(existing)} present on Dropbox')

    missing = sorted(unique_originals - existing)
    print(f'  {len(missing)} missing — searching elsewhere …\n')

    copied = lost = 0
    lost_files = []
    for i, fname in enumerate(missing, 1):
        elsewhere = find_anywhere(
            dbx, fname, exclude_path_lower=f'{ORIG_FOLDER.lower()}/{fname.lower()}'
        )
        if elsewhere:
            try:
                dbx.files_copy_v2(elsewhere, f'{ORIG_FOLDER}/{fname}')
                copied += 1
                if copied <= 5 or copied % 25 == 0:
                    print(f'  ✓ [{i}/{len(missing)}] copy {fname}  ←  {elsewhere}')
            except dropbox.exceptions.ApiError as e:
                print(f'  ! copy failed for {fname}: {e}')
                lost += 1
                lost_files.append(fname)
        else:
            lost += 1
            lost_files.append(fname)

    print(f'\nDone: copied={copied}, irrecoverable={lost}')
    if lost_files:
        print('\nFiles not found anywhere on Dropbox:')
        for n in lost_files[:30]:
            print(f'  - {n}')
        if len(lost_files) > 30:
            print(f'  … and {len(lost_files) - 30} more')

    cur.close()
    conn.close()


if __name__ == '__main__':
    main()
