#!/bin/sh
# Fetch Rebrickable catalogue CSVs and build the local index.
# Run once after cloning:  ./setup.sh
set -e

BASE="https://cdn.rebrickable.com/media/downloads"
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/data"

FILES="
colors.csv
elements.csv
inventories.csv
inventory_minifigs.csv
inventory_parts.csv
inventory_sets.csv
minifigs.csv
part_categories.csv
part_relationships.csv
parts.csv
set_mappings.csv
sets.csv
themes.csv
"

for f in $FILES; do
    if [ -s "$DIR/data/$f" ]; then
        echo "skip  $f (already present)"
    else
        echo "fetch $f"
        curl -fsSL --retry 3 -A "Mozilla/5.0" "$BASE/$f.gz" -o "$DIR/data/$f.gz"
        gunzip -f "$DIR/data/$f.gz"
    fi
done

echo "building index.pkl (takes ~30s)..."
cd "$DIR"
python3 -c "
import match
match.load(verbose=True)
print('index built')
"
