"""Print fresh SECRET_KEY / ENCRYPTION_KEY values for .env.   Usage: python scripts/generate_keys.py [--write]

``--write`` appends them to .env if (and only if) those variables are not already set there.
"""
import re
import secrets
import sys
from pathlib import Path

from cryptography.fernet import Fernet

env = Path(__file__).resolve().parent.parent / ".env"
keys = {"SECRET_KEY": secrets.token_urlsafe(48), "ENCRYPTION_KEY": Fernet.generate_key().decode()}
if "--write" in sys.argv:
    text = env.read_text() if env.exists() else ""
    add = [f"{k}={v}" for k, v in keys.items() if not re.search(rf"^{k}=.+", text, re.M)]
    text = "\n".join(l for l in text.splitlines() if not re.match(r"^(SECRET_KEY|ENCRYPTION_KEY)=\s*$", l)) + ("\n" if text else "")
    env.write_text(text + "\n".join(add) + ("\n" if add else ""))
    env.chmod(0o600)
    print(f"wrote {', '.join(k.split('=')[0] for k in add) or 'nothing (keys already set)'} to {env}")
else:
    for k, v in keys.items():
        print(f"{k}={v}")
    print("\nKeep these secret and back up ENCRYPTION_KEY: without it stored consultations cannot be decrypted.", file=sys.stderr)
