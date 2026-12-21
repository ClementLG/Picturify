import json
import ssl
import urllib.request


def get_latest_version(package_name):
    url = f"https://pypi.org/pypi/{package_name}/json"
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(url, context=ctx, timeout=15) as response:
            data = json.loads(response.read().decode())
            return data["info"]["version"]
    except Exception as e:
        return f"Error: {e}"


packages = [
    "Flask",
    "Pillow",
    "piexif",
    "python-dotenv",
    "gunicorn",
    "Flask-WTF",
    "Flask-Talisman",
    "pillow-heif",
]

if __name__ == "__main__":
    print("Latest versions:")
    for package in packages:
        version = get_latest_version(package)
        print(f"{package}=={version}")
