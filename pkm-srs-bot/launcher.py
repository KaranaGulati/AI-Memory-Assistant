"""Launcher that ensures user site-packages are on sys.path, then runs main."""
import sys
import os

# Force enable user site-packages (pm2 on Windows may disable this)
user_site = r"C:\Users\Asus\AppData\Roaming\Python\Python314\site-packages"
if user_site not in sys.path:
    sys.path.insert(0, user_site)

# Add project root to path
project_dir = os.path.dirname(os.path.abspath(__file__))
if project_dir not in sys.path:
    sys.path.insert(0, project_dir)

os.chdir(project_dir)

# Deep debug
debug_path = os.path.join(project_dir, "logs", "launcher_debug.txt")
with open(debug_path, "w") as f:
    f.write(f"Python: {sys.executable}\n")
    f.write(f"Version: {sys.version}\n\n")

    # Check if the directory exists and list contents
    f.write(f"user_site exists: {os.path.exists(user_site)}\n")
    f.write(f"user_site isdir: {os.path.isdir(user_site)}\n")

    telegram_dir = os.path.join(user_site, "telegram")
    f.write(f"telegram dir exists: {os.path.exists(telegram_dir)}\n")
    f.write(f"telegram dir isdir: {os.path.isdir(telegram_dir)}\n")

    if os.path.isdir(telegram_dir):
        f.write(f"telegram contents: {os.listdir(telegram_dir)[:10]}\n")
        init_file = os.path.join(telegram_dir, "__init__.py")
        f.write(f"__init__.py exists: {os.path.exists(init_file)}\n")

    # Try importlib directly
    f.write("\nTrying importlib...\n")
    import importlib
    import importlib.util
    spec = importlib.util.find_spec("telegram")
    f.write(f"find_spec('telegram'): {spec}\n")

    # Try loading directly
    f.write("\nTrying direct load...\n")
    try:
        loader = importlib.machinery.SourceFileLoader("telegram", os.path.join(telegram_dir, "__init__.py"))
        f.write(f"Direct load: found file\n")
    except Exception as e:
        f.write(f"Direct load error: {e}\n")

    f.flush()

# Bail with debug info
sys.exit(0)
