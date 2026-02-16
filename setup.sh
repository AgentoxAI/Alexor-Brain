#!/bin/bash

# 1. Activate environment only if not already active
# VIRTUAL_ENV is an environment variable set by virtualenv/venv upon activation

# add the credentials.json in plugins folder.
if [ -z "$VIRTUAL_ENV" ]; then
    echo "Activating environment..."
    source alexor/bin/activate
else
    echo "Environment already active: $VIRTUAL_ENV"
fi

# 2. Uninstall conflicting packages with automatic yes confirmation
# This removes the incorrect 'fitz' and any old 'pymupdf' versions
echo "Removing conflicting fitz and pymupdf packages..."
pip uninstall -y fitz pymupdf PyMuPDF

# 3. Install the latest correct PyMuPDF package
echo "Installing the latest pymupdf..."
pip install --upgrade pymupdf

echo "Setup complete."