#!/bin/bash
# Portable conda environment setup for OpenMailBot
# Works across different systems - conda must be in PATH

set -e

ENV_NAME="openmailbot"
PYTHON_VERSION="3.11"

echo "Setting up conda environment: $ENV_NAME"

# Check if conda is available
if ! command -v conda &> /dev/null; then
    echo "Error: conda not found in PATH. Please install Anaconda/Miniconda first."
    exit 1
fi

# Create environment if it doesn't exist
if ! conda env list | grep -q "^$ENV_NAME "; then
    echo "Creating conda environment: $ENV_NAME with Python $PYTHON_VERSION"
    conda create -n "$ENV_NAME" python="$PYTHON_VERSION" -y
else
    echo "Environment $ENV_NAME already exists"
fi

# Install requirements
echo "Installing dependencies..."
echo "  - Installing backend requirements..."
conda run -n "$ENV_NAME" pip install -r backend/requirements.txt -q

echo "  - Installing agent backend requirements..."
conda run -n "$ENV_NAME" pip install -r agent_backend/requirements.txt -q

echo "  - Installing additional packages..."
conda run -n "$ENV_NAME" pip install \
  langchain_anthropic \
  langchain_groq \
  langchain_google_genai \
  langchain_ollama \
  llama-index-readers-file \
  google-auth-oauthlib \
  -q

echo "✓ Environment setup complete!"
echo ""
echo "To activate the environment, run:"
echo "  conda activate $ENV_NAME"
echo ""
echo "To start the server:"
echo "  conda activate $ENV_NAME"
echo "  python backend/main.py"
