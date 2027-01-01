#!/bin/bash
# Publica las fechas del ultimo reentrenamiento en la rama "estado" del repo.
# La rama tiene siempre un unico commit (se sobrescribe), asi no engorda.
set -e
NYC=/home/pedro/NYC
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/id_estado -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

"$NYC/venv/bin/python" -c '
import json, pickle, sys
m = pickle.load(open(sys.argv[1], "rb"))
json.dump({"train_date": m["train_date"], "data_until": m.get("data_until")}, open(sys.argv[2], "w"))
' "$NYC/modelo_xgboost_final.pkl" "$TMP/estado.json"

git -C "$TMP" init -q
git -C "$TMP" add estado.json
git -C "$TMP" -c user.name=Pedro-Heredia -c user.email=92536783+Pedro-Heredia@users.noreply.github.com commit -qm "Estado del modelo"
git -C "$TMP" push -qf git@github.com:Pedro-Heredia/NYC-Metro-Predictor.git HEAD:estado
echo "Estado publicado: $(cat "$TMP/estado.json")"
