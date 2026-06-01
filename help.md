# Recorder

Enregistre un flux MXL (vidéo + N pistes audio) vers un fichier. Profils codec broadcast, segmentation automatique, nommage par template, bibliothèque de clips.

## Sources

Les sources vidéo et audio sont câblées depuis la page **Câbles** (hot-wire). L'UI affiche les sources actives avec leurs infos de format (résolution, fps, chroma, canaux).

## Profils codec

| Famille | Profils |
|---------|---------|
| H.264 / FFV1 | Proxy (8 Mb/s), Mezzanine (50 Mb/s), Archive (lossless) |
| Apple ProRes | Proxy, LT, 422, HQ, 4444 |
| Avid DNxHD | SQ (115 Mb/s), HQ (175 Mb/s), HQX (220 Mb/s) — **1080p uniquement** |

> **DNxHD** exige des combinaisons résolution × fps × bitrate standardisées Avid. Hors de ces combinaisons, ffmpeg refusera et le job échouera.

## Flux audio multiples

Configurer le nombre de flux audio au déploiement (1 à 8). Chaque flux est câblé indépendamment et enregistré comme une piste audio séparée dans le fichier de sortie.

## Segmentation

Découper l'enregistrement en fichiers de durée fixe : 10 min, 30 min, 1h, ou désactivé.

## Nommage

Template avec variables : `%date%` (YYYYMMDD), `%heure%` (HHMMSS), `%n%` (compteur). Exemple : `tournage_%date%_%heure%` → `tournage_20260531_141500.mp4`.

## Bibliothèque

La section bibliothèque liste les clips enregistrés avec durée, taille et date. Le clip en cours d'enregistrement est marqué **live**.

## Notes

- Le container doit être associé à un projet pour accéder au bon dossier de stockage
- Les credentials filebrowser (stockage) sont persistés dans la config — ils survivent au redémarrage du container
