"""
Main Flask application for Rock Art Database Manager.
"""
import os
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, render_template, redirect, url_for, flash, request, jsonify, send_file
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from werkzeug.utils import secure_filename
import xlsxwriter
from io import BytesIO
from threading import Lock

from config import config
from models import db, User, RockArt, Image, TypeDescription, Tracing, AuditLog, ROLES, ROLE_RANK
from functools import wraps
from forms import LoginForm, RegistrationForm, RockArtForm, ImageUploadForm, SearchForm, TypeDescriptionForm
from utils import save_uploaded_image, delete_image_files, import_type_descriptions_from_excel, fetch_image_bytes_from_dropbox

# Initialize Flask app
app = Flask(__name__)

# Load configuration
env = os.environ.get('FLASK_ENV', 'development')
app.config.from_object(config[env])

# Initialize extensions
db.init_app(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access this page.'


@login_manager.user_loader
def load_user(user_id):
    """Load user by ID for Flask-Login."""
    return User.query.get(int(user_id))


# ----------------------------------------------------------------------------
# RBAC + audit helpers
# ----------------------------------------------------------------------------
def require_role(min_role):
    """Decorator: only users whose role >= min_role can access the route."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            if not getattr(current_user, 'has_role', None) or not current_user.has_role(min_role):
                flash(f'This action requires "{min_role}" privileges.', 'warning')
                return redirect(url_for('index'))
            return view(*args, **kwargs)
        return wrapper
    return decorator


def log_action(action, entity_type=None, entity_id=None, details=None):
    """Persist an entry in audit_log. Best-effort: never blocks the request."""
    try:
        entry = AuditLog(
            user_id=current_user.id if current_user.is_authenticated else None,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details,
            ip_address=(request.headers.get('X-Forwarded-For', request.remote_addr or '')[:45]),
            user_agent=request.headers.get('User-Agent', '')[:512],
        )
        db.session.add(entry)
        db.session.commit()
    except Exception as e:
        print(f'audit_log write failed for {action}: {e}')
        db.session.rollback()


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

# Dropbox link cache (in-memory cache for temporary links)
# Format: {filename: {'url': 'https://...', 'expires': datetime}}
_dropbox_link_cache = {}
_cache_lock = Lock()


_dropbox_client = None


def _get_dropbox_client():
    """Return a process-wide Dropbox client so the OAuth access token is
    refreshed once and reused, instead of on every temporary-link request."""
    global _dropbox_client
    with _cache_lock:
        if _dropbox_client is None:
            import dropbox
            _dropbox_client = dropbox.Dropbox(
                oauth2_refresh_token=app.config['DROPBOX_REFRESH_TOKEN'],
                app_key=app.config['DROPBOX_APP_KEY'],
                app_secret=app.config['DROPBOX_APP_SECRET'],
            )
        return _dropbox_client


def get_dropbox_temporary_link(dropbox_path):
    """
    Get a temporary link from Dropbox API with caching.

    Args:
        dropbox_path: Full path in Dropbox like '/Soqotra/ROCKART DATABASE/original_images/file.jpg'

    Returns:
        Temporary download URL (valid for 4 hours) or None if failed
    """
    # Check cache first
    with _cache_lock:
        if dropbox_path in _dropbox_link_cache:
            cached = _dropbox_link_cache[dropbox_path]
            if cached['expires'] > datetime.now():
                return cached['url']
            else:
                # Expired, remove from cache
                del _dropbox_link_cache[dropbox_path]

    # Generate new temporary link
    try:
        dbx = _get_dropbox_client()

        # Get temporary link (valid for 4 hours)
        result = dbx.files_get_temporary_link(dropbox_path)
        temp_url = result.link

        # Cache the link (expires in 3 hours to be safe)
        with _cache_lock:
            _dropbox_link_cache[dropbox_path] = {
                'url': temp_url,
                'expires': datetime.now() + timedelta(seconds=app.config['DROPBOX_LINK_CACHE_TIMEOUT'])
            }

        return temp_url

    except Exception as e:
        # Log error and return None to fallback to local
        print(f"Dropbox API Error for {dropbox_path}: {str(e)}")
        return None


def get_image_url(image_path):
    """
    Convert local image path to Dropbox URL if USE_DROPBOX is enabled.

    Args:
        image_path: Path like 'original_images\\_DSC3341.JPG' or 'thumbnails\\thumb__DSC3341.JPG'

    Returns:
        Full URL to image (Dropbox if enabled, otherwise local static URL)
    """
    if not image_path:
        return None

    # If Dropbox is not enabled, return local static URL
    if not app.config.get('USE_DROPBOX', False):
        # Convert backslash to forward slash for web URLs
        web_path = image_path.replace('\\', '/')
        return url_for('static', filename=web_path)

    # Extract filename from path (handle both / and \ separators)
    normalized_path = image_path.replace('\\', '/')
    filename = normalized_path.split('/')[-1]

    # Determine which Dropbox folder based on path
    # If path contains 'thumbnails', use thumbnail folder, otherwise use original folder
    if 'thumbnails' in normalized_path.lower():
        dropbox_folder = app.config['DROPBOX_THUMBNAIL_FOLDER']
    else:
        dropbox_folder = app.config['DROPBOX_ORIGINAL_FOLDER']

    # Construct full Dropbox path
    dropbox_path = f"{dropbox_folder}/{filename}"

    # Get temporary link from Dropbox API
    temp_url = get_dropbox_temporary_link(dropbox_path)

    if temp_url:
        # Use Markup to prevent HTML escaping
        from markupsafe import Markup
        return Markup(temp_url)
    else:
        # Fallback to local static URL if Dropbox API fails
        web_path = image_path.replace('\\', '/')
        return url_for('static', filename=web_path)


# Register Jinja2 filter
app.jinja_env.filters['image_url'] = get_image_url


# ============================================================================
# AUTHENTICATION ROUTES
# ============================================================================

@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login page."""
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        if user is None or not user.check_password(form.password.data):
            flash('Invalid username or password', 'danger')
            return redirect(url_for('login'))

        login_user(user)
        user.last_login_at = datetime.now()
        db.session.commit()
        log_action('login', entity_type='user', entity_id=user.id)
        flash(f'Welcome back, {user.username}!', 'success')

        # Redirect to next page or index
        next_page = request.args.get('next')
        return redirect(next_page) if next_page else redirect(url_for('index'))

    return render_template('login.html', form=form)


@app.route('/register', methods=['GET', 'POST'])
def register():
    """Registration page."""
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    form = RegistrationForm()
    if form.validate_on_submit():
        user = User(username=form.username.data, email=form.email.data)
        user.set_password(form.password.data)
        db.session.add(user)
        db.session.commit()

        flash('Registration successful! You can now log in.', 'success')
        return redirect(url_for('login'))

    return render_template('register.html', form=form)


@app.route('/logout')
@login_required
def logout():
    """Logout current user."""
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))


# ============================================================================
# MAIN ROUTES
# ============================================================================

