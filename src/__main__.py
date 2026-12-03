import sqlite3
from demo import main

try:
    main()
except (OSError, sqlite3.Error, ValueError) as error:
    raise SystemExit(str(error))
