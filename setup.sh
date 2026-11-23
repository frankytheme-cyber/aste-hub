#!/bin/bash
# Setup iniziale — installa le dipendenze Python

set -e
cd "$(dirname "$0")"

echo "📦 Installo dipendenze Python..."
python3 -m pip install -r requirements.txt

echo "📁 Creo cartella dati..."
mkdir -p data

echo ""
echo "✅ Setup completato!"
echo ""
echo "Per avviare il backend:"
echo "  ./start.sh"
echo ""
echo "Per eseguire lo scraping manuale da CLI:"
echo "  python3 -m scraper.main   # catalogo completo in data/aste.json"
echo ""
echo "Il frontend React (case-asta.jsx) si connette automaticamente a http://localhost:8000"
