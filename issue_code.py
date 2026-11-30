#!/usr/bin/env python3
"""Issue a single-use Novem Vitae CPTC seat code and store it in cptc.db.

Usage (from the project root, with the venv python):
    venv/bin/python issue_code.py --note "Jack Poynton jack@bluecatconsulting.onmicrosoft.com"

Prints the new code, e.g. NV-AB12C-DE34F. A code is good for one signup;
the seat runs 4 calendar months from the signup date.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from server import issue_code  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Issue a CPTC seat code.")
    parser.add_argument("--note", default="", help="Who the code is for.")
    args = parser.parse_args()
    code = issue_code(args.note)
    print(code)


if __name__ == "__main__":
    main()
