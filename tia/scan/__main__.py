"""python -m tia.scan: the TIA Code Scanner (see tia/scan/scanner.py)."""
import sys

from .scanner import ScannerError, main

try:
    sys.exit(main())
except ScannerError as e:
    print(f"TIA Code Scanner: {e}", file=sys.stderr)
    sys.exit(2)