@app.route('/')
def index():
    """Landing page (anonymous) or dashboard (authenticated)."""
    if not current_user.is_authenticated:
        return render_template('landing.html')

    total_records = RockArt.query.count()
    total_images = Image.query.count()
    recent_records = RockArt.query.order_by(RockArt.created_at.desc()).limit(5).all()

    return render_template('index.html',
                           total_records=total_records,
                           total_images=total_images,
                           recent_records=recent_records)


@app.route('/records')
@login_required
def records():
    """List all rock art records with pagination and search."""
    page = request.args.get('page', 1, type=int)
    search_query = request.args.get('q', '', type=str)

    query = RockArt.query

    # Apply search filter if query exists
    if search_query:
        search_pattern = f'%{search_query}%'
        query = query.filter(
            db.or_(
                RockArt.site.like(search_pattern),
                RockArt.motif.like(search_pattern),
                RockArt.panel.like(search_pattern),
                RockArt.groups.like(search_pattern),
                RockArt.type.like(search_pattern),
                RockArt.description.like(search_pattern)
            )
        )

    # Paginate results
    pagination = query.order_by(RockArt.created_at.desc()).paginate(
        page=page,
        per_page=app.config['RECORDS_PER_PAGE'],
        error_out=False
    )

    return render_template('records.html',
                           records=pagination.items,
                           pagination=pagination,
                           search_query=search_query)


@app.route('/record/<int:record_id>')
@login_required
def record_detail(record_id):
    """View detailed information about a specific record."""
    record = RockArt.query.get_or_404(record_id)
    return render_template('record_detail.html', record=record)


@app.route('/record/new', methods=['GET', 'POST'])
@require_role('editor')
def record_create():
    """Create a new rock art record."""
    form = RockArtForm()

    # Populate type choices
    types = TypeDescription.query.all()
    form.type.choices = [('', '-- Select Type --')] + [(t.type_name, t.type_name) for t in types]

    if form.validate_on_submit():
        record = RockArt(
            site=form.site.data,
            motif=form.motif.data,
            panel=form.panel.data,
            groups=form.groups.data,
            type=form.type.data,
            date=form.date.data,
            description=form.description.data
        )

        # Parse coordinates if provided
        if form.latitude.data and form.longitude.data:
            try:
                record.latitude = float(form.latitude.data)
                record.longitude = float(form.longitude.data)
            except ValueError:
                flash('Invalid coordinates format', 'warning')

        db.session.add(record)
        db.session.commit()
        log_action('record_create', 'record', record.id,
                   {'site': record.site, 'motif': record.motif})

        flash('Record created successfully!', 'success')
        return redirect(url_for('record_detail', record_id=record.id))

    return render_template('record_form.html', form=form, title='New Record')


@app.route('/record/<int:record_id>/edit', methods=['GET', 'POST'])
@require_role('editor')
def record_edit(record_id):
    """Edit an existing rock art record."""
    record = RockArt.query.get_or_404(record_id)
    form = RockArtForm(obj=record)

    # Populate type choices
    types = TypeDescription.query.all()
    form.type.choices = [('', '-- Select Type --')] + [(t.type_name, t.type_name) for t in types]

    if form.validate_on_submit():
        record.site = form.site.data
        record.motif = form.motif.data
        record.panel = form.panel.data
        record.groups = form.groups.data
        record.type = form.type.data
        record.date = form.date.data
        record.description = form.description.data

        # Parse coordinates if provided
        if form.latitude.data and form.longitude.data:
            try:
                record.latitude = float(form.latitude.data)
                record.longitude = float(form.longitude.data)
            except ValueError:
                flash('Invalid coordinates format', 'warning')

        db.session.commit()
        log_action('record_edit', 'record', record.id,
                   {'site': record.site, 'motif': record.motif})
        flash('Record updated successfully!', 'success')
        return redirect(url_for('record_detail', record_id=record.id))

    # Pre-populate coordinate fields
    if request.method == 'GET':
        if record.latitude:
            form.latitude.data = str(record.latitude)
        if record.longitude:
            form.longitude.data = str(record.longitude)

    return render_template('record_form.html', form=form, title='Edit Record', record=record)


@app.route('/record/<int:record_id>/delete', methods=['POST'])
@require_role('editor')
def record_delete(record_id):
    """Delete a rock art record and all associated images."""
    record = RockArt.query.get_or_404(record_id)

    # Delete all associated images from filesystem
    for image in record.images:
        delete_image_files(image.image_path, image.thumbnail_path)

    rec_meta = {'site': record.site, 'motif': record.motif, 'images': len(record.images)}
    # Delete record (cascade will delete image records)
    db.session.delete(record)
    db.session.commit()
    log_action('record_delete', 'record', record_id, rec_meta)

    flash('Record deleted successfully!', 'success')
    return redirect(url_for('records'))


# ============================================================================
# IMAGE ROUTES
# ============================================================================

@app.route('/record/<int:record_id>/upload', methods=['POST'])
@require_role('editor')
def image_upload(record_id):
    """Upload image to a record."""
    record = RockArt.query.get_or_404(record_id)

    if 'image' not in request.files:
        if request.is_json:
            return jsonify({'success': False, 'error': 'No file selected'}), 400
        flash('No file selected', 'danger')
        return redirect(url_for('record_detail', record_id=record_id))

    file = request.files['image']

    if file.filename == '':
        if request.is_json:
            return jsonify({'success': False, 'error': 'No file selected'}), 400
        flash('No file selected', 'danger')
        return redirect(url_for('record_detail', record_id=record_id))

    # Save image and create thumbnail
    original_path, thumbnail_path, original_filename = save_uploaded_image(file, record_id)

    if original_path and thumbnail_path:
        # Create image record
        image = Image(
            record_id=record_id,
            image_path=original_path,
            thumbnail_path=thumbnail_path,
            original_filename=original_filename
        )
        db.session.add(image)
        db.session.commit()
        log_action('image_upload', 'image', image.id,
                   {'record_id': record_id, 'filename': original_filename})

        if request.is_json:
            return jsonify({'success': True, 'image_id': image.id})
        flash('Image uploaded successfully!', 'success')
    else:
        if request.is_json:
            return jsonify({'success': False, 'error': 'Error uploading image'}), 500
        flash('Error uploading image', 'danger')

    return redirect(url_for('record_detail', record_id=record_id))


@app.route('/image/<int:image_id>/delete', methods=['POST'])
@require_role('editor')
def image_delete(image_id):
    """Delete an image."""
    image = Image.query.get_or_404(image_id)
    record_id = image.record_id
    img_meta = {'record_id': record_id, 'filename': image.original_filename}

    # Delete files from filesystem
    delete_image_files(image.image_path, image.thumbnail_path)

    # Delete database record
    db.session.delete(image)
    db.session.commit()
    log_action('image_delete', 'image', image_id, img_meta)

    flash('Image deleted successfully!', 'success')
    return redirect(url_for('record_detail', record_id=record_id))


@app.route('/image/<int:image_id>/view')
@login_required
def image_view(image_id):
    """View image with magnifier and screenshot capability."""
    image = Image.query.get_or_404(image_id)
    record = image.record
    return render_template('image_viewer.html', image=image, record=record)


