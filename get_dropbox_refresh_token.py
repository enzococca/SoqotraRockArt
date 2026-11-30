"""
One-time interactive helper to obtain a Dropbox OAuth2 refresh token.

Prerequisites: a Dropbox app at https://www.dropbox.com/developers/apps
with the required scopes (files.content.read, files.content.write).

Usage:
    python get_dropbox_refresh_token.py

Outputs three values to paste into Railway env vars (and into local .env):
    DROPBOX_APP_KEY
    DROPBOX_APP_SECRET
    DROPBOX_REFRESH_TOKEN
"""
import sys

try:
    import dropbox
except ImportError:
    print("dropbox SDK is not installed. Run: pip install dropbox")
    sys.exit(1)


def main():
    print("=== Dropbox refresh-token generator ===\n")
    app_key = input("App Key:    ").strip()
    app_secret = input("App Secret: ").strip()
    if not app_key or not app_secret:
        print("App Key and Secret are required.")
        sys.exit(1)

    flow = dropbox.DropboxOAuth2FlowNoRedirect(
        app_key,
        app_secret,
        token_access_type='offline',  # required for a refresh token
    )

    authorize_url = flow.start()
    print("\n1. Open this URL in your browser:")
    print(f"   {authorize_url}")
    print("\n2. Click 'Allow' (log in first if needed)")
    print("3. Copy the authorization code that Dropbox displays\n")

    auth_code = input("Authorization code: ").strip()

    try:
        result = flow.finish(auth_code)
    except Exception as e:
        print(f"\nFailed to exchange code: {e}")
        sys.exit(1)

    print("\n=== SUCCESS — save these env vars ===\n")
    print(f"DROPBOX_APP_KEY={app_key}")
    print(f"DROPBOX_APP_SECRET={app_secret}")
    print(f"DROPBOX_REFRESH_TOKEN={result.refresh_token}")
    print("\nAdd them to Railway (Variables tab) and to .env for local dev.")


if __name__ == '__main__':
    main()
