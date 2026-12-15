
#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
    echo "Virtual environment not found. Creating one..."
    python3 -m venv .venv
fi

source .venv/bin/activate

echo "Installing/updating project..."
python -m pip install -e .

echo "Starting Archivist..."
python -m archivist "$@"