# ============================================================================
# MAP ROUTES
# ============================================================================

@app.route('/map')
@login_required
def map_view():
    """Display all records on a map."""
    # Get records with coordinates
    records = RockArt.query.filter(
        RockArt.latitude.isnot(None),
        RockArt.longitude.isnot(None)
    ).all()

    # Convert to GeoJSON format
    features = []
    for record in records:
        features.append({
            'type': 'Feature',
            'geometry': {
                'type': 'Point',
                'coordinates': [record.longitude, record.latitude]
            },
            'properties': {
                'id': record.id,
                'site': record.site,
                'motif': record.motif,
                'type': record.type,
                'description': record.description[:100] if record.description else ''
            }
        })

    geojson = {
        'type': 'FeatureCollection',
        'features': features
    }

    # Check for custom basemap
    basemap_path = Path(app.static_folder) / 'basemaps' / 'soqotra.tif'
    has_basemap = basemap_path.exists()

    return render_template('map.html', geojson=geojson, has_basemap=has_basemap)


@app.route('/viewer/thumb/<int:image_id>')
def viewer_thumb(image_id):
    """Public redirect to an image thumbnail, limited to records the public
    viewer already exposes (those with coordinates)."""
    image = Image.query.get_or_404(image_id)
    record = image.record
    if record is None or record.latitude is None or record.longitude is None:
        return ('Not found', 404)
    url = get_image_url(image.thumbnail_path or image.image_path)
    if not url:
        return ('Not found', 404)
    resp = redirect(str(url))
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/viewer')
def public_viewer():
    """Public viewer accessible without login."""
    # Get all records with coordinates
    records = RockArt.query.filter(
        RockArt.latitude.isnot(None),
        RockArt.longitude.isnot(None)
    ).all()

    # Convert to GeoJSON
    features = []
    for record in records:
        # Get first image thumbnail URL if exists
        # Lazy: the browser asks /viewer/thumb/<id> only when it shows the image,
        # so rendering does not wait on one Dropbox API call per record
        thumbnail_url = url_for('viewer_thumb', image_id=record.images[0].id) if record.images else None

        features.append({
            'type': 'Feature',
            'geometry': {
                'type': 'Point',
                'coordinates': [record.longitude, record.latitude]
            },
            'properties': {
                'id': record.id,
                'site': record.site,
                'motif': record.motif,
                'panel': record.panel,
                'groups': record.groups,
                'type': record.type,
                'date': record.date.strftime('%Y-%m-%d') if record.date else None,
                'description': record.description,
                'image_count': len(record.images),
                'thumbnail': thumbnail_url
            }
        })

    geojson = {
        'type': 'FeatureCollection',
        'features': features
    }

    # Check for basemap
    basemap_path = Path(app.static_folder) / 'basemaps' / 'soqotra.tif'
    has_basemap = basemap_path.exists()

    return render_template('public_viewer.html', geojson=geojson, has_basemap=has_basemap)


@app.route('/map/3d')
@login_required
def map_3d_view():
    """Cesium-based 3D viewer.

    Reads from /api/records/geojson client-side. Optional CESIUM_ION_TOKEN
    env var unlocks Cesium World Terrain and Ion-hosted assets; without it the
    viewer still works with OSM imagery on the ellipsoid (no terrain).
    """
    return render_template(
        'map_3d.html',
        cesium_token=os.environ.get('CESIUM_ION_TOKEN', ''),
        ion_terrain_asset_id=os.environ.get('CESIUM_ION_TERRAIN_ASSET_ID', ''),
        ion_imagery_asset_id=os.environ.get('CESIUM_ION_IMAGERY_ASSET_ID', ''),
    )


@app.route('/api/records/geojson')
@login_required
def api_records_geojson():
    """API endpoint returning records as GeoJSON."""
    records = RockArt.query.filter(
        RockArt.latitude.isnot(None),
        RockArt.longitude.isnot(None)
    ).all()

    features = []
    for record in records:
        features.append({
            'type': 'Feature',
            'geometry': {
                'type': 'Point',
                'coordinates': [record.longitude, record.latitude]
            },
            'properties': record.to_dict()
        })

    return jsonify({
        'type': 'FeatureCollection',
        'features': features
    })


# ============================================================================
# GEOPACKAGE UPLOAD
# ============================================================================

@app.route('/upload/geopackage', methods=['GET', 'POST'])
@require_role('editor')
def upload_geopackage():
    """Upload GeoPackage file to import coordinates."""
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected', 'danger')
            return redirect(url_for('upload_geopackage'))

        file = request.files['file']

        if file.filename == '':
            flash('No file selected', 'danger')
            return redirect(url_for('upload_geopackage'))

        if not file.filename.endswith('.gpkg'):
            flash('Only GeoPackage (.gpkg) files are supported', 'danger')
            return redirect(url_for('upload_geopackage'))

        try:
            import geopandas as gpd
            import tempfile

            # Save to temporary file
            with tempfile.NamedTemporaryFile(delete=False, suffix='.gpkg') as tmp:
                file.save(tmp.name)
                tmp_path = tmp.name

            # Read GeoPackage
            gdf = gpd.read_file(tmp_path)

            # Reproject to WGS84 (EPSG:4326) if needed
            if gdf.crs and gdf.crs.to_epsg() != 4326:
                gdf = gdf.to_crs(epsg=4326)

            # Import coordinates
            imported = 0
            updated = 0
            errors = []

            for idx, row in gdf.iterrows():
                # Try to match by PtID or motif field
                pt_id = row.get('PtID') or row.get('motif') or row.get('Motif')
                site = row.get('site') or row.get('Site')

                if not pt_id:
                    continue

                # Find matching record
                record = RockArt.query.filter_by(motif=pt_id).first()

                if record:
                    # Extract coordinates (WGS84)
                    if hasattr(row.geometry, 'x') and hasattr(row.geometry, 'y'):
                        record.longitude = row.geometry.x  # Longitude first
                        record.latitude = row.geometry.y   # Latitude second
                        if site:
                            record.site = site
                        updated += 1
                else:
                    # Create new record
                    if site and hasattr(row.geometry, 'x'):
                        new_record = RockArt(
                            site=site,
                            motif=pt_id,
                            longitude=row.geometry.x,
                            latitude=row.geometry.y
                        )
                        db.session.add(new_record)
                        imported += 1

            db.session.commit()

            # Clean up
            os.unlink(tmp_path)

            flash(f'GeoPackage imported! {imported} new records, {updated} updated with coordinates.', 'success')
            return redirect(url_for('map_view'))

        except Exception as e:
            flash(f'Error importing GeoPackage: {str(e)}', 'danger')
            return redirect(url_for('upload_geopackage'))

    return render_template('upload_geopackage.html')


