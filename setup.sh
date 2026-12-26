#!/bin/bash
# Setup iniziale — installa le dipendenze Python

set -e
cd "$(dirname "$0")"

echo "📦 Creo l'ambiente Python locale e installo le dipendenze..."
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

echo "📁 Creo cartella dati..."
mkdir -p data

echo ""
echo "✅ Setup completato!"
echo ""
echo "Per avviare il backend:"
echo "  ./start.sh"
echo ""
echo "Per eseguire lo scraping manuale da CLI:"
echo "  .venv/bin/python -m scraper.main   # catalogo completo in data/aste.json"
echo ""
echo "Il frontend React usa il proxy /api di Vite verso http://localhost:8001"
