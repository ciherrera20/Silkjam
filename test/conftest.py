import os

# Importing networking modules requires a deployment domain, even in unit tests.
os.environ.setdefault("DOMAIN", "localhost")