@app.route('/upload/basemap', methods=['GET', 'POST'])
@require_role('editor')
def upload_basemap():
    """Upload basemap (GeoTIFF, GeoPackage, or georeferenced image)."""
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected', 'danger')
            return redirect(url_for('upload_basemap'))

        file = request.files['file']

        if file.filename == '':
            flash('No file selected', 'danger')
            return redirect(url_for('upload_basemap'))

        # Check file extension
        allowed = {'.tif', '.tiff', '.gpkg', '.jpg', '.jpeg', '.png'}
        file_ext = Path(file.filename).suffix.lower()

        if file_ext not in allowed:
            flash('Unsupported file format. Use: TIFF, GeoPackage, JPG, or PNG', 'danger')
            return redirect(url_for('upload_basemap'))

        try:
            # Create basemaps directory
            basemap_dir = Path(app.static_folder) / 'basemaps'
            basemap_dir.mkdir(parents=True, exist_ok=True)

            # Save as soqotra.tif (or appropriate extension)
            target_filename = f'soqotra{file_ext}'
            basemap_path = basemap_dir / target_filename

            # Backup existing if present
            if basemap_path.exists():
                backup_path = basemap_dir / f'soqotra_backup{file_ext}'
                basemap_path.rename(backup_path)

            file.save(basemap_path)

            flash(f'Basemap "{file.filename}" uploaded successfully!', 'success')
            return redirect(url_for('map_view'))

        except Exception as e:
            flash(f'Error uploading basemap: {str(e)}', 'danger')
            return redirect(url_for('upload_basemap'))

    return render_template('upload_basemap.html')


# ============================================================================
# EXPORT ROUTES
# ============================================================================

@app.route('/export/excel')
@login_required
def export_excel():
    """Export all records to Excel with thumbnails."""
    # Create in-memory output file
    output = BytesIO()
    workbook = xlsxwriter.Workbook(output)
    worksheet = workbook.add_worksheet('Rock Art Records')

    # Formats
    header_format = workbook.add_format({'bold': True, 'bg_color': '#D9E1F2'})
    text_format = workbook.add_format({'text_wrap': True, 'valign': 'vcenter'})

    # Set column widths
    worksheet.set_column('A:A', 8)   # ID
    worksheet.set_column('B:B', 15)  # Site
    worksheet.set_column('C:C', 15)  # Motif
    worksheet.set_column('D:D', 12)  # Panel
    worksheet.set_column('E:E', 12)  # Groups
    worksheet.set_column('F:F', 20)  # Type
    worksheet.set_column('G:G', 12)  # Date
    worksheet.set_column('H:H', 40)  # Description
    worksheet.set_column('I:I', 30)  # Thumbnail

    # Write headers
    headers = ['ID', 'Site', 'Motif', 'Panel', 'Groups', 'Type', 'Date', 'Description', 'Thumbnail']
    for col, header in enumerate(headers):
        worksheet.write(0, col, header, header_format)

    # Write data
    row_num = 1
    records = RockArt.query.order_by(RockArt.id).all()

    for record in records:
        if record.images:
            # One row per image
            for image in record.images:
                # Write record data
                worksheet.write(row_num, 0, record.id)
                worksheet.write(row_num, 1, record.site or '')
                worksheet.write(row_num, 2, record.motif or '')
                worksheet.write(row_num, 3, record.panel or '')
                worksheet.write(row_num, 4, record.groups or '')
                worksheet.write(row_num, 5, record.type or '')
                worksheet.write(row_num, 6, record.date.strftime('%Y-%m-%d') if record.date else '')
                worksheet.write(row_num, 7, record.description or '', text_format)

                # Insert thumbnail (from Dropbox in production, local fs in dev)
                thumb_inserted = False
                if app.config.get('USE_DROPBOX', False):
                    thumb_bytes = fetch_image_bytes_from_dropbox(image.thumbnail_path)
                    if thumb_bytes:
                        worksheet.set_row(row_num, 150)
                        try:
                            worksheet.insert_image(
                                row_num, 8, image.thumbnail_path,
                                {'image_data': BytesIO(thumb_bytes),
                                 'x_scale': 0.75, 'y_scale': 0.75},
                            )
                            thumb_inserted = True
                        except Exception as e:
                            print(f"Error inserting thumbnail from Dropbox: {e}")
                if not thumb_inserted:
                    local = Path(app.static_folder) / image.thumbnail_path.replace('\\', '/')
                    if local.exists():
                        worksheet.set_row(row_num, 150)
                        try:
                            worksheet.insert_image(
                                row_num, 8, str(local),
                                {'x_scale': 0.75, 'y_scale': 0.75},
                            )
                        except Exception as e:
                            print(f"Error inserting thumbnail from local fs: {e}")

                row_num += 1
        else:
            # Record without images
            worksheet.write(row_num, 0, record.id)
            worksheet.write(row_num, 1, record.site or '')
            worksheet.write(row_num, 2, record.motif or '')
            worksheet.write(row_num, 3, record.panel or '')
            worksheet.write(row_num, 4, record.groups or '')
            worksheet.write(row_num, 5, record.type or '')
            worksheet.write(row_num, 6, record.date.strftime('%Y-%m-%d') if record.date else '')
            worksheet.write(row_num, 7, record.description or '', text_format)
            row_num += 1

    workbook.close()
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'rockart_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
    )


@app.route('/record/<int:record_id>/export/pdf')
@login_required
def export_record_pdf(record_id):
    """Export single record to PDF with images."""
    record = RockArt.query.get_or_404(record_id)

    try:
        from reportlab.lib.pagesizes import letter, A4
        from reportlab.lib.units import inch
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT, TA_CENTER

        # Create PDF
        output = BytesIO()
        doc = SimpleDocTemplate(output, pagesize=letter)
        story = []
        styles = getSampleStyleSheet()

        # Title
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=24,
            textColor=colors.HexColor('#0d6efd'),
            spaceAfter=30,
            alignment=TA_CENTER
        )
        story.append(Paragraph(f"{record.site} - {record.motif}", title_style))
        story.append(Spacer(1, 0.3*inch))

        # Record data table
        data = [
            ['Field', 'Value'],
            ['ID', str(record.id)],
            ['Site', record.site or '-'],
            ['Motif', record.motif or '-'],
            ['Panel', record.panel or '-'],
            ['Groups', record.groups or '-'],
            ['Type', record.type or '-'],
            ['Date', record.date.strftime('%Y-%m-%d') if record.date else '-'],
        ]

        if record.latitude and record.longitude:
            data.append(['Coordinates', f"{record.latitude:.6f}, {record.longitude:.6f}"])

        t = Table(data, colWidths=[2*inch, 4*inch])
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0d6efd')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 12),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (0, -1), colors.HexColor('#f8f9fa')),
            ('GRID', (0, 0), (-1, -1), 1, colors.black)
        ]))
        story.append(t)
        story.append(Spacer(1, 0.3*inch))

        # Description
        if record.description:
            story.append(Paragraph('<b>Description:</b>', styles['Heading2']))
            story.append(Spacer(1, 0.1*inch))
            story.append(Paragraph(record.description, styles['BodyText']))
            story.append(Spacer(1, 0.3*inch))

        # Images
        if record.images:
            story.append(Paragraph(f'<b>Images ({len(record.images)}):</b>', styles['Heading2']))
            story.append(Spacer(1, 0.2*inch))

            for img in record.images:
                img_source = None
                if app.config.get('USE_DROPBOX', False):
                    data = fetch_image_bytes_from_dropbox(img.image_path)
                    if data:
                        img_source = BytesIO(data)
                if img_source is None:
                    local = Path(app.static_folder) / img.image_path.replace('\\', '/')
                    if local.exists():
                        img_source = str(local)
                if img_source is None:
                    continue
                try:
                    rl_img = RLImage(img_source, width=5*inch, height=3.5*inch)
                    story.append(rl_img)
                    story.append(Paragraph(f'<i>{img.original_filename}</i>', styles['Italic']))
                    story.append(Spacer(1, 0.2*inch))
                except Exception as e:
                    print(f"PDF image insert failed for image {img.id}: {e}")

        # Build PDF
        doc.build(story)
        output.seek(0)

        return send_file(
            output,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f'{record.site}_{record.motif}.pdf'
        )

    except ImportError:
        flash('PDF export requires reportlab library. Please install it.', 'warning')
        return redirect(url_for('record_detail', record_id=record_id))
    except Exception as e:
        flash(f'Error creating PDF: {str(e)}', 'danger')
        return redirect(url_for('record_detail', record_id=record_id))


