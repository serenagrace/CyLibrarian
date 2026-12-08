#!/bin/bash
set -e
cd "$(dirname "$0")/.."
isort .
black . --target-version py311
