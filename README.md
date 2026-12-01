# sparky2garmin

Copie vos **exercices** et **workouts** de [SparkyFitness](https://github.com/CodeWithCJ/SparkyFitness) vers **Garmin Connect**.

| Dans SparkyFitness | Devient dans Garmin Connect |
| --- | --- |
| Séance terminée (journal d'exercices) : musculation, course, vélo, etc. | **Activité** (avec séries, reps, charges et repos pour la musculation, distance/calories/FC pour le cardio) |
| Workout / preset (modèle de séance) | **Entraînement** structuré, envoyable sur la montre |
| Plan d'entraînement hebdomadaire | Séances placées dans le **calendrier** Garmin (donc sur la montre le bon jour) |
| Pesée (check-in) : poids, % gras, % eau, masse musculaire, masse osseuse, BMR | **Pesée** Garmin avec composition corporelle (IMC calculé si la taille est connue) |

Seules les données **créées dans SparkyFitness** sont envoyées (sources `Manual`, `Sparky`, `Workout Preset`, `Workout Plan`), comme le fait SparkyFitness pour Apple Health / Health Connect. Ce qui vient déjà de Garmin, Strava, Health Connect, etc. n'est jamais renvoyé : pas de doublons en boucle. Les séances seulement planifiées ou non terminées sont ignorées.

## Installation

Python 3.12 ou plus récent.

```bash
cd sparky2garmin
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Dans `.env`, renseignez au minimum :

- `SPARKY_URL` : l'adresse de votre SparkyFitness
- `SPARKY_API_KEY` : une clé API créée dans SparkyFitness (Paramètres, Clés API). **Lecture seule suffit.**

Puis connectez Garmin une fois (le code MFA est demandé si besoin, les jetons sont gardés dans `data/garmin_tokens`) :

```bash
python sparky2garmin.py login
```

Vérifiez les deux connexions :

```bash
python sparky2garmin.py check
```

## Utilisation

Toujours commencer par une simulation, qui n'envoie rien :

```bash
python sparky2garmin.py sync --dry-run
```

Synchroniser workouts + séances des `LOOKBACK_DAYS` derniers jours (14 par défaut) :

```bash
python sparky2garmin.py sync
```

Rattraper tout l'historique depuis une date :

```bash
python sparky2garmin.py activities --since 2025-01-01
```

Autres commandes :

| Commande | Effet |
| --- | --- |
| `workouts [--name Push] [--force]` | Envoie/met à jour les presets comme entraînements Garmin |
| `activities [--since DATE] [--update-changed]` | Envoie les séances terminées. `--update-changed` remplace sur Garmin une séance modifiée ensuite dans Sparky |
| `schedule [--days 28]` | Place les séances des plans hebdomadaires Sparky dans le calendrier Garmin (et les déplace/retire si le plan change). Les plans séquentiels n'ont pas de jours fixes et ne sont pas planifiés |
| `weight [--since DATE]` | Envoie les pesées. Une pesée déjà présente sur Garmin ce jour-là (même poids, venant de la balance ou de Garmin) n'est pas dupliquée ; une pesée corrigée dans Sparky remplace l'ancienne |
| `sync --force` | Renvoie tout : remplace les activités et entraînements déjà envoyés (après une correction de noms d'exercices, par exemple) |
| `activities --dry-run --save-fit ./fit` | Écrit les fichiers FIT générés pour inspection |
| `map "Nom d'exercice" ...` | Montre l'exercice Garmin choisi |
| `map --search curl` | Cherche dans le catalogue Garmin (1527 exercices) |

Les relances sont sans risque : `data/state.json` mémorise ce qui a déjà été envoyé.

### Automatiser

Cron, toutes les heures :

```bash
0 * * * * cd /chemin/sparky2garmin && .venv/bin/python sparky2garmin.py sync >> data/sync.log 2>&1
```

### Docker / TrueNAS

Chaque push sur `main` construit l'image `ghcr.io/spyspirit0/sparky2garmin:latest` (GitHub Actions, amd64 et arm64). L'image ne contient aucun secret : `.env`, jetons Garmin, `state.json` et `exercise_map.json` vivent dans le volume `/data`.

1. Créez un dossier pour les données, par exemple `/mnt/tank/apps/sparky2garmin`, et mettez-y un `.env` (copie de `.env.example`, `chmod 600`).
2. TrueNAS : Apps, Discover Apps, menu ⋮, **Install via YAML** :

```yaml
services:
  sparky2garmin:
    image: ghcr.io/spyspirit0/sparky2garmin:latest
    container_name: sparky2garmin
    volumes:
      - /mnt/tank/apps/sparky2garmin:/data
    environment:
      - SYNC_INTERVAL=21600
    restart: unless-stopped
```

3. Shell de l'app, une seule fois :

```bash
python sparky2garmin.py login
```

Mise à jour : bouton Update de l'app (ou Restart avec "pull image") quand une nouvelle image est publiée. Hors TrueNAS, `docker compose up -d` avec le `docker-compose.yml` du dépôt fait la même chose.

## Correspondance des exercices

Garmin n'accepte que les exercices de son propre catalogue. Chaque nom Sparky est associé, dans cet ordre :

1. à votre correspondance manuelle dans `data/exercise_map.json` (voir `exercise_map.example.json`) ;
2. à une table intégrée de noms de machines et d'exercices de salle courants (`BUILTIN_MAP` dans le script) ;
3. au nom identique du catalogue Garmin ;
4. au nom le plus proche (ex. `Barbell Bench Press - Medium Grip` vers `Barbell Bench Press`) ;
5. à une catégorie par mots-clés, y compris en français (`Développé couché` vers Bench Press, `Tractions` vers Pull Up, `Gainage` vers Plank...) ;
6. sinon, exercice inconnu (la série est quand même envoyée).

Après chaque synchronisation, la liste des associations approximatives et des exercices non reconnus est affichée : corrigez-les dans `data/exercise_map.json`, par exemple :

```json
{
  "Leg Extensions": {"category": "SQUAT", "exercise": ""},
  "Hammer Curls": "Dumbbell Hammer Curl"
}
```

## Comment c'est fait

- Lecture : API SparkyFitness `GET /api/v2/exercise-entries/history` (séances), `GET /api/workout-presets` (workouts), `GET /api/user-preferences` (fuseau horaire).
- Activités : un fichier FIT "activité" est généré avec le SDK FIT officiel de Garmin (`garmin-fit-sdk`), avec un message `set` par série (catégorie et exercice Garmin, reps, charge, durée) et les repos, puis envoyé via [python-garminconnect](https://github.com/cyberjunky/python-garminconnect). Le titre et le résumé des séries sont ensuite posés sur l'activité.
- Horaires : ceux enregistrés par l'écran d'entraînement de Sparky quand ils existent ; sinon l'heure de la séance, sinon midi, avec des séries réparties sur la durée (`DEFAULT_SET_SECONDS`, `DEFAULT_REST_SECONDS`).
- Entraînements : séries identiques regroupées en "N séries", supersets Sparky convertis en blocs répétés, charges en kg, repos minutés.

## Limites connues

- Garmin Connect n'a pas d'API publique pour les particuliers : python-garminconnect utilise l'API web non officielle. Un changement côté Garmin peut casser l'envoi jusqu'à mise à jour de la bibliothèque (`pip install -U garminconnect`).
- Aucune donnée inventée : pas de courbe de fréquence cardiaque (seulement moyenne/max si Sparky les a). Garmin ne calculera donc pas de charge d'entraînement pour ces activités.
- Tour de cou, taille, hanches, pas et FC au repos de Sparky ne sont pas envoyés : Garmin n'a pas d'endroit pour les recevoir.
- Sparky n'enregistre qu'une pesée par jour, sans heure exacte : l'heure de la dernière modification du jour est utilisée, sinon 8 h.
- Le tracé GPS des sorties enregistrées par le téléphone dans Sparky n'est pas transféré (distance et durée oui).
- Si une activité envoyée est supprimée dans Garmin, elle n'est pas renvoyée automatiquement : retirez sa ligne de `data/state.json`.

## Tests

```bash
python tests/test_offline.py && python tests/test_schedule.py && python tests/test_weight.py
```

Le test lance un faux serveur SparkyFitness, génère les activités FIT et les relit avec le décodeur officiel Garmin, et valide les entraînements avec le modèle de python-garminconnect.