@app.route('/record/<int:record_id>/print')
@login_required
def print_record(record_id):
    """Print-friendly view of record."""
    record = RockArt.query.get_or_404(record_id)
    return render_template('record_print.html', record=record)


# ============================================================================
# TRANSLATION ROUTES
# ============================================================================

@app.route('/record/<int:record_id>/translate', methods=['POST'])
@login_required
def translate_record(record_id):
    """Translate record description."""
    record = RockArt.query.get_or_404(record_id)

    target_lang = request.form.get('target_lang', 'it')  # Default to Italian

    if not record.description:
        flash('No description to translate', 'warning')
        return redirect(url_for('record_detail', record_id=record_id))

    try:
        from deep_translator import GoogleTranslator

        # Detect source language and translate
        translator = GoogleTranslator(source='auto', target=target_lang)
        translated = translator.translate(record.description)

        # Append translation to description
        record.description = f"{record.description}\n\n--- Translation ({target_lang}) ---\n{translated}"
        db.session.commit()

        flash(f'Translation added successfully!', 'success')
    except Exception as e:
        flash(f'Translation error: {str(e)}', 'danger')

    return redirect(url_for('record_detail', record_id=record_id))


# ============================================================================
# DATABASE MANAGEMENT ROUTES (SQLite-only legacy — disabled on Postgres)
# ============================================================================

def _sqlite_only_guard():
    """Return a redirect response if the active DB is not SQLite, else None."""
    if not app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite:'):
        flash('Database management (switch / upload / create) is only available '
              'in local SQLite mode.', 'info')
        return redirect(url_for('index'))
    return None


@app.route('/databases')
@login_required
def list_databases():
    """List all available databases."""
    guard = _sqlite_only_guard()
    if guard is not None:
        return guard
    db_dir = Path(app.config['SQLALCHEMY_DATABASE_URI'].replace('sqlite:///', '').replace('/rockart.db', ''))
    databases = []

    if db_dir.exists():
        for db_file in db_dir.glob('*.db'):
            databases.append({
                'name': db_file.name,
                'path': str(db_file),
                'size': db_file.stat().st_size,
                'modified': datetime.fromtimestamp(db_file.stat().st_mtime)
            })

    return render_template('databases.html', databases=databases)


@app.route('/database/switch', methods=['POST'])
@login_required
def switch_database():
    """Switch to a different database."""
    guard = _sqlite_only_guard()
    if guard is not None:
        return guard
    db_name = request.form.get('db_name')

    if not db_name:
        flash('No database specified', 'danger')
        return redirect(url_for('list_databases'))

    try:
        import shutil

        current_db_name = 'rockart.db'
        current_db_path = Path(app.root_path) / current_db_name
        new_db_path = Path(app.root_path) / db_name

        if not new_db_path.exists():
            flash(f'Database "{db_name}" not found', 'danger')
            return redirect(url_for('list_databases'))

        # Backup current database
        if current_db_path.exists():
            backup_name = f'{current_db_name}.backup.{datetime.now().strftime("%Y%m%d_%H%M%S")}'
            backup_path = Path(app.root_path) / backup_name
            shutil.copy2(current_db_path, backup_path)
            flash(f'Current database backed up as: {backup_name}', 'info')

        # Replace with new database
        shutil.copy2(new_db_path, current_db_path)

        flash(f'Switched to database: {db_name}. Please refresh and login with the new database credentials.', 'success')
        return redirect(url_for('logout'))

    except Exception as e:
        flash(f'Error switching database: {str(e)}', 'danger')
        return redirect(url_for('list_databases'))


@app.route('/database/upload', methods=['GET', 'POST'])
@login_required
def upload_database():
    """Upload an existing database file."""
    guard = _sqlite_only_guard()
    if guard is not None:
        return guard
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected', 'danger')
            return redirect(url_for('upload_database'))

        file = request.files['file']

        if file.filename == '':
            flash('No file selected', 'danger')
            return redirect(url_for('upload_database'))

        if not file.filename.endswith('.db'):
            flash('Only .db files are supported', 'danger')
            return redirect(url_for('upload_database'))

        try:
            # Save uploaded database
            filename = secure_filename(file.filename)
            db_path = Path(app.root_path) / filename
            make_active = request.form.get('make_active') == '1'

            if db_path.exists() and not make_active:
                flash(f'Database "{filename}" already exists. Please rename it.', 'warning')
                return redirect(url_for('upload_database'))

            file.save(db_path)

            # If user wants to make this database active
            if make_active:
                current_db_name = 'rockart.db'  # Default database name
                current_db_path = Path(app.root_path) / current_db_name

                # Backup current database if it exists
                if current_db_path.exists():
                    import shutil
                    from datetime import datetime
                    backup_name = f'{current_db_name}.backup.{datetime.now().strftime("%Y%m%d_%H%M%S")}'
                    backup_path = Path(app.root_path) / backup_name
                    shutil.copy2(current_db_path, backup_path)
                    flash(f'Current database backed up as: {backup_name}', 'info')

                # Replace current database with uploaded one
                import shutil
                shutil.copy2(db_path, current_db_path)

                flash(f'Database "{filename}" uploaded and activated! Please refresh the page and login with the new database credentials.', 'success')
                return redirect(url_for('logout'))  # Force logout to refresh session
            else:
                flash(f'Database "{filename}" uploaded successfully!', 'success')
                return redirect(url_for('list_databases'))

        except Exception as e:
            flash(f'Error uploading database: {str(e)}', 'danger')
            return redirect(url_for('upload_database'))

    return render_template('upload_database.html')


