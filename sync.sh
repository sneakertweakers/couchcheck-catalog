#!/usr/bin/env bash
set -euo pipefail

mode="${1:?catalog mode required}"
requests="${2:?request budget required}"
case "$mode" in index|backfill|daily) ;; *) exit 64 ;; esac
[[ "$requests" =~ ^[1-9][0-9]{0,3}$ ]] && (( requests <= 3600 )) || exit 64

mkdir -p state
tag="catalog-checkpoints"
release="$(gh release list --limit 30 --json tagName --jq '.[]|select(.tagName == "catalog-checkpoints")|.tagName')"
if [[ -z "$release" ]]; then
    [[ "$mode" == "index" ]] || { echo 'Start with the initial index workflow.' >&2; exit 1; }
    gh release create "$tag" --title "Catalog recovery checkpoints" --notes "Rolling, TVmaze-only data under CC BY-SA 4.0." --prerelease --latest=false
fi
assets="$(gh release view "$tag" --json assets --jq '.assets|sort_by(.updatedAt)|reverse|.[].name')"
working="state/checkpoint.json.gz"
prior="state/prior.json.gz"
write_slot=a
restored=false
while IFS= read -r name; do
    case "$name" in
        checkpoint-a.json.gz) other=b ;;
        checkpoint-b.json.gz) other=a ;;
        *) continue ;;
    esac
    if gh release download "$tag" --pattern "$name" --dir state --clobber &&
       python3 catalog.py check --state "state/$name"; then
        cp "state/$name" "$working"
        cp "$working" "$prior"
        write_slot="$other"
        restored=true
        break
    fi
done <<< "$assets"
if [[ "$restored" == false && ( "$mode" != index || -n "$assets" ) ]]; then
    echo 'No usable checkpoint could be restored. Inspect the release before proceeding.' >&2
    exit 1
fi

# The previous slot stays available if this upload is interrupted. Ingestion
# failure retains the newest validated local checkpoint and skips deployment.
ingest_status=0
python3 catalog.py "$mode" --state "$working" --requests "$requests" || ingest_status=$?
if ! cmp -s "$working" "$prior"; then
    python3 catalog.py check --state "$working"
    new="state/checkpoint-$write_slot.json.gz"
    cp "$working" "$new"
    gh release upload "$tag" "$new" --clobber
fi
if (( ingest_status != 0 )); then exit "$ingest_status"; fi

if [[ "${CATALOG_PUBLISH:-false}" != true ]]; then
    exit 0
fi
if ! python3 catalog.py check --state "$working" | grep -q 'indexComplete=True'; then
    echo 'Catalog index is incomplete. Saved checkpoint; skipped deploy.'
    exit 0
fi
if [[ -f "$prior" ]] && python3 catalog.py check --state "$prior" | grep -q 'indexComplete=True'; then
    python3 catalog.py build --state "$prior" --output dist
fi
python3 catalog.py build --state "$working" --output dist --keep-previous