@app.route('/database/create', methods=['GET', 'POST'])
@login_required
def create_database():
    """Create a new empty database."""
    guard = _sqlite_only_guard()
    if guard is not None:
        return guard
    if request.method == 'POST':
        db_name = request.form.get('db_name')

        if not db_name:
            flash('Database name is required', 'danger')
            return redirect(url_for('create_database'))

        # Sanitize filename
        db_name = secure_filename(db_name)
        if not db_name.endswith('.db'):
            db_name += '.db'

        db_path = Path(app.root_path) / db_name

        if db_path.exists():
            flash('Database already exists', 'warning')
            return redirect(url_for('create_database'))

        try:
            # Create new database with same schema
            import sqlite3
            conn = sqlite3.connect(str(db_path))
            cursor = conn.cursor()

            # Create tables
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS rockart (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site TEXT NOT NULL,
                    motif TEXT NOT NULL,
                    panel TEXT,
                    groups TEXT,
                    type TEXT,
                    date DATE,
                    description TEXT,
                    latitude REAL,
                    longitude REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER NOT NULL,
                    image_path TEXT NOT NULL,
                    thumbnail_path TEXT NOT NULL,
                    original_filename TEXT,
                    uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (record_id) REFERENCES rockart(id) ON DELETE CASCADE
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS type_descriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type_name TEXT UNIQUE NOT NULL,
                    description TEXT
                )
            ''')

            conn.commit()
            conn.close()

            flash(f'Database "{db_name}" created successfully!', 'success')
            return redirect(url_for('list_databases'))

        except Exception as e:
            flash(f'Error creating database: {str(e)}', 'danger')
            return redirect(url_for('create_database'))

    return render_template('create_database.html')


# ============================================================================
# API ROUTES
# ============================================================================

# ============================================================================
# ADMIN: USER MANAGEMENT + AUDIT LOG
# ============================================================================

@app.route('/admin/users', methods=['GET'])
@require_role('admin')
def admin_users():
    users = User.query.order_by(User.role.desc(), User.username).all()
    # Per-user activity counts
    counts = dict(
        db.session.query(AuditLog.user_id, db.func.count(AuditLog.id))
        .group_by(AuditLog.user_id).all()
    )
    return render_template('admin_users.html', users=users, counts=counts, roles=ROLES)


@app.route('/admin/users/<int:user_id>/role', methods=['POST'])
@require_role('admin')
def admin_user_role(user_id):
    user = User.query.get_or_404(user_id)
    new_role = request.form.get('role', '').strip()
    if new_role not in ROLES:
        flash(f'Invalid role: {new_role}', 'danger')
        return redirect(url_for('admin_users'))
    if user.id == current_user.id and new_role != 'admin':
        flash("You can't demote yourself.", 'warning')
        return redirect(url_for('admin_users'))
    old_role = user.role
    user.role = new_role
    db.session.commit()
    log_action('user_role_change', 'user', user.id,
               {'username': user.username, 'old_role': old_role, 'new_role': new_role})
    flash(f'{user.username}: role changed {old_role} → {new_role}', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/toggle_active', methods=['POST'])
@require_role('admin')
def admin_user_toggle(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You can't deactivate yourself.", 'warning')
        return redirect(url_for('admin_users'))
    user.is_active = not user.is_active
    db.session.commit()
    log_action('user_toggle_active', 'user', user.id,
               {'username': user.username, 'is_active': user.is_active})
    flash(
        f'{user.username} { "re-activated" if user.is_active else "deactivated" }.',
        'success' if user.is_active else 'warning',
    )
    return redirect(url_for('admin_users'))


@app.route('/admin/audit')
@require_role('admin')
def admin_audit():
    page = request.args.get('page', 1, type=int)
    user_filter = request.args.get('user', '').strip()
    action_filter = request.args.get('action', '').strip()
    q = AuditLog.query
    if user_filter.isdigit():
        q = q.filter(AuditLog.user_id == int(user_filter))
    if action_filter:
        q = q.filter(AuditLog.action == action_filter)
    pagination = q.order_by(AuditLog.created_at.desc()).paginate(
        page=page, per_page=50, error_out=False
    )
    distinct_actions = [r[0] for r in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action).all()]
    users = User.query.order_by(User.username).all()
    return render_template(
        'admin_audit.html',
        pagination=pagination,
        actions=distinct_actions,
        users=users,
        user_filter=user_filter,
        action_filter=action_filter,
    )


@app.route('/api/stats')
@login_required
def api_stats():
    """Aggregates for the dashboard charts."""
    by_site = dict(
        db.session.query(RockArt.site, db.func.count(RockArt.id))
        .group_by(RockArt.site).order_by(db.func.count(RockArt.id).desc()).all()
    )
    by_type_raw = (
        db.session.query(RockArt.type, db.func.count(RockArt.id))
        .group_by(RockArt.type).order_by(db.func.count(RockArt.id).desc()).all()
    )
    by_type = {(t or '— untyped'): c for t, c in by_type_raw}

    with_coords = db.session.query(db.func.count(RockArt.id)).filter(
        RockArt.latitude.isnot(None), RockArt.longitude.isnot(None)
    ).scalar()

    # Tracings tag cloud (top 12)
    tag_cloud = []
    try:
        rows = db.session.execute(db.text("""
            SELECT t, COUNT(*) AS c FROM (
                SELECT unnest(global_tags) AS t FROM tracings
                UNION ALL
                SELECT unnest(region_tags) AS t FROM tracings
            ) s
            WHERE t IS NOT NULL AND t <> ''
            GROUP BY t ORDER BY c DESC LIMIT 12
        """)).fetchall()
        tag_cloud = [{'tag': r[0], 'count': r[1]} for r in rows]
    except Exception:
        pass

    # Activity timeline (last 30 days, by day)
    timeline = []
    try:
        rows = db.session.execute(db.text("""
            SELECT DATE(created_at) AS d, COUNT(*) AS c
            FROM rockart
            WHERE created_at >= NOW() - INTERVAL '60 days'
            GROUP BY DATE(created_at)
            ORDER BY d
        """)).fetchall()
        timeline = [{'day': r[0].isoformat() if r[0] else None, 'count': r[1]} for r in rows]
    except Exception:
        pass

    total_records = RockArt.query.count()
    total_images = Image.query.count()
    total_tracings = Tracing.query.count()
    total_types = TypeDescription.query.count()
    total_sites = db.session.query(RockArt.site).distinct().count()

    return jsonify({
        'totals': {
            'records': total_records,
            'images': total_images,
            'tracings': total_tracings,
            'types': total_types,
            'sites': total_sites,
            'with_coords': with_coords,
        },
        'by_site': by_site,
        'by_type': by_type,
        'tag_cloud': tag_cloud,
        'timeline': timeline,
    })


@app.route('/api/types/<type_name>/description')
@login_required
def api_type_description(type_name):
    """Get description for a specific type."""
    type_desc = TypeDescription.query.filter_by(type_name=type_name).first()
    if type_desc:
        return jsonify({'description': type_desc.description})
    return jsonify({'description': ''}), 404


# ============================================================================
# TRACING (drawing overlay) ROUTES
# ============================================================================

import base64

DROPBOX_TRACING_FOLDER = '/Soqotra/ROCKART DATABASE/tracings'
DROPBOX_TRACING_THUMB_FOLDER = '/Soqotra/ROCKART DATABASE/tracings_thumbs'


def _upload_tracing_assets(composite_b64, overlay_b64, base_filename):
    """Upload composite PNG, overlay PNG and a JPEG thumb to Dropbox.

    Returns (composite_rel, overlay_rel, thumb_rel) DB-style relative paths.
    """
    from PIL import Image as PILImage
    composite_bytes = base64.b64decode(composite_b64.split(',', 1)[-1])
    overlay_bytes = base64.b64decode(overlay_b64.split(',', 1)[-1]) if overlay_b64 else None

    # Build a thumbnail from the composite
    with PILImage.open(BytesIO(composite_bytes)) as img:
        if img.mode != 'RGB':
            img = img.convert('RGB')
        thumb = img.copy()
        thumb.thumbnail((200, 200), PILImage.Resampling.LANCZOS)
        out = BytesIO()
        thumb.save(out, 'JPEG', quality=85)
        thumb_bytes = out.getvalue()

    composite_name = f'{base_filename}.png'
    overlay_name = f'{base_filename}_overlay.png'
    thumb_name = f'{base_filename}.jpg'

    if app.config.get('USE_DROPBOX', False):
        import dropbox
        dbx = dropbox.Dropbox(
            oauth2_refresh_token=app.config['DROPBOX_REFRESH_TOKEN'],
            app_key=app.config['DROPBOX_APP_KEY'],
            app_secret=app.config['DROPBOX_APP_SECRET'],
        )
        mode = dropbox.files.WriteMode('overwrite')
        dbx.files_upload(composite_bytes, f'{DROPBOX_TRACING_FOLDER}/{composite_name}', mode=mode)
        if overlay_bytes:
            dbx.files_upload(overlay_bytes, f'{DROPBOX_TRACING_FOLDER}/{overlay_name}', mode=mode)
        dbx.files_upload(thumb_bytes, f'{DROPBOX_TRACING_THUMB_FOLDER}/{thumb_name}', mode=mode)
    else:
        # Local fallback for dev
        local_orig = Path(app.static_folder) / 'tracings'
        local_thumb = Path(app.static_folder) / 'tracings_thumbs'
        local_orig.mkdir(parents=True, exist_ok=True)
        local_thumb.mkdir(parents=True, exist_ok=True)
        (local_orig / composite_name).write_bytes(composite_bytes)
        if overlay_bytes:
            (local_orig / overlay_name).write_bytes(overlay_bytes)
        (local_thumb / thumb_name).write_bytes(thumb_bytes)

    return (
        f'tracings/{composite_name}',
        f'tracings/{overlay_name}' if overlay_bytes else None,
        f'tracings_thumbs/{thumb_name}',
    )


def _delete_tracing_assets(tracing):
    """Best-effort: remove the tracing's files from Dropbox (or local fs)."""
    if app.config.get('USE_DROPBOX', False):
        import dropbox
        dbx = dropbox.Dropbox(
            oauth2_refresh_token=app.config['DROPBOX_REFRESH_TOKEN'],
            app_key=app.config['DROPBOX_APP_KEY'],
            app_secret=app.config['DROPBOX_APP_SECRET'],
        )
        for rel in (tracing.composite_path, tracing.overlay_path, tracing.thumbnail_path):
            if not rel:
                continue
            filename = rel.replace('\\', '/').split('/')[-1]
            folder = (
                DROPBOX_TRACING_THUMB_FOLDER
                if 'tracings_thumbs' in rel
                else DROPBOX_TRACING_FOLDER
            )
            try:
                dbx.files_delete_v2(f'{folder}/{filename}')
            except Exception as e:
                print(f'Tracing file delete skipped for {filename}: {e}')


def _tracing_image_url(rel_path):
    """Return a URL for a tracing asset using the same Dropbox-or-local logic
    as get_image_url, but routed to the tracings folders."""
    if not rel_path:
        return None
    if not app.config.get('USE_DROPBOX', False):
        return url_for('static', filename=rel_path.replace('\\', '/'))
    filename = rel_path.replace('\\', '/').split('/')[-1]
    folder = (
        DROPBOX_TRACING_THUMB_FOLDER
        if 'tracings_thumbs' in rel_path
        else DROPBOX_TRACING_FOLDER
    )
    temp = get_dropbox_temporary_link(f'{folder}/{filename}')
    if temp:
        from markupsafe import Markup
        return Markup(temp)
    return url_for('static', filename=rel_path.replace('\\', '/'))


app.jinja_env.filters['tracing_url'] = _tracing_image_url


@app.route('/record/<int:record_id>/image/<int:image_id>/trace', methods=['GET', 'POST'])
@require_role('editor')
def trace_image(record_id, image_id):
    """Editor for creating a tracing on top of a record image."""
    record = RockArt.query.get_or_404(record_id)
    image = Image.query.get_or_404(image_id)
    if image.record_id != record_id:
        flash('Image does not belong to this record.', 'danger')
        return redirect(url_for('record_detail', record_id=record_id))

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        composite_b64 = data.get('composite_png')
        if not composite_b64:
            return jsonify({'error': 'composite_png missing'}), 400
        overlay_b64 = data.get('overlay_png')
        global_tags = [t.strip() for t in (data.get('global_tags') or []) if t and t.strip()]
        regions = data.get('regions') or []
        region_tags = sorted({(r.get('tag') or '').strip() for r in regions if r.get('tag')})
        region_tags = [t for t in region_tags if t]

        ts = datetime.now().strftime('%Y%m%dT%H%M%S')
        base_filename = f'tracing_{record_id}_{image_id}_{ts}'
        composite_rel, overlay_rel, thumb_rel = _upload_tracing_assets(
            composite_b64, overlay_b64, base_filename
        )

        tracing = Tracing(
            image_id=image_id,
            record_id=record_id,
            composite_path=composite_rel,
            overlay_path=overlay_rel,
            thumbnail_path=thumb_rel,
            fabric_json=data.get('fabric_json'),
            global_tags=global_tags,
            region_tags=region_tags,
            regions=regions,
            scale_pixels_per_cm=data.get('scale_pixels_per_cm'),
            created_by=current_user.id,
        )
        db.session.add(tracing)
        db.session.commit()
        return jsonify({
            'ok': True,
            'tracing_id': tracing.id,
            'redirect': url_for('tracing_detail', tracing_id=tracing.id),
        })

    # GET: render editor — template uses the `image_url` Jinja filter on image.image_path
    return render_template(
        'trace_editor.html',
        record=record,
        image=image,
        existing=None,
    )


@app.route('/tracing/<int:tracing_id>/edit', methods=['GET', 'POST'])
@require_role('editor')
def trace_edit(tracing_id):
    """Re-open an existing tracing in the editor (loads its fabric_json)."""
    tracing = Tracing.query.get_or_404(tracing_id)
    record = tracing.record
    image = tracing.image
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        composite_b64 = data.get('composite_png')
        if not composite_b64:
            return jsonify({'error': 'composite_png missing'}), 400
        overlay_b64 = data.get('overlay_png')
        global_tags = [t.strip() for t in (data.get('global_tags') or []) if t and t.strip()]
        regions = data.get('regions') or []
        region_tags = sorted({(r.get('tag') or '').strip() for r in regions if r.get('tag')})
        region_tags = [t for t in region_tags if t]

        # Reuse the same base filename root so Dropbox keeps a single artefact set
        base_filename = tracing.composite_path.rsplit('/', 1)[-1].rsplit('.', 1)[0]
        composite_rel, overlay_rel, thumb_rel = _upload_tracing_assets(
            composite_b64, overlay_b64, base_filename
        )

        tracing.composite_path = composite_rel
        tracing.overlay_path = overlay_rel
        tracing.thumbnail_path = thumb_rel
        tracing.fabric_json = data.get('fabric_json')
        tracing.global_tags = global_tags
        tracing.region_tags = region_tags
        tracing.regions = regions
        tracing.scale_pixels_per_cm = data.get('scale_pixels_per_cm')
        db.session.commit()
        return jsonify({'ok': True, 'tracing_id': tracing.id,
                        'redirect': url_for('tracing_detail', tracing_id=tracing.id)})

    return render_template('trace_editor.html', record=record, image=image, existing=tracing)


@app.route('/tracing/<int:tracing_id>')
@login_required
def tracing_detail(tracing_id):
    tracing = Tracing.query.get_or_404(tracing_id)
    return render_template('tracing_detail.html', tracing=tracing)


@app.route('/tracing/<int:tracing_id>/delete', methods=['POST'])
@require_role('editor')
def tracing_delete(tracing_id):
    tracing = Tracing.query.get_or_404(tracing_id)
    record_id = tracing.record_id
    _delete_tracing_assets(tracing)
    db.session.delete(tracing)
    db.session.commit()
    flash('Tracing deleted.', 'success')
    return redirect(url_for('record_detail', record_id=record_id))


@app.route('/tracings')
@login_required
def tracings_list():
    """List/search tracings by tag (matches both global_tags and region_tags)."""
    tag = (request.args.get('tag') or '').strip()
    page = request.args.get('page', 1, type=int)
    query = Tracing.query
    if tag:
        # Postgres: tag in either array
        query = query.filter(
            db.or_(
                Tracing.global_tags.any(tag),
                Tracing.region_tags.any(tag),
            )
        )
    pagination = query.order_by(Tracing.created_at.desc()).paginate(
        page=page, per_page=24, error_out=False
    )
    return render_template('tracings_list.html', pagination=pagination, tag=tag)


@app.route('/api/tracings/tags')
@login_required
def api_tracings_tags():
    """Return the distinct list of tags used across all tracings (for autocomplete)."""
    rows = db.session.execute(db.text("""
        SELECT DISTINCT t FROM (
            SELECT unnest(global_tags) AS t FROM tracings
            UNION
            SELECT unnest(region_tags) AS t FROM tracings
        ) s
        WHERE t IS NOT NULL AND t <> ''
        ORDER BY t
    """)).fetchall()
    return jsonify([r[0] for r in rows])


# ============================================================================
# TYPE DESCRIPTIONS CRUD
# ============================================================================

@app.route('/types')
@login_required
def types_list():
    """List all type descriptions, ordered alphabetically."""
    types = TypeDescription.query.order_by(TypeDescription.type_name).all()
    # Count records per type for context
    counts = dict(
        db.session.query(RockArt.type, db.func.count(RockArt.id))
        .group_by(RockArt.type)
        .all()
    )
    return render_template('types_list.html', types=types, counts=counts)


@app.route('/types/new', methods=['GET', 'POST'])
@require_role('editor')
def type_create():
    form = TypeDescriptionForm()
    if form.validate_on_submit():
        if TypeDescription.query.filter_by(type_name=form.type_name.data).first():
            flash(f'Type "{form.type_name.data}" already exists.', 'warning')
        else:
            t = TypeDescription(
                type_name=form.type_name.data,
                description=form.description.data,
            )
            db.session.add(t)
            db.session.commit()
            flash(f'Type "{t.type_name}" created.', 'success')
            return redirect(url_for('types_list'))
    return render_template('type_form.html', form=form, type=None, title='New Type')


@app.route('/types/<int:type_id>/edit', methods=['GET', 'POST'])
@require_role('editor')
def type_edit(type_id):
    t = TypeDescription.query.get_or_404(type_id)
    old_name = t.type_name
    form = TypeDescriptionForm(obj=t)
    if form.validate_on_submit():
        # Detect rename collision
        new_name = form.type_name.data
        if new_name != old_name and TypeDescription.query.filter_by(type_name=new_name).first():
            flash(f'Type "{new_name}" already exists.', 'warning')
        else:
            t.type_name = new_name
            t.description = form.description.data
            db.session.commit()
            # Cascade rename onto rockart.type so existing records keep working
            if new_name != old_name:
                RockArt.query.filter_by(type=old_name).update({'type': new_name})
                db.session.commit()
            flash(f'Type "{t.type_name}" updated.', 'success')
            return redirect(url_for('types_list'))
    return render_template('type_form.html', form=form, type=t, title=f'Edit "{t.type_name}"')


@app.route('/types/<int:type_id>/delete', methods=['POST'])
@require_role('editor')
def type_delete(type_id):
    t = TypeDescription.query.get_or_404(type_id)
    in_use = RockArt.query.filter_by(type=t.type_name).count()
    if in_use:
        flash(
            f'Cannot delete "{t.type_name}" — still used by {in_use} record(s). '
            'Reassign or clear the type field on those records first.',
            'danger',
        )
        return redirect(url_for('types_list'))
    db.session.delete(t)
    db.session.commit()
    flash(f'Type "{t.type_name}" deleted.', 'success')
    return redirect(url_for('types_list'))


# ============================================================================
# INITIALIZATION
# ============================================================================

def init_db():
    """Initialize database with tables and default data."""
    with app.app_context():
        db.create_all()

        # Create default admin user if no users exist
        if User.query.count() == 0:
            admin = User(username='admin', email='admin@example.com')
            admin.set_password('admin123')  # Change this in production!
            db.session.add(admin)
            db.session.commit()
            print("Created default admin user (username: admin, password: admin123)")

        # Import type descriptions if list_type.xlsx exists
        excel_path = Path(__file__).parent.parent / 'list_type.xlsx'
        if excel_path.exists() and TypeDescription.query.count() == 0:
            type_descriptions = import_type_descriptions_from_excel(excel_path)
            for type_name, description in type_descriptions.items():
                type_desc = TypeDescription(type_name=type_name, description=description)
                db.session.add(type_desc)
            db.session.commit()
            print(f"Imported {len(type_descriptions)} type descriptions from Excel")


@app.cli.command()
def initdb():
    """Initialize the database."""
    init_db()
    print("Database initialized successfully!")


if __name__ == '__main__':
    # Create upload directories
    app.config['ORIGINAL_FOLDER'].mkdir(parents=True, exist_ok=True)
    app.config['THUMBNAIL_FOLDER'].mkdir(parents=True, exist_ok=True)

    # Initialize database
    init_db()

    # Run app
    app.run(debug=True)
